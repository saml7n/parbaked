"""Tests for local-disk, eject-friendly file uploads (#705)."""

from __future__ import annotations

import io
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.testclient import TestClient
from sqlmodel import Field, Session, SQLModel
from starlette.datastructures import Headers

from parbaked.auth.jwt import create_jwt
from parbaked.auth.models import User, UserStatus
from parbaked.auth.passwords import hash_password
from parbaked.config import ParbakedConfig, UploadsConfig
from parbaked.eject import eject
from parbaked.mcp.tools.add_model import tool_add_model
from parbaked.mcp.tools.add_route import tool_add_route
from parbaked.runtime import create_app, current_user, get_session
from parbaked.uploads import (
    UploadError,
    delete_upload,
    resolve_upload_path,
    sanitize_filename,
    save_upload,
    sign_upload_url,
    verify_upload_signature,
)


def _make_upload(
    filename: str,
    content: bytes,
    content_type: str = "application/octet-stream",
) -> UploadFile:
    return UploadFile(
        file=io.BytesIO(content),
        filename=filename,
        headers=Headers({"content-type": content_type}),
    )


class _PhotoUploadTestModel(SQLModel, table=True):
    __tablename__ = "photo_upload_test"
    id: int | None = Field(default=None, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id")
    caption: str = ""
    image: str = ""


class _GlobalAssetUploadTestModel(SQLModel, table=True):
    __tablename__ = "global_asset_upload_test"
    id: int | None = Field(default=None, primary_key=True)
    asset: str = ""


# ---------------------------------------------------------------------------
# Config & validation
# ---------------------------------------------------------------------------


def test_uploads_config_defaults_and_toml(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text(
        '[uploads]\nroot = "./my_uploads"\nmax_size_bytes = 2048\n'
        'allowed_mime_types = ["image/png", "text/*"]\nsigned_url_ttl_seconds = 120\n'
    )
    cfg = ParbakedConfig.from_project_root(tmp_path)
    assert cfg.uploads.root == "./my_uploads"
    assert cfg.uploads.max_size_bytes == 2048
    assert cfg.uploads.allowed_mime_types == ["image/png", "text/*"]
    assert cfg.uploads.signed_url_ttl_seconds == 120


def test_path_traversal_and_filename_sanitisation(tmp_path: Path) -> None:
    assert sanitize_filename("hello world!.png") == "hello_world_.png"

    for bad in ["", ".", "..", "../secret.txt", "/etc/passwd", "a/b.txt", "a\\b.txt", "a\x00b.txt"]:
        with pytest.raises(UploadError) as exc:
            sanitize_filename(bad)
        assert exc.value.status_code == 400

    with pytest.raises(UploadError):
        resolve_upload_path(tmp_path, "../evil", "1", "ok.txt")
    with pytest.raises(UploadError):
        resolve_upload_path(tmp_path, "photos", "../1", "ok.txt")


def test_size_cap_and_mime_validation(tmp_path: Path) -> None:
    cfg = UploadsConfig(
        root=str(tmp_path),
        max_size_bytes=16,
        allowed_mime_types=["image/png", "text/*"],
    )

    # Under size cap + allowed MIME succeeds
    rel = save_upload(
        _make_upload("note.txt", b"hello", "text/plain; charset=utf-8"),
        table="notes",
        row_id=7,
        config=cfg,
    )
    assert rel == "notes/7/note.txt"
    assert (tmp_path / "notes" / "7" / "note.txt").read_bytes() == b"hello"

    # Over size cap fails with 413 and writes nothing
    with pytest.raises(UploadError) as exc_size:
        save_upload(
            _make_upload("big.txt", b"x" * 17, "text/plain"),
            table="notes",
            row_id=8,
            config=cfg,
        )
    assert exc_size.value.status_code == 413
    assert not (tmp_path / "notes" / "8").exists()

    # Disallowed MIME fails with 415
    with pytest.raises(UploadError) as exc_mime:
        save_upload(
            _make_upload("app.exe", b"mz", "application/x-msdownload"),
            table="notes",
            row_id=9,
            config=cfg,
        )
    assert exc_mime.value.status_code == 415


def test_delete_upload_removes_file_and_prunes_empty_dirs(tmp_path: Path) -> None:
    cfg = UploadsConfig(root=str(tmp_path))
    rel = save_upload(
        _make_upload("pic.png", b"\x89PNG", "image/png"),
        table="photos",
        row_id=42,
        config=cfg,
    )
    assert (tmp_path / rel).is_file()
    assert delete_upload(rel, config=cfg) is True
    assert not (tmp_path / rel).exists()
    assert not (tmp_path / "photos" / "42").exists()
    assert not (tmp_path / "photos").exists()
    assert tmp_path.is_dir()
    assert delete_upload(rel, config=cfg) is False


def test_signed_url_sign_and_verify() -> None:
    secret = "a" * 40
    url = sign_upload_url("photos/1/pic.png", secret=secret, expires_in=60, now=1000)
    assert url.startswith("/uploads/photos/1/pic.png?expires=1060&sig=")
    sig = url.split("sig=")[1]
    assert verify_upload_signature(
        "photos/1/pic.png", expires=1060, sig=sig, secret=secret, now=1050
    )
    assert not verify_upload_signature(
        "photos/1/pic.png", expires=1060, sig=sig, secret=secret, now=1061
    )
    assert not verify_upload_signature(
        "photos/1/pic.png", expires=1060, sig="bad", secret=secret, now=1050
    )


# ---------------------------------------------------------------------------
# HTTP upload + serving + auth gate + signed URLs
# ---------------------------------------------------------------------------


def _seed_active_user(engine, email: str) -> User:
    with Session(engine) as session:
        user = User(
            email=email,
            name=email.split("@")[0],
            password_hash=hash_password("ValidPass123!"),
            status=UserStatus.active,
            email_verified=True,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        return user


def test_http_multipart_upload_serving_auth_and_signed_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "upload_demo"\n[uploads]\nroot = "./uploads"\nmax_size_bytes = 65536\n'
    )
    monkeypatch.chdir(tmp_path)
    cfg = ParbakedConfig.from_project_root(
        tmp_path,
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
    )
    app = create_app(
        config=cfg,
        secrets_file=tmp_path / ".secrets",
        banner=False,
    )
    pb = app.state.parbaked
    if _PhotoUploadTestModel.__tablename__ not in SQLModel.metadata.tables:
        SQLModel.metadata._add_table(
            _PhotoUploadTestModel.__tablename__,
            None,
            _PhotoUploadTestModel.__table__,
        )
    SQLModel.metadata.create_all(pb.engine)

    # Mount a consumer multipart POST route at /api/photos (>8KB tests BodySizeLimitMiddleware)
    api_router = APIRouter(prefix="/api/photos")

    @api_router.post("")
    def upload_photo(
        caption: str = Form(...),
        image: UploadFile = File(...),
        session: Session = Depends(get_session),
        user: User = Depends(current_user),
    ):
        row = _PhotoUploadTestModel(user_id=user.id, caption=caption, image="")
        session.add(row)
        session.commit()
        session.refresh(row)
        rel = save_upload(
            image,
            table="photo_upload_test",
            row_id=row.id,
            config=pb.config.uploads,
            base_dir=tmp_path / "uploads",
        )
        row.image = rel
        session.add(row)
        session.commit()
        session.refresh(row)
        return {"id": row.id, "image": row.image}

    app.include_router(api_router)

    owner = _seed_active_user(pb.engine, "owner@example.com")
    other = _seed_active_user(pb.engine, "other@example.com")

    client = TestClient(app)
    owner_token = create_jwt(owner.id, pb.config)
    other_token = create_jwt(other.id, pb.config)

    # Upload a 12KB PNG (> 8KB default JSON body limit, < 64KB upload limit)
    payload = b"\x89PNG\r\n\x1a\n" + b"0" * (12 * 1024)
    resp = client.post(
        "/api/photos",
        data={"caption": "sunset"},
        files={"image": ("sunset.png", payload, "image/png")},
        headers={"Authorization": f"Bearer {owner_token}"},
    )
    assert resp.status_code == 200, resp.text
    rel_path = resp.json()["image"]
    assert rel_path.startswith("photo_upload_test/")
    assert (tmp_path / "uploads" / rel_path).read_bytes() == payload

    # Unauthenticated download -> 401
    unauth = client.get(f"/uploads/{rel_path}")
    assert unauth.status_code == 401

    # Different user -> 403 (row-access rule)
    wrong_user = client.get(
        f"/uploads/{rel_path}",
        headers={"Authorization": f"Bearer {other_token}"},
    )
    assert wrong_user.status_code == 403

    # Owner -> 200 with detected content-type and nosniff
    ok = client.get(
        f"/uploads/{rel_path}",
        headers={"Authorization": f"Bearer {owner_token}"},
    )
    assert ok.status_code == 200
    assert ok.content == payload
    assert ok.headers["content-type"].startswith("image/png")
    assert ok.headers["x-content-type-options"] == "nosniff"

    # Signed URL -> 200 without auth
    signed = sign_upload_url(rel_path, secret=pb.config.jwt_secret, expires_in=300)
    signed_ok = client.get(signed)
    assert signed_ok.status_code == 200
    assert signed_ok.content == payload

    # Tampered signed URL -> 403
    tampered = client.get(signed[:-4] + "0000")
    assert tampered.status_code == 403

    # Expired signed URL -> 403
    expired = sign_upload_url(rel_path, secret=pb.config.jwt_secret, expires_in=1, now=1)
    assert client.get(expired).status_code == 403


# ---------------------------------------------------------------------------
# MCP tool_add_model + tool_add_route
# ---------------------------------------------------------------------------


def test_mcp_add_model_file_field_and_add_route_multipart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "parbaked.toml").write_text('app_name = "gallery"\n')
    monkeypatch.chdir(tmp_path)

    res_model = tool_add_model(
        "Photo",
        fields={"caption": "str", "image": "file", "thumbnail": "file | None"},
        per_user=True,
    )
    assert res_model["ok"] is True
    models_src = (tmp_path / "models.py").read_text()
    assert "image: str  # parbaked:file" in models_src
    assert "thumbnail: str | None = None  # parbaked:file" in models_src

    res_route = tool_add_route("/api/photos", requires_auth=True, http_method="post")
    assert res_route["ok"] is True
    assert res_route["multipart"] is True
    assert res_route["file_fields"] == ["image", "thumbnail"]

    route_src = (tmp_path / "routes" / "api" / "photos.py").read_text()
    assert "UploadFile = File(...)" in route_src
    assert "Form(...)" in route_src
    assert "save_upload(" in route_src


# ---------------------------------------------------------------------------
# Eject copies uploads/ and documents it in MANIFEST.md
# ---------------------------------------------------------------------------


def test_eject_copies_uploads_and_documents_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "eject_uploads"\n[uploads]\nroot = "./uploads"\n'
    )
    monkeypatch.chdir(tmp_path)

    uploads_dir = tmp_path / "uploads"
    save_upload(
        _make_upload("doc.txt", b"important doc", "text/plain"),
        table="documents",
        row_id=3,
        config=UploadsConfig(root=str(uploads_dir)),
    )

    cfg = ParbakedConfig.from_project_root(
        tmp_path,
        database_url=f"sqlite:///{tmp_path / 'eject.db'}",
    )
    app = create_app(
        config=cfg,
        secrets_file=tmp_path / ".secrets",
        banner=False,
    )
    pb = app.state.parbaked

    export_dir = tmp_path / "export"
    eject(export_dir, config=pb.config)

    exported_file = export_dir / "uploads" / "documents" / "3" / "doc.txt"
    assert exported_file.is_file()
    assert exported_file.read_bytes() == b"important doc"

    manifest = (export_dir / "MANIFEST.md").read_text()
    assert "uploads/" in manifest
    assert "uploads/<table>/<row-id>/<filename>" in manifest
    assert "re-attach" in manifest


def test_ownership_fails_closed_on_unregistered_table_and_handles_uuid_pk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uuid import uuid4

    class _UuidMemoModel(SQLModel, table=True):
        __tablename__ = "uuid_memo_705"
        memo_id: UUID = Field(default_factory=uuid4, primary_key=True)
        user_id: str
        file_path: str

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "uuid_demo"\n[uploads]\nroot = "./uploads"\n'
    )
    cfg = ParbakedConfig.from_project_root(tmp_path, database_url=f"sqlite:///{tmp_path / 't.db'}")
    app = create_app(config=cfg, secrets_file=tmp_path / ".secrets", banner=False)
    pb = app.state.parbaked
    SQLModel.metadata.create_all(pb.engine)

    alice = _seed_active_user(pb.engine, "alice_uuid@example.com")
    bob = _seed_active_user(pb.engine, "bob_uuid@example.com")
    alice_tok = create_jwt(alice.id, pb.config)
    bob_tok = create_jwt(bob.id, pb.config)

    # Unregistered table must fail closed (403)
    unreg_path = tmp_path / "uploads" / "ghost_table" / "1" / "secret.txt"
    unreg_path.parent.mkdir(parents=True, exist_ok=True)
    unreg_path.write_bytes(b"ghost")

    memo = _UuidMemoModel(user_id=str(alice.id), file_path="")
    with Session(pb.engine) as session:
        session.add(memo)
        session.commit()
        session.refresh(memo)
        memo.file_path = f"uuid_memo_705/{memo.memo_id}/note.txt"
        session.add(memo)
        session.commit()
        session.refresh(memo)
    memo_file = tmp_path / "uploads" / "uuid_memo_705" / str(memo.memo_id) / "note.txt"
    memo_file.parent.mkdir(parents=True, exist_ok=True)
    memo_file.write_bytes(b"alice-memo")

    client = TestClient(app)
    assert (
        client.get(
            "/uploads/ghost_table/1/secret.txt",
            headers={"Authorization": f"Bearer {bob_tok}"},
        ).status_code
        == 403
    )
    # Non-id UUID PK: owner gets 200, other user gets 403
    assert (
        client.get(
            f"/uploads/uuid_memo_705/{memo.memo_id}/note.txt",
            headers={"Authorization": f"Bearer {alice_tok}"},
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/uploads/uuid_memo_705/{memo.memo_id}/note.txt",
            headers={"Authorization": f"Bearer {bob_tok}"},
        ).status_code
        == 403
    )


def test_delete_me_erases_user_uploads_and_invalidates_signed_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "gdpr_demo"\n[uploads]\nroot = "./uploads"\n'
    )
    cfg = ParbakedConfig.from_project_root(tmp_path, database_url=f"sqlite:///{tmp_path / 't.db'}")
    app = create_app(config=cfg, secrets_file=tmp_path / ".secrets", banner=False)
    pb = app.state.parbaked
    if _PhotoUploadTestModel.__tablename__ not in SQLModel.metadata.tables:
        SQLModel.metadata._add_table(
            _PhotoUploadTestModel.__tablename__,
            None,
            _PhotoUploadTestModel.__table__,
        )
    SQLModel.metadata.create_all(pb.engine)

    alice = _seed_active_user(pb.engine, "alice_gdpr@example.com")
    alice_tok = create_jwt(alice.id, pb.config)
    row = _PhotoUploadTestModel(user_id=alice.id, caption="bye", image="")
    with Session(pb.engine) as session:
        session.add(row)
        session.commit()
        session.refresh(row)
    rel = save_upload(
        _make_upload("bye.png", b"data", "image/png"),
        table="photo_upload_test",
        row_id=row.id,
        config=pb.config.uploads,
        base_dir=tmp_path / "uploads",
    )
    with Session(pb.engine) as session:
        db_row = session.get(_PhotoUploadTestModel, row.id)
        assert db_row is not None
        db_row.image = rel
        session.add(db_row)
        session.commit()
    signed = sign_upload_url(rel, secret=pb.config.jwt_secret, expires_in=300)
    client = TestClient(app)
    assert client.get(signed).status_code == 200
    assert (
        client.delete("/auth/me", headers={"Authorization": f"Bearer {alice_tok}"}).status_code
        == 204
    )
    assert not (tmp_path / "uploads" / rel).exists()
    assert client.get(signed).status_code == 404


def test_fly_env_override_and_ignore_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from parbaked.uploads import resolve_uploads_root

    monkeypatch.setenv("PARBAKED_UPLOADS_ROOT", str(tmp_path / "fly_data_uploads"))
    assert resolve_uploads_root(UploadsConfig()) == (tmp_path / "fly_data_uploads").resolve()

    repo_root = Path(__file__).resolve().parents[1]
    assert (
        "uploads/" in (repo_root / "src/parbaked/cli/templates/starter/gitignore.tpl").read_text()
    )
    assert (
        "uploads/" in (repo_root / "src/parbaked/cli/deploy_templates/dockerignore.tpl").read_text()
    )
    assert (
        'PARBAKED_UPLOADS_ROOT = "/data/uploads"'
        in (repo_root / "src/parbaked/cli/deploy_templates/fly.toml.tpl").read_text()
    )


def test_standalone_eject_ports_upload_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from parbaked.eject import eject
    from parbaked.mcp.tools.add_model import tool_add_model
    from parbaked.mcp.tools.add_route import tool_add_route

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "sa_up"\n[uploads]\nroot = "./uploads"\n')
    (tmp_path / "models.py").write_text("from sqlmodel import Field, SQLModel\n")
    (tmp_path / "routes").mkdir()
    assert tool_add_model("Photo", {"image": "file"}, per_user=True)["ok"] is True
    assert tool_add_route("/api/photos", http_method="post", model="Photo")["ok"] is True

    cfg = ParbakedConfig.from_project_root(tmp_path, database_url=f"sqlite:///{tmp_path / 't.db'}")
    app = create_app(config=cfg, secrets_file=tmp_path / ".secrets", banner=False)
    export_dir = tmp_path / "standalone_out"
    eject(export_dir, config=app.state.parbaked.config, standalone=True)

    ported_route = (export_dir / "routes" / "api" / "photos.py").read_text()
    assert "from parbaked" not in ported_route
    assert "from main import" in ported_route
    main_py = (export_dir / "main.py").read_text()
    assert "/uploads/{table}/{row_id}/{filename}" in main_py
    assert "uploads/" in (export_dir / ".dockerignore").read_text()


def test_rolled_back_delete_preserves_upload_and_custom_root_cleans_on_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "custom_root_demo"\n[uploads]\nroot = "./media"\n'
    )
    cfg = ParbakedConfig.from_project_root(tmp_path, database_url=f"sqlite:///{tmp_path / 't.db'}")
    app = create_app(config=cfg, secrets_file=tmp_path / ".secrets", banner=False)
    pb = app.state.parbaked
    if _PhotoUploadTestModel.__tablename__ not in SQLModel.metadata.tables:
        SQLModel.metadata._add_table(
            _PhotoUploadTestModel.__tablename__,
            None,
            _PhotoUploadTestModel.__table__,
        )
    SQLModel.metadata.create_all(pb.engine)
    alice = _seed_active_user(pb.engine, "alice_rb@example.com")
    alice_tok = create_jwt(alice.id, pb.config)

    row = _PhotoUploadTestModel(user_id=alice.id, caption="rb", image="")
    with Session(pb.engine) as session:
        session.add(row)
        session.commit()
        session.refresh(row)
    rel = save_upload(
        _make_upload("keep.png", b"png-bytes", "image/png"),
        table="photo_upload_test",
        row_id=row.id,
        config=pb.config.uploads,
        base_dir=tmp_path / "media",
    )
    with Session(pb.engine) as session:
        db_row = session.get(_PhotoUploadTestModel, row.id)
        assert db_row is not None
        db_row.image = rel
        session.add(db_row)
        session.commit()

    # Rolled-back delete must keep the file on disk
    with Session(pb.engine) as session:
        db_row = session.get(_PhotoUploadTestModel, row.id)
        assert db_row is not None
        session.delete(db_row)
        session.flush()
        session.rollback()
    assert (tmp_path / "media" / rel).exists()
    client = TestClient(app)
    assert (
        client.get(f"/uploads/{rel}", headers={"Authorization": f"Bearer {alice_tok}"}).status_code
        == 200
    )

    # Committed delete must remove the file from custom root ./media
    with Session(pb.engine) as session:
        db_row = session.get(_PhotoUploadTestModel, row.id)
        assert db_row is not None
        session.delete(db_row)
        session.commit()
    assert not (tmp_path / "media" / rel).exists()


def test_bulk_delete_and_id_reuse_cannot_serve_orphan_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import text

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "bulk_demo"\n[uploads]\nroot = "./uploads"\n'
    )
    cfg = ParbakedConfig.from_project_root(tmp_path, database_url=f"sqlite:///{tmp_path / 't.db'}")
    app = create_app(config=cfg, secrets_file=tmp_path / ".secrets", banner=False)
    pb = app.state.parbaked
    if _PhotoUploadTestModel.__tablename__ not in SQLModel.metadata.tables:
        SQLModel.metadata._add_table(
            _PhotoUploadTestModel.__tablename__,
            None,
            _PhotoUploadTestModel.__table__,
        )
    SQLModel.metadata.create_all(pb.engine)
    alice = _seed_active_user(pb.engine, "alice_bulk@example.com")
    bob = _seed_active_user(pb.engine, "bob_bulk@example.com")
    bob_tok = create_jwt(bob.id, pb.config)

    row = _PhotoUploadTestModel(user_id=alice.id, caption="a", image="")
    with Session(pb.engine) as session:
        session.add(row)
        session.commit()
        session.refresh(row)
    rel = save_upload(
        _make_upload("secret.png", b"alice-secret", "image/png"),
        table="photo_upload_test",
        row_id=row.id,
        config=pb.config.uploads,
        base_dir=tmp_path / "uploads",
    )
    with Session(pb.engine) as session:
        db_row = session.get(_PhotoUploadTestModel, row.id)
        assert db_row is not None
        db_row.image = rel
        session.add(db_row)
        session.commit()
    old_signed = sign_upload_url(rel, secret=pb.config.jwt_secret, expires_in=300)

    # Raw SQL delete leaves orphan file on disk; Bob reuses the same row ID
    with Session(pb.engine) as session:
        session.execute(text("DELETE FROM photo_upload_test WHERE id = :rid"), {"rid": row.id})
        session.add(_PhotoUploadTestModel(id=row.id, user_id=bob.id, caption="b", image=""))
        session.commit()

    client = TestClient(app)
    assert (
        client.get(f"/uploads/{rel}", headers={"Authorization": f"Bearer {bob_tok}"}).status_code
        == 404
    )
    assert client.get(old_signed).status_code == 404


def test_file_path_param_collision_and_list_upload_file_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from parbaked.body_limit import _upload_file_slots

    assert _upload_file_slots(UploadFile) == 1
    assert _upload_file_slots(UploadFile | None) == 1
    assert _upload_file_slots(list[UploadFile]) >= 2
    assert _upload_file_slots(list[UploadFile] | None) >= 2

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "pf_demo"\n')
    (tmp_path / "models.py").write_text(
        "from sqlmodel import Field, SQLModel\n\n"
        "class Pf(SQLModel, table=True):\n"
        "    id: int | None = Field(default=None, primary_key=True)\n"
        "    f: str  # parbaked:file\n"
    )
    (tmp_path / "routes").mkdir()
    res = tool_add_route("/api/pf/{f}", http_method="post", model="Pf")
    assert res["ok"] is True
    src = Path(res["file"]).read_text()
    assert "f: str" in src
    assert "f_file: UploadFile = File(...)" in src
    compile(src, res["file"], "exec")
