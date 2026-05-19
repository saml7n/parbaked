"""FastAPI router builder: signup, verify, login, approve, reject, me."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from html import escape as _esc
from uuid import UUID

import bcrypt
import jwt
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Form,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, EmailStr, Field, field_validator
from slowapi import Limiter
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from parbaked._clientip import client_ip
from parbaked._form_css import _FORM_CSS
from parbaked.auth.deps import make_current_user
from parbaked.auth.jwt import create_jwt
from parbaked.auth.models import User, UserStatus
from parbaked.auth.passwords import hash_password, verify_password
from parbaked.auth.service import approve_user, reject_user, safe_send
from parbaked.auth.tokens import (
    InvalidApprovalToken,
    InvalidPasswordResetToken,
    InvalidVerifyToken,
    create_approval_token,
    create_password_reset_token,
    create_verify_token,
    verify_approval_token,
    verify_password_reset_token,
    verify_verify_token,
)
from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailTransport
from parbaked.email.templates import Templates
from parbaked.hooks import Hooks
from parbaked.logging import log_event

logger = logging.getLogger("parbaked.auth")


# Pre-computed bcrypt hash used to equalise login response time when an email
# isn't registered. Without this, the "unknown user" branch returns in <1ms
# while the "known user, wrong password" branch spends ~100ms in bcrypt — an
# attacker can probe /auth/login to enumerate which emails have accounts (#133).
# Generating once at module import keeps the bcrypt cost constant across both
# paths; doing it per-request would add a second hash and shift the timing back.
_DUMMY_PASSWORD_HASH = bcrypt.hashpw(b"x", bcrypt.gensalt()).decode()


# bcrypt silently truncates input past 72 bytes — a user typing a 100-char
# passphrase would only have the first 72 bytes hashed, so the remaining
# entropy is wasted and any prefix-match passphrase logs in. We reject up
# front rather than pre-hashing with SHA-256, because the upper bound is
# unambiguous and avoids quietly changing the hashing pipeline (#167).
_BCRYPT_MAX_BYTES = 72


def _reject_if_too_long_for_bcrypt(password: str) -> None:
    """Raise 422 if ``password`` would be truncated by bcrypt.

    The limit is on the UTF-8 byte length, not the character count — a
    72-character passphrase made of 4-byte emoji would still bust the
    cap. Mirror bcrypt's own check so the user gets a real error instead
    of a silently-shortened hash.
    """
    if len(password.encode("utf-8")) > _BCRYPT_MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Password is too long (max {_BCRYPT_MAX_BYTES} bytes).",
        )


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------


class SignupRequest(BaseModel):
    # RFC 5321 caps the full email address at 254 chars (#191). Without the
    # explicit max_length we'd happily accept multi-kilobyte addresses that
    # later choke on DB inserts or downstream email APIs.
    email: EmailStr = Field(max_length=254)
    name: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("name")
    @classmethod
    def _name_not_whitespace(cls, v: str) -> str:
        # Strip first, then re-check length. A signup with name="   " would
        # otherwise create an active account whose display name is three
        # spaces — invisible in the UI and a free phishing footprint (#191).
        stripped = v.strip()
        if not stripped:
            raise ValueError("name must not be empty or whitespace-only")
        # Reject embedded newlines and other control characters (#212). A name
        # like "Sam\nAdmin: type help" passes the basic length/empty checks but
        # garbles every plain-text email body that interpolates {user.name}
        # (the Mail.app reader sees a fake second line). HTML output is
        # _esc()'d so it's visually safe, but the plain-text rendering of
        # ``Hi {user.name},`` is broken on every client. A custom SMTP
        # transport would also be CRLF-injectable via the subject line.
        # Tab and ordinary space are the only whitespace we keep — names like
        # "von der Leyen" must still work, and a tab in display names is
        # unusual but not a vector. Everything else (newlines, NUL bytes,
        # NEL (\x85), Unicode line/paragraph separators, etc.) is out.
        for ch in stripped:
            if ch in " \t":
                continue
            cp = ord(ch)
            # ASCII control characters (C0 + DEL) + C1 controls (\x80-\x9f)
            # + any other whitespace (vertical tab, form feed, line separators).
            if cp < 0x20 or cp == 0x7f or 0x80 <= cp <= 0x9f or ch.isspace():
                raise ValueError(
                    "name must not contain newlines or control characters"
                )
        return stripped


class SignupResponse(BaseModel):
    user_id: str
    status: UserStatus
    # ``email_sent`` reflects whether the deployment is in email-mode
    # (``config.email_enabled``), NOT whether the transport actually
    # succeeded. The previous "true return of _safe_send" semantics (#88)
    # leaked enumeration: a broken Resend key meant fresh signups
    # returned False while duplicates returned True, letting an attacker
    # distinguish known-vs-unknown emails by probing one fresh address
    # to confirm the transport is broken (#179).
    #
    # Actual transport failures are still logged in the audit event
    # (``extra={'email_sent': ..., 'email_enabled': ...}``) and surface
    # as a warning in the server logs — the admin sees them, the
    # attacker doesn't.
    email_sent: bool = True


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class UserPublic(BaseModel):
    id: str
    email: EmailStr
    name: str
    status: UserStatus


class LoginResponse(BaseModel):
    token: str
    user: UserPublic


class ForgotPasswordRequest(BaseModel):
    # Mirror the signup-side cap so an attacker can't slip a multi-KB address
    # past forgot-password to probe rate limits or send-side cost (#191).
    email: EmailStr = Field(max_length=254)


class ForgotPasswordResponse(BaseModel):
    status: str = "ok"
    # In dashboard-only mode (#74) the user must ask the app admin for
    # a reset link out-of-band — parbaked has no way to email them.
    # The boolean lets the front-end show an honest message instead of
    # the default "check your inbox" copy.
    email_enabled: bool = True


class ErrorResponse(BaseModel):
    """OpenAPI shape for FastAPI's :class:`HTTPException` default body (#186).

    Every parbaked auth route that raises ``HTTPException`` returns a
    body of the form ``{"detail": "..."}`` — this schema documents that
    so OpenAPI consumers (Stoplight, swagger-codegen, the FastAPI Swagger
    UI itself) generate accurate clients instead of treating error
    branches as untyped.
    """

    detail: str


# Re-used in ``responses=`` blocks below. Centralised so the per-route
# declarations stay terse and the prose lives in one place.
_RATE_LIMIT_RESPONSE = {
    "description": "Rate limit exceeded. See the X-RateLimit-* headers.",
    "model": ErrorResponse,
}
_UNAUTHORIZED_RESPONSE = {
    "description": "Missing or invalid credentials / bearer token.",
    "model": ErrorResponse,
}
_FORBIDDEN_RESPONSE = {
    "description": "Authenticated but the account is not eligible.",
    "model": ErrorResponse,
}
_RESET_FORM_HTML = (
    """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Reset your password</title>
<style>
"""
    + _FORM_CSS
    + """
</style>
</head>
<body>
  <form method="post" action="{action}" class="card">
    <h1>Choose a new password</h1>
    <p class="sub">For {email}</p>
    {error_html}
    <label for="password">New password</label>
    <input id="password" name="password" type="password" autofocus required minlength="8">
    <label for="confirm">Confirm password</label>
    <input id="confirm" name="confirm" type="password" required minlength="8">
    <button type="submit">Set new password</button>
  </form>
</body>
</html>
"""
)


def _render_reset_form(action_url: str, email: str, error: str | None = None) -> str:
    error_html = f'<p class="err">{_esc(error)}</p>' if error else ""
    return _RESET_FORM_HTML.format(
        action=_esc(action_url, quote=True),
        email=_esc(email),
        error_html=error_html,
    )


# ---------------------------------------------------------------------------
# Confirmation pages (admin click-through)
# ---------------------------------------------------------------------------

_PAGE_SHELL = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
          max-width: 32rem; margin: 4rem auto; padding: 0 1.5rem; color: #1a1a1a; }}
  h1 {{ font-size: 1.5rem; margin-bottom: 0.5rem; }}
  p  {{ line-height: 1.5; color: #444; }}
  .ok    {{ color: #15803d; }}
  .nope  {{ color: #b91c1c; }}
</style>
</head>
<body>
  <h1 class="{cls}">{heading}</h1>
  <p>{body}</p>
</body>
</html>
"""


def _ok_page(heading: str, body: str) -> HTMLResponse:
    """Render the success confirmation page.

    Both ``heading`` and ``body`` are HTML-escaped here so callers can pass
    raw user data (user.email, user.name) without thinking about injection.
    Anyone wanting actual markup must build their own response.
    """
    return HTMLResponse(
        _PAGE_SHELL.format(
            title=_esc(heading),
            heading=_esc(heading),
            body=_esc(body),
            cls="ok",
        )
    )


def _err_page(heading: str, body: str, status_code: int = 400) -> HTMLResponse:
    """Render the error page. Same escaping contract as :func:`_ok_page`."""
    return HTMLResponse(
        _PAGE_SHELL.format(
            title=_esc(heading),
            heading=_esc(heading),
            body=_esc(body),
            cls="nope",
        ),
        status_code=status_code,
    )


def _user_from_unverified_token(token: str, session: Session) -> User | None:
    """Resolve the User a token claims to be for, *without* verifying the token.

    Some flows (currently password reset, historically admin-invite/claim before
    #130) need the live User row to perform the real verification — e.g. the
    password-reset fingerprint must be checked against the user's current
    ``password_hash``, which means we have to look the user up before we can
    fully verify the token. We peek at the ``sub`` claim with every JWT check
    disabled, coerce it to a UUID, and look the user up.

    Using ``verify_signature=False`` here is intentional and safe: the caller
    is REQUIRED to perform the real signature/exp/audience verification in a
    second step against the resolved user. If the signature is bad or the
    token is stale, that second step rejects it — this helper only narrows
    "which user is this token addressed to?" so the caller can hand the right
    fingerprint to the real verifier. A token with a forged ``sub`` claim
    still fails the signature check; an unsigned token returning ``None``
    here would have failed the verifier too.
    """
    try:
        # Peek-only: disable every check. Real verification (signature, exp,
        # audience, and the per-user fingerprint) runs in the caller's second
        # pass against the resolved user.
        payload = jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_aud": False,
                "verify_iat": False,
            },
        )
    except jwt.InvalidTokenError:
        return None
    subject = payload.get("sub")
    if not subject:
        return None
    try:
        user_uuid = UUID(subject)
    except (TypeError, ValueError):
        return None
    return session.get(User, user_uuid)


# ---------------------------------------------------------------------------
# Router builder
# ---------------------------------------------------------------------------


def build_auth_router(
    config: ParbakedConfig,
    get_session: Callable[..., Session],
    email: EmailTransport,
    *,
    limiter: Limiter | None = None,
    templates: Templates | None = None,
    hooks: Hooks | None = None,
    prefix: str = "/auth",
    tags: list[str] | None = None,
) -> APIRouter:
    """Construct the signup/login/approval router.

    Args:
        config: parbaked settings (secrets, branding, rate limits).
        get_session: FastAPI dependency yielding a SQLModel ``Session``. parbaked
            calls this via ``Depends`` — supply the same one you use elsewhere.
        email: any object implementing :class:`EmailTransport`. Use
            :class:`ConsoleEmail` for dev and tests.
        limiter: optional slowapi ``Limiter``. If omitted, rate limiting is OFF
            on these routes — fine for tests but DO NOT ship to production
            without it. Pair with :func:`install_rate_limiting`.
        templates: override the email body renderers if you want custom copy.
        prefix: URL prefix. Default ``/auth``.
        tags: OpenAPI tags. Default ``["auth"]``.
    """
    templates = templates or Templates()
    hooks = hooks or Hooks()
    current_user = make_current_user(config, get_session)
    router = APIRouter(prefix=prefix, tags=tags or ["auth"])

    # slowapi requires the decorator at definition time, so we resolve to a
    # no-op when no limiter is provided.
    def _limit(rule: str) -> Callable[[Callable], Callable]:
        if limiter is None:
            return lambda f: f
        return limiter.limit(rule)

    # ----- signup ----------------------------------------------------
    # Signup intentionally does NOT declare a 409 response: the duplicate-
    # email branch returns the same 201 + SignupResponse shape as a fresh
    # signup so the API doesn't enumerate existing accounts (#179).
    @router.post(
        "/signup",
        response_model=SignupResponse,
        status_code=status.HTTP_201_CREATED,
        responses={
            status.HTTP_429_TOO_MANY_REQUESTS: _RATE_LIMIT_RESPONSE,
        },
    )
    @_limit(config.ratelimit_signup)
    async def signup(
        request: Request,
        response: Response,  # noqa: ARG001 — slowapi injects rate-limit headers
        body: SignupRequest,
        background_tasks: BackgroundTasks,
        session: Session = Depends(get_session),
    ) -> SignupResponse:
        # bcrypt truncates past 72 bytes — reject before hashing so a
        # long passphrase doesn't silently drop entropy (#167).
        _reject_if_too_long_for_bcrypt(body.password)

        # Normalise email at signup so case variants of the same address
        # ("Foo@x.com" and "foo@x.com") can't both create accounts (#164).
        # All lookup sites (login, forgot-password, etc.) also lower-case
        # their query, so a user signing up as "FOO@x.com" can log in with
        # "foo@x.com".
        email_normalised = body.email.lower()

        # Duplicate-email branch: return the SAME response shape as a fresh
        # signup so an attacker probing /auth/signup with arbitrary addresses
        # can't tell which ones already have accounts (#179). We don't re-send
        # a verify email and don't touch the existing row — legitimate users
        # who already signed up recover their account via forgot-password.
        # The "duplicate suppressed" event is recorded in the audit log
        # (visible to admins) but never echoed in the response body.
        existing = session.exec(
            select(User).where(User.email == email_normalised)
        ).first()
        if existing is not None:
            # Burn a bcrypt hash so the duplicate-email response time matches
            # the fresh-signup path (which hashes at line 414). Without this,
            # the duplicate branch returns in <1ms while the fresh path takes
            # ~100ms in bcrypt — an attacker measuring response time can still
            # enumerate registered emails despite the identical response shape
            # (#179, mirrors the login _DUMMY_PASSWORD_HASH burn at #133).
            hash_password(body.password)
            log_event(
                "signup.duplicate_suppressed",
                user_id=str(existing.id),
                email=existing.email,
                ip=client_ip(request, config),
                extra={"reason": "pre_check"},
            )
            # ``email_sent`` mirrors what a fresh signup would have returned:
            # True iff email mode is enabled. Hardcoding True here would leak
            # no-email-mode accounts via the response (fresh signups in
            # no-email mode return email_sent=False — see #74).
            return SignupResponse(
                user_id=str(existing.id),
                status=UserStatus.pending,
                email_sent=config.email_enabled,
            )

        user = User(
            email=email_normalised,
            name=body.name,
            password_hash=hash_password(body.password),
            status=UserStatus.pending,
        )

        if not config.email_enabled:
            # Dashboard-only mode (#74). The verify step exists to filter
            # bot signups out of the admin queue using a possess-the-email
            # check; without email there's no way to perform that check,
            # so the admin's manual triage IS the filter. Mark the user
            # verified at signup time so they show up in the pending
            # queue immediately.
            user.email_verified_at = datetime.now(UTC)

        session.add(user)
        try:
            session.commit()
        except IntegrityError:
            # Concurrent signup with the same email — the pre-check above
            # is racy under load, but the UNIQUE constraint on users.email
            # is not. Both racing requests pass the SELECT, the slower
            # INSERT fails here. Roll back so the session is usable, then
            # look up the race winner and return the same non-enumerating
            # response shape the pre-check path returns (#179, #189). If
            # the lookup somehow still misses (genuinely unexpected) fall
            # through and let the original IntegrityError surface.
            session.rollback()
            winner = session.exec(
                select(User).where(User.email == email_normalised)
            ).first()
            if winner is not None:
                # No bcrypt burn needed here — hash_password already ran at
                # line 414 before the failing commit, so this path's timing
                # naturally matches the fresh-signup path's bcrypt cost.
                log_event(
                    "signup.duplicate_suppressed",
                    user_id=str(winner.id),
                    email=winner.email,
                    ip=client_ip(request, config),
                    extra={"reason": "race"},
                )
                return SignupResponse(
                    user_id=str(winner.id),
                    status=UserStatus.pending,
                    email_sent=config.email_enabled,
                )
            raise
        session.refresh(user)

        # Email the user a verification magic link. The admin doesn't get
        # notified until the user actually clicks through — that's how we
        # filter out junk signups before they reach the admin queue. In
        # no-email mode we already marked the user verified above and
        # skip this send entirely.
        #
        # The send is queued via ``BackgroundTasks`` so the response
        # returns before the ~200-500ms Resend HTTP call completes —
        # otherwise the fresh path would take ~300ms (bcrypt + HTTP) while
        # the duplicate path takes ~100ms (bcrypt only), an attacker-
        # measurable difference that defeats the bcrypt-equalised
        # timing closure (#179, Devin). Transport failures land in the
        # warning log; the audit event records dispatch intent only.
        if config.email_enabled:
            verify_token = create_verify_token(user.id, config)
            verify_url = f"{config.app_url.rstrip('/')}{prefix}/verify/{verify_token}"
            background_tasks.add_task(
                safe_send,
                email,
                templates.user_verify_email(user, verify_url, config),
            )

        log_event(
            "signup",
            user_id=str(user.id),
            email=user.email,
            ip=client_ip(request, config),
            extra={
                "email_dispatched": config.email_enabled,
                "email_enabled": config.email_enabled,
            },
        )
        hooks.fire("signup", user)
        # ``email_sent`` in the response reflects email-mode, not the
        # transport's actual success — otherwise a broken Resend key
        # would let an attacker enumerate accounts by probing one fresh
        # address first (fresh → False, duplicate → True). The real
        # outcome is in the audit event above + the warning log.
        return SignupResponse(
            user_id=str(user.id),
            status=user.status,
            email_sent=config.email_enabled,
        )

    # ----- verify email ---------------------------------------------
    @router.get("/verify/{token}", response_class=HTMLResponse)
    async def verify(
        request: Request,
        token: str,
        session: Session = Depends(get_session),
    ) -> HTMLResponse:
        try:
            user_id = verify_verify_token(token, config)
        except InvalidVerifyToken as exc:
            logger.info("verify rejected: %s", exc)
            log_event(
                "verify.fail",
                ip=client_ip(request, config),
                success=False,
                extra={"reason": "invalid_token", "detail": str(exc)},
            )
            return _err_page(
                "Link invalid or expired",
                "Sign up again to receive a fresh verification link.",
                status_code=400,
            )

        user = session.get(User, user_id)
        if user is None:
            return _err_page("User no longer exists", "The signup may have been deleted.", 404)
        if user.email_verified_at is not None:
            return _ok_page(
                "Already verified", f"{user.email} is already verified — awaiting approval."
            )

        user.email_verified_at = datetime.now(UTC)
        session.add(user)
        session.commit()
        session.refresh(user)

        # Now that we've proven the email is real, notify the admin.
        if config.admin_email:
            approve = create_approval_token(user.id, "approve", config)
            reject = create_approval_token(user.id, "reject", config)
            approve_url = f"{config.app_url.rstrip('/')}{prefix}/approve/{approve}"
            reject_url = f"{config.app_url.rstrip('/')}{prefix}/reject/{reject}"
            safe_send(
                email,
                templates.admin_approval_request(user, approve_url, reject_url, config),
            )

        log_event("verify", user_id=str(user.id), email=user.email, ip=client_ip(request, config))
        hooks.fire("verify", user)
        return _ok_page(
            "Email verified",
            f"Thanks, {user.name}. {user.email} is confirmed — an admin will "
            "approve your account shortly.",
        )

    # ----- login -----------------------------------------------------
    @router.post(
        "/login",
        response_model=LoginResponse,
        responses={
            status.HTTP_401_UNAUTHORIZED: _UNAUTHORIZED_RESPONSE,
            status.HTTP_403_FORBIDDEN: _FORBIDDEN_RESPONSE,
            status.HTTP_429_TOO_MANY_REQUESTS: _RATE_LIMIT_RESPONSE,
        },
    )
    @_limit(config.ratelimit_login)
    async def login(
        request: Request,
        response: Response,  # noqa: ARG001
        body: LoginRequest,
        session: Session = Depends(get_session),
    ) -> LoginResponse:
        ip = client_ip(request, config)
        # Lookup is case-insensitive — emails are stored lower-cased at
        # signup (#164) so "Foo@X.com" and "foo@x.com" resolve to the same
        # account.
        user = session.exec(
            select(User).where(User.email == body.email.lower())
        ).first()
        # Same response for "no user" and "wrong password" to avoid
        # enumeration. When the email is unknown we still run bcrypt against
        # a fixed dummy hash so the response time matches the wrong-password
        # path — otherwise a timing side channel reveals which emails are
        # registered (#133).
        if user is None:
            verify_password(body.password, _DUMMY_PASSWORD_HASH)  # constant-time burn
            log_event(
                "login.fail",
                email=body.email,
                ip=ip,
                success=False,
                extra={"reason": "invalid_credentials"},
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials"
            )
        if not verify_password(body.password, user.password_hash):
            log_event(
                "login.fail",
                email=body.email,
                ip=ip,
                success=False,
                extra={"reason": "invalid_credentials"},
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials"
            )
        # Account-state branches below run only on a correct-password request,
        # which means the caller already proved they own the account — so
        # surfacing "unverified" vs "not active" doesn't help an enumerator.
        # We keep the "email not verified" message distinct because it is
        # user-actionable (the verify magic link is the recovery path). We
        # deliberately collapse `pending` and `rejected` into a single generic
        # "Account not active" response (#136 option 3): exposing the precise
        # admin-decision state to the user offers no recovery path and leaks
        # internal moderation status. Future security passes: this is
        # intentional, do not split the messages back out.
        if user.email_verified_at is None:
            log_event(
                "login.fail",
                user_id=str(user.id),
                email=user.email,
                ip=ip,
                success=False,
                extra={"reason": "unverified"},
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Email not yet verified — check your inbox for the verification link.",
            )
        if user.status == UserStatus.pending:
            log_event(
                "login.fail",
                user_id=str(user.id),
                email=user.email,
                ip=ip,
                success=False,
                extra={"reason": "pending_approval"},
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Account not active"
            )
        if user.status == UserStatus.rejected:
            log_event(
                "login.fail",
                user_id=str(user.id),
                email=user.email,
                ip=ip,
                success=False,
                extra={"reason": "rejected"},
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Account not active"
            )

        token = create_jwt(user.id, config)
        log_event("login.success", user_id=str(user.id), email=user.email, ip=ip)
        return LoginResponse(
            token=token,
            user=UserPublic(
                id=str(user.id), email=user.email, name=user.name, status=user.status
            ),
        )

    # ----- approve ---------------------------------------------------
    @router.get("/approve/{token}", response_class=HTMLResponse)
    async def approve(
        request: Request,
        token: str,
        session: Session = Depends(get_session),
    ) -> HTMLResponse:
        try:
            user_id, action = verify_approval_token(token, config)
        except InvalidApprovalToken as exc:
            logger.info("approve rejected: %s", exc)
            return _err_page(
                "Link invalid or expired",
                "Use the admin dashboard to approve this signup instead.",
                status_code=400,
            )
        if action != "approve":
            return _err_page("Wrong link", "This link doesn't approve.", status_code=400)

        user = session.get(User, user_id)
        if user is None:
            return _err_page("User no longer exists", "The signup may have been deleted.", 404)
        if user.status == UserStatus.active:
            return _ok_page("Already approved", f"{user.email} is already active.")

        approve_user(
            user, session,
            config=config, email=email, templates=templates, hooks=hooks,
            via="magic_link", ip=client_ip(request, config),
        )
        return _ok_page("Approved", f"{user.email} can now sign in.")

    # ----- reject ----------------------------------------------------
    @router.get("/reject/{token}", response_class=HTMLResponse)
    async def reject(
        request: Request,
        token: str,
        session: Session = Depends(get_session),
    ) -> HTMLResponse:
        try:
            user_id, action = verify_approval_token(token, config)
        except InvalidApprovalToken as exc:
            logger.info("reject rejected: %s", exc)
            return _err_page(
                "Link invalid or expired",
                "Use the admin dashboard to reject this signup instead.",
                status_code=400,
            )
        if action != "reject":
            return _err_page("Wrong link", "This link doesn't reject.", status_code=400)

        user = session.get(User, user_id)
        if user is None:
            return _err_page("User no longer exists", "The signup may have been deleted.", 404)
        if user.status == UserStatus.rejected:
            return _ok_page("Already rejected", f"{user.email} was already rejected.")

        reject_user(
            user, session,
            config=config, email=email, templates=templates, hooks=hooks,
            via="magic_link", ip=client_ip(request, config),
        )
        return _ok_page("Rejected", f"{user.email} has been rejected and notified.")

    # ----- forgot password ------------------------------------------
    @router.post(
        "/forgot-password",
        response_model=ForgotPasswordResponse,
        status_code=status.HTTP_202_ACCEPTED,
        responses={
            status.HTTP_429_TOO_MANY_REQUESTS: _RATE_LIMIT_RESPONSE,
        },
    )
    @_limit(config.ratelimit_password_reset)
    async def forgot_password(
        request: Request,
        response: Response,  # noqa: ARG001 — slowapi injects rate-limit headers
        body: ForgotPasswordRequest,
        session: Session = Depends(get_session),
    ) -> ForgotPasswordResponse:
        # Always return 202 regardless of whether the email exists, so the
        # endpoint can't be used to discover which addresses are registered.
        ip = client_ip(request, config)

        if not config.email_enabled:
            # Dashboard-only mode (#74). No transport configured — the
            # endpoint still returns 202 to preserve the no-enumeration
            # invariant, but the boolean lets the front-end surface the
            # "ask your admin for a reset link" message instead of
            # "check your inbox" gaslighting.
            log_event(
                "password_reset.request",
                email=body.email,
                ip=ip,
                success=False,
                extra={"reason": "no_email_configured"},
            )
            return ForgotPasswordResponse(email_enabled=False)

        # Case-insensitive lookup — signup stores lower-cased (#164).
        user = session.exec(
            select(User).where(User.email == body.email.lower())
        ).first()
        if user is None:
            log_event(
                "password_reset.request",
                email=body.email,
                ip=ip,
                success=False,
                extra={"reason": "unknown_email"},
            )
            return ForgotPasswordResponse()

        reset_token = create_password_reset_token(user.id, user.password_hash, config)
        reset_url = f"{config.app_url.rstrip('/')}{prefix}/reset/{reset_token}"
        safe_send(email, templates.password_reset(user, reset_url, config))
        log_event(
            "password_reset.request",
            user_id=str(user.id),
            email=user.email,
            ip=ip,
        )
        return ForgotPasswordResponse()

    # ----- reset form (GET) -----------------------------------------
    @router.get("/reset/{token}", response_class=HTMLResponse)
    async def reset_form(
        request: Request,  # noqa: ARG001 — kept for symmetry with POST
        token: str,
        session: Session = Depends(get_session),
    ) -> HTMLResponse:
        # We need the user to validate the token (the fingerprint check needs
        # their current password_hash). Decode without verification first to
        # extract the subject, then verify against the live hash.
        user = _user_from_unverified_token(token, session)
        if user is None:
            return _err_page(
                "Link invalid or expired",
                "Request a new password-reset email and try again.",
                status_code=400,
            )
        try:
            verify_password_reset_token(token, user.password_hash, config)
        except InvalidPasswordResetToken as exc:
            logger.info("password reset rejected: %s", exc)
            return _err_page(
                "Link invalid or expired",
                "Request a new password-reset email and try again.",
                status_code=400,
            )
        return HTMLResponse(_render_reset_form(f"{prefix}/reset/{token}", user.email))

    # ----- reset submit (POST) --------------------------------------
    @router.post("/reset/{token}", response_class=HTMLResponse)
    async def reset_submit(
        request: Request,
        token: str,
        password: str = Form(..., min_length=8, max_length=128),
        confirm: str = Form(..., min_length=8, max_length=128),
        session: Session = Depends(get_session),
    ) -> HTMLResponse:
        ip = client_ip(request, config)
        user = _user_from_unverified_token(token, session)
        if user is None:
            log_event(
                "password_reset.fail",
                ip=ip,
                success=False,
                extra={"reason": "unknown_user"},
            )
            return _err_page(
                "Link invalid or expired",
                "Request a new password-reset email and try again.",
                400,
            )

        try:
            verify_password_reset_token(token, user.password_hash, config)
        except InvalidPasswordResetToken as exc:
            log_event(
                "password_reset.fail",
                user_id=str(user.id),
                email=user.email,
                ip=ip,
                success=False,
                extra={"reason": "invalid_token", "detail": str(exc)},
            )
            return _err_page(
                "Link invalid or expired",
                "Request a new password-reset email and try again.",
                400,
            )

        if password != confirm:
            return HTMLResponse(
                _render_reset_form(
                    f"{prefix}/reset/{token}",
                    user.email,
                    error="Passwords didn't match.",
                ),
                status_code=400,
            )

        # bcrypt truncates past 72 bytes — reject in the password-change path
        # too, otherwise a user resetting from a 100-char password would have
        # their tail silently dropped (#167). Surface as a 422 in the form.
        if len(password.encode("utf-8")) > _BCRYPT_MAX_BYTES:
            return HTMLResponse(
                _render_reset_form(
                    f"{prefix}/reset/{token}",
                    user.email,
                    error=f"Password is too long (max {_BCRYPT_MAX_BYTES} bytes).",
                ),
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        user.password_hash = hash_password(password)
        # Forgot-password is the canonical "I think my account is compromised"
        # signal. Revoke every existing session at the same time we rotate
        # the password (#37) so the attacker holding a stolen JWT is kicked.
        user.revoked_at = datetime.now(UTC)
        session.add(user)
        session.commit()
        # Rotating the hash invalidates this token and any other outstanding
        # reset links for the same user. No state to clean up.

        log_event(
            "password_reset.success",
            user_id=str(user.id),
            email=user.email,
            ip=ip,
        )
        return _ok_page(
            "Password updated",
            f"{user.email} can now sign in with the new password.",
        )

    # ----- me --------------------------------------------------------
    @router.get(
        "/me",
        response_model=UserPublic,
        responses={
            status.HTTP_401_UNAUTHORIZED: _UNAUTHORIZED_RESPONSE,
        },
    )
    async def me(user: User = Depends(current_user)) -> UserPublic:
        return UserPublic(id=str(user.id), email=user.email, name=user.name, status=user.status)

    return router
