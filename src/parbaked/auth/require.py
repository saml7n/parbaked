"""Public ``require_admin`` FastAPI dependency (#873).

Consumer-facing gate for "this route is admin-only". Use as
``Depends(require_admin)`` on any route the operator wants to keep
behind admin authentication — either an ``Authorization: Bearer <jwt>``
admin token (e.g. minted by ``admin_bearer`` /
``create_admin_session_token``) or the ``parbaked_admin_session``
cookie minted by the kernel's ``/auth/admin/login`` flow::

    from fastapi import APIRouter, Depends
    from parbaked import require_admin

    router = APIRouter()

    @router.get("/admin-only")
    def view(claims: dict = Depends(require_admin)):
        # claims["sub"] == "admin", claims has "jti" / "exp"
        return {"ok": True}

The helper accepts either an ``Authorization: Bearer <jwt>`` header or
the ``parbaked_admin_session`` cookie (an explicit Bearer credential
takes precedence and fails closed rather than falling back to a cookie).
It validates the token against the live
:class:`~parbaked.config.ParbakedConfig`, checks the persistent
revocation set (so a captured cookie or Bearer token can't be replayed
after admin logout — #200 / #424), and on success returns the decoded
JWT payload so the route can inspect ``sub`` / ``jti`` / ``exp``.

Failure modes raise :class:`fastapi.HTTPException`:

- ``401`` with ``WWW-Authenticate: Bearer`` (when a Bearer token was
  presented) or ``WWW-Authenticate: Cookie`` (when missing credentials
  or a cookie failed) on missing, forged, expired, wrong-app, or
  revoked admin tokens.
- ``403`` (``Admin role required``) when a valid non-admin user Bearer
  JWT is presented, matching ``/admin/api/*`` (#359).

Routes that prefer a redirect over a JSON 401 (browser-form flows) can
wrap this helper in their own dependency.

Pre-#873 the canonical way to gate a consumer route on admin auth
was to import the internal :func:`parbaked.auth.tokens.verify_admin_session_token`
directly and re-implement the cookie-read + InvalidAdminSession handling
inline. AGENTS.md documented the workaround under "Interim guidance —
workarounds until v1.4.1". This module is that workaround's public
replacement; the internal verify helper stays in place because the
kernel's own admin routes use it directly (different ergonomics —
GET requests redirect rather than 401, and the kernel router owns the
revocation check). Consumer routes should always go through
:func:`require_admin`.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import Cookie, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlmodel import Session

from parbaked.auth.deps import _api_key_header, resolve_authenticated_user
from parbaked.auth.deps import _bearer as _user_bearer
from parbaked.auth.jwt import InvalidTokenError, decode_jwt
from parbaked.auth.models import User, UserStatus
from parbaked.auth.tokens import (
    InvalidAdminSession,
    verify_admin_session_token,
)
from parbaked.operations.api_keys import (
    authenticate_api_key,
    is_api_key_format,
    normalize_scopes,
)

#: Cookie name the kernel admin login flow sets. Mirrors
#: ``parbaked.admin._COOKIE_NAME`` — kept as a constant here so the
#: public surface doesn't import the private kernel module.
_ADMIN_SESSION_COOKIE = "parbaked_admin_session"

#: Bearer credential extractor. ``auto_error=False`` so missing headers
#: fall through to the ``parbaked_admin_session`` cookie path and our
#: own 401/403 status-code discipline applies. Uses a distinct OpenAPI
#: ``scheme_name`` (``AdminBearer``) so consumer apps that mount both
#: ``current_user`` (``HTTPBearer``) and ``require_admin`` routes do not
#: share a single OpenAPI security scheme between user and admin tokens.
_bearer = HTTPBearer(
    scheme_name="AdminBearer",
    description="Admin session JWT (from admin_bearer or /auth/admin/login).",
    auto_error=False,
)


def require_admin(
    request: Request,
    session_cookie: str | None = Cookie(default=None, alias=_ADMIN_SESSION_COOKIE),
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict:
    """FastAPI dependency that gates a route on admin authentication.

    Use as ``Depends(require_admin)`` on any consumer-defined route that
    should require an authenticated admin — via either an
    ``Authorization: Bearer <jwt>`` admin token or the
    ``parbaked_admin_session`` cookie minted by ``/auth/admin/login``.

    When an ``Authorization: Bearer <jwt>`` header is present, it takes
    precedence and is validated strictly (an invalid, revoked, or
    non-admin Bearer token fails closed rather than falling back to a
    cookie). Otherwise, falls back to the ``parbaked_admin_session``
    cookie.

    Validates the token against the live
    :class:`~parbaked.config.ParbakedConfig` bound on
    ``request.app.state.parbaked`` (so app-isolation #793 Lift 6 holds —
    a token from App A can't unlock App B even when they share a secret
    because the JWT's ``iss`` claim is per-app, #747), and checks the
    persistent revocation table so a captured cookie or Bearer token
    can't be replayed after the admin signs out (#200, persisted in
    #424).

    Returns the decoded JWT payload (a dict with ``sub`` / ``jti`` /
    ``exp`` / ``iat`` / ``aud`` / ``iss`` claims) on success so the
    route can read whatever it needs.

    Raises :class:`fastapi.HTTPException`:

    - ``401`` on missing credentials, forged / malformed / expired
      token, wrong-app issuer, or revoked token (with
      ``WWW-Authenticate: Bearer`` for a failed Bearer credential, or
      ``WWW-Authenticate: Cookie`` otherwise).
    - ``403`` (``Admin role required``) when a valid non-admin user
      Bearer JWT is presented.

    This is a plain ``def`` (not ``async def``) — FastAPI runs sync
    dependencies through the threadpool, which is the right shape
    because the underlying JWT decode + SQLite revocation lookup are
    blocking calls. Matches the pattern :func:`parbaked.current_user`
    follows.
    """
    # Late imports keep ``parbaked.auth.require`` cheap to import and
    # break the import cycle that would otherwise form (the kernel
    # runtime imports the auth package, and a top-level import of
    # ``parbaked.runtime`` here would re-enter that init).
    from parbaked.admin import _is_revoked
    from parbaked.runtime import _pb_from_request

    bearer_token = creds.credentials if isinstance(creds, HTTPAuthorizationCredentials) else None

    # Fail closed on an explicit ``Authorization: Bearer`` header with an
    # empty credential: FastAPI's ``HTTPBearer(auto_error=False)`` drops an
    # empty token to ``None``, which would otherwise silently fall back to
    # an ambient admin cookie (unlike a whitespace-only token, which 401s).
    if bearer_token is None:
        raw_auth = request.headers.get("authorization")
        if raw_auth is not None:
            stripped = raw_auth.strip()
            scheme = stripped.split(None, 1)[0].lower() if stripped else ""
            if scheme == "bearer":
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Admin session invalid or expired.",
                    headers={"WWW-Authenticate": "Bearer"},
                )

    if bearer_token is not None:
        token = bearer_token
        www_authenticate = "Bearer"
    elif session_cookie:
        token = session_cookie
        www_authenticate = "Cookie"
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin session required.",
            headers={"WWW-Authenticate": "Cookie"},
        )

    pb = _pb_from_request(request)
    config = pb.config

    try:
        payload = verify_admin_session_token(token, config)
    except InvalidAdminSession as exc:
        if bearer_token is not None:
            # Distinguish a valid non-admin user JWT or API key (403) from an
            # invalid / expired / forged token (401), matching
            # ``/admin/api/*`` (#359).
            if is_api_key_format(token):
                with Session(pb.engine) as session:
                    resolved = authenticate_api_key(session, token, touch_last_used=False)
                if resolved is not None and resolved[1].status == UserStatus.active:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Admin role required",
                    ) from exc
            else:
                try:
                    user_payload = decode_jwt(token, config)
                except InvalidTokenError:
                    user_payload = None
                if user_payload and user_payload.get("sub"):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Admin role required",
                    ) from exc
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin session invalid or expired.",
            headers={"WWW-Authenticate": www_authenticate},
        ) from exc

    jti = payload.get("jti")
    if jti:
        # The revocation table is per-app: same SQLite DB the kernel
        # admin router uses. We open our own Session against pb.engine
        # rather than depending on get_session at the FastAPI level so
        # the public surface stays a one-import dependency — consumers
        # write ``Depends(require_admin)``, not
        # ``Depends(require_admin), Depends(get_session)``.
        with Session(pb.engine) as session:
            if _is_revoked(session, str(jti)):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Admin session was revoked — sign in again.",
                    headers={"WWW-Authenticate": www_authenticate},
                )

    return payload


def require_scopes(*scopes: str) -> Callable[..., User]:
    """Return a FastAPI dependency that requires an active user with all ``scopes``.

    Interactive session JWTs (from ``/auth/login`` or magic links) carry full
    user privileges and satisfy any scope requirement. Per-user API keys
    (``Authorization: Bearer pbk_...`` or ``X-API-Key: pbk_...``) must have
    every listed scope granted, or the request fails with HTTP 403.
    """
    normalized = tuple(normalize_scopes(scopes))
    if not normalized:
        raise ValueError("require_scopes() requires at least one scope.")

    def _require_scopes(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(_user_bearer),
        x_api_key: str | None = Depends(_api_key_header),
    ) -> User:
        from parbaked.runtime import _pb_from_request

        pb = _pb_from_request(request)
        resolved_x_api_key = (
            x_api_key if isinstance(x_api_key, str) else request.headers.get("x-api-key")
        )
        with Session(pb.engine) as session:
            return resolve_authenticated_user(
                creds=creds,
                session=session,
                config=pb.config,
                x_api_key=resolved_x_api_key,
                has_auth_header="authorization" in request.headers,
                required_scopes=normalized,
                allow_api_key=True,
            )

    return _require_scopes


__all__ = ["require_admin", "require_scopes"]
