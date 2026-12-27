"""Independent ASGI entrypoint. Run with uvicorn main:app."""

import hashlib
import hmac
import logging
import os
import secrets
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import Annotated
from uuid import UUID, uuid4

import bcrypt
import jwt
from _standalone_fts import FTSError as FTSError
from _standalone_fts import FTSHit as FTSHit
from _standalone_fts import FTSIndex as FTSIndex
from _standalone_realtime import RealtimeBroker as RealtimeBroker
from _standalone_realtime import RealtimeEvent as RealtimeEvent
from _standalone_realtime import close_realtime, close_realtime_owner
from _standalone_realtime import publish_event as publish_event
from _standalone_realtime import sse_response as sse_response
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi import BackgroundTasks as BackgroundTasks
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr, TypeAdapter, ValidationError, field_validator
from pydantic import Field as InputField
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sqlalchemy import String, event, func, text, type_coerce, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.pool import StaticPool
from sqlmodel import Field, Session, SQLModel, create_engine, select
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match, Mount, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_ROOT = Path(__file__).resolve().parent
_USER_AUDIENCE = "standalone-user"
_ADMIN_AUDIENCE = "standalone-admin"
_MAX_BODY_BYTES = 1024 * 1024
_ACCOUNT_API_PATHS = ("/auth", "/admin/api")
_BACKEND_PATHS = (
    *_ACCOUNT_API_PATHS,
    "/health",
    "/api",
    "/webhooks",
    "/docs",
    "/redoc",
    "/openapi.json",
)
_ERASED_HASH = "!deleted!"
_EMAIL_VALIDATOR = TypeAdapter(EmailStr)
_logger = logging.getLogger(__name__)
_bearer = HTTPBearer(auto_error=False)
_api_key_header = APIKeyHeader(
    name="X-API-Key",
    scheme_name="ParbakedApiKey",
    auto_error=False,
)
_API_KEY_PREFIX = "pbk_"
_limiter = Limiter(key_func=get_remote_address, key_style="endpoint")
ratelimit = _limiter.limit


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


class UserStatus(StrEnum):
    pending = "pending"
    active = "active"
    rejected = "rejected"


def _now() -> datetime:
    return datetime.now(UTC)


class User(SQLModel, table=True):
    __tablename__ = "users"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    email: str = Field(unique=True, index=True, max_length=255)
    name: str = Field(max_length=255)
    password_hash: str
    status: UserStatus = Field(default=UserStatus.pending)
    email_verified_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now)
    approved_at: datetime | None = None
    revoked_at: datetime | None = None
    email_change_nonce: str = Field(
        default="", max_length=64, sa_column_kwargs={"server_default": ""}
    )
    approval_decision_nonce: str = Field(
        default="", max_length=64, sa_column_kwargs={"server_default": ""}
    )
    magic_link_nonce: str = Field(
        default="", max_length=64, sa_column_kwargs={"server_default": ""}
    )


class ApiKey(SQLModel, table=True):
    __tablename__ = "_parbaked_api_keys"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    name: str = Field(max_length=100)
    key_prefix: str = Field(index=True, max_length=24)
    key_hash: str = Field(unique=True, index=True, max_length=64)
    scopes: str = Field(default="", max_length=1000)
    created_at: datetime = Field(default_factory=_now)
    expires_at: datetime | None = Field(default=None)
    last_used_at: datetime | None = Field(default=None)
    revoked_at: datetime | None = Field(default=None)


class _Login(BaseModel):
    email: EmailStr
    password: str = InputField(min_length=1, max_length=72)


class _Signup(_Login):
    name: str = InputField(min_length=1, max_length=255)
    password: str = InputField(min_length=8, max_length=72)

    @field_validator("email", mode="before")
    @classmethod
    def _require_bare_email(cls, value: object) -> object:
        if isinstance(value, str) and ("<" in value or ">" in value):
            try:
                _EMAIL_VALIDATOR.validate_python(value)
            except ValidationError:
                return value
            raise ValueError(
                "email must be a bare address - display-name forms "
                "(Name <addr>) are composed by parbaked, not passed in"
            )
        return value

    @field_validator("name")
    @classmethod
    def _validate_name(cls, name: str) -> str:
        name = name.strip()
        if not name:
            raise ValueError("name must not be empty or whitespace-only")
        return name


class _UserResponse(BaseModel):
    id: str
    email: str
    name: str
    status: UserStatus


class _LoginResponse(BaseModel):
    access_token: str
    token_type: str
    expires_in: int
    user: _UserResponse


class _SignupResponse(BaseModel):
    user_id: str
    status: UserStatus
    email_sent: bool


class _AdminLogin(BaseModel):
    password: str = InputField(min_length=1, max_length=1024)


def _env(name: str, fallback: str = "") -> str:
    return os.getenv(name, os.getenv(f"PARBAKED_{name}", fallback))


def _get_session(request: Request) -> Iterator[Session]:
    with Session(request.app.state.engine) as session:
        yield session


get_session = _get_session


class UploadError(Exception):
    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def resolve_uploads_root(config: object = None, *, project_root: Path | None = None) -> Path:
    raw = os.getenv("PARBAKED_UPLOADS_ROOT") or getattr(config, "root", "./uploads")
    p = Path(raw)
    if p.is_absolute():
        return p.resolve()
    base = project_root.resolve() if project_root is not None else _ROOT.resolve()
    return (base / p).resolve()


_DEFAULT_MAX_UPLOAD_BYTES = 10 * 1024 * 1024
_DEFAULT_ALLOWED_MIME_TYPES: tuple[str, ...] = ()


def _validate_upload_mime(content_type: str | None, allowed: tuple[str, ...] | list[str]) -> None:
    if not allowed:
        return
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    for pattern in allowed:
        p = pattern.strip().lower()
        if not p:
            continue
        if p == "*/*" or p == ct:
            return
        if p.endswith("/*") and ct.startswith(p[:-1]):
            return
    raise UploadError(f"Unsupported media type: {ct or 'unknown'}.", status_code=415)


def save_upload(
    file: object,
    *,
    table: str,
    row_id: str | int,
    config: object = None,
    base_dir: Path | None = None,
) -> str:
    import re

    root = base_dir.resolve() if base_dir is not None else resolve_uploads_root(config)
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", getattr(file, "filename", "") or "upload").strip(
        "."
    )
    if not safe_name or ".." in safe_name:
        raise UploadError("Invalid filename.", status_code=400)
    allowed = getattr(config, "allowed_mime_types", None)
    if allowed is None:
        allowed = _DEFAULT_ALLOWED_MIME_TYPES
    _validate_upload_mime(getattr(file, "content_type", None), allowed)
    row_dir = (root / str(table) / str(row_id)).resolve()
    if not row_dir.is_relative_to(root):
        raise UploadError("Resolved upload path escapes uploads root.", status_code=400)
    row_dir.mkdir(parents=True, exist_ok=True)
    nonce = secrets.token_hex(8)
    candidate = f"{nonce}_{safe_name}"
    stem = Path(candidate).stem
    suffix = Path(candidate).suffix
    idx = 1
    while (row_dir / candidate).exists():
        candidate = f"{stem}_{idx}{suffix}"
        idx += 1
    dest = (row_dir / candidate).resolve()
    if not dest.is_relative_to(root):
        raise UploadError("Resolved upload path escapes uploads root.", status_code=400)
    max_bytes = getattr(config, "max_size_bytes", None)
    if max_bytes is None:
        max_bytes = _DEFAULT_MAX_UPLOAD_BYTES
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = file.file.read(65536)  # type: ignore[attr-defined]
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise UploadError("File exceeds maximum allowed size.", status_code=413)
        chunks.append(chunk)
    dest.write_bytes(b"".join(chunks))
    return f"{table}/{row_id}/{candidate}"


def sign_upload_url(
    relative_path: str,
    *,
    secret: str,
    expires_in: int | None = None,
    config: object = None,
    now: int | None = None,
) -> str:
    import hashlib
    import hmac
    import time as _time
    from urllib.parse import quote

    ttl = (
        int(expires_in)
        if expires_in is not None
        else int(getattr(config, "signed_url_ttl_seconds", 3600))
    )
    current = int(_time.time()) if now is None else int(now)
    expires = current + ttl
    sig = hmac.new(
        secret.encode(), f"{relative_path}:{expires}".encode(), hashlib.sha256
    ).hexdigest()
    quoted = "/".join(quote(p, safe="") for p in relative_path.split("/"))
    return f"/uploads/{quoted}?expires={expires}&sig={sig}"


def verify_upload_signature(
    relative_path: str,
    *,
    expires: str | int,
    sig: str,
    secret: str,
    now: int | None = None,
) -> bool:
    import hashlib
    import hmac
    import time as _time

    try:
        exp_int = int(expires)
    except (TypeError, ValueError):
        return False
    current = int(_time.time()) if now is None else int(now)
    if exp_int < current:
        return False
    expected = hmac.new(
        secret.encode(), f"{relative_path}:{exp_int}".encode(), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, str(sig))


def delete_upload(
    relative_path: str,
    *,
    config: object = None,
    base_dir: Path | None = None,
) -> bool:
    root = base_dir.resolve() if base_dir is not None else resolve_uploads_root(config)
    target = (root / relative_path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return False
    target.unlink()
    return True


_Session = Annotated[Session, Depends(_get_session)]
_Credential = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
_ApiKeyCredential = Annotated[str | None, Depends(_api_key_header)]


def _encode(request: Request, subject: str, audience: str, seconds: int) -> str:
    now = _now()
    return jwt.encode(
        {
            "sub": subject,
            "aud": audience,
            "iss": request.app.state.issuer,
            "iat": now.timestamp(),
            "exp": now + timedelta(seconds=seconds),
        },
        request.app.state.jwt_secret,
        algorithm="HS256",
    )


def _decode(request: Request, credential: _Credential, audience: str) -> dict:
    if credential is None:
        raise _unauthenticated()
    try:
        return jwt.decode(
            credential.credentials,
            request.app.state.jwt_secret,
            algorithms=["HS256"],
            issuer=request.app.state.issuer,
            audience=audience,
            options={"require": ["sub", "exp", "iat"]},
        )
    except jwt.InvalidTokenError as exc:
        raise _unauthenticated() from exc


def _unauthenticated() -> HTTPException:
    return HTTPException(
        401, "Invalid or missing credentials", headers={"WWW-Authenticate": "Bearer"}
    )


def _find_user_by_id(session: Session, user_id: UUID) -> User | None:
    if session.get_bind().dialect.name != "sqlite":
        return session.get(User, user_id)
    stored_id = type_coerce(User.id, String)
    return session.exec(select(User).where(stored_id.in_((user_id.hex, str(user_id))))).first()


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _resolve_user(
    request: Request,
    credential: _Credential,
    x_api_key: _ApiKeyCredential,
    session: _Session,
    *,
    required_scopes: tuple[str, ...] = (),
    touch_last_used: bool = True,
) -> User:
    has_auth_header = "authorization" in request.headers
    api_key_token: str | None = None
    if credential is not None:
        if credential.credentials.startswith(_API_KEY_PREFIX):
            api_key_token = credential.credentials
    elif has_auth_header:
        raise _unauthenticated()
    elif x_api_key is not None:
        api_key_token = x_api_key.strip()

    if api_key_token is not None:
        if (
            not api_key_token.startswith(_API_KEY_PREFIX)
            or len(api_key_token) > 128
            or not api_key_token.isascii()
        ):
            raise _unauthenticated()
        digest = hashlib.sha256(api_key_token.encode("utf-8")).hexdigest()
        api_key = session.exec(select(ApiKey).where(ApiKey.key_hash == digest)).first()
        now = _now()
        if (
            api_key is None
            or not hmac.compare_digest(api_key.key_hash, digest)
            or api_key.revoked_at is not None
            or (api_key.expires_at is not None and _as_utc(api_key.expires_at) <= now)
        ):
            raise _unauthenticated()
        user_id = api_key.user_id
        user = _find_user_by_id(session, user_id)
        if user is None or user.password_hash == _ERASED_HASH:
            raise _unauthenticated()
        if user.revoked_at is not None and _as_utc(api_key.created_at) <= _as_utc(user.revoked_at):
            raise _unauthenticated()
        if user.status != UserStatus.active:
            raise HTTPException(403, "Account not active")
        if required_scopes:
            granted = {s.strip() for s in api_key.scopes.split(",") if s.strip()}
            missing = [s for s in required_scopes if s not in granted]
            if missing:
                raise HTTPException(
                    403, f"Insufficient API key scope (missing: {', '.join(missing)})"
                )
        if touch_last_used and (
            api_key.last_used_at is None
            or (now - _as_utc(api_key.last_used_at)).total_seconds() >= 60
        ):
            stamped = max(now, _as_utc(api_key.created_at))
            session.exec(
                update(ApiKey)
                .where(ApiKey.key_hash == digest)
                .values(last_used_at=stamped)
                .execution_options(synchronize_session=False)
            )
            session.commit()
            user = _find_user_by_id(session, user_id)
            if user is None:
                raise _unauthenticated()
        return user

    claims = _decode(request, credential, _USER_AUDIENCE)
    try:
        user = _find_user_by_id(session, UUID(claims["sub"]))
    except ValueError as exc:
        raise _unauthenticated() from exc
    if user is None or user.password_hash == _ERASED_HASH:
        raise _unauthenticated()
    if user.revoked_at is not None and claims["iat"] <= _as_utc(user.revoked_at).timestamp():
        raise _unauthenticated()
    if user.status != UserStatus.active:
        raise HTTPException(403, "Account not active")
    return user


def _resolve_realtime_user(request: Request, credential: _Credential) -> User:
    with Session(request.app.state.engine) as session:
        return _resolve_user(
            request, credential, request.headers.get("x-api-key"), session, touch_last_used=False
        )


def current_user(
    request: Request,
    credential: _Credential,
    x_api_key: _ApiKeyCredential = None,
) -> User:
    """Resolve the active user for a standalone Bearer JWT or per-user API key."""
    resolved_x_api_key = (
        x_api_key if isinstance(x_api_key, str) else request.headers.get("x-api-key")
    )
    with Session(request.app.state.engine) as session:
        return _resolve_user(request, credential, resolved_x_api_key, session)


def require_scopes(*scopes: str) -> Callable[..., User]:
    """Return a user dependency enforcing API key scopes in a standalone export."""
    cleaned = tuple(sorted({s.strip() for s in scopes if isinstance(s, str) and s.strip()}))
    if not cleaned:
        raise ValueError("require_scopes requires at least one non-empty scope")

    def _scoped_user(
        request: Request,
        credential: _Credential,
        x_api_key: _ApiKeyCredential = None,
    ) -> User:
        resolved_x_api_key = (
            x_api_key if isinstance(x_api_key, str) else request.headers.get("x-api-key")
        )
        with Session(request.app.state.engine) as session:
            return _resolve_user(
                request, credential, resolved_x_api_key, session, required_scopes=cleaned
            )

    return _scoped_user


def require_admin(request: Request, credential: _Credential) -> dict:
    """Enforce the admin Bearer role on a route."""
    try:
        claims = _decode(request, credential, _ADMIN_AUDIENCE)
    except HTTPException:
        _decode(request, credential, _USER_AUDIENCE)
        raise HTTPException(403, "Admin role required") from None
    if claims["sub"] != "admin":
        raise _unauthenticated()
    return claims


def _user_view(user: User) -> dict:
    return {"id": str(user.id), "email": user.email, "name": user.name, "status": user.status}


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _admin_user_view(user: User) -> dict:
    return {
        **_user_view(user),
        "email_verified": user.email_verified_at is not None,
        "created_at": _iso_utc(user.created_at),
        "email_verified_at": _iso_utc(user.email_verified_at),
        "approved_at": _iso_utc(user.approved_at),
        "revoked_at": _iso_utc(user.revoked_at),
    }


def _find_user(session: Session, email: str) -> User | None:
    return session.exec(select(User).where(func.lower(User.email) == email.lower())).first()


def _hook(hooks: ModuleType | None, name: str, user: User) -> None:
    callback = getattr(hooks, name, None)
    if callable(callback):
        try:
            callback(user)
        except Exception:
            _logger.exception("Lifecycle hook %s failed", name)


def _mount_accounts(app: FastAPI, hooks: ModuleType | None) -> None:
    @app.post("/auth/signup", status_code=201, response_model=_SignupResponse)
    @ratelimit("5/minute")
    def signup(request: Request, response: Response, body: _Signup, session: _Session) -> dict:
        password = body.password.encode()
        if len(password) > 72:
            raise HTTPException(422, "Password is too long (max 72 bytes).")
        hashed = bcrypt.hashpw(password, bcrypt.gensalt()).decode()
        user = User(email=body.email.lower(), name=body.name, password_hash=hashed)
        public_id = user.id
        if _find_user(session, body.email) is None:
            session.add(user)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                if _find_user(session, body.email) is None:
                    raise
            else:
                session.refresh(user)
                _hook(hooks, "on_signup", user)
        return {"user_id": str(public_id), "status": "pending", "email_sent": False}

    @app.post("/auth/login", response_model=_LoginResponse)
    @ratelimit("10/minute")
    def login(request: Request, response: Response, body: _Login, session: _Session) -> dict:
        user = _find_user(session, body.email)
        password = body.password.encode()
        password_hash = user.password_hash.encode() if user else app.state.dummy_hash
        try:
            matches = len(password) <= 72 and bcrypt.checkpw(password, password_hash)
        except ValueError:
            matches = False
        if not matches or user is None:
            raise HTTPException(401, "Invalid credentials")
        if user.status != UserStatus.active:
            raise HTTPException(403, "Account not active")
        expires_in = 86_400
        return {
            "access_token": _encode(request, str(user.id), _USER_AUDIENCE, expires_in),
            "token_type": "Bearer",
            "expires_in": expires_in,
            "user": _user_view(user),
        }

    @app.get("/auth/me", response_model=_UserResponse)
    def me(user: Annotated[User, Depends(current_user)]) -> dict:
        return _user_view(user)

    @app.post("/auth/forgot-password")
    def forgot_password() -> None:
        raise HTTPException(501, "Password reset is not available in this standalone app.")

    @app.post("/auth/admin/login", include_in_schema=False)
    @ratelimit("5/minute")
    def admin_login(request: Request, response: Response, body: _AdminLogin) -> dict:
        if not app.state.admin_password or not secrets.compare_digest(
            body.password.encode(), app.state.admin_password
        ):
            raise _unauthenticated()
        expires_in = 3600
        return {
            "access_token": _encode(request, "admin", _ADMIN_AUDIENCE, expires_in),
            "token_type": "Bearer",
            "expires_in": expires_in,
        }

    admin = APIRouter(
        prefix="/admin/api", dependencies=[Depends(require_admin)], include_in_schema=False
    )

    @admin.get("/users")
    def list_users(
        session: _Session,
        status_filter: str | None = None,
        status: str | None = None,
        include_deleted: bool = False,
    ) -> dict:
        query = select(User).order_by(User.created_at, User.id)
        if not include_deleted:
            query = query.where(User.password_hash != _ERASED_HASH)
        selected = status_filter if status_filter is not None else status
        if selected is not None:
            try:
                query = query.where(User.status == UserStatus(selected))
            except ValueError as exc:
                raise HTTPException(400, f"Invalid status filter: {selected!r}") from exc
        users = [_admin_user_view(user) for user in session.exec(query)]
        return {"ok": True, "users": users, "count": len(users)}

    def decide(session: Session, user_id: str, status: UserStatus) -> dict:
        try:
            user = _find_user_by_id(session, UUID(user_id))
        except ValueError:
            user = _find_user(session, user_id)
        if user is None:
            raise HTTPException(404, "User not found")
        if status == UserStatus.active and user.password_hash == _ERASED_HASH:
            raise HTTPException(409, "Account has been erased")
        fired_hooks = []
        if user.status != status:
            now = _now()
            values: dict[str, UserStatus | datetime] = {"status": status}
            if status == UserStatus.active:
                values["approved_at"] = now
                if user.email_verified_at is None:
                    values["email_verified_at"] = now
            else:
                values["revoked_at"] = now
            email = user.email
            session.exec(
                update(User)
                .where(User.email == email)
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            session.commit()
            if status == UserStatus.rejected:
                close_realtime_owner(app, str(user.id))
            user = _find_user(session, email)
            if user is None:
                raise HTTPException(404, "User not found")
            hook = "on_approve" if status == UserStatus.active else "on_reject"
            _hook(hooks, hook, user)
            fired_hooks.append(hook)
        return {"ok": True, "user": _admin_user_view(user), "fired_hooks": fired_hooks}

    @admin.post("/users/{user_id}/approve")
    def approve(user_id: str, session: _Session) -> dict:
        return decide(session, user_id, UserStatus.active)

    @admin.post("/users/{user_id}/reject")
    def reject(user_id: str, session: _Session) -> dict:
        return decide(session, user_id, UserStatus.rejected)

    app.include_router(admin)


def _mount_routes(app: FastAPI) -> None:
    root = _ROOT / "routes"
    for file in sorted(root.rglob("*.py")):
        if file.name.startswith("_"):
            continue
        parts = file.relative_to(root).with_suffix("").parts
        module_name = "_app_routes." + ".".join(parts)
        spec = spec_from_file_location(module_name, file)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Could not load route {file}")
        module = module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            sys.modules.pop(module_name, None)
            raise RuntimeError(f"Failed to import route {file}: {exc}") from exc
        router = getattr(module, "router", None)
        if isinstance(router, APIRouter):
            prefix_parts = parts[:-1] if parts[-1] == "index" else parts
            prefix = "/" + "/".join(prefix_parts) if prefix_parts else ""
            for route in router.routes:
                route_path = getattr(route, "path", None)
                if route_path is None:
                    continue
                path = (prefix + route_path).rstrip("/")
                if path in {"/health", "/docs", "/openapi.json", "/redoc"} or _under_path(
                    path, _ACCOUNT_API_PATHS
                ):
                    raise RuntimeError(f"Route file {file} mounts reserved path {path!r}")
            app.include_router(router, prefix=prefix)


def _route_path(scope: Scope) -> str:
    path = scope["path"]
    root = scope.get("root_path", "")
    if root and (path == root or path.startswith(root + "/")):
        return path[len(root) :]
    return path


def _add_trailing_slash_aliases(app: FastAPI) -> None:
    routes = [route for route in app.routes if isinstance(route, Route)]
    registered: dict[str, set[str]] = {}
    for route in routes:
        registered.setdefault(route.path, set()).update(route.methods or ())
    for route in routes:
        if not route.path or route.path.endswith("/"):
            continue
        alias = route.path + "/"
        methods = (set(route.methods or ()) & {"GET", "HEAD", "POST"}) - registered.get(
            alias, set()
        )
        if not methods:
            continue
        name = route.name + "_trailing_slash_alias"
        if isinstance(route, APIRoute):
            app.router.add_api_route(
                alias,
                route.endpoint,
                name=name,
                methods=sorted(methods),
                include_in_schema=False,
                dependencies=route.dependencies,
                status_code=route.status_code,
                response_model=route.response_model,
                response_model_include=route.response_model_include,
                response_model_exclude=route.response_model_exclude,
                response_model_by_alias=route.response_model_by_alias,
                response_model_exclude_unset=route.response_model_exclude_unset,
                response_model_exclude_defaults=route.response_model_exclude_defaults,
                response_model_exclude_none=route.response_model_exclude_none,
                response_class=route.response_class,
                responses=route.responses,
                route_class_override=type(route),
            )
        else:
            app.add_route(
                alias, route.endpoint, methods=sorted(methods), name=name, include_in_schema=False
            )
        registered.setdefault(alias, set()).update(methods)


def _under_path(path: str, bases: tuple[str, ...]) -> bool:
    return any(path == base or path.startswith(base + "/") for base in bases)


class _WebMount(Mount):
    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        if (
            scope["type"] != "http"
            or scope["method"] not in {"GET", "HEAD"}
            or _under_path(_route_path(scope), _BACKEND_PATHS)
        ):
            return Match.NONE, {}
        return super().matches(scope)


class _Web(StaticFiles):
    async def get_response(self, path: str, scope: dict) -> Response:
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if (
                exc.status_code != 404
                or Path(path).suffix
                or "text/html" not in Request(scope).headers.get("accept", "")
            ):
                raise
            response = await super().get_response("index.html", scope)
        if response.headers.get("content-type", "").startswith("text/html"):
            html = Path(response.path).read_text(encoding="utf-8")
            return HTMLResponse(html.replace("{{__CSP_NONCE__}}", scope["state"]["csp_nonce"]))
        return response


class _BodySizeLimit:
    def __init__(self, app: ASGIApp, max_bytes: int = _MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] not in {"POST", "PUT", "PATCH"}
            or not _under_path(_route_path(scope), _ACCOUNT_API_PATHS)
        ):
            await self.app(scope, receive, send)
            return
        content_length = Headers(scope=scope).get("content-length")
        if content_length is not None:
            try:
                declared = int(content_length)
            except ValueError:
                await JSONResponse({"detail": "Invalid Content-Length"}, 400)(scope, receive, send)
                return
            if declared > self.max_bytes:
                await JSONResponse({"detail": "Request body too large"}, 413)(scope, receive, send)
                return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise HTTPException(413, "Request body too large")
            return message

        await self.app(scope, limited_receive, send)


def create_app() -> FastAPI:
    """Configure the database, account API, consumer routes and static frontend."""
    database_url = _env("DATABASE_URL", "sqlite:///./app.db")
    jwt_secret = _env("JWT_SECRET")
    admin_password = _env("ADMIN_PASSWORD").encode()
    environment = _env("ENV", "development")
    if environment not in {"development", "test", "production"}:
        raise RuntimeError("ENV must be development, test or production")
    if environment == "production" and (len(jwt_secret.encode()) < 32 or not admin_password):
        raise RuntimeError("Production requires JWT_SECRET (at least 32 bytes) and ADMIN_PASSWORD")
    app_name = _env("APP_NAME", "Standalone app")
    if database_url in {"sqlite://", "sqlite:///:memory:"}:
        engine = create_engine(
            database_url, poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
    else:
        engine = create_engine(database_url)
    if engine.dialect.name == "sqlite":

        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, record) -> None:
            connection.execute("PRAGMA foreign_keys=ON")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            SQLModel.metadata.create_all(engine)
            app.state.dummy_hash = bcrypt.hashpw(secrets.token_bytes(32), bcrypt.gensalt())
            yield
        finally:
            close_realtime(app)
            engine.dispose()

    app = FastAPI(title=app_name, lifespan=lifespan)
    app.state.engine = engine
    app.state._parbaked_realtime_user = _resolve_realtime_user
    app.state.issuer = app_name
    app.state.jwt_secret = jwt_secret or secrets.token_urlsafe(32)
    app.state.admin_password = admin_password
    app.state.limiter = _limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(_BodySizeLimit)

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        nonce = request.state.csp_nonce = secrets.token_urlsafe(16)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if environment == "production":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers.setdefault(
                "Content-Security-Policy",
                f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'",
            )
        return response

    @app.api_route("/health", methods=["GET", "HEAD"], include_in_schema=False)
    def health() -> Response:
        try:
            with app.state.engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except SQLAlchemyError:
            return JSONResponse({"status": "degraded", "db": "error"}, 503)
        return JSONResponse({"status": "ok", "db": "ok"})

    if (_ROOT / "models.py").is_file() or (_ROOT / "models" / "__init__.py").is_file():
        import_module("models")
    hooks = import_module("hooks") if (_ROOT / "hooks.py").is_file() else None
    _mount_accounts(app, hooks)
    _mount_routes(app)

    @app.get("/uploads/{table}/{row_id}/{filename}")
    def _serve_upload(
        table: str,
        row_id: str,
        filename: str,
        request: Request,
        session: _Session,
        credential: _Credential,
        expires: str | None = None,
        sig: str | None = None,
    ) -> Response:
        import mimetypes

        from fastapi.responses import FileResponse

        rel = f"{table}/{row_id}/{filename}"
        user: User | None = None
        if expires is not None or sig is not None:
            if (
                not expires
                or not sig
                or not verify_upload_signature(
                    rel,
                    expires=expires,
                    sig=sig,
                    secret=request.app.state.jwt_secret,
                )
            ):
                raise HTTPException(403, "Invalid or expired upload signature")
        else:
            user = _resolve_user(request, credential, request.headers.get("x-api-key"), session)

        sa_table = SQLModel.metadata.tables.get(table)
        if sa_table is None:
            if user is not None:
                raise HTTPException(403, "Forbidden")
        else:
            pk_cols = list(sa_table.primary_key.columns)
            if len(pk_cols) != 1:
                raise HTTPException(403, "Forbidden")
            pk_col = pk_cols[0]
            lookup_id: object = row_id
            try:
                py_type = pk_col.type.python_type
            except NotImplementedError:
                py_type = str
            if py_type is int:
                try:
                    lookup_id = int(row_id)
                except ValueError:
                    raise HTTPException(404, "Upload not found") from None
            elif py_type is UUID:
                try:
                    lookup_id = UUID(row_id)
                except ValueError:
                    raise HTTPException(404, "Upload not found") from None
            row = session.execute(select(sa_table).where(pk_col == lookup_id)).first()
            if row is None:
                raise HTTPException(404, "Upload not found")
            if user is not None and "user_id" in sa_table.c:
                owner = row._mapping["user_id"]
                if owner is None or str(owner) != str(user.id):
                    raise HTTPException(403, "Forbidden")
            values = {str(v) for v in row._mapping.values() if v is not None}
            if rel not in values:
                raise HTTPException(404, "Upload not found")

        root = resolve_uploads_root()
        target = (root / table / row_id / filename).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise HTTPException(404, "Upload not found")
        media_type, _ = mimetypes.guess_type(target.name)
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
            headers["Content-Disposition"] = f'attachment; filename="{target.name}"'
        return FileResponse(target, media_type=resolved_media, headers=headers)

    _add_trailing_slash_aliases(app)
    web = _ROOT / "web"
    if web.is_dir():
        app.router.routes.append(_WebMount("/", app=_Web(directory=web, html=True), name="web"))
    return app


app = create_app()
