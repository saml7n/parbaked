"""Public ``require_admin`` FastAPI dependency (#873).

Consumer-facing gate for "this route is admin-only". Use as
``Depends(require_admin)`` on any route the operator wants to keep
behind the admin session cookie minted by the kernel's
``/auth/admin/login`` flow::

    from fastapi import APIRouter, Depends
    from parbaked import require_admin

    router = APIRouter()

    @router.get("/admin-only")
    def view(claims: dict = Depends(require_admin)):
        # claims["sub"] == "admin", claims has "jti" / "exp"
        return {"ok": True}

The helper reads the ``parbaked_admin_session`` cookie, validates it
against the live :class:`~parbaked.config.ParbakedConfig`, checks the
persistent revocation set (so a captured cookie can't be replayed
after admin logout — #200 / #424), and on success returns the decoded
JWT payload so the route can inspect ``sub`` / ``jti`` / ``exp``.

Failure modes all collapse to :class:`fastapi.HTTPException` with
status ``401`` and the ``WWW-Authenticate: Cookie`` header. Routes
that prefer a redirect over a JSON 401 (browser-form flows) can wrap
this helper in their own dependency.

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

from fastapi import Cookie, HTTPException, Request, status
from sqlmodel import Session

from parbaked.auth.tokens import (
    InvalidAdminSession,
    verify_admin_session_token,
)

#: Cookie name the kernel admin login flow sets. Mirrors
#: ``parbaked.admin._COOKIE_NAME`` — kept as a constant here so the
#: public surface doesn't import the private kernel module.
_ADMIN_SESSION_COOKIE = "parbaked_admin_session"


def require_admin(
    request: Request,
    session_cookie: str | None = Cookie(default=None, alias=_ADMIN_SESSION_COOKIE),
) -> dict:
    """FastAPI dependency that gates a route on a valid admin session cookie.

    Use as ``Depends(require_admin)`` on any consumer-defined route that
    should require the admin to be signed in to the kernel's
    ``/auth/admin`` dashboard.

    Reads the ``parbaked_admin_session`` cookie, validates it against
    the live :class:`~parbaked.config.ParbakedConfig` bound on
    ``request.app.state.parbaked`` (so app-isolation #793 Lift 6 holds —
    a cookie from App A can't unlock App B even when they share a
    secret because the JWT's ``iss`` claim is per-app, #747), and
    checks the persistent revocation table so a captured cookie can't
    be replayed after the admin clicks "Sign out" (#200, persisted in
    #424).

    Returns the decoded JWT payload (a dict with ``sub`` / ``jti`` /
    ``exp`` / ``iat`` / ``aud`` / ``iss`` claims) on success so the
    route can read whatever it needs.

    Raises :class:`fastapi.HTTPException` with status ``401`` on:

    - Missing ``parbaked_admin_session`` cookie
    - Forged / malformed / expired token
    - Token signed by a different parbaked app (iss-binding reject)
    - Revoked token (admin clicked Sign out, ``jti`` is in the
      revocation table)

    The 401 carries a ``WWW-Authenticate: Cookie`` header so consumers
    of the response can tell apart "you need to authenticate" from
    other 4xx failures.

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

    if not session_cookie:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin session required.",
            headers={"WWW-Authenticate": "Cookie"},
        )

    pb = _pb_from_request(request)
    config = pb.config

    try:
        payload = verify_admin_session_token(session_cookie, config)
    except InvalidAdminSession as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin session invalid or expired.",
            headers={"WWW-Authenticate": "Cookie"},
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
                    headers={"WWW-Authenticate": "Cookie"},
                )

    return payload


__all__ = ["require_admin"]
