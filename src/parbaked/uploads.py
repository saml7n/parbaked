"""Local-disk, eject-friendly file uploads (#705).

Files are stored under ``<uploads.root>/<table>/<row-id>/<filename>`` and
referenced from SQLModel tables via their relative path
``<table>/<row-id>/<filename>`` in a plain ``String`` column.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import mimetypes
import os
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import event, select
from sqlalchemy.orm import Mapper, object_session
from sqlmodel import Session, SQLModel
from starlette.datastructures import UploadFile

from parbaked.config import UploadsConfig
from parbaked.exceptions import ParbakedError

if TYPE_CHECKING:
    from parbaked.app import Parbaked

_bearer = HTTPBearer(auto_error=False)

_CHUNK_SIZE = 64 * 1024
_MAX_FILENAME_LEN = 200
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class UploadError(ParbakedError):
    """Raised when an upload fails validation (path, size, or MIME type)."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def resolve_uploads_root(
    config: UploadsConfig | None = None,
    *,
    project_root: Path | None = None,
) -> Path:
    """Resolve the local uploads root directory."""
    cfg = config or UploadsConfig()
    env_root = os.getenv("PARBAKED_UPLOADS_ROOT")
    raw = Path(env_root) if (env_root and cfg.root == "./uploads") else Path(cfg.root)
    if raw.is_absolute():
        return raw.resolve()
    base = project_root.resolve() if project_root is not None else Path.cwd().resolve()
    return (base / raw).resolve()


def validate_segment(segment: str | int, label: str = "segment") -> str:
    """Validate a single path segment (table name or row id)."""
    value = str(segment)
    if not value or value in {".", ".."} or "\x00" in value:
        raise UploadError(f"Invalid {label}: {value!r}", status_code=400)
    if "/" in value or "\\" in value or not _SAFE_SEGMENT_RE.match(value):
        raise UploadError(f"Invalid {label}: {value!r}", status_code=400)
    return value


def sanitize_filename(filename: str) -> str:
    """Sanitize a client-supplied filename against path traversal."""
    if not isinstance(filename, str) or not filename or "\x00" in filename:
        raise UploadError("Invalid filename.", status_code=400)
    if ".." in filename or filename.startswith(("/", "\\")):
        raise UploadError(
            "Filename must not contain path traversal or absolute paths.", status_code=400
        )
    if "/" in filename or "\\" in filename:
        raise UploadError("Filename must not contain path separators.", status_code=400)

    cleaned = _SAFE_FILENAME_RE.sub("_", filename).strip(".")
    if not cleaned or cleaned in {".", ".."}:
        raise UploadError("Invalid filename.", status_code=400)
    if len(cleaned) > _MAX_FILENAME_LEN:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and stem and len(ext) <= 20:
            cleaned = f"{stem[: _MAX_FILENAME_LEN - len(ext) - 1]}.{ext}"
        else:
            cleaned = cleaned[:_MAX_FILENAME_LEN]
    return cleaned


def resolve_upload_path(
    root: Path,
    table: str,
    row_id: str | int,
    filename: str,
) -> Path:
    """Resolve ``<root>/<table>/<row_id>/<filename>`` and enforce containment."""
    safe_table = validate_segment(table, "table")
    safe_row_id = validate_segment(row_id, "row_id")
    safe_name = sanitize_filename(filename)

    resolved_root = root.resolve()
    candidate = (resolved_root / safe_table / safe_row_id / safe_name).resolve()
    if not candidate.is_relative_to(resolved_root):
        raise UploadError("Resolved upload path escapes uploads root.", status_code=400)
    return candidate


def _normalize_mime(value: str | None) -> str:
    if not value:
        return ""
    return value.split(";", 1)[0].strip().lower()


def validate_mime_type(
    content_type: str | None,
    filename: str,
    allowed_mime_types: list[str],
) -> str:
    """Validate MIME type against ``allowed_mime_types`` (empty = any)."""
    detected = _normalize_mime(content_type)
    if not detected or detected == "application/octet-stream":
        guessed, _ = mimetypes.guess_type(filename)
        if guessed:
            detected = guessed.lower()
    if not detected:
        detected = "application/octet-stream"

    if not allowed_mime_types:
        return detected

    for pattern in allowed_mime_types:
        norm = _normalize_mime(pattern)
        if not norm:
            continue
        if norm == "*/*" or norm == detected:
            return detected
        if norm.endswith("/*") and detected.startswith(norm[:-1]):
            return detected

    raise UploadError(
        f"MIME type {detected!r} is not allowed.",
        status_code=415,
    )


def save_upload(
    file: UploadFile,
    *,
    table: str,
    row_id: str | int,
    config: UploadsConfig | None = None,
    base_dir: Path | None = None,
) -> str:
    """Validate and persist an uploaded file to local disk.

    Returns the relative path ``<table>/<row_id>/<filename>`` suitable for
    storing in a SQLAlchemy ``String`` column.
    """
    cfg = config or UploadsConfig()
    root = base_dir.resolve() if base_dir is not None else resolve_uploads_root(cfg)

    raw_name = file.filename or ""
    safe_table = validate_segment(table, "table")
    safe_row_id = validate_segment(row_id, "row_id")
    safe_name = sanitize_filename(raw_name)
    validate_mime_type(file.content_type, safe_name, cfg.allowed_mime_types)
    nonce = secrets.token_hex(8)
    stored_name = sanitize_filename(f"{nonce}_{safe_name}")

    dest = resolve_upload_path(root, safe_table, safe_row_id, stored_name)

    chunks: list[bytes] = []
    total = 0
    file.file.seek(0)
    while True:
        chunk = file.file.read(_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > cfg.max_size_bytes:
            raise UploadError(
                f"File exceeds maximum allowed size of {cfg.max_size_bytes} bytes.",
                status_code=413,
            )
        chunks.append(chunk)

    dest.parent.mkdir(parents=True, exist_ok=True)
    # Disambiguate colliding filenames within the same row directory.
    if dest.exists():
        stem, dot, ext = stored_name.rpartition(".")
        base_stem = stem if dot and stem else stored_name
        suffix = f".{ext}" if dot and stem else ""
        counter = 1
        while dest.exists():
            tag = f"_{counter}"
            max_stem = max(1, _MAX_FILENAME_LEN - len(suffix) - len(tag))
            stored_name = f"{base_stem[:max_stem]}{tag}{suffix}"
            dest = resolve_upload_path(root, safe_table, safe_row_id, stored_name)
            counter += 1
    # Re-verify containment after directory creation (symlink defence).
    if not dest.resolve().is_relative_to(root.resolve()):
        raise UploadError("Resolved upload path escapes uploads root.", status_code=400)
    dest.write_bytes(b"".join(chunks))
    return f"{safe_table}/{safe_row_id}/{stored_name}"


def delete_upload(
    relative_path: str,
    *,
    config: UploadsConfig | None = None,
    base_dir: Path | None = None,
) -> bool:
    """Delete a previously saved upload by its relative path.

    Returns ``True`` if the file existed and was deleted, ``False`` if missing.
    """
    cfg = config or UploadsConfig()
    root = base_dir.resolve() if base_dir is not None else resolve_uploads_root(cfg)

    parts = relative_path.split("/")
    if len(parts) != 3:
        raise UploadError("Invalid upload relative path.", status_code=400)
    target = resolve_upload_path(root, parts[0], parts[1], parts[2])
    if not target.is_file():
        return False

    target.unlink()
    # Prune empty row_id and table directories without ever removing root.
    parent = target.parent
    while parent != root and parent.is_relative_to(root):
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent
    return True


def delete_row_uploads(
    table: str,
    row_id: str | int,
    *,
    config: UploadsConfig | None = None,
    base_dir: Path | None = None,
    project_root: Path | None = None,
) -> int:
    """Delete all uploaded files belonging to ``table`` / ``row_id``.

    Returns the number of files removed.
    """
    cfg = config or UploadsConfig()
    root = (
        base_dir.resolve()
        if base_dir is not None
        else resolve_uploads_root(cfg, project_root=project_root)
    )
    try:
        safe_table = validate_segment(table, "table")
        safe_row_id = validate_segment(row_id, "row_id")
    except UploadError:
        return 0
    row_dir = (root / safe_table / safe_row_id).resolve()
    if not row_dir.is_relative_to(root) or not row_dir.is_dir():
        return 0
    removed = sum(1 for p in row_dir.rglob("*") if p.is_file())
    shutil.rmtree(row_dir, ignore_errors=True)
    table_dir = row_dir.parent
    if table_dir != root and table_dir.is_relative_to(root):
        with contextlib.suppress(OSError):
            table_dir.rmdir()
    return removed


def collect_user_upload_rows(
    user_id: str | UUID,
    *,
    session: Session,
) -> list[tuple[str, str]]:
    """Return ``(table_name, row_id)`` pairs owned by ``user_id`` across consumer tables."""
    found: list[tuple[str, str]] = []
    user_id_str = str(user_id)
    for table_name, sa_table in list(SQLModel.metadata.tables.items()):
        if "user_id" not in sa_table.c:
            continue
        pk_cols = list(sa_table.primary_key.columns)
        if len(pk_cols) != 1:
            continue
        pk_col = pk_cols[0]
        user_col = sa_table.c.user_id
        try:
            col_py = user_col.type.python_type
        except NotImplementedError:
            col_py = str
        lookup_uid: object = user_id
        if col_py is str:
            lookup_uid = user_id_str
        elif col_py is UUID and not isinstance(user_id, UUID):
            try:
                lookup_uid = UUID(user_id_str)
            except ValueError:
                continue
        try:
            rows = session.execute(select(pk_col).where(user_col == lookup_uid)).scalars().all()
        except Exception:
            continue
        for rid in rows:
            found.append((table_name, str(rid)))
    return found


def delete_user_uploads(
    user_id: str | UUID,
    *,
    session: Session,
    config: UploadsConfig | None = None,
    project_root: Path | None = None,
) -> int:
    """Delete all uploaded files owned by ``user_id`` across consumer tables (#705)."""
    removed = 0
    for table_name, rid in collect_user_upload_rows(user_id, session=session):
        removed += delete_row_uploads(
            table_name,
            rid,
            config=config,
            project_root=project_root,
        )
    return removed


_ROW_DELETE_HOOK_INSTALLED = False
_ENGINE_UPLOADS_CONFIG: dict[int, tuple[UploadsConfig, Path | None]] = {}


def _install_row_delete_cleanup() -> None:
    global _ROW_DELETE_HOOK_INSTALLED
    if _ROW_DELETE_HOOK_INSTALLED:
        return

    @event.listens_for(Mapper, "after_delete")
    def _cleanup_uploads_on_row_delete(mapper: Mapper, _connection: object, target: object) -> None:
        table_name = getattr(mapper.local_table, "name", None)
        if not table_name:
            return
        pk_cols = list(mapper.primary_key)
        if len(pk_cols) != 1:
            return
        pk_val = getattr(target, pk_cols[0].name, None)
        if pk_val is None:
            return
        session = object_session(target)
        if session is not None:
            pending: list[tuple[str, str]] = session.info.setdefault(
                "_pb_pending_upload_deletes", []
            )
            pending.append((table_name, str(pk_val)))

    @event.listens_for(Session, "after_commit")
    def _flush_pending_upload_deletes(session: Session) -> None:
        pending = session.info.pop("_pb_pending_upload_deletes", None)
        if not pending:
            return
        cfg: UploadsConfig | None = None
        project_root: Path | None = None
        with contextlib.suppress(Exception):
            bind = session.get_bind()
            engine = getattr(bind, "engine", bind)
            cfg, project_root = _ENGINE_UPLOADS_CONFIG.get(id(engine), (None, None))
        for table_name, rid in pending:
            delete_row_uploads(table_name, rid, config=cfg, project_root=project_root)

    @event.listens_for(Session, "after_rollback")
    def _discard_pending_upload_deletes(session: Session) -> None:
        session.info.pop("_pb_pending_upload_deletes", None)

    _ROW_DELETE_HOOK_INSTALLED = True


def _compute_signature(relative_path: str, expires: int, secret: str) -> str:
    payload = f"{relative_path}:{expires}".encode()
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def sign_upload_url(
    relative_path: str,
    *,
    secret: str,
    expires_in: int | None = None,
    config: UploadsConfig | None = None,
    now: int | None = None,
) -> str:
    """Build a time-bounded signed ``/uploads/...`` URL for public access."""
    parts = relative_path.split("/")
    if len(parts) != 3:
        raise UploadError("Invalid upload relative path.", status_code=400)
    safe_table = validate_segment(parts[0], "table")
    safe_row_id = validate_segment(parts[1], "row_id")
    safe_name = sanitize_filename(parts[2])
    norm = f"{safe_table}/{safe_row_id}/{safe_name}"

    ttl = (
        int(expires_in)
        if expires_in is not None
        else (config.signed_url_ttl_seconds if config is not None else 3600)
    )
    current = int(time.time()) if now is None else int(now)
    expires = current + ttl
    sig = _compute_signature(norm, expires, secret)
    quoted = "/".join(quote(p, safe="") for p in (safe_table, safe_row_id, safe_name))
    return f"/uploads/{quoted}?expires={expires}&sig={sig}"


def verify_upload_signature(
    relative_path: str,
    *,
    expires: str | int,
    sig: str,
    secret: str,
    now: int | None = None,
) -> bool:
    """Verify a signed upload URL's expiry and HMAC-SHA256 signature."""
    try:
        exp_int = int(expires)
    except (TypeError, ValueError):
        return False
    current = int(time.time()) if now is None else int(now)
    if exp_int < current:
        return False
    expected = _compute_signature(relative_path, exp_int, secret)
    return hmac.compare_digest(expected, str(sig))


def _coerce_pk_value(pk_col: object, row_id: str) -> object:
    lookup_id: object = row_id
    try:
        py_type = pk_col.type.python_type  # type: ignore[attr-defined]
    except NotImplementedError:
        py_type = str
    if py_type is int:
        try:
            lookup_id = int(row_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="Upload not found") from None
    elif py_type is UUID:
        try:
            lookup_id = UUID(row_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="Upload not found") from None
    return lookup_id


def _verify_live_row_reference(
    pb: Parbaked,
    *,
    table: str,
    row_id: str,
    rel: str,
) -> None:
    """Ensure the DB row still exists and references ``rel`` (prevents orphan/ID-reuse leaks)."""
    sa_table = SQLModel.metadata.tables.get(table)
    if sa_table is None:
        return
    pk_cols = list(sa_table.primary_key.columns)
    if len(pk_cols) != 1:
        return
    pk_col = pk_cols[0]
    lookup_id = _coerce_pk_value(pk_col, row_id)
    with Session(pb.engine) as session:
        row = session.execute(select(sa_table).where(pk_col == lookup_id)).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Upload not found")
    values = {str(v) for v in row._mapping.values() if v is not None}
    if rel not in values:
        raise HTTPException(status_code=404, detail="Upload not found")


def _check_row_access(
    pb: Parbaked,
    *,
    table: str,
    row_id: str,
    rel: str,
    user_id: str | None,
    is_admin: bool,
) -> None:
    """Enforce per-user row-access rules and live-row reference check."""
    sa_table = SQLModel.metadata.tables.get(table)
    if sa_table is None:
        if is_admin:
            return
        raise HTTPException(status_code=403, detail="Forbidden")
    pk_cols = list(sa_table.primary_key.columns)
    if len(pk_cols) != 1:
        if is_admin:
            return
        raise HTTPException(status_code=403, detail="Forbidden")
    pk_col = pk_cols[0]
    lookup_id = _coerce_pk_value(pk_col, row_id)

    with Session(pb.engine) as session:
        row = session.execute(select(sa_table).where(pk_col == lookup_id)).first()

    if row is None:
        raise HTTPException(status_code=404, detail="Upload not found")
    if "user_id" in sa_table.c and not is_admin:
        owner_id = row._mapping["user_id"]
        if owner_id is None:
            raise HTTPException(status_code=404, detail="Upload not found")
        if user_id is None or str(owner_id) != str(user_id):
            raise HTTPException(status_code=403, detail="Forbidden")
    values = {str(v) for v in row._mapping.values() if v is not None}
    if rel not in values:
        raise HTTPException(status_code=404, detail="Upload not found")


def build_uploads_router(pb: Parbaked) -> APIRouter:
    """Build the ``GET /uploads/{table}/{row_id}/{filename}`` router."""
    _install_row_delete_cleanup()
    _ENGINE_UPLOADS_CONFIG[id(pb.engine)] = (pb.config.uploads, getattr(pb, "project_root", None))
    router = APIRouter(tags=["uploads"])

    @router.get("/uploads/{table}/{row_id}/{filename}")
    def serve_upload(
        table: str,
        row_id: str,
        filename: str,
        request: Request,
        expires: str | None = Query(default=None),
        sig: str | None = Query(default=None),
        session_cookie: str | None = Cookie(default=None, alias="parbaked_admin_session"),
        creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    ) -> FileResponse:
        project_root = getattr(pb, "project_root", None)
        root = resolve_uploads_root(pb.config.uploads, project_root=project_root)
        try:
            safe_table = validate_segment(table, "table")
            safe_row_id = validate_segment(row_id, "row_id")
            safe_name = sanitize_filename(filename)
            path = resolve_upload_path(root, safe_table, safe_row_id, safe_name)
        except UploadError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        rel = f"{safe_table}/{safe_row_id}/{safe_name}"

        # 1. Optional signed URL path for time-bounded public access.
        if expires is not None or sig is not None:
            if not expires or not sig:
                raise HTTPException(status_code=403, detail="Invalid upload signature")
            if not verify_upload_signature(
                rel,
                expires=expires,
                sig=sig,
                secret=pb.config.jwt_secret,
            ):
                raise HTTPException(status_code=403, detail="Invalid or expired upload signature")
            _verify_live_row_reference(pb, table=safe_table, row_id=safe_row_id, rel=rel)
        else:
            # 2. Authenticated access: admin OR active user matching row-access rule.
            from parbaked.auth.require import require_admin
            from parbaked.runtime import current_user

            is_admin = False
            user_id: str | None = None

            try:
                require_admin(request, session_cookie=session_cookie, creds=creds)
                is_admin = True
            except HTTPException:
                is_admin = False

            if not is_admin:
                try:
                    user = current_user(request, creds=creds)
                except HTTPException as exc:
                    if exc.status_code == 403:
                        raise
                    raise HTTPException(status_code=401, detail="Authentication required") from None
                user_id = str(user.id)

            _check_row_access(
                pb,
                table=safe_table,
                row_id=safe_row_id,
                rel=rel,
                user_id=user_id,
                is_admin=is_admin,
            )

        if not path.is_file():
            raise HTTPException(status_code=404, detail="Upload not found")

        media_type, _ = mimetypes.guess_type(path.name)
        resolved_media = (media_type or "application/octet-stream").lower()
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        }
        if resolved_media in {
            "text/html",
            "application/xhtml+xml",
            "image/svg+xml",
            "application/javascript",
            "text/javascript",
            "text/xml",
            "application/xml",
        }:
            headers["Content-Disposition"] = f'attachment; filename="{path.name}"'
        return FileResponse(
            path,
            media_type=resolved_media,
            headers=headers,
        )

    return router
