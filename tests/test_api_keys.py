"""Regression tests for per-user scoped API keys (#1028)."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import inspect
from sqlmodel import Session, SQLModel, create_engine, select

import parbaked
import parbaked.auth
from parbaked import (
    ParbakedConfig,
    User,
    UserStatus,
    current_user,
    require_admin,
    require_scopes,
)
from parbaked._log_filters import redact_token_paths
from parbaked.app import Parbaked
from parbaked.auth.jwt import create_jwt
from parbaked.auth.models import ApiKey
from parbaked.auth.passwords import hash_password
from parbaked.auth.tokens import create_admin_session_token
from parbaked.eject import eject
from parbaked.email import ConsoleEmail
from parbaked.hooks import Hooks
from parbaked.migrations import LATEST_VERSION, apply_migrations
from parbaked.operations.api_keys import create_api_key, hash_api_key
from parbaked.operations.users import reject_user

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")


def _make_user(
    session: Session,
    email: str = "alice@example.com",
    *,
    name: str = "Alice",
    status: UserStatus = UserStatus.active,
) -> User:
    user = User(
        email=email,
        name=name,
        password_hash=hash_password("S3cur3-Passphrase!"),
        status=status,
        email_verified_at=datetime.now(UTC),
        approved_at=datetime.now(UTC) if status == UserStatus.active else None,
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


_REQUIRE_NOTES_READ = Depends(require_scopes("notes:read"))
_REQUIRE_NOTES_WRITE = Depends(require_scopes("notes:read", "notes:write"))


def _make_kernel_app(
    tmp_path: Path, **config_overrides
) -> tuple[FastAPI, Parbaked, ParbakedConfig]:
    db_path = tmp_path / "app.db"
    cfg = ParbakedConfig(
        app_name="ApiKeyTest",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        database_url=f"sqlite:///{db_path}",
        ratelimit_signup="1000/minute",
        ratelimit_login="1000/minute",
        ratelimit_admin_reset="1000/minute",
        ratelimit_global="10000/minute",
        **config_overrides,
    )
    app = FastAPI()
    pb = Parbaked(
        config=cfg,
        email=ConsoleEmail(),
        secrets_file=tmp_path / ".parbaked.json",
    )
    pb.install(app)

    @app.get("/api/whoami")
    def whoami(user: User = Depends(current_user)) -> dict:
        return {"id": str(user.id), "email": user.email}

    @app.get("/api/notes")
    def read_notes(user: User = _REQUIRE_NOTES_READ) -> dict:
        return {"email": user.email, "action": "read"}

    @app.post("/api/notes")
    def write_notes(user: User = _REQUIRE_NOTES_WRITE) -> dict:
        return {"email": user.email, "action": "write"}

    @app.get("/api/admin-check")
    def admin_check(claims: dict = Depends(require_admin)) -> dict:
        return {"sub": claims["sub"]}

    return app, pb, cfg


def test_public_exports() -> None:
    assert "require_scopes" in parbaked.__all__
    assert "require_scopes" in parbaked.auth.__all__
    with pytest.raises(ValueError, match="at least one scope"):
        require_scopes()
    with pytest.raises(ValueError, match="Invalid scope"):
        require_scopes("BAD SCOPE")


def test_self_service_create_list_use_and_revoke(tmp_path: Path) -> None:
    app, pb, cfg = _make_kernel_app(tmp_path)
    with Session(pb.engine) as session:
        alice = _make_user(session, "alice@example.com")
        bob = _make_user(session, "bob@example.com")
        alice_jwt = create_jwt(alice.id, cfg)
        bob_jwt = create_jwt(bob.id, cfg)

    client = TestClient(app)

    # Create a scoped key via session JWT.
    resp = client.post(
        "/auth/me/api-keys",
        headers={"Authorization": f"Bearer {alice_jwt}"},
        json={"name": "laptop-cli", "scopes": ["notes:read", "notes:read"], "expires_in_days": 30},
    )
    assert resp.status_code == 201, resp.text
    assert resp.headers.get("cache-control") == "no-store"
    created = resp.json()
    raw_key = created["key"]
    key_id = created["id"]
    assert raw_key.startswith("pbk_")
    assert created["key_prefix"] == raw_key[:12]
    assert created["scopes"] == ["notes:read"]
    assert created["active"] is True
    assert created["expires_at"] is not None
    assert created["last_used_at"] is None

    # Only the SHA-256 digest is stored in SQLite, never the raw key.
    with Session(pb.engine) as session:
        row = session.get(ApiKey, UUID(key_id))
        assert row is not None
        assert row.key_hash == hash_api_key(raw_key)
        assert row.key_hash != raw_key

    # Listing keys never exposes the raw key.
    list_resp = client.get(
        "/auth/me/api-keys",
        headers={"Authorization": f"Bearer {alice_jwt}"},
    )
    assert list_resp.status_code == 200
    assert list_resp.headers.get("cache-control") == "no-store"
    keys = list_resp.json()["keys"]
    assert len(keys) == 1
    assert keys[0]["id"] == key_id
    assert "key" not in keys[0]

    # Key authenticates via Authorization: Bearer pbk_... on /auth/me and custom routes.
    me_resp = client.get("/auth/me", headers={"Authorization": f"Bearer {raw_key}"})
    assert me_resp.status_code == 200
    assert me_resp.json()["email"] == "alice@example.com"

    # Key authenticates via X-API-Key as well.
    x_resp = client.get("/api/whoami", headers={"X-API-Key": raw_key})
    assert x_resp.status_code == 200
    assert x_resp.json()["email"] == "alice@example.com"

    # Fail-closed precedence: bad Authorization header must NOT fall back to valid X-API-Key.
    fail_closed = client.get(
        "/api/whoami",
        headers={"Authorization": "Bearer invalid-jwt", "X-API-Key": raw_key},
    )
    assert fail_closed.status_code == 401
    empty_auth = client.get(
        "/api/whoami",
        headers={"Authorization": "Bearer ", "X-API-Key": raw_key},
    )
    assert empty_auth.status_code == 401

    # last_used_at is recorded after use.
    after_use = client.get("/auth/me/api-keys", headers={"Authorization": f"Bearer {alice_jwt}"})
    assert after_use.json()["keys"][0]["last_used_at"] is not None

    # Scope enforcement: notes:read succeeds, notes:write is forbidden (403).
    ok_read = client.get("/api/notes", headers={"Authorization": f"Bearer {raw_key}"})
    assert ok_read.status_code == 200
    denied = client.post("/api/notes", headers={"Authorization": f"Bearer {raw_key}"})
    assert denied.status_code == 403
    assert "notes:write" in denied.json()["detail"]

    # Interactive session JWT satisfies require_scopes without needing an API key.
    jwt_write = client.post("/api/notes", headers={"Authorization": f"Bearer {alice_jwt}"})
    assert jwt_write.status_code == 200

    # API keys cannot manage API keys or perform account-mutating /auth/me actions.
    assert (
        client.post(
            "/auth/me/api-keys",
            headers={"Authorization": f"Bearer {raw_key}"},
            json={"name": "escalated"},
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/auth/me/api-keys",
            headers={"Authorization": f"Bearer {raw_key}"},
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/auth/me/api-keys/{key_id}",
            headers={"Authorization": f"Bearer {raw_key}"},
        ).status_code
        == 403
    )
    del_me = client.delete("/auth/me", headers={"Authorization": f"Bearer {raw_key}"})
    assert del_me.status_code == 403
    assert (
        client.post(
            "/auth/me/email",
            headers={"Authorization": f"Bearer {raw_key}"},
            json={"new_email": "alice2@example.com"},
        ).status_code
        == 403
    )

    # Cross-user isolation: Bob cannot revoke Alice's key.
    assert (
        client.delete(
            f"/auth/me/api-keys/{key_id}",
            headers={"Authorization": f"Bearer {bob_jwt}"},
        ).status_code
        == 404
    )

    # Alice revokes her key; revocation is idempotent and immediately invalidates the key.
    rev = client.delete(
        f"/auth/me/api-keys/{key_id}",
        headers={"Authorization": f"Bearer {alice_jwt}"},
    )
    assert rev.status_code == 200
    assert rev.json()["revoked"] is True
    assert rev.json()["already_revoked"] is False

    rev_again = client.delete(
        f"/auth/me/api-keys/{key_id}",
        headers={"Authorization": f"Bearer {alice_jwt}"},
    )
    assert rev_again.status_code == 200
    assert rev_again.json()["already_revoked"] is True

    assert client.get("/auth/me", headers={"Authorization": f"Bearer {raw_key}"}).status_code == 401
    assert client.get("/api/whoami", headers={"X-API-Key": raw_key}).status_code == 401

    # Default list hides revoked keys; include_revoked=true shows them.
    assert (
        client.get("/auth/me/api-keys", headers={"Authorization": f"Bearer {alice_jwt}"}).json()[
            "keys"
        ]
        == []
    )
    with_revoked = client.get(
        "/auth/me/api-keys?include_revoked=true",
        headers={"Authorization": f"Bearer {alice_jwt}"},
    ).json()["keys"]
    assert len(with_revoked) == 1
    assert with_revoked[0]["active"] is False
    assert with_revoked[0]["revoked_at"] is not None


def test_expiry_limits_and_validation(tmp_path: Path) -> None:
    app, pb, cfg = _make_kernel_app(tmp_path, api_keys_max_per_user=2, api_key_max_expiry_days=30)
    with Session(pb.engine) as session:
        alice = _make_user(session)
        alice_jwt = create_jwt(alice.id, cfg)

    client = TestClient(app)

    # Exceeding max expiry days returns 422.
    bad_exp = client.post(
        "/auth/me/api-keys",
        headers={"Authorization": f"Bearer {alice_jwt}"},
        json={"name": "too-long", "expires_in_days": 31},
    )
    assert bad_exp.status_code == 422

    # Invalid scope returns 422.
    bad_scope = client.post(
        "/auth/me/api-keys",
        headers={"Authorization": f"Bearer {alice_jwt}"},
        json={"name": "bad-scope", "scopes": ["UPPERCASE"]},
    )
    assert bad_scope.status_code == 422

    # Lone surrogate in name returns 422 (never 500).
    surrogate = client.post(
        "/auth/me/api-keys",
        headers={"Authorization": f"Bearer {alice_jwt}", "Content-Type": "application/json"},
        content=b'{"name":"bad\\ud800key"}',
    )
    assert surrogate.status_code == 422

    # Active key limit enforcement (max 2).
    k1 = client.post(
        "/auth/me/api-keys",
        headers={"Authorization": f"Bearer {alice_jwt}"},
        json={"name": "key-1"},
    )
    k2 = client.post(
        "/auth/me/api-keys",
        headers={"Authorization": f"Bearer {alice_jwt}"},
        json={"name": "key-2"},
    )
    assert k1.status_code == 201 and k2.status_code == 201

    k3 = client.post(
        "/auth/me/api-keys",
        headers={"Authorization": f"Bearer {alice_jwt}"},
        json={"name": "key-3"},
    )
    assert k3.status_code == 409

    # Expired key is rejected with 401 and does not count against active cap.
    with Session(pb.engine) as session:
        row = session.get(ApiKey, UUID(k1.json()["id"]))
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(seconds=5)
        session.add(row)
        session.commit()

    assert (
        client.get("/auth/me", headers={"Authorization": f"Bearer {k1.json()['key']}"}).status_code
        == 401
    )

    # Slot freed by expiry allows creating key-3.
    k3_ok = client.post(
        "/auth/me/api-keys",
        headers={"Authorization": f"Bearer {alice_jwt}"},
        json={"name": "key-3"},
    )
    assert k3_ok.status_code == 201


def test_admin_surfaces_reject_user_api_keys_and_admin_api_crud(tmp_path: Path) -> None:
    app, pb, cfg = _make_kernel_app(tmp_path)
    with Session(pb.engine) as session:
        alice = _make_user(session)
        _, raw_key = create_api_key(session, alice, name="ops", scopes=["read"], config=cfg)

    admin_jwt = create_admin_session_token(cfg, ttl_hours=1)
    client = TestClient(app)

    # Valid user API key gets 403 on admin API and require_admin routes (matching user JWTs).
    assert (
        client.get("/admin/api/users", headers={"Authorization": f"Bearer {raw_key}"}).status_code
        == 403
    )
    assert (
        client.get("/api/admin-check", headers={"Authorization": f"Bearer {raw_key}"}).status_code
        == 403
    )

    # Forged pbk_ key gets 401 on admin surfaces.
    assert (
        client.get(
            "/admin/api/users", headers={"Authorization": "Bearer pbk_forged_invalid_key"}
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/api/admin-check", headers={"Authorization": "Bearer pbk_forged_invalid_key"}
        ).status_code
        == 401
    )

    # Admin API CRUD for a user's API keys.
    create_resp = client.post(
        "/admin/api/users/alice@example.com/api-keys",
        headers={"Authorization": f"Bearer {admin_jwt}"},
        json={"name": "admin-minted", "scopes": ["notes:read"], "expires_in_days": 7},
    )
    assert create_resp.status_code == 201
    assert create_resp.headers.get("cache-control") == "no-store"
    minted = create_resp.json()["api_key"]
    assert minted["key"].startswith("pbk_")

    list_resp = client.get(
        "/admin/api/users/alice@example.com/api-keys",
        headers={"Authorization": f"Bearer {admin_jwt}"},
    )
    assert list_resp.status_code == 200
    assert list_resp.json()["count"] == 2
    assert all("key" not in item for item in list_resp.json()["keys"])

    del_resp = client.delete(
        f"/admin/api/users/alice@example.com/api-keys/{minted['id']}",
        headers={"Authorization": f"Bearer {admin_jwt}"},
    )
    assert del_resp.status_code == 200
    assert del_resp.json()["revoked"] is True
    assert (
        client.get("/auth/me", headers={"Authorization": f"Bearer {minted['key']}"}).status_code
        == 401
    )


def test_reject_and_gdpr_delete_invalidate_api_keys(tmp_path: Path) -> None:
    app, pb, cfg = _make_kernel_app(tmp_path)
    with Session(pb.engine) as session:
        alice = _make_user(session, "alice@example.com")
        bob = _make_user(session, "bob@example.com")
        _, alice_key = create_api_key(session, alice, name="alice-script", config=cfg)
        _, bob_key = create_api_key(session, bob, name="bob-script", config=cfg)
        bob_jwt = create_jwt(bob.id, cfg)
        alice_id = alice.id
        bob_id = bob.id

    client = TestClient(app)

    # Rejecting Alice revokes all of her API keys in the DB.
    with Session(pb.engine) as session:
        user = session.get(User, alice_id)
        assert user is not None
        reject_user(
            user,
            session,
            config=cfg,
            email=ConsoleEmail(),
            templates=pb.templates,
            hooks=Hooks(),
            via="test",
        )
        rows = session.exec(select(ApiKey).where(ApiKey.user_id == alice_id)).all()
        assert len(rows) == 1
        assert rows[0].revoked_at is not None

    rejected_use = client.get("/auth/me", headers={"Authorization": f"Bearer {alice_key}"})
    assert rejected_use.status_code == 401

    # GDPR DELETE /auth/me erases Bob's API key rows completely.
    del_resp = client.delete("/auth/me", headers={"Authorization": f"Bearer {bob_jwt}"})
    assert del_resp.status_code == 204
    with Session(pb.engine) as session:
        assert session.exec(select(ApiKey).where(ApiKey.user_id == bob_id)).all() == []
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {bob_key}"}).status_code == 401


def test_cli_api_keys_subprocess_json_and_human(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "parbaked.toml").write_text(
        'app_name = "CliKeys"\n'
        'app_url = "http://localhost:8000"\n'
        'database_url = "sqlite:///app.db"\n',
        encoding="utf-8",
    )
    engine = create_engine(f"sqlite:///{proj / 'app.db'}")
    SQLModel.metadata.create_all(engine)
    apply_migrations(engine)
    with Session(engine) as session:
        _make_user(session, "alice@example.com")

    def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "parbaked.cli.main", *args],
            cwd=proj,
            capture_output=True,
            text=True,
            check=False,
        )

    # Create via CLI --json.
    created = run_cli(
        "users",
        "api-keys",
        "create",
        "alice@example.com",
        "--name",
        "ci-bot",
        "--scope",
        "notes:read",
        "--scope",
        "jobs:read",
        "--expires-days",
        "14",
        "--json",
    )
    assert created.returncode == 0, created.stderr
    data = json.loads(created.stdout)
    assert data["ok"] is True
    key_id = data["api_key"]["id"]
    assert data["api_key"]["key"].startswith("pbk_")
    assert data["api_key"]["scopes"] == ["jobs:read", "notes:read"]

    # List via CLI --json never exposes the raw key.
    listed = run_cli("users", "api-keys", "list", "alice@example.com", "--json")
    assert listed.returncode == 0, listed.stderr
    list_data = json.loads(listed.stdout)
    assert list_data["count"] == 1
    assert "key" not in list_data["keys"][0]

    # Human table list works.
    listed_human = run_cli("users", "api-keys", "list", "alice@example.com")
    assert listed_human.returncode == 0
    assert "ci-bot" in listed_human.stdout

    # Invalid UUID emits JSON error on stderr with empty stdout.
    bad_id = run_cli("users", "api-keys", "revoke", "alice@example.com", "not-a-uuid", "--json")
    assert bad_id.returncode == 1
    assert bad_id.stdout == ""
    assert json.loads(bad_id.stderr)["ok"] is False

    # Revoke specific key via CLI --json.
    revoked = run_cli("users", "api-keys", "revoke", "alice@example.com", key_id, "--json")
    assert revoked.returncode == 0, revoked.stderr
    rev_data = json.loads(revoked.stdout)
    assert rev_data["ok"] is True
    assert rev_data["revoked"] is True
    assert rev_data["already_revoked"] is False

    # Create two more and revoke --all.
    c1 = run_cli("users", "api-keys", "create", "alice@example.com", "--name", "k1")
    c2 = run_cli("users", "api-keys", "create", "alice@example.com", "--name", "k2")
    assert c1.returncode == 0
    assert c2.returncode == 0
    rev_all = run_cli("users", "api-keys", "revoke", "alice@example.com", "--all", "--json")
    assert rev_all.returncode == 0, rev_all.stderr
    assert json.loads(rev_all.stdout)["revoked_count"] == 2


def test_migration_014_and_eject_and_log_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    # Migration 014 creates _parbaked_api_keys on an existing DB.
    db_path = tmp_path / "mig.db"
    engine = create_engine(f"sqlite:///{db_path}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE _parbaked_api_keys")
        conn.exec_driver_sql(
            f"INSERT OR REPLACE INTO _parbaked_schema_version (id, version) "
            f"VALUES (1, {LATEST_VERSION() - 1})"
        )
    assert not inspect(engine).has_table("_parbaked_api_keys")
    result = apply_migrations(engine)
    assert result.to_version == LATEST_VERSION()
    assert inspect(engine).has_table("_parbaked_api_keys")

    # Eject exports _parbaked_api_keys DDL and CSV.
    out_dir = tmp_path / "export"
    cfg = ParbakedConfig(
        app_name="EjectKeys",
        app_url="http://testserver",
        database_url=f"sqlite:///{db_path}",
    )
    with Session(engine) as session:
        alice = _make_user(session)
        create_api_key(session, alice, name="export-me", scopes=["read"], config=cfg)

    eject(out_dir, config=cfg)
    assert "_parbaked_api_keys" in (out_dir / "schema.sql").read_text(encoding="utf-8")
    csv_text = (out_dir / "data" / "_parbaked_api_keys.csv").read_text(encoding="utf-8")
    assert "export-me" in csv_text

    # Access log redaction scrubs raw pbk_ keys in every position.
    sample = (
        "Authorization: Bearer pbk_SuperSecretValue1234567890 "
        "X-API-Key: pbk_AnotherSecretValue987654321"
    )
    redacted = redact_token_paths(sample)
    assert "pbk_SuperSecretValue1234567890" not in redacted
    assert "pbk_AnotherSecretValue987654321" not in redacted
    assert "<redacted>" in redacted


def test_review_hardening_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regressions for password-reset revocation, last_used_at on 403, bool expiry,
    bulk-revoke expired exclusion, OpenAPI X-API-Key scheme, and pre-014 compatibility.
    """
    from parbaked.auth.service import complete_password_reset
    from parbaked.auth.tokens import create_password_reset_token
    from parbaked.operations.api_keys import revoke_all_user_api_keys

    app, pb, cfg = _make_kernel_app(tmp_path)
    with Session(pb.engine) as session:
        alice = _make_user(session, "alice@example.com")
        alice_id = alice.id
        alice_jwt = create_jwt(alice.id, cfg)
        fresh_key, fresh_raw = create_api_key(
            session, alice, name="readonly", scopes=["notes:read"], config=cfg
        )
        fresh_key_id = fresh_key.id
        expired_key, _ = create_api_key(
            session, alice, name="old-expired", scopes=["notes:read"], expires_in_days=1, config=cfg
        )
        expired_key_id = expired_key.id
        expired_key.expires_at = datetime.now(UTC) - timedelta(hours=1)
        session.add(expired_key)
        session.commit()

    client = TestClient(app)

    # 1. Denied 403 requests must NOT stamp last_used_at.
    assert (
        client.post("/api/notes", headers={"Authorization": f"Bearer {fresh_raw}"}).status_code
        == 403
    )
    assert (
        client.get(
            "/auth/me/api-keys", headers={"Authorization": f"Bearer {fresh_raw}"}
        ).status_code
        == 403
    )
    with Session(pb.engine) as session:
        row = session.get(ApiKey, fresh_key_id)
        assert row is not None
        assert row.last_used_at is None

    # 2. Boolean expires_in_days is rejected with 422 on both self-service and admin APIs.
    admin_jwt = create_admin_session_token(cfg, ttl_hours=1)
    assert (
        client.post(
            "/auth/me/api-keys",
            headers={"Authorization": f"Bearer {alice_jwt}"},
            json={"name": "bool-exp", "expires_in_days": True},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/admin/api/users/alice@example.com/api-keys",
            headers={"Authorization": f"Bearer {admin_jwt}"},
            json={"name": "bool-exp", "expires_in_days": True},
        ).status_code
        == 422
    )

    # 3. OpenAPI schema advertises X-API-Key header scheme on current_user & require_scopes routes.
    schema = app.openapi()
    sec_schemes = schema.get("components", {}).get("securitySchemes", {})
    assert any(
        s.get("type") == "apiKey" and s.get("in") == "header" and s.get("name") == "X-API-Key"
        for s in sec_schemes.values()
    )

    # 4. Bulk revocation only counts active (non-expired) keys.
    with Session(pb.engine) as session:
        revoked_count = revoke_all_user_api_keys(session, alice_id)
        assert revoked_count == 1
        exp_row = session.get(ApiKey, expired_key_id)
        assert exp_row is not None
        assert exp_row.revoked_at is None

    # 5. Password reset revokes existing API keys; a key minted right after reset works.
    with Session(pb.engine) as session:
        alice = session.get(User, alice_id)
        assert alice is not None
        _, pre_reset_raw = create_api_key(session, alice, name="pre-reset", config=cfg)
        token = create_password_reset_token(alice.id, alice.password_hash, cfg)
        complete_password_reset(
            token,
            "N3w-S3cur3-Passphrase!",
            "N3w-S3cur3-Passphrase!",
            session=session,
            config=cfg,
        )
    assert (
        client.get("/auth/me", headers={"Authorization": f"Bearer {pre_reset_raw}"}).status_code
        == 401
    )

    with Session(pb.engine) as session:
        alice = session.get(User, alice_id)
        assert alice is not None
        _, post_reset_raw = create_api_key(session, alice, name="post-reset", config=cfg)
    assert (
        client.get("/auth/me", headers={"Authorization": f"Bearer {post_reset_raw}"}).status_code
        == 200
    )

    # 6. Pre-014 DB (missing _parbaked_api_keys): reject_user and eject succeed cleanly.
    pre_dir = tmp_path / "pre014"
    pre_dir.mkdir()
    monkeypatch.chdir(pre_dir)
    pre_db = pre_dir / "v13.db"
    pre_engine = create_engine(f"sqlite:///{pre_db}")
    SQLModel.metadata.create_all(pre_engine)
    with pre_engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE _parbaked_api_keys")
    pre_cfg = ParbakedConfig(
        app_name="Pre014",
        app_url="http://testserver",
        database_url=f"sqlite:///{pre_db}",
    )
    with Session(pre_engine) as session:
        pre_user = _make_user(session, "legacy@example.com")
        reject_user(
            pre_user,
            session,
            config=pre_cfg,
            email=ConsoleEmail(),
            templates=pb.templates,
            hooks=Hooks(),
            via="test",
        )
    eject(pre_dir / "export", config=pre_cfg)
    assert (pre_dir / "export" / "data" / "_parbaked_api_keys.csv").exists()

    # 7. First API-key request on runtime.current_user & require_scopes reads user.email without
    # DetachedInstanceError, and last_used_at / revoked_at never predate created_at.
    from parbaked._eject_standalone import _port_helpers
    from parbaked.auth.service import revoke_user_sessions
    from parbaked.operations.api_keys import revoke_api_key

    with Session(pb.engine) as session:
        alice = session.get(User, alice_id)
        assert alice is not None
        first_key, first_raw = create_api_key(
            session, alice, name="first-use", scopes=["notes:read"], config=cfg
        )
        first_key_id = first_key.id
        first_created = first_key.created_at
    # First request stamps last_used_at (commits); handler reads user.email after session closes.
    r_first = client.get("/api/notes", headers={"Authorization": f"Bearer {first_raw}"})
    assert r_first.status_code == 200
    assert r_first.json()["email"] == "alice@example.com"
    with Session(pb.engine) as session:
        refreshed = session.get(ApiKey, first_key_id)
        assert refreshed is not None and refreshed.last_used_at is not None
        assert refreshed.last_used_at >= first_created
        revoked_row, changed = revoke_api_key(
            session, key_id=first_key_id, user_id=alice_id, config=cfg
        )
        assert changed is True
        assert revoked_row.revoked_at is not None
        assert revoked_row.revoked_at >= first_created

    # 8. Session revocation (user.revoked_at) does not strand API key quota slots.
    cap_cfg = ParbakedConfig(
        app_name="CapTest",
        app_url="http://testserver",
        database_url=cfg.database_url,
        api_keys_max_per_user=1,
    )
    with Session(pb.engine) as session:
        bob = _make_user(session, "bob-cap@example.com")
        create_api_key(session, bob, name="slot-1", config=cap_cfg)
        revoke_user_sessions(bob)
        session.add(bob)
        session.commit()
        session.refresh(bob)
        _, replacement_raw = create_api_key(session, bob, name="slot-2", config=cap_cfg)
        assert replacement_raw.startswith("pbk_")

    # 9. Standalone eject rewrites `from parbaked import require_scopes` -> `from main import ...`.
    route_file = tmp_path / "scoped_route.py"
    route_file.write_text(
        "from fastapi import APIRouter, Depends\nfrom parbaked import require_scopes\n",
        encoding="utf-8",
    )
    _port_helpers(route_file)
    assert "from main import require_scopes" in route_file.read_text(encoding="utf-8")
    from parbaked import _eject_standalone

    standalone_main = (
        Path(_eject_standalone.__file__).with_name("_eject_runtime.py").read_text(encoding="utf-8")
    )
    assert "def require_scopes(" in standalone_main
    assert "class ApiKey(" in standalone_main

    # 10. Session-only OpenAPI routes do NOT advertise X-API-Key, and padded 100-char names work.
    api_key_scheme_names = {
        name
        for name, spec in sec_schemes.items()
        if spec.get("type") == "apiKey"
        and spec.get("in") == "header"
        and spec.get("name") == "X-API-Key"
    }
    session_only_op = schema["paths"]["/auth/me/api-keys"]["post"]
    session_only_sec_keys = {k for entry in session_only_op.get("security", []) for k in entry}
    assert session_only_sec_keys.isdisjoint(api_key_scheme_names)

    with Session(pb.engine) as session:
        carol = _make_user(session, "carol-pad@example.com")
        carol_jwt = create_jwt(carol.id, cfg)
    padded_name = "a" * 100 + "   "
    r_pad = client.post(
        "/auth/me/api-keys",
        headers={"Authorization": f"Bearer {carol_jwt}"},
        json={"name": padded_name},
    )
    assert r_pad.status_code == 201
    assert r_pad.json()["name"] == "a" * 100
    r_pad_admin = client.post(
        "/admin/api/users/carol-pad@example.com/api-keys",
        headers={"Authorization": f"Bearer {admin_jwt}"},
        json={"name": padded_name},
    )
    assert r_pad_admin.status_code == 201
    assert r_pad_admin.json()["api_key"]["name"] == "a" * 100


def test_standalone_eject_csv_restore_first_api_key_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First X-API-Key request after unchanged CSV restore must return 200, not 500."""
    import csv
    import os
    import sqlite3

    from parbaked.eject import eject

    project = tmp_path / "proj"
    routes_dir = project / "routes"
    routes_dir.mkdir(parents=True)
    (project / "parbaked.toml").write_text('app_name = "api-key-restore"\n', encoding="utf-8")
    (routes_dir / "scoped.py").write_text(
        "from fastapi import APIRouter, Depends\n"
        "from parbaked import require_scopes\n"
        "router = APIRouter()\n"
        "@router.get('/')\n"
        "def read_items(user=Depends(require_scopes('read:items'))):\n"
        "    return {'email': user.email}\n"
        "@router.get('/write')\n"
        "def write_items(user=Depends(require_scopes('write:items'))):\n"
        "    return {'email': user.email}\n",
        encoding="utf-8",
    )

    db_path = project / "source.db"
    monkeypatch.chdir(project)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{db_path}")

    app = FastAPI()
    cfg = ParbakedConfig(
        app_name="api-key-restore",
        app_url="http://testserver",
        database_url=f"sqlite:///{db_path}",
    )
    pb = Parbaked(app, config=cfg)
    with Session(pb.engine) as session:
        user = _make_user(session, "restored-key@example.com")
        _, raw_key = create_api_key(
            session, user, name="restored-script", scopes=["read:items"], config=cfg
        )
    pb.engine.dispose()

    out = eject(project / "export", standalone=True)
    runtime_db = out / "runtime.db"
    with sqlite3.connect(runtime_db) as conn:
        conn.executescript((out / "schema.sqlite.sql").read_text(encoding="utf-8"))
        for table in ("users", "_parbaked_api_keys"):
            with (out / "data" / f"{table}.csv").open(newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    assert "-" in row["id"]
                    values = [None if value == r"\N" else value for value in row.values()]
                    placeholders = ", ".join("?" for _ in row)
                    conn.execute(
                        f"INSERT INTO {table} ({', '.join(row)}) VALUES ({placeholders})",
                        values,
                    )

    runtime_check = f"""\
from fastapi.testclient import TestClient
from main import app
with TestClient(app) as client:
    first = client.get("/scoped/", headers={{"X-API-Key": {raw_key!r}}})
    assert first.status_code == 200, first.text
    assert first.json() == {{"email": "restored-key@example.com"}}
    second = client.get("/scoped/", headers={{"X-API-Key": {raw_key!r}}})
    assert second.status_code == 200, second.text
    assert second.json() == {{"email": "restored-key@example.com"}}
    denied = client.get("/scoped/write", headers={{"X-API-Key": {raw_key!r}}})
    assert denied.status_code == 403, denied.text
"""
    env = {
        **os.environ,
        "PYTHONPATH": "",
        "DATABASE_URL": "sqlite:///./runtime.db",
        "ADMIN_PASSWORD": "test-admin-only",
        "JWT_SECRET": "test-secret-only-at-least-32-bytes",
        "ENV": "production",
    }
    proc = subprocess.run(
        [sys.executable, "-c", runtime_check],
        cwd=out,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    with sqlite3.connect(runtime_db) as conn:
        last_used = conn.execute("SELECT last_used_at FROM _parbaked_api_keys").fetchone()
        assert last_used is not None and last_used[0] is not None
