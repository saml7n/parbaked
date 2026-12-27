"""FastAPI router builder: signup, verify, login, approve, reject, me."""

from __future__ import annotations

import logging
from collections.abc import Callable
from html import escape
from uuid import UUID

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
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, EmailStr, Field, StrictInt, ValidationError, field_validator
from slowapi import Limiter
from sqlmodel import Session
from starlette.types import Receive, Scope, Send

from parbaked._clientip import client_ip
from parbaked._form_css import _FORM_CSS
from parbaked.auth._email_shape import DISPLAY_NAME_EMAIL_ERROR, is_display_name_form
from parbaked.auth.deps import make_current_user
from parbaked.auth.models import User, UserStatus
from parbaked.auth.passwords import PWNED_PASSWORD_ERROR_MESSAGE
from parbaked.auth.service import (
    AuthenticateOutcome,
    EmailChangeCompleteOutcome,
    EmailChangeOutcome,
    ResetOutcome,
    SignupOutcome,
    VerifyOutcome,
    authenticate_user,
    complete_email_change,
    complete_password_reset,
    delete_user,
    load_signup_invite,
    redeem_invite_signup,
    request_email_change,
    request_magic_link,
    signup_user,
    user_from_unverified_token,
    validate_magic_link,
    verify_email,
    verify_magic_link,
)
from parbaked.auth.tokens import (
    InvalidApprovalToken,
    InvalidInviteToken,
    InvalidMagicLinkToken,
    InvalidPasswordResetToken,
    verify_approval_token,
    verify_password_reset_token,
)
from parbaked.auth.validators import (
    reject_format_category_unicode,
    reject_lone_surrogates,
    reject_pwned_password,
)
from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailTransport
from parbaked.email.templates import Templates
from parbaked.hooks import DeleteHookError, Hooks
from parbaked.operations.api_keys import (
    ApiKeyLimitExceededError,
    ApiKeyNotFoundError,
    api_key_view_dict,
    create_api_key,
    list_api_keys,
    revoke_api_key,
)
from parbaked.operations.users import (
    approve_user,
    reject_user,
    request_password_reset,
)
from parbaked.realtime import close_realtime_owner
from parbaked.security_headers import CSP_NONCE_PLACEHOLDER

logger = logging.getLogger("parbaked.auth")


# bcrypt silently truncates input past 72 bytes — a user typing a 100-char
# passphrase would only have the first 72 bytes hashed, so the remaining
# entropy is wasted and any prefix-match passphrase logs in. We reject up
# front rather than pre-hashing with SHA-256, because the upper bound is
# unambiguous and avoids quietly changing the hashing pipeline (#167). The
# signup path enforces this inside ``signup_user``; the reset-submit form
# still does its own check below because it surfaces a different UX (a
# 422 HTML re-render of the form rather than a JSON error).
_BCRYPT_MAX_BYTES = 72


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
    invite_token: str | None = Field(default=None, min_length=1, max_length=2048)

    @field_validator("email", mode="before")
    @classmethod
    def _require_bare_email(cls, value: object) -> object:
        if isinstance(value, str) and is_display_name_form(value):
            raise ValueError(DISPLAY_NAME_EMAIL_ERROR)
        return value

    # Reject lone Unicode surrogates on every user-controlled string field
    # before downstream str-to-bytes encoders see them (#414). A name or
    # password containing ``"\ud800"`` (a lone surrogate) used to crash with
    # ``UnicodeEncodeError: surrogates not allowed`` somewhere downstream
    # (welcome-email template render, audit-log JSON write, or — most
    # commonly — the validation-error JSON response builder echoing the bad
    # input back). Surfaces as HTTP 500 + traceback in logs. The sanitizing
    # :class:`RequestValidationError` handler in
    # :mod:`parbaked.auth.validators` is the actual fix that prevents 500s
    # for ANY field shape; this validator runs first to give a clearer,
    # field-named 422 error in the common case.
    _reject_lone_surrogates_name_password = field_validator("name", "password", mode="before")(
        reject_lone_surrogates
    )

    # Reject Unicode ``Cf`` ("Format") category characters in ``name``
    # before the value reaches the welcome-email body, audit log, admin
    # dashboard, or any other rendering surface (#772). RLO (U+202E),
    # ZWSP / ZWNJ / ZWJ (U+200B/C/D), BOM (U+FEFF), and WORD JOINER
    # (U+2060) all render as zero glyphs but reshape neighbouring text —
    # the canonical attack is a name stored as ``"Bob ‮elppa‬"`` that
    # renders as ``"Bob apple"`` in a moderator's dashboard while the
    # underlying string is ``"Bob elppa"`` with an embedded RLO override.
    # Same family enables ZWSP homograph rows where two visually-identical
    # names map to distinct users. Catches the whole category rather than
    # an enumerated allowlist of code points so any future ``Cf`` shipped
    # by Unicode is blocked by construction.
    _reject_cf_unicode_name = field_validator("name", mode="before")(reject_format_category_unicode)

    # Reject signup attempts that reuse one of the bundled top-10K
    # most-commonly-breached passwords (#824). ``mode="after"`` so we
    # only probe the frozenset for well-formed candidates that already
    # cleared the type / min_length / max_length / surrogate gates above
    # — the cheap rules run first. Anti-enumeration: the canonical
    # rejection message (PWNED_PASSWORD_ERROR_MESSAGE, defined alongside
    # the wordlist loader in :mod:`parbaked.auth.passwords`) names
    # neither the underlying list nor any partial match; it surfaces as
    # the same 422 + ``detail[*]`` shape as every other field-validator
    # refusal so consumers don't need a new branch. Applied here rather
    # than at the model-level so the validation-error redaction layer
    # (#815) still scrubs the echoed password value verbatim — the
    # field-named loc lets that layer recognise the password slot.
    _reject_pwned_password_signup = field_validator("password", mode="after")(reject_pwned_password)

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
        # escape()'d so it's visually safe, but the plain-text rendering of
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
            if cp < 0x20 or cp == 0x7F or 0x80 <= cp <= 0x9F or ch.isspace():
                raise ValueError("name must not contain newlines or control characters")
        return stripped


class SignupResponse(BaseModel):
    user_id: str
    status: UserStatus
    email_sent: bool = Field(
        default=True,
        description=(
            "Held constant for anti-enumeration (#179, #605). Always "
            "``True`` when email is configured — the value does NOT "
            "reflect actual transport delivery. A broken Resend key "
            "used to return False for fresh signups and True for "
            "duplicates, letting an attacker probe known-vs-unknown "
            "emails by checking one fresh address. Actual delivery "
            "failures are logged in the audit event "
            "(``extra={'email_sent': ..., 'email_enabled': ...}``) and "
            "surface as warnings in the server log — the admin sees "
            "them, the attacker doesn't. "
            ""
            "See ``email_delivered`` on ``ChangeEmailResponse`` "
            "(``POST /auth/me/email``, #573) for honest send status "
            "on authenticated paths — that endpoint already requires a "
            "session cookie, so there's no enumeration channel to "
            "protect and the truthful boolean is operator-actionable "
            "feedback the user can use to retry."
        ),
    )


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class InviteSignupResponse(TokenResponse):
    user_id: str
    status: UserStatus = UserStatus.active
    email_sent: bool


class MagicLinkRequest(BaseModel):
    email: EmailStr = Field(max_length=254)


class MagicLinkVerifyRequest(BaseModel):
    token: str = Field(min_length=1, max_length=2048)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str

    # Surrogate guard mirrors SignupRequest (#414). EmailStr-typed fields
    # are covered by the sanitizing validation-error handler installed at
    # the app level, so we only attach the validator to the user-typed
    # str field here.
    _reject_lone_surrogates_password = field_validator("password", mode="before")(
        reject_lone_surrogates
    )


class UserPublic(BaseModel):
    id: str
    email: EmailStr
    name: str
    status: UserStatus


class LoginResponse(BaseModel):
    # OAuth 2.0 (RFC 6749, §5.1) access-token response shape (#358). Every
    # OAuth2-shaped client library (httpx-oauth, authlib, requests-oauthlib,
    # fastapi-users' OAuth2PasswordBearer, …) keys off ``access_token`` —
    # the prior non-standard ``token`` field broke them on first try. The
    # token IS used as a Bearer credential (``Authorization: Bearer <…>``),
    # so the rename matches actual semantics. ``expires_in`` is reported in
    # seconds and is derived from ``config.jwt_expiry_days`` so consumers
    # don't have to introspect the JWT ``exp`` claim to schedule a refresh.
    #
    # The deprecated ``token`` alias that v1.3.0's #366 re-exposed for
    # back-compat with pre-a7 consumers (fairshare, fairshare2, the
    # pre-a7 starter) is gone in 1.4.0 (#369). The 1.3.x line carried
    # the alias for a full patch cycle (1.3.0 → 1.3.2) so every consumer
    # had time to migrate to ``access_token``.
    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    user: UserPublic


class ChangeEmailRequest(BaseModel):
    """Body for ``POST /auth/me/email`` (#275).

    Validates the address format + length up-front so the service layer
    never sees a bad shape. Same 254-char cap as signup / forgot-password
    so an attacker can't slip a multi-KB address past the endpoint.
    """

    new_email: EmailStr = Field(max_length=254)


class CreateApiKeyRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=list)
    expires_in_days: StrictInt | None = Field(default=None, ge=1)

    @field_validator("name", mode="before")
    @classmethod
    def _clean_name(cls, value: object) -> object:
        value = reject_lone_surrogates(value)
        return value.strip() if isinstance(value, str) else value

    @field_validator("scopes", mode="before")
    @classmethod
    def _validate_scopes_no_surrogates(cls, value: object) -> object:
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    reject_lone_surrogates(item)
        return value


class ApiKeyPublic(BaseModel):
    id: str
    name: str
    key_prefix: str
    scopes: list[str]
    created_at: str | None
    expires_at: str | None
    last_used_at: str | None
    revoked_at: str | None
    active: bool


class ApiKeyCreatedResponse(ApiKeyPublic):
    key: str


class ApiKeyListResponse(BaseModel):
    keys: list[ApiKeyPublic]


class ApiKeyRevokeResponse(BaseModel):
    id: str
    revoked: bool
    already_revoked: bool
    revoked_at: str | None


class ChangeEmailResponse(BaseModel):
    """Response for ``POST /auth/me/email`` (#275).

    Returned with status 202 — the change isn't applied until the user
    clicks the verify link sent to the new address.

    ``email_delivered`` reports whether the underlying transport accepted
    the verify message (#573). Honest on this endpoint because the user
    is already authenticated, so there's no enumeration channel to
    protect: a transport failure here is just operational information
    the user (and their support agent) can act on. The unauthenticated
    signup / forgot-password endpoints deliberately *don't* expose this
    truth value — see ``SignupResponse.email_sent`` (#179, #605).
    """

    status: str = "verify_sent"
    new_email: EmailStr
    email_delivered: bool = Field(
        default=True,
        description=(
            "Honest delivery status (#573, #605) — safe to expose "
            "because the user is authenticated, so revealing the "
            "transport result can't be turned into an account-"
            "enumeration oracle. ``True`` when the underlying "
            "transport accepted the verify message; ``False`` if it "
            "failed (the new-email change is still recorded as "
            "pending so the user can retry from the same UI). "
            ""
            "Compare to the deliberately-opaque ``email_sent`` on "
            "``SignupResponse`` (``POST /auth/signup``, #179) — that "
            "field is held constant at ``True`` to prevent attackers "
            "from probing which addresses are registered. The two "
            "fields look similar by name but encode the opposite "
            "design intent."
        ),
    )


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
    error_html = f'<p class="err">{escape(error)}</p>' if error else ""
    return _RESET_FORM_HTML.format(
        action=escape(action_url, quote=True),
        email=escape(email),
        error_html=error_html,
    )


# ---------------------------------------------------------------------------
# Confirmation pages (admin click-through)
# ---------------------------------------------------------------------------

# Confirmation pages (verify-email, admin-approve, password-updated,
# email-change) share the starter's visual tokens — same system-ui font,
# same ``#111`` body text, same ``#b00`` red — wrapped in the same
# card-on-``#f6f7f9`` layout as ``_FORM_CSS`` so the inbox-click handoff
# is visually seamless (#294). ``.ok`` / ``.nope`` keep semantic green /
# red on the heading itself because these pages are *all* status pages
# and the colour-as-feedback is the point. The starter ``.err`` red
# (``#b00``) is reused for ``.nope`` so the two reds match across the
# kernel surface.
_PAGE_SHELL = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif;
          background: #f6f7f9; color: #111; margin: 0; padding: 0;
          min-height: 100vh; display: flex; align-items: center;
          justify-content: center; line-height: 1.5; }}
  .card {{ background: white; padding: 32px; border-radius: 8px;
           border: 1px solid #e5e7eb; max-width: 24rem; width: 100%;
           box-sizing: border-box; }}
  h1 {{ font-size: 1.5rem; margin: 0 0 0.5rem 0; }}
  p  {{ margin: 0; color: #555; }}
  .ok    {{ color: #166534; }}
  .nope  {{ color: #b00; }}
</style>
</head>
<body>
  <div class="card">
    <h1 class="{cls}">{heading}</h1>
    <p>{body}</p>
  </div>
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
            title=escape(heading),
            heading=escape(heading),
            body=escape(body),
            cls="ok",
        )
    )


def _err_page(heading: str, body: str, status_code: int = 400) -> HTMLResponse:
    """Render the error page. Same escaping contract as :func:`_ok_page`."""
    return HTMLResponse(
        _PAGE_SHELL.format(
            title=escape(heading),
            heading=escape(heading),
            body=escape(body),
            cls="nope",
        ),
        status_code=status_code,
    )


_LINK_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _link_page(response: HTMLResponse) -> HTMLResponse:
    response.headers.update(_LINK_HEADERS)
    return response


def _invite_form(email: str | None, error: str = "", status_code: int = 200) -> HTMLResponse:
    email_field = (
        '<input type="text" inputmode="email" name="email" id="email" '
        f'value="{escape(email or "", quote=True)}" '
        f'autocomplete="email" required maxlength="254"{" readonly" if email else ""}>'
    )
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Accept invite</title><style>{_FORM_CSS}</style>"
        '<form method="post" class="card"><h1>Accept invite</h1>'
        f'<p class="sub">{escape(error)}</p><label for="email">Email</label>{email_field}'
        '<label for="name">Name</label><input name="name" id="name" autocomplete="name" '
        'required maxlength="255">'
        '<label for="password">Password</label><input type="password" name="password" '
        'id="password" autocomplete="new-password" required minlength="8" maxlength="72">'
        '<button type="submit">Create account</button></form></html>',
        status_code=status_code,
        headers=_LINK_HEADERS,
    )


def _sign_in_page(
    request: Request, access_token: str, *, heading: str, status_code: int = 200
) -> HTMLResponse:
    nonce = escape(getattr(request.state, "csp_nonce", CSP_NONCE_PLACEHOLDER), quote=True)
    credential = escape(access_token, quote=True)
    destination = escape(request.scope.get("root_path", "").rstrip("/") + "/", quote=True)
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{heading}</title><style>{_FORM_CSS}</style>"
        f'<main class="card"><h1>{heading}</h1>'
        f'<button type="button" id="continue" data-token="{credential}" '
        f'data-destination="{destination}">Continue to app</button>'
        f'<script nonce="{nonce}">'
        'const button = document.getElementById("continue");'
        'button.addEventListener("click", () => {'
        'localStorage.setItem("parbaked_token", button.dataset.token);'
        "location.replace(button.dataset.destination);"
        "});</script></main></html>",
        headers=_LINK_HEADERS,
        status_code=status_code,
    )


def _magic_link_confirmation() -> HTMLResponse:
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Sign in</title><style>{_FORM_CSS}</style>"
        '<form method="post" class="card">'
        '<h1>Sign in</h1><button type="submit">Confirm sign-in</button></form></html>',
        headers=_LINK_HEADERS,
    )


# ``user_from_unverified_token`` was lifted into ``parbaked.auth.service``
# alongside the reset orchestration (#227). Re-exported here under the old
# private name so external callers (if any) keep working; the GET reset_form
# below uses the imported name directly.


# ---------------------------------------------------------------------------
# Router builder
# ---------------------------------------------------------------------------


class _LoginRoute(APIRoute):
    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        await super().handle(scope, receive, send)
        # FastAPI attaches background tasks only to responses returned by the endpoint.
        tasks = getattr(Request(scope).state, "parbaked_login_failure_tasks", None)
        if tasks is not None:
            await tasks()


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
    session_only_user = make_current_user(config, get_session, allow_api_key=False)
    router = APIRouter(prefix=prefix, tags=tags or ["auth"])

    # slowapi requires the decorator at definition time, so we resolve to a
    # no-op when no limiter is provided.
    def _limit(rule: str) -> Callable[[Callable], Callable]:
        if limiter is None:
            return lambda f: f
        return limiter.limit(rule)

    def _redeem(body: SignupRequest, token: str, session: Session) -> InviteSignupResponse:
        try:
            user, access_token = redeem_invite_signup(
                session,
                config,
                token=token,
                email=body.email,
                name=body.name,
                password=body.password,
                hooks=hooks,
            )
        except InvalidInviteToken as exc:
            raise HTTPException(
                status_code=400, detail="This invite is invalid, expired or no longer available."
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return InviteSignupResponse(
            user_id=str(user.id), access_token=access_token, email_sent=False
        )

    # ----- signup ----------------------------------------------------
    # Signup intentionally does NOT declare a 409 response: the duplicate-
    # email branch returns the same 201 + SignupResponse shape as a fresh
    # signup so the API doesn't enumerate existing accounts (#179).
    # Trailing-slash alias mirrors #568's login fix — carried over to
    # signup / forgot-password / me-email under #613.
    @router.post(
        "/signup",
        response_model=InviteSignupResponse | SignupResponse,
        status_code=status.HTTP_201_CREATED,
        responses={
            status.HTTP_429_TOO_MANY_REQUESTS: _RATE_LIMIT_RESPONSE,
        },
    )
    @router.post(
        "/signup/",
        response_model=InviteSignupResponse | SignupResponse,
        status_code=status.HTTP_201_CREATED,
        include_in_schema=False,
        responses={
            status.HTTP_429_TOO_MANY_REQUESTS: _RATE_LIMIT_RESPONSE,
        },
    )
    @_limit(config.ratelimit_signup)
    def signup(
        request: Request,
        response: Response,
        body: SignupRequest,
        background_tasks: BackgroundTasks,
        session: Session = Depends(get_session),
    ) -> SignupResponse | InviteSignupResponse:
        if body.invite_token is not None:
            response.headers.update(_LINK_HEADERS)
            return _redeem(body, body.invite_token, session)

        (
            outcome,
            user,
            reported_status,
            email_sent,
            send_verify_email,
            reported_user_id,
        ) = signup_user(
            body.email,
            body.name,
            body.password,
            session=session,
            config=config,
            email_transport=email,
            templates=templates,
            hooks=hooks,
            verify_url_prefix=prefix,
            ip=client_ip(request, config),
        )
        # #425: service returns ``password_too_long`` outcome rather than
        # raising HTTPException. Translate to the same 422 the pre-refactor
        # service raised directly so the HTTP contract stays byte-identical.
        if outcome is SignupOutcome.password_too_long:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Password is too long (max {_BCRYPT_MAX_BYTES} bytes).",
            )
        # Service contract: success outcome carries a populated payload.
        if user is None or reported_user_id is None or reported_status is None:
            raise RuntimeError(
                f"signup_user returned {outcome!r} without a payload — service contract violated"
            )
        # HTTP path backgrounds the verify-email dispatch so the response
        # returns before the ~200-500ms Resend HTTP call completes. The
        # duplicate-email branch returns ``send_verify_email=None`` (we
        # never re-mail an existing user — see #261 item 2 / #179). CLI
        # and MCP callers don't need ``BackgroundTasks`` to invoke the
        # service; they can run the callable synchronously.
        if send_verify_email is not None:
            background_tasks.add_task(send_verify_email)
        # ``reported_user_id`` is ``str(user.id)`` for fresh signups and
        # a fresh ``uuid4()`` (NOT the existing row id) for the
        # duplicate / race-loser branches — defense-in-depth on top of
        # the ``status`` + ``email_sent`` constants that already
        # prevent enumeration (#636 atop #179). Routing the value
        # through the service means a future change to
        # ``SignupResponse`` shape can't accidentally re-expose the
        # underlying row id.
        return SignupResponse(
            user_id=reported_user_id,
            status=reported_status,
            email_sent=email_sent,
        )

    @router.get("/invite/{token}", response_class=HTMLResponse)
    @_limit(config.ratelimit_reset_token)
    def invite_form(
        request: Request,  # noqa: ARG001 — slowapi key
        token: str,
        session: Session = Depends(get_session),
    ) -> HTMLResponse:
        try:
            invite = load_signup_invite(session, config, token)
        except InvalidInviteToken:
            return _link_page(_err_page("Invalid invite", "Ask your administrator for a new link."))
        return _invite_form(invite.email)

    @router.post("/invite/{token}", response_model=InviteSignupResponse, status_code=201)
    @_limit(config.ratelimit_signup)
    async def invite_submit(
        request: Request,
        token: str,
        session: Session = Depends(get_session),
    ) -> Response:
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        form = content_type == "application/x-www-form-urlencoded"
        if not form and content_type != "application/json":
            raise HTTPException(status_code=415, detail="Expected a form or JSON body.")

        async def retry_form(message: str) -> HTMLResponse:
            try:
                invite = await run_in_threadpool(load_signup_invite, session, config, token)
            except InvalidInviteToken:
                return _link_page(
                    _err_page("Invalid invite", "Ask your administrator for a new link.")
                )
            return _invite_form(invite.email, message, 422)

        try:
            fields = dict(await request.form()) if form else await request.json()
            body = SignupRequest.model_validate(fields)
        except (ValidationError, ValueError) as exc:
            message = "Enter a valid email, name, and a strong password of at least 8 characters."
            if form:
                return await retry_form(message)
            raise HTTPException(status_code=422, detail=message) from exc
        try:
            result = await run_in_threadpool(_redeem, body, token, session)
        except HTTPException as exc:
            if form:
                if exc.status_code == 422:
                    return await retry_form(str(exc.detail))
                return _link_page(_err_page("Invalid invite", str(exc.detail), exc.status_code))
            raise
        if form:
            return _sign_in_page(
                request, result.access_token, heading="Account created", status_code=201
            )
        return JSONResponse(result.model_dump(mode="json"), status_code=201, headers=_LINK_HEADERS)

    if config.magic_link_login_enabled:

        @router.post("/magic-link/request")
        @_limit(config.ratelimit_password_reset)
        def magic_link_request(
            request: Request,  # noqa: ARG001 — slowapi key
            response: Response,  # noqa: ARG001 — slowapi injects rate-limit headers
            body: MagicLinkRequest,
            background_tasks: BackgroundTasks,
            session: Session = Depends(get_session),
        ) -> dict[str, str]:
            request_magic_link(
                session,
                config,
                email,
                email=body.email,
                dispatch=background_tasks.add_task,
                templates=templates,
                prefix=prefix,
            )
            return {"status": "ok"}

        def _magic_link_response(request: Request, token: str, session: Session) -> TokenResponse:
            try:
                access_token = verify_magic_link(
                    session, config, token=token, ip=client_ip(request, config)
                )
            except InvalidMagicLinkToken as exc:
                raise HTTPException(
                    status_code=400, detail=str(exc), headers=_LINK_HEADERS
                ) from exc
            return TokenResponse(access_token=access_token)

        @router.post("/magic-link/verify", response_model=TokenResponse)
        @_limit(config.ratelimit_reset_token)
        def magic_link_verify(
            request: Request,
            response: Response,
            body: MagicLinkVerifyRequest,
            session: Session = Depends(get_session),
        ) -> TokenResponse:
            response.headers.update(_LINK_HEADERS)
            return _magic_link_response(request, body.token, session)

        @router.get("/magic-link/{token}", response_class=HTMLResponse)
        @_limit(config.ratelimit_reset_token)
        def magic_link_get(
            request: Request,  # noqa: ARG001 — slowapi key
            token: str,
            session: Session = Depends(get_session),
        ) -> HTMLResponse:
            try:
                validate_magic_link(session, config, token=token)
            except InvalidMagicLinkToken as exc:
                return _link_page(_err_page("Invalid sign-in link", str(exc)))
            return _magic_link_confirmation()

        @router.post("/magic-link/{token}", response_class=HTMLResponse)
        @_limit(config.ratelimit_reset_token)
        def magic_link_submit(
            request: Request,
            token: str,
            session: Session = Depends(get_session),
        ) -> HTMLResponse:
            try:
                result = _magic_link_response(request, token, session)
            except HTTPException as exc:
                return _link_page(
                    _err_page("Invalid sign-in link", str(exc.detail), exc.status_code)
                )
            return _sign_in_page(request, result.access_token, heading="Sign in")

    # ----- verify email ---------------------------------------------
    # #730: same per-IP rate-limit as ``/auth/reset/{token}`` (#566). The
    # decorator caps token-click GET sprays so an attacker can't burn
    # audit-log lines / DB lookups / future timing-oracle surfaces by
    # rotating garbage tokens. Re-uses ``ratelimit_reset_token`` for v1.4.0
    # — a dedicated ``ratelimit_token_click`` knob is a post-stable knob
    # we may add if the two families need to diverge.
    @router.get("/verify/{token}", response_class=HTMLResponse)
    @_limit(config.ratelimit_reset_token)
    def verify(
        request: Request,
        token: str,
        session: Session = Depends(get_session),
    ) -> HTMLResponse:
        outcome, user = verify_email(
            token,
            session=session,
            config=config,
            email_transport=email,
            templates=templates,
            hooks=hooks,
            approval_url_prefix=prefix,
            ip=client_ip(request, config),
        )
        # Defense-in-depth (#653): a leaked or shared verify URL must not
        # disclose the bound email on stale-replay. Pre-fix, the
        # ``already_verified`` branch echoed ``user.email`` into the
        # confirmation page so anyone holding the URL after the legit
        # click could re-fetch it and learn the email + registration
        # status. Collapse ``invalid_token`` / ``user_not_found`` /
        # ``already_verified`` into one opaque page — only the
        # first-click ``verified`` branch reveals identity, and only
        # because that path is the legitimate user's own browser
        # rendering their own success page.
        if outcome in (
            VerifyOutcome.invalid_token,
            VerifyOutcome.user_not_found,
            VerifyOutcome.already_verified,
        ):
            return _err_page(
                "Link invalid or expired",
                "Verification link has already been used or is invalid.",
                status_code=400,
            )
        # Service contract: ``verified`` outcome always carries a
        # non-None user. Explicit guard instead of ``assert`` so this
        # survives ``python -O`` stripping (#261 item 3).
        if user is None:
            raise RuntimeError(
                f"verify_email returned {outcome!r} without a user — service contract violated"
            )
        return _ok_page(
            "Email verified",
            f"Thanks, {user.name}. {user.email} is confirmed — an admin will "
            "approve your account shortly.",
        )

    # ----- login -----------------------------------------------------
    # Trailing-slash variant alias (#568): Starlette redirect_slashes=True
    # does not propagate through APIRouter mount boundaries on POST
    # under real uvicorn (only TestClient short-circuits the mount stack),
    # so POST /auth/login/ would 405 in production. The route-level alias
    # below makes both shapes resolve identically; the trailing form is
    # hidden from /openapi.json so the canonical /login remains the
    # documented endpoint.
    login_router = APIRouter(route_class=_LoginRoute)

    @login_router.post(
        "/login",
        response_model=LoginResponse,
        responses={
            status.HTTP_401_UNAUTHORIZED: _UNAUTHORIZED_RESPONSE,
            status.HTTP_403_FORBIDDEN: _FORBIDDEN_RESPONSE,
            status.HTTP_429_TOO_MANY_REQUESTS: _RATE_LIMIT_RESPONSE,
        },
    )
    @login_router.post(
        "/login/",
        response_model=LoginResponse,
        include_in_schema=False,
        responses={
            status.HTTP_401_UNAUTHORIZED: _UNAUTHORIZED_RESPONSE,
            status.HTTP_403_FORBIDDEN: _FORBIDDEN_RESPONSE,
            status.HTTP_429_TOO_MANY_REQUESTS: _RATE_LIMIT_RESPONSE,
        },
    )
    @_limit(config.ratelimit_login)
    def login(
        request: Request,
        response: Response,  # noqa: ARG001
        body: LoginRequest,
        session: Session = Depends(get_session),
    ) -> LoginResponse:
        failure_tasks = BackgroundTasks()
        outcome, user, token = authenticate_user(
            body.email,
            body.password,
            session=session,
            config=config,
            email_transport=email,
            templates=templates,
            dispatch=failure_tasks.add_task,
            ip=client_ip(request, config),
        )
        if outcome is AuthenticateOutcome.invalid_credentials:
            if failure_tasks.tasks:
                request.state.parbaked_login_failure_tasks = failure_tasks
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials",
            )
        if outcome is AuthenticateOutcome.not_verified:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Email not yet verified — check your inbox for the verification link.",
            )
        if outcome is AuthenticateOutcome.not_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account not active",
            )
        # Service contract: success carries a populated user + token.
        if user is None or token is None:
            raise RuntimeError(
                f"authenticate_user returned {outcome!r} without a token — "
                "service contract violated"
            )
        # ``expires_in`` is reported in seconds per RFC 6749 §5.1; mirrors
        # the ``exp`` claim minted in ``parbaked.auth.jwt`` from the same
        # ``config.jwt_expiry_days`` (#358).
        return LoginResponse(
            access_token=token,
            token_type="Bearer",
            expires_in=config.jwt_expiry_days * 86400,
            user=UserPublic(id=str(user.id), email=user.email, name=user.name, status=user.status),
        )

    router.include_router(login_router)

    # Defense-in-depth (#665, same family as #653): the approve/reject
    # error branches must NOT distinguish ``user_not_found`` vs
    # ``already_decided_other_way`` (peer link burned) vs
    # ``already_decided_same_way`` (same link replayed after nonce
    # rotation) vs ``wrong_action`` (token minted for the peer endpoint)
    # vs ``invalid_token``. Pre-fix each branch had its own heading +
    # body, so a probe could enumerate "this user exists" vs not, and
    # "approved" vs "rejected" vs "pending". Collapse them all to one
    # byte-identical opaque page; the admin sees the truth in audit
    # logs, the attacker sees nothing. Only the legit first-click
    # success page reveals identity — that's the admin's own browser
    # viewing their own decision-success page.
    def _decision_opaque_page() -> HTMLResponse:
        return _err_page(
            "Link invalid or expired",
            "Decision link has already been used or is invalid.",
            status_code=400,
        )

    # ----- approve ---------------------------------------------------
    # #730: per-IP rate-limit on the approval click path — see ``verify``
    # above for the rationale.
    @router.get("/approve/{token}", response_class=HTMLResponse)
    @_limit(config.ratelimit_reset_token)
    def approve(
        request: Request,
        token: str,
        session: Session = Depends(get_session),
    ) -> HTMLResponse:
        try:
            user_id, action, claimed_nonce = verify_approval_token(token, config)
        except InvalidApprovalToken as exc:
            logger.info("approve rejected: %s", exc)
            return _decision_opaque_page()
        if action != "approve":
            logger.info("approve rejected: token action=%s", action)
            return _decision_opaque_page()

        user = session.get(User, user_id)
        if user is None:
            logger.info("approve rejected: user %s not found", user_id)
            return _decision_opaque_page()
        # Per-user nonce check (#629): the token's mint-time nonce must
        # equal ``user.approval_decision_nonce``. Mismatch means the peer
        # approve/reject link from the same email was already clicked
        # (or a newer admin-notification email superseded this one).
        if claimed_nonce != user.approval_decision_nonce:
            logger.info("approve rejected: nonce mismatch for user %s", user_id)
            return _decision_opaque_page()
        if user.status == UserStatus.active:
            logger.info("approve no-op: user %s already active", user_id)
            return _decision_opaque_page()

        # Approve outcome is irrelevant on the magic-link path (we
        # already gated already-active above and routed it to the
        # opaque page); discard the returned enum.
        from parbaked.operations.users import ApproveOutcome

        outcome = approve_user(
            user,
            session,
            config=config,
            email=email,
            templates=templates,
            hooks=hooks,
            via="magic_link",
            ip=client_ip(request, config),
        )
        if outcome is ApproveOutcome.erased:
            logger.info("approve rejected: user %s is erased", user_id)
            return _decision_opaque_page()
        return _ok_page("Approved", f"{user.email} can now sign in.")

    # ----- reject ----------------------------------------------------
    # #730: per-IP rate-limit on the reject click path — see ``verify``
    # above for the rationale.
    @router.get("/reject/{token}", response_class=HTMLResponse)
    @_limit(config.ratelimit_reset_token)
    def reject(
        request: Request,
        token: str,
        session: Session = Depends(get_session),
    ) -> HTMLResponse:
        try:
            user_id, action, claimed_nonce = verify_approval_token(token, config)
        except InvalidApprovalToken as exc:
            logger.info("reject rejected: %s", exc)
            return _decision_opaque_page()
        if action != "reject":
            logger.info("reject rejected: token action=%s", action)
            return _decision_opaque_page()

        user = session.get(User, user_id)
        if user is None:
            logger.info("reject rejected: user %s not found", user_id)
            return _decision_opaque_page()
        # Per-user nonce check (#629); see the same block in ``approve``
        # for the rationale.
        if claimed_nonce != user.approval_decision_nonce:
            logger.info("reject rejected: nonce mismatch for user %s", user_id)
            return _decision_opaque_page()
        if user.status == UserStatus.rejected:
            logger.info("reject no-op: user %s already rejected", user_id)
            return _decision_opaque_page()

        # Reject outcome is irrelevant on the magic-link path (we
        # already gated already-rejected above and routed it to the
        # opaque page); discard the returned enum.
        reject_user(
            user,
            session,
            config=config,
            email=email,
            templates=templates,
            hooks=hooks,
            via="magic_link",
            ip=client_ip(request, config),
            on_revoked=lambda: close_realtime_owner(request.app, str(user_id)),
        )
        return _ok_page("Rejected", f"{user.email} has been rejected and notified.")

    # ----- forgot password ------------------------------------------
    # Trailing-slash alias mirrors #568 (see signup above) — #613.
    @router.post(
        "/forgot-password",
        response_model=ForgotPasswordResponse,
        status_code=status.HTTP_202_ACCEPTED,
        responses={
            status.HTTP_429_TOO_MANY_REQUESTS: _RATE_LIMIT_RESPONSE,
        },
    )
    @router.post(
        "/forgot-password/",
        response_model=ForgotPasswordResponse,
        status_code=status.HTTP_202_ACCEPTED,
        include_in_schema=False,
        responses={
            status.HTTP_429_TOO_MANY_REQUESTS: _RATE_LIMIT_RESPONSE,
        },
    )
    @_limit(config.ratelimit_password_reset)
    def forgot_password(
        request: Request,
        response: Response,  # noqa: ARG001 — slowapi injects rate-limit headers
        body: ForgotPasswordRequest,
        session: Session = Depends(get_session),
    ) -> ForgotPasswordResponse:
        email_enabled = request_password_reset(
            body.email,
            session=session,
            config=config,
            email_transport=email,
            templates=templates,
            reset_url_prefix=prefix,
            ip=client_ip(request, config),
        )
        return ForgotPasswordResponse(email_enabled=email_enabled)

    # ----- reset form (GET) -----------------------------------------
    # Both the GET (form render) and POST (form submit) are rate-limited
    # so an attacker can't spray the route to brute-force tokens or
    # flood the form-render path (#566). Pre-fix the route fell under
    # the wide global 100/minute. Keying is per-IP (see
    # ``parbaked.ratelimit`` docstring) — combined with the token's
    # TTL + per-user-hash fingerprint this is sufficient hardening; a
    # per-token key_func is a larger change deferred to a follow-up.
    @router.get("/reset/{token}", response_class=HTMLResponse)
    @_limit(config.ratelimit_reset_token)
    def reset_form(
        request: Request,  # noqa: ARG001 — slowapi needs the Request to key the bucket
        token: str,
        session: Session = Depends(get_session),
    ) -> HTMLResponse:
        # We need the user to validate the token (the fingerprint check needs
        # their current password_hash). Decode without verification first to
        # extract the subject, then verify against the live hash.
        user = user_from_unverified_token(token, session)
        if user is None:
            return _err_page(
                "Link invalid or expired",
                "Request a new password-reset email and try again.",
                status_code=400,
            )
        try:
            verify_password_reset_token(
                token,
                user.password_hash,
                config,
                email=user.email,
                email_changed_at=user.email_changed_at,
            )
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
    @_limit(config.ratelimit_reset_token)
    def reset_submit(
        request: Request,
        token: str,
        password: str = Form(..., min_length=8, max_length=128),
        confirm: str = Form(..., min_length=8, max_length=128),
        session: Session = Depends(get_session),
    ) -> HTMLResponse:
        outcome, user = complete_password_reset(
            token,
            password,
            confirm,
            session=session,
            config=config,
            ip=client_ip(request, config),
        )
        if outcome is ResetOutcome.invalid_token:
            return _err_page(
                "Link invalid or expired",
                "Request a new password-reset email and try again.",
                400,
            )
        # Service contract: every non-invalid_token outcome carries a
        # resolved user. Use an explicit guard instead of ``assert`` so
        # this survives ``python -O`` stripping (#261 item 3).
        if user is None:
            raise RuntimeError(
                f"complete_password_reset returned {outcome!r} without a user "
                "— service contract violated"
            )
        if outcome is ResetOutcome.password_mismatch:
            return HTMLResponse(
                _render_reset_form(
                    f"{prefix}/reset/{token}",
                    user.email,
                    error="Passwords didn't match.",
                ),
                status_code=400,
            )
        if outcome is ResetOutcome.password_too_long:
            return HTMLResponse(
                _render_reset_form(
                    f"{prefix}/reset/{token}",
                    user.email,
                    error=f"Password is too long (max {_BCRYPT_MAX_BYTES} bytes).",
                ),
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        if outcome is ResetOutcome.pwned_password:
            # Same 422 + form re-render as the too-long branch above;
            # the canonical anti-enumeration message lives in
            # :data:`parbaked.auth.passwords.PWNED_PASSWORD_ERROR_MESSAGE`
            # so the signup-side field-validator and the reset-side
            # form surface keep the wording in lockstep (#824). The
            # message names neither the underlying list nor a partial
            # match, mirroring the no-enumeration discipline the rest
            # of the auth surfaces follow.
            return HTMLResponse(
                _render_reset_form(
                    f"{prefix}/reset/{token}",
                    user.email,
                    error=PWNED_PASSWORD_ERROR_MESSAGE,
                ),
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        close_realtime_owner(request.app, str(user.id))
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
    def me(user: User = Depends(current_user)) -> UserPublic:
        return UserPublic(id=str(user.id), email=user.email, name=user.name, status=user.status)

    # ----- delete me (GDPR Article 17 right-to-erasure, #275) -------
    @router.delete(
        "/me",
        status_code=status.HTTP_204_NO_CONTENT,
        responses={
            status.HTTP_401_UNAUTHORIZED: _UNAUTHORIZED_RESPONSE,
            status.HTTP_500_INTERNAL_SERVER_ERROR: {
                "description": "Account deletion hook failed.",
                "model": ErrorResponse,
            },
        },
    )
    def delete_me(
        request: Request,
        user: User = Depends(session_only_user),
        session: Session = Depends(get_session),
    ) -> Response:
        from parbaked.uploads import collect_user_upload_rows, delete_row_uploads

        pb_inst = getattr(request.app.state, "parbaked", None)
        project_root = getattr(pb_inst, "project_root", None)
        user_upload_rows = collect_user_upload_rows(user.id, session=session)
        owner_id = str(user.id)
        try:
            delete_user(
                user,
                session=session,
                config=config,
                hooks=hooks,
                ip=client_ip(request, config),
            )
        except DeleteHookError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Account deletion failed.",
            ) from exc
        close_realtime_owner(request.app, owner_id)
        for table_name, rid in user_upload_rows:
            delete_row_uploads(
                table_name,
                rid,
                config=config.uploads,
                project_root=project_root,
            )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # ----- change me/email (GDPR Article 16 rectification, #275) ----
    # Trailing-slash alias mirrors #568 (see signup / forgot-password
    # above) — #613.
    @router.post(
        "/me/email",
        response_model=ChangeEmailResponse,
        status_code=status.HTTP_202_ACCEPTED,
        responses={
            status.HTTP_400_BAD_REQUEST: {
                "description": "new_email matches the user's current email — no change needed.",
                "model": ErrorResponse,
            },
            status.HTTP_401_UNAUTHORIZED: _UNAUTHORIZED_RESPONSE,
            status.HTTP_409_CONFLICT: {
                "description": (
                    "Deployment is in dashboard-only / no-email mode and the "
                    "verify-new-inbox round-trip can't be completed (#305) — "
                    "the admin must rotate the email via the ``parbaked "
                    "users`` CLI or by editing the row directly. Per #654, "
                    "the duplicate-email branch returns 202 with the same "
                    "shape as a real send (anti-enumeration) — the unique "
                    "constraint at verify-click time enforces uniqueness."
                ),
                "model": ErrorResponse,
            },
        },
    )
    @router.post(
        "/me/email/",
        response_model=ChangeEmailResponse,
        status_code=status.HTTP_202_ACCEPTED,
        include_in_schema=False,
        responses={
            status.HTTP_400_BAD_REQUEST: {
                "description": "new_email matches the user's current email — no change needed.",
                "model": ErrorResponse,
            },
            status.HTTP_401_UNAUTHORIZED: _UNAUTHORIZED_RESPONSE,
            status.HTTP_409_CONFLICT: {
                "description": (
                    "Deployment is in dashboard-only / no-email mode and the "
                    "verify-new-inbox round-trip can't be completed (#305) — "
                    "the admin must rotate the email via the ``parbaked "
                    "users`` CLI or by editing the row directly. Per #654, "
                    "the duplicate-email branch returns 202 with the same "
                    "shape as a real send (anti-enumeration) — the unique "
                    "constraint at verify-click time enforces uniqueness."
                ),
                "model": ErrorResponse,
            },
        },
    )
    # Rate-limit complements the anti-enum 202-always shape (#654 option c).
    # A single authed attacker can probe arbitrary emails via this endpoint;
    # the 202-always closes the binary-signal side, this closes the volume side.
    @_limit(config.ratelimit_password_reset)
    def change_email(
        request: Request,
        response: Response,  # noqa: ARG001 — slowapi compatibility (rate limit hooks)
        body: ChangeEmailRequest,
        background_tasks: BackgroundTasks,
        user: User = Depends(session_only_user),
        session: Session = Depends(get_session),
    ) -> ChangeEmailResponse:
        # HTTPException is imported at module top (#425). The 409 / 400
        # branches below are mapped from the service-layer outcome enum.
        outcome, send_verify = request_email_change(
            user,
            body.new_email,
            session=session,
            config=config,
            email_transport=email,
            templates=templates,
            change_url_prefix=prefix,
            ip=client_ip(request, config),
        )
        if outcome is EmailChangeOutcome.email_disabled:
            # Pre-#305 this path returned ``status: verify_sent`` even
            # though no transport existed to send the verify-new-inbox
            # email through. See EmailChangeOutcome.email_disabled for
            # why there's no honest fallback.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Email change requires email mode; this deployment is "
                    "running dashboard-only. Ask your admin to rotate the "
                    "email via the ``parbaked users`` CLI or by editing the "
                    "row directly."
                ),
            )
        if outcome is EmailChangeOutcome.same_email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That's already your email.",
            )
        if outcome is EmailChangeOutcome.conflict:
            # Anti-enumeration (#654): authenticated users could otherwise
            # probe arbitrary addresses by checking 409 (taken) vs 202
            # (fresh). Authed enumeration is less urgent than the
            # unauthenticated signup channel (#179) but the watertight
            # directive is to close it anyway — same opaque response
            # shape as a real send. The unique-email DB constraint and
            # the conflict_race branch in ``complete_email_change``
            # remain the actual gate: a verify click for a token whose
            # ``new_email`` matches another user can't swap the row.
            # No send is attempted (we don't want to email the other
            # user about a stranger's change request), but the response
            # body matches the success shape so the two outcomes are
            # indistinguishable to the caller.
            return ChangeEmailResponse(new_email=body.new_email)
        # outcome is EmailChangeOutcome.sent — dispatch the verify email
        # inline so we can report honest delivery status (#573). Authed
        # endpoint, no enumeration risk to protect (unlike signup). The
        # ``safe_send`` inside the closure swallows the underlying error
        # (still logged) and returns False so the caller learns the
        # transport failed without learning *why*. ``background_tasks``
        # stays in the signature for parity with sibling handlers that
        # do queue work.
        _ = background_tasks  # noqa: F841 — see comment above
        delivered = True
        if send_verify is not None:
            delivered = bool(send_verify())
        return ChangeEmailResponse(new_email=body.new_email, email_delivered=delivered)

    # ----- verify email-change (#275) ------------------------------
    # #730: per-IP rate-limit on the email-change confirm click path —
    # see ``verify`` above for the rationale.
    @router.get("/me/email/verify/{token}", response_class=HTMLResponse)
    @_limit(config.ratelimit_reset_token)
    def verify_email_change(
        request: Request,
        token: str,
        session: Session = Depends(get_session),
    ) -> HTMLResponse:
        outcome, user = complete_email_change(
            token,
            session=session,
            config=config,
            email_transport=email,
            templates=templates,
            ip=client_ip(request, config),
        )
        if outcome is EmailChangeCompleteOutcome.invalid_token:
            return _err_page(
                "Link invalid or expired",
                "Request a new email-change verification and try again.",
                status_code=400,
            )
        if outcome is EmailChangeCompleteOutcome.user_not_found:
            return _err_page(
                "User no longer exists",
                "The account may have been deleted.",
                status_code=404,
            )
        # Service contract: changed / already_completed / conflict
        # always carry a non-None user. Guard with an explicit check
        # instead of an assert that ``python -O`` would strip (#261 item 3).
        if user is None:
            raise RuntimeError(
                f"complete_email_change returned {outcome!r} without a user — "
                "service contract violated"
            )
        if outcome is EmailChangeCompleteOutcome.already_completed:
            return _err_page(
                "Already done",
                f"Your email is already {user.email}.",
                status_code=400,
            )
        if outcome is EmailChangeCompleteOutcome.superseded:
            return _err_page(
                "Link superseded",
                "This email-change link has been superseded by a newer request.",
                status_code=400,
            )
        if outcome is EmailChangeCompleteOutcome.conflict:
            return _err_page(
                "Email no longer available",
                "Another account claimed that address before you confirmed. "
                "Request a different new email.",
                status_code=409,
            )
        close_realtime_owner(request.app, str(user.id))
        return _ok_page(
            "Email updated",
            f"Your account email is now {user.email}. Sign in again to "
            "continue — your previous session has been revoked.",
        )

    # ----- per-user API keys (#1028) ---------------------------------
    @router.post(
        "/me/api-keys",
        response_model=ApiKeyCreatedResponse,
        status_code=status.HTTP_201_CREATED,
        responses={
            status.HTTP_401_UNAUTHORIZED: _UNAUTHORIZED_RESPONSE,
            status.HTTP_403_FORBIDDEN: {
                "description": "Session authentication required (API keys cannot mint new keys).",
                "model": ErrorResponse,
            },
            status.HTTP_409_CONFLICT: {
                "description": "Active API key limit reached for this user.",
                "model": ErrorResponse,
            },
            status.HTTP_429_TOO_MANY_REQUESTS: _RATE_LIMIT_RESPONSE,
        },
    )
    @_limit(config.ratelimit_login)
    def create_my_api_key(
        request: Request,
        response: Response,
        body: CreateApiKeyRequest,
        user: User = Depends(session_only_user),
        session: Session = Depends(get_session),
    ) -> ApiKeyCreatedResponse:
        try:
            api_key, raw_key = create_api_key(
                session,
                user,
                name=body.name,
                scopes=body.scopes,
                expires_in_days=body.expires_in_days,
                config=config,
                ip=client_ip(request, config),
                via="http",
            )
        except ApiKeyLimitExceededError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        response.headers["Cache-Control"] = "no-store"
        return ApiKeyCreatedResponse(**api_key_view_dict(api_key, raw_key=raw_key))

    @router.get(
        "/me/api-keys",
        response_model=ApiKeyListResponse,
        responses={
            status.HTTP_401_UNAUTHORIZED: _UNAUTHORIZED_RESPONSE,
            status.HTTP_403_FORBIDDEN: {
                "description": "Session authentication required.",
                "model": ErrorResponse,
            },
        },
    )
    def list_my_api_keys(
        response: Response,
        include_revoked: bool = False,
        user: User = Depends(session_only_user),
        session: Session = Depends(get_session),
    ) -> ApiKeyListResponse:
        rows = list_api_keys(session, user.id, include_revoked=include_revoked)
        response.headers["Cache-Control"] = "no-store"
        return ApiKeyListResponse(keys=[ApiKeyPublic(**api_key_view_dict(row)) for row in rows])

    @router.delete(
        "/me/api-keys/{key_id}",
        response_model=ApiKeyRevokeResponse,
        responses={
            status.HTTP_401_UNAUTHORIZED: _UNAUTHORIZED_RESPONSE,
            status.HTTP_403_FORBIDDEN: {
                "description": "Session authentication required.",
                "model": ErrorResponse,
            },
            status.HTTP_404_NOT_FOUND: {
                "description": "API key not found.",
                "model": ErrorResponse,
            },
        },
    )
    def revoke_my_api_key(
        request: Request,
        response: Response,
        key_id: UUID,
        user: User = Depends(session_only_user),
        session: Session = Depends(get_session),
    ) -> ApiKeyRevokeResponse:
        try:
            api_key, changed = revoke_api_key(
                session,
                key_id=key_id,
                user_id=user.id,
                config=config,
                ip=client_ip(request, config),
                via="http",
            )
        except ApiKeyNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        response.headers["Cache-Control"] = "no-store"
        view = api_key_view_dict(api_key)
        return ApiKeyRevokeResponse(
            id=view["id"],
            revoked=True,
            already_revoked=not changed,
            revoked_at=view["revoked_at"],
        )

    return router
