"""FastAPI dependency factory for authenticating requests.

Usage::

    from parbaked.auth import make_current_user

    current_user = make_current_user(config, get_session)

    @app.get("/me")
    def me(user: User = Depends(current_user)):
        return user
"""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from sqlmodel import Session

from parbaked._time import as_utc
from parbaked.auth.jwt import InvalidTokenError, decode_jwt
from parbaked.auth.models import User, UserStatus
from parbaked.config import ParbakedConfig
from parbaked.operations.api_keys import (
    authenticate_api_key,
    is_api_key_format,
    normalize_scopes,
    parse_scopes,
    touch_api_key_last_used,
)

_bearer = HTTPBearer(auto_error=False)
_api_key_header = APIKeyHeader(
    name="X-API-Key",
    scheme_name="ParbakedApiKey",
    auto_error=False,
)


def resolve_authenticated_user(
    *,
    creds: HTTPAuthorizationCredentials | None,
    session: Session,
    config: ParbakedConfig,
    x_api_key: str | None = None,
    has_auth_header: bool = False,
    required_scopes: tuple[str, ...] = (),
    allow_api_key: bool = True,
    touch_last_used: bool = True,
) -> User:
    """Resolve an active :class:`User` from a Bearer JWT or per-user API key.

    Authentication precedence (fail-closed):
    1. If an ``Authorization`` header is present, only that credential is used
       (never falls back to ``X-API-Key``). ``Bearer pbk_...`` is validated as
       an API key; any other ``Bearer`` token is validated as a session JWT.
    2. Otherwise, if ``X-API-Key`` is present, it is validated as an API key.
    3. Otherwise raises 401.
    """
    api_key_token: str | None = None
    jwt_token: str | None = None

    if creds is not None:
        if is_api_key_format(creds.credentials):
            api_key_token = creds.credentials
        else:
            jwt_token = creds.credentials
    elif has_auth_header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )
    elif x_api_key is not None:
        api_key_token = x_api_key.strip()
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )

    if api_key_token is not None:
        resolved = authenticate_api_key(session, api_key_token, touch_last_used=False)
        if resolved is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired API key",
            )
        api_key, user = resolved
        if user.status != UserStatus.active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Account is {user.status.value}",
            )
        if not allow_api_key:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "Session authentication required; API keys cannot be used for this endpoint."
                ),
            )
        if required_scopes:
            granted = set(parse_scopes(api_key.scopes))
            missing = [scope for scope in required_scopes if scope not in granted]
            if missing:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Insufficient API key scope (missing: {', '.join(missing)})",
                )
        if touch_last_used:
            touch_api_key_last_used(session, api_key, user=user)
        return user

    assert jwt_token is not None
    try:
        payload = decode_jwt(jwt_token, config)
        user_id = UUID(payload["sub"])
        issued_at = float(payload["iat"])
    except (InvalidTokenError, KeyError, ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token"
        ) from exc

    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="User no longer exists"
        )

    # Token revocation: if the user's ``revoked_at`` is at or after this
    # token's ``iat``, the token was minted before the revocation event
    # (admin reject, password reset, "log out everywhere") and must be
    # refused. SQLite returns naive datetimes — treat any missing tzinfo
    # as UTC, which is how we always write them.
    pwd_iat = payload.get("pwd_iat")
    if (user.revoked_at is not None and as_utc(user.revoked_at).timestamp() >= issued_at) or (
        pwd_iat is not None and int(as_utc(user.password_changed_at).timestamp()) > pwd_iat
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session was revoked — sign in again.",
        )

    if user.status != UserStatus.active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=f"Account is {user.status.value}"
        )
    return user


def resolve_realtime_user(request: Request, creds: HTTPAuthorizationCredentials | None) -> User:
    pb = request.app.state.parbaked
    with Session(pb.engine) as session:
        user = resolve_authenticated_user(
            creds=creds,
            session=session,
            config=pb.config,
            x_api_key=request.headers.get("x-api-key"),
            has_auth_header="authorization" in request.headers,
            touch_last_used=False,
        )
        return user


def make_current_user(
    config: ParbakedConfig,
    get_session: Callable[..., Session],
    *,
    required_scopes: tuple[str, ...] = (),
    allow_api_key: bool = True,
) -> Callable[..., User]:
    """Return a FastAPI dependency that resolves the authenticated active User.

    Accepts either a session JWT (``Authorization: Bearer <jwt>``) or, when
    ``allow_api_key=True``, a per-user API key (``Authorization: Bearer pbk_...``
    or ``X-API-Key: pbk_...``).

    Raises 401 for missing/invalid/expired/revoked credentials or deleted users.
    Raises 403 if the user isn't ``active``, if an API key is used on a
    session-only endpoint, or if an API key lacks ``required_scopes``.
    """
    normalized_scopes = tuple(normalize_scopes(required_scopes))

    if not allow_api_key:

        def _session_only_user(
            request: Request,
            creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
            session: Session = Depends(get_session),
        ) -> User:
            return resolve_authenticated_user(
                creds=creds,
                session=session,
                config=config,
                x_api_key=request.headers.get("x-api-key"),
                has_auth_header="authorization" in request.headers,
                required_scopes=normalized_scopes,
                allow_api_key=False,
            )

        return _session_only_user

    def _current_user(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
        x_api_key: str | None = Depends(_api_key_header),
        session: Session = Depends(get_session),
    ) -> User:
        resolved_x_api_key = (
            x_api_key if isinstance(x_api_key, str) else request.headers.get("x-api-key")
        )
        return resolve_authenticated_user(
            creds=creds,
            session=session,
            config=config,
            x_api_key=resolved_x_api_key,
            has_auth_header="authorization" in request.headers,
            required_scopes=normalized_scopes,
            allow_api_key=True,
        )

    return _current_user
