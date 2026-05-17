"""Sign in with Google — single-provider OAuth (#41).

One provider, no abstraction layer. Two endpoints:

- ``GET /auth/google/start`` — redirect the user to Google's authorization URL.
- ``GET /auth/google/callback`` — exchange the code, upsert the User, mint a
  parbaked session JWT.

The approval gate still applies. A first-time Google signup creates a User in
``status=pending`` and the admin still has to approve. Google sign-in does
NOT bypass that opinion; it only saves the user from inventing a password.

Why no abstraction layer / pluggable provider registry: parbaked is opinionated
about everything else (one email provider, one config object, one auth model).
A "plug in any OAuth provider" surface explodes the test matrix and creates a
v2 migration the day someone adds a second provider. If GitHub / Microsoft /
generic OIDC matter, you'll outgrow parbaked anyway — that's the Authlib /
FastAPI-Users segment.
"""

from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlmodel import Session, select

from parbaked._clientip import client_ip
from parbaked.auth.jwt import create_jwt
from parbaked.auth.models import User, UserStatus
from parbaked.auth.tokens import (
    InvalidGoogleStateToken,
    create_google_state_token,
    verify_google_state_token,
)
from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailMessage, EmailTransport
from parbaked.email.templates import Templates
from parbaked.hooks import Hooks
from parbaked.logging import log_event

logger = logging.getLogger("parbaked.auth.google")

# Hard-coded Google endpoints — they're not going to change, and reaching the
# discovery document at every boot is needless network for known-stable URLs.
_GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
_GOOGLE_ISSUERS = {"https://accounts.google.com", "accounts.google.com"}


class GoogleAuthError(Exception):
    """Anything wrong with the Google OAuth round-trip."""


# PyJWKClient caches keys for an hour by default, which is what we want.
# Module-level singleton so the cache survives across requests.
_jwks_client: jwt.PyJWKClient | None = None


def _get_jwks_client() -> jwt.PyJWKClient:
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = jwt.PyJWKClient(_GOOGLE_JWKS_URL, cache_keys=True, lifespan=3600)
    return _jwks_client


def _http_post_form(url: str, fields: dict[str, str]) -> dict[str, Any]:
    """POST application/x-www-form-urlencoded, parse JSON response."""
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "parbaked/0.7 (+https://github.com/saml7n/parbaked)",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except Exception as exc:  # noqa: BLE001 — caller turns this into GoogleAuthError
        raise GoogleAuthError(f"Google token exchange failed: {exc}") from exc


def _verify_id_token(id_token: str, client_id: str) -> dict[str, Any]:
    """Verify Google's id_token signature + standard claims. Returns the payload."""
    try:
        signing_key = _get_jwks_client().get_signing_key_from_jwt(id_token)
        payload = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=client_id,
            options={"require": ["sub", "iss", "aud", "exp", "iat"]},
        )
    except jwt.PyJWTError as exc:
        raise GoogleAuthError(f"id_token verification failed: {exc}") from exc
    if payload.get("iss") not in _GOOGLE_ISSUERS:
        raise GoogleAuthError(f"id_token issuer is not Google: {payload.get('iss')!r}")
    if not payload.get("email") or not payload.get("sub"):
        raise GoogleAuthError("id_token is missing email or sub claim")
    # Google sets email_verified=true for accounts that have completed
    # verification. Treat anything else as a no-go — we don't want to trust
    # an email Google itself hasn't verified.
    if payload.get("email_verified") is not True:
        raise GoogleAuthError("Google reports email is not verified")
    return payload


def build_google_router(
    config: ParbakedConfig,
    get_session: Callable[..., Session],
    email: EmailTransport,
    *,
    templates: Templates | None = None,
    hooks: Hooks | None = None,
    prefix: str = "/auth/google",
) -> APIRouter:
    """Construct the two-route Google OAuth router.

    Wired in by :class:`Parbaked` only when ``config.google_enabled`` is True.
    Routes are no-ops (404) when the config doesn't have a client ID.
    """
    if templates is None:
        templates = Templates()
    if hooks is None:
        hooks = Hooks()
    router = APIRouter(prefix=prefix, tags=["auth"])

    def _redirect_uri() -> str:
        return f"{config.app_url.rstrip('/')}{prefix}/callback"

    @router.get("/start")
    async def start(request: Request) -> RedirectResponse:  # noqa: ARG001 — symmetry
        """Redirect to Google's authorization endpoint with a fresh ``state``."""
        if not config.google_enabled:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Google sign-in is not configured.",
            )
        state = create_google_state_token(config)
        params = {
            "client_id": config.google_client_id,
            "response_type": "code",
            "scope": "openid email profile",
            "redirect_uri": _redirect_uri(),
            "state": state,
            # Force account chooser even when the user has a single Google
            # account active — avoids the "I'm signed in as someone else"
            # confusion that catches users out in real flows.
            "prompt": "select_account",
        }
        return RedirectResponse(
            url=f"{_GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}",
            status_code=status.HTTP_302_FOUND,
        )

    @router.get("/callback")
    async def callback(
        request: Request,
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
        session: Session = Depends(get_session),
    ) -> RedirectResponse:
        """Exchange the code, upsert the user, mint a session JWT.

        On success we redirect to the configured ``login_path`` with the JWT
        as a fragment (``#token=<jwt>``) so the user's login page can pull
        it out and stash it in ``localStorage`` — same pattern the starter
        already uses for password login. Putting it in the fragment keeps
        the token out of server access logs and out of the Referer header.
        """
        if not config.google_enabled:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

        ip = client_ip(request, config)

        if error:
            # User clicked "Cancel" on Google's consent screen, or Google
            # itself returned an error. Log it, redirect to the app's login
            # page so the user can try again.
            log_event(
                "google.callback.fail", ip=ip, success=False, extra={"reason": error}
            )
            return _redirect_to_login(config, error="google_cancelled")

        if not code or not state:
            log_event(
                "google.callback.fail",
                ip=ip,
                success=False,
                extra={"reason": "missing_code_or_state"},
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Missing code or state parameter.",
            )

        try:
            verify_google_state_token(state, config)
        except InvalidGoogleStateToken as exc:
            log_event(
                "google.callback.fail",
                ip=ip,
                success=False,
                extra={"reason": "bad_state"},
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid state parameter: {exc}",
            ) from exc

        # Exchange the code for tokens.
        try:
            token_resp = _http_post_form(
                _GOOGLE_TOKEN_URL,
                {
                    "code": code,
                    "client_id": config.google_client_id,
                    "client_secret": config.google_client_secret,
                    "redirect_uri": _redirect_uri(),
                    "grant_type": "authorization_code",
                },
            )
            id_token = token_resp.get("id_token")
            if not id_token:
                raise GoogleAuthError("Token response missing id_token")
            claims = _verify_id_token(id_token, config.google_client_id)
        except GoogleAuthError as exc:
            logger.warning("Google OAuth callback failed: %s", exc)
            log_event(
                "google.callback.fail",
                ip=ip,
                success=False,
                extra={"reason": "verification_failed"},
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Google sign-in failed verification.",
            ) from exc

        sub = claims["sub"]
        google_email = claims["email"]
        google_name = claims.get("name") or claims.get("given_name") or google_email

        # Upsert ordering matters:
        # 1. If a user exists with this google_sub → log them in.
        # 2. Otherwise, if a user exists with this verified email → LINK the
        #    Google identity to the existing account (set google_sub).
        # 3. Otherwise, create a brand-new pending User.
        user: User | None = session.exec(
            select(User).where(User.google_sub == sub)
        ).first()
        is_new_user = False
        if user is None:
            user = session.exec(select(User).where(User.email == google_email)).first()
            if user is not None:
                # Account-linking. Only allow when the existing parbaked-side
                # email is already verified — otherwise we'd let someone with
                # an unverified parbaked signup hijack the account by signing
                # in with that email's Google.
                if user.email_verified_at is None:
                    log_event(
                        "google.callback.fail",
                        email=google_email,
                        ip=ip,
                        success=False,
                        extra={"reason": "unverified_local_account"},
                    )
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=(
                            "An unverified account with this email already exists. "
                            "Finish email verification before linking Google sign-in."
                        ),
                    )
                user.google_sub = sub
            else:
                # Brand-new user. status=pending so the approval gate still applies.
                user = User(
                    email=google_email,
                    name=google_name,
                    password_hash="",  # never used; google_sub is the auth factor
                    status=UserStatus.pending,
                    email_verified_at=datetime.now(UTC),  # Google did the verification
                    google_sub=sub,
                )
                is_new_user = True
                session.add(user)
                session.commit()
                session.refresh(user)
                # Notify the admin so the approval queue moves.
                if config.admin_email:
                    from parbaked.auth.tokens import create_approval_token

                    approve = create_approval_token(user.id, "approve", config)
                    reject = create_approval_token(user.id, "reject", config)
                    approve_url = f"{config.app_url.rstrip('/')}/auth/approve/{approve}"
                    reject_url = f"{config.app_url.rstrip('/')}/auth/reject/{reject}"
                    try:
                        email.send(
                            templates.admin_approval_request(
                                user, approve_url, reject_url, config
                            )
                        )
                    except Exception:  # noqa: BLE001 — best-effort
                        logger.exception("Admin approval email failed; continuing.")
                hooks.fire("signup", user)
                log_event("signup", user_id=str(user.id), email=user.email, ip=ip,
                          extra={"via": "google"})

        if not is_new_user:
            session.add(user)
            session.commit()
            session.refresh(user)

        # Approval gate stops the JWT mint for non-active users. Match the
        # password-login behaviour from auth/router.py:393-416 — surface
        # pending vs rejected separately so the user gets an accurate
        # message, not the misleading "awaiting approval" for a rejection.
        if user.status != UserStatus.active:
            reason = (
                "account_rejected"
                if user.status == UserStatus.rejected
                else "pending_approval"
            )
            log_event(
                f"google.callback.{user.status.value}",
                user_id=str(user.id),
                email=user.email,
                ip=ip,
            )
            return _redirect_to_login(config, error=reason)

        token = create_jwt(user.id, user.email, user.name, config)
        log_event(
            "google.callback.success",
            user_id=str(user.id),
            email=user.email,
            ip=ip,
        )
        return _redirect_to_login(config, token=token)

    return router


def _redirect_to_login(
    config: ParbakedConfig, *, token: str | None = None, error: str | None = None
) -> RedirectResponse:
    """Redirect to the app's login page with token or error in the URL fragment.

    Fragment (not query string) keeps the token out of server access logs
    and Referer headers. The starter's login.html already reads token from
    ``localStorage``; we extend it to also pull from ``location.hash``.
    """
    base = f"{config.app_url.rstrip('/')}{config.login_path}"
    if token:
        return RedirectResponse(url=f"{base}#token={token}", status_code=302)
    if error:
        return RedirectResponse(url=f"{base}?error={error}", status_code=302)
    return RedirectResponse(url=base, status_code=302)


# Avoid an unused-import warning for EmailMessage — re-exported by name only.
_ = EmailMessage
