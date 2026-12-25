"""Independent ASGI entrypoint. Run with uvicorn main:app."""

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
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi import BackgroundTasks as BackgroundTasks
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr
from pydantic import Field as InputField
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sqlalchemy import event, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlmodel import Field, Session, SQLModel, create_engine, select
from starlette.exceptions import HTTPException as StarletteHTTPException

_ROOT = Path(__file__).resolve().parent
_USER_AUDIENCE = "standalone-user"
_ADMIN_AUDIENCE = "standalone-admin"
_logger = logging.getLogger(__name__)
_bearer = HTTPBearer(auto_error=False)
_limiter = Limiter(key_func=get_remote_address)
ratelimit = _limiter.limit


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


class _Login(BaseModel):
    email: EmailStr
    password: str = InputField(min_length=1, max_length=72)


class _Signup(_Login):
    name: str = InputField(min_length=1, max_length=255)
    password: str = InputField(min_length=8, max_length=72)


class _AdminLogin(BaseModel):
    password: str = InputField(min_length=1, max_length=1024)


def _env(name: str, fallback: str = "") -> str:
    return os.getenv(name, os.getenv(f"PARBAKED_{name}", fallback))


def _get_session(request: Request) -> Iterator[Session]:
    with Session(request.app.state.engine) as session:
        yield session


_Session = Annotated[Session, Depends(_get_session)]
_Credential = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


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


def current_user(request: Request, credential: _Credential, session: _Session) -> User:
    """Resolve the active user for a standalone Bearer token."""
    claims = _decode(request, credential, _USER_AUDIENCE)
    try:
        user = session.get(User, UUID(claims["sub"]))
    except ValueError as exc:
        raise _unauthenticated() from exc
    if user is None:
        raise _unauthenticated()
    if user.revoked_at is not None:
        revoked_at = user.revoked_at
        if revoked_at.tzinfo is None:
            revoked_at = revoked_at.replace(tzinfo=UTC)
        if claims["iat"] <= revoked_at.timestamp():
            raise _unauthenticated()
    if user.status != UserStatus.active:
        raise HTTPException(403, "Account not active")
    return user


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
    @app.post("/auth/signup", status_code=201)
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

    @app.post("/auth/login")
    @ratelimit("10/minute")
    def login(request: Request, response: Response, body: _Login, session: _Session) -> dict:
        user = _find_user(session, body.email)
        password = body.password.encode()
        password_hash = user.password_hash.encode() if user else app.state.dummy_hash
        if len(password) > 72 or not bcrypt.checkpw(password, password_hash) or user is None:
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

    @app.get("/auth/me")
    def me(user: Annotated[User, Depends(current_user)]) -> dict:
        return _user_view(user)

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
    def list_users(session: _Session, status: UserStatus | None = None) -> dict:
        query = select(User).order_by(User.created_at, User.id)
        if status is not None:
            query = query.where(User.status == status)
        return {"users": [_user_view(user) for user in session.exec(query)]}

    def decide(session: Session, user_id: str, status: UserStatus) -> dict:
        try:
            user = session.get(User, UUID(user_id))
        except ValueError:
            user = _find_user(session, user_id)
        if user is None:
            raise HTTPException(404, "User not found")
        if user.status != status:
            user.status = status
            if status == UserStatus.active:
                user.approved_at = _now()
            else:
                user.revoked_at = _now()
            session.add(user)
            session.commit()
            session.refresh(user)
            _hook(hooks, "on_approve" if status == UserStatus.active else "on_reject", user)
        return _user_view(user)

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
                path = (prefix + route.path).rstrip("/")
                if path in {"/health", "/docs", "/openapi.json", "/redoc"} or any(
                    path == base or path.startswith(base + "/") for base in ("/auth", "/admin/api")
                ):
                    raise RuntimeError(f"Route file {file} mounts reserved path {path!r}")
            app.include_router(router, prefix=prefix)


class _Web(StaticFiles):
    async def get_response(self, path: str, scope: dict) -> Response:
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            reserved = ("auth", "admin/api")
            if (
                exc.status_code != 404
                or Path(path).suffix
                or any(path == base or path.startswith(base + "/") for base in reserved)
                or "text/html" not in Request(scope).headers.get("accept", "")
            ):
                raise
            response = await super().get_response("index.html", scope)
        if response.headers.get("content-type", "").startswith("text/html"):
            html = Path(response.path).read_text(encoding="utf-8")
            return HTMLResponse(html.replace("{{__CSP_NONCE__}}", scope["state"]["csp_nonce"]))
        return response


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
            engine.dispose()

    app = FastAPI(title=app_name, lifespan=lifespan)
    app.state.engine = engine
    app.state.issuer = app_name
    app.state.jwt_secret = jwt_secret or secrets.token_urlsafe(32)
    app.state.admin_password = admin_password
    app.state.limiter = _limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        nonce = request.state.csp_nonce = secrets.token_urlsafe(16)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Content-Security-Policy"] = (
                f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'"
            )
        return response

    @app.get("/health", include_in_schema=False)
    def health() -> dict:
        return {"status": "ok"}

    if (_ROOT / "models.py").is_file() or (_ROOT / "models" / "__init__.py").is_file():
        import_module("models")
    hooks = import_module("hooks") if (_ROOT / "hooks.py").is_file() else None
    _mount_accounts(app, hooks)
    _mount_routes(app)
    web = _ROOT / "web"
    if web.is_dir():
        app.mount("/", _Web(directory=web, html=True), name="web")
    return app


app = create_app()
