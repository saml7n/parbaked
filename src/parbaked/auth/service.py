"""Auth orchestration service (#35, #227, #425).

The HTTP routes in :mod:`parbaked.auth.router` are thin translators: they
parse the request body, call into here, then format the response. The
business logic — duplicate-email checks, password hashing, token mint,
audit event shape, hook firing — lives in this module so that CLI / MCP /
direct tests can reuse it without spinning up an HTTP client.

Functions in here return ``*Outcome`` enums (see :class:`VerifyOutcome`,
:class:`ResetOutcome`, :class:`AuthenticateOutcome`, …) rather than
raising :class:`fastapi.HTTPException` (#425). The HTTP layer translates
outcomes to status codes at the boundary; CLI and MCP surfaces consume
the outcomes directly without a ``try/except HTTPException`` dance. This
keeps the service framework-agnostic — non-HTTP callers (future
admin-API per #359, MCP tools, ``parbaked`` CLI commands) don't have to
import FastAPI to consume orchestration results.
"""

from __future__ import annotations

import enum
import functools
import hmac
import logging
import smtplib
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import bcrypt
import jwt
from sqlalchemy import DateTime, String, case, cast, literal, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from parbaked._time import as_utc
from parbaked.auth.jwt import create_jwt
from parbaked.auth.models import InviteLink, User, UserStatus
from parbaked.auth.passwords import (
    PWNED_PASSWORD_ERROR_MESSAGE,
    hash_password,
    is_pwned_password,
    verify_password,
)
from parbaked.auth.tokens import (
    InvalidEmailChangeToken,
    InvalidInviteToken,
    InvalidMagicLinkToken,
    InvalidPasswordResetToken,
    InvalidVerifyToken,
    _fresh_approval_decision_nonce,
    _fresh_email_change_nonce,
    _fresh_magic_link_nonce,
    _is_valid_email_shape,
    create_approval_token,
    create_email_change_token,
    create_magic_link_token,
    create_verify_token,
    verify_email_change_token,
    verify_invite_token,
    verify_magic_link_token,
    verify_password_reset_token,
    verify_verify_token,
)
from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailMessage, EmailTransport
from parbaked.email.templates import Templates
from parbaked.hooks import Hooks
from parbaked.logging import log_event

logger = logging.getLogger("parbaked.auth")


# bcrypt silently truncates input past 72 bytes — a user typing a 100-char
# passphrase would only have the first 72 bytes hashed, so the remaining
# entropy is wasted and any prefix-match passphrase logs in. We reject up
# front rather than pre-hashing with SHA-256, because the upper bound is
# unambiguous and avoids quietly changing the hashing pipeline (#167).
_BCRYPT_MAX_BYTES = 72


# Pre-computed bcrypt hash used to equalise login response time when an email
# isn't registered. Without this, the "unknown user" branch returns in <1ms
# while the "known user, wrong password" branch spends ~100ms in bcrypt — an
# attacker can probe /auth/login to enumerate which emails have accounts (#133).
#
# Lazy-initialised via ``functools.cache`` so the ~100ms bcrypt cost is paid
# at most once per process AND only on the first call site that needs it
# (the first /auth/login against an unknown email). Eager module-level
# computation taxed every CLI invocation — ``parbaked --help`` imports
# :mod:`parbaked.cli.users` which imports this module, so the dummy hash
# fired even when no auth flow ran (#261).
@functools.cache
def _dummy_password_hash() -> str:
    return bcrypt.hashpw(b"x", bcrypt.gensalt()).decode()


def _password_generation(user: User) -> int:
    return int(as_utc(user.password_changed_at).timestamp())


def revoke_user_sessions(user: User) -> None:
    now = datetime.now(UTC)
    user.revoked_at = now
    user.password_changed_at = max(now, datetime.fromtimestamp(_password_generation(user) + 1, UTC))


def _password_too_long_for_bcrypt(password: str) -> bool:
    """Return True if ``password`` would be truncated by bcrypt.

    The limit is on the UTF-8 byte length, not the character count — a
    72-character passphrase made of 4-byte emoji would still bust the
    cap. Mirror bcrypt's own check so the user gets a real error instead
    of a silently-shortened hash (#167).

    Pre-#425 this helper raised :class:`fastapi.HTTPException` directly;
    callers now check the boolean and return their own outcome enum so
    the service stays framework-agnostic.
    """
    return len(password.encode("utf-8")) > _BCRYPT_MAX_BYTES


def user_from_unverified_token(token: str, session: Session) -> User | None:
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


def safe_send(email: EmailTransport, message: EmailMessage) -> bool:
    """Send an email best-effort. Failures are logged but never propagate
    so DB state changes and hook firings downstream of the send still happen.

    Returns ``True`` if the transport accepted the message, ``False`` if it
    raised. Callers that need to surface delivery status to a user-facing
    response (signup #88 — "Check your inbox" lies if Resend was 403'd by
    sandbox / rate limit / bad key) can branch on the boolean. Existing
    callers that ignore it stay correct since the success/no-op path is
    unchanged.

    Unified replacement for the prior ``_safe_send`` (auth router) and inline
    ``contextlib.suppress(Exception)`` (admin) — #36.
    """
    try:
        email.send(message)
    except Exception as exc:  # noqa: BLE001 — best-effort by design
        # Terse one-line warning rather than ``logger.exception`` (#927).
        # The transport failure is expected/recoverable (Resend 401, rate
        # limit, sandbox restriction, network blip) and the caller's
        # response/CLI envelope is built to handle ``safe_send`` returning
        # False. A 35-line traceback on the operator's stderr for every
        # ``parbaked users approve --json`` against a deployment whose
        # Resend key has rotated is noise, and worse: it pollutes the
        # ``--json`` happy-path stderr that agent tooling watches for
        # genuine errors. Keep the message + repr(exc) so the operator
        # can still tell at a glance which transport failure occurred.
        # SMTP errors can echo server responses, including message content.
        logger.warning(
            "Email send failed: %s",
            type(exc).__name__ if isinstance(exc, smtplib.SMTPException) else exc,
        )
        return False
    return True


def _resend_verify_for_pending(
    user: User,
    *,
    config: ParbakedConfig,
    email_transport: EmailTransport,
    templates: Templates,
    verify_url_prefix: str,
) -> Callable[[], None] | None:
    """Build a verify-email send callable for a duplicate-signup against an
    existing pending+unverified user (#314).

    Returns the same kind of zero-arg callable :func:`signup_user` returns
    on a fresh signup (caller threads it through ``BackgroundTasks.add_task``
    so timing matches the fresh path) — or ``None`` when no resend should
    fire. The gate is intentionally tight:

    - ``config.email_enabled`` must be True. Dashboard-only deployments
      (#74) have no transport to send through and no enumeration risk
      worth the cost (single-operator PoCs); the issue explicitly carves
      this out as out-of-scope.
    - ``user.status`` must be :attr:`UserStatus.pending`. Re-sending a
      verify link to an ``active`` user would email a useless link they
      already clicked. ``rejected`` users were declined by the admin —
      the user should contact the admin, not get another verify mail.
    - ``user.email_verified_at`` must be ``None``. A ``pending``-but-
      ``verified`` user clicked their original verify link and is waiting
      on admin approval; their email already got through, and re-sending
      a stale verify link would only confuse them.

    The mint reuses ``create_verify_token`` so the link carries the same
    JWT shape as a fresh signup's. The token's TTL restarts from now,
    which is the whole point of the resend: a user who let the original
    link expire gets a working one by retrying signup.
    """
    if not config.email_enabled:
        return None
    if user.status != UserStatus.pending:
        return None
    if user.email_verified_at is not None:
        return None

    verify_token = create_verify_token(user.id, config)
    verify_url = f"{config.app_url.rstrip('/')}{verify_url_prefix}/verify/{verify_token}"
    verify_message = templates.user_verify_email(user, verify_url, config)

    def send_verify_email() -> None:
        safe_send(email_transport, verify_message)

    return send_verify_email


class SignupOutcome(enum.StrEnum):
    """Result of :func:`signup_user` — did the signup succeed or get refused?

    pydantic catches malformed emails and short passwords at the HTTP
    boundary, so this enum only carries the post-validation branches.
    The only refusal branch is ``password_too_long`` — bcrypt silently
    truncates input past 72 bytes (#167) so we reject before hashing.
    Duplicate-email signups still report ``success`` because the
    anti-enumeration contract (#179) demands an identical response shape
    for fresh and duplicate signups; the duplicate-detection logic is
    inside the function and reflected in the returned payload
    (``reported_user_id`` / ``send_verify_email``).
    """

    success = "success"
    """Signup recorded (fresh OR duplicate — see #179). Caller should
    return the populated payload tuple."""

    password_too_long = "password_too_long"
    """Submitted password exceeds the 72-byte bcrypt cap (#167). Caller
    should return 422 at the HTTP layer."""


def signup_user(
    email: str,
    name: str,
    password: str,
    *,
    session: Session,
    config: ParbakedConfig,
    email_transport: EmailTransport,
    templates: Templates,
    hooks: Hooks,
    verify_url_prefix: str,
    ip: str | None = None,
) -> tuple[
    SignupOutcome,
    User | None,
    UserStatus | None,
    bool,
    Callable[[], None] | None,
    str | None,
]:
    """Create a pending user.

    Returns ``(outcome, user, reported_status, email_sent,
    send_verify_email, reported_user_id)``.

    On :attr:`SignupOutcome.success` (both fresh and duplicate-signup
    branches), every payload slot after ``outcome`` is populated. On
    :attr:`SignupOutcome.password_too_long`, every slot after ``outcome``
    is ``None``/``False`` (no user was created).

    ``reported_status`` is what the API/CLI should claim back to the
    caller. For a fresh signup it equals ``user.status`` (always
    ``pending`` initially); for a duplicate signup it is hardcoded to
    ``pending`` regardless of the existing user's real status, so the
    response shape can't be used to distinguish active / rejected /
    unknown accounts (#179).

    ``reported_user_id`` is the user id string the API/CLI should
    echo back in the response. For a fresh signup it is
    ``str(user.id)`` (the real row id, which the caller may need to
    correlate with the verify-email click). For a duplicate signup
    (pre-check or race-loser branch) it is a fresh ``uuid4()`` not
    bound to any row — defense-in-depth on top of the
    ``reported_status`` / ``email_sent`` constants, so the response
    cannot leak the existing user's persistent id to an attacker
    probing ``/auth/signup`` with known addresses (#636,
    complements #179).

    ``email_sent`` reflects whether the deployment is in email mode
    (``config.email_enabled``), NOT whether the transport actually
    succeeded — that decoupling is what keeps the response from leaking
    "this address is registered" through a broken transport (#179).

    ``send_verify_email`` is a zero-arg callable the caller is expected
    to dispatch — ``None`` when no email needs sending (dashboard-only
    mode, OR a duplicate signup against an already-verified / active /
    rejected account). For duplicate signups against an account that's
    still ``pending`` and unverified, the callable re-mints + re-sends
    the verify link (#314) — fixing the "forgot I signed up, retry, see
    'Check your inbox' with nothing arriving" UX wart the #179
    no-enumeration defence created. HTTP routes wrap the callable in
    ``background_tasks.add_task(send_verify_email)`` so the response
    returns before the ~200-500ms Resend HTTP call completes — without
    backgrounding, the fresh-signup branch would be ~300ms while the
    duplicate branch is ~100ms, a timing oracle that defeats the
    bcrypt-equalised closure (#179). The resend rides the SAME queue
    for the same reason — a duplicate-resend taking 300ms while the
    no-resend duplicate (active/rejected user) returned in 100ms would
    re-introduce the side channel. CLI / MCP callers — which don't have
    an attacker probing response times — can invoke it synchronously.
    Returning the dispatch as a callable keeps ``BackgroundTasks`` (a
    FastAPI type) out of the service layer so non-HTTP surfaces don't
    have to fabricate one (#261 item 2).

    Returns :attr:`SignupOutcome.password_too_long` if the password would
    be truncated by bcrypt (#167); the caller maps that to 422 at the
    HTTP layer. Duplicate-email signups return the existing user with the
    same response shape as a fresh signup so the API doesn't enumerate
    accounts (#179, #189).

    ``verify_url_prefix`` is the absolute path the verify magic link
    should be built under (typically ``"/auth"`` matching the router
    prefix). The route handler supplies it; the CLI / MCP can pass
    whatever maps to their deployment.
    """
    # bcrypt truncates past 72 bytes — reject before hashing so a
    # long passphrase doesn't silently drop entropy (#167).
    if _password_too_long_for_bcrypt(password):
        return (
            SignupOutcome.password_too_long,
            None,
            None,
            False,
            None,
            None,
        )

    # Normalise email at signup so case variants of the same address
    # ("Foo@x.com" and "foo@x.com") can't both create accounts (#164).
    # All lookup sites (login, forgot-password, etc.) also lower-case
    # their query, so a user signing up as "FOO@x.com" can log in with
    # "foo@x.com".
    email_normalised = email.lower()

    # Duplicate-email branch: return the SAME response shape as a fresh
    # signup so an attacker probing /auth/signup with arbitrary addresses
    # can't tell which ones already have accounts (#179). We don't touch
    # the existing row, BUT in email mode we re-mint + re-send the verify
    # link to the legitimate owner when they're still ``pending`` and
    # haven't verified yet (#314) — that's the "I forgot I signed up,
    # retry, see 'Check your inbox' with no email arriving" UX wart the
    # no-enumeration defence created. The resend never fires for
    # already-verified / active / rejected accounts: those users either
    # don't need a verify link (active, rejected) or already received one
    # they clicked through (status==pending AND email_verified_at set
    # means "awaiting admin approval", not "never got the email"). The
    # response shape stays identical regardless — see ``send_verify_email``
    # plumbing below for how the resend rides the same BackgroundTasks
    # queue as the fresh-signup send so timing stays equalised.
    existing = session.exec(select(User).where(User.email == email_normalised)).first()
    if existing is not None:
        # Burn a bcrypt hash so the duplicate-email response time matches
        # the fresh-signup path (which hashes below). Without this,
        # the duplicate branch returns in <1ms while the fresh path takes
        # ~100ms in bcrypt — an attacker measuring response time can still
        # enumerate registered emails despite the identical response shape
        # (#179, mirrors the login _DUMMY_PASSWORD_HASH burn at #133).
        hash_password(password)
        send_verify_email = _resend_verify_for_pending(
            existing,
            config=config,
            email_transport=email_transport,
            templates=templates,
            verify_url_prefix=verify_url_prefix,
        )
        log_event(
            "signup.duplicate_suppressed",
            redact_pii=config.log_redact_pii,
            user_id=str(existing.id),
            email=existing.email,
            ip=ip,
            extra={
                "reason": (
                    "pre_check_pending_resend" if send_verify_email is not None else "pre_check"
                ),
            },
        )
        # ``email_sent`` mirrors what a fresh signup would have returned:
        # True iff email mode is enabled. Hardcoding True here would leak
        # no-email-mode accounts via the response (fresh signups in
        # no-email mode return email_sent=False — see #74). Same goes for
        # the status: report ``pending`` regardless of the actual stored
        # status so the response shape can't distinguish active/rejected
        # accounts from unknown ones.
        #
        # ``reported_user_id`` is a fresh ``uuid4()`` rather than
        # ``str(existing.id)`` (#636). The existing user's persistent
        # id has no business showing up in a response to a stranger
        # who happened to try signing up with their email — leaking it
        # would hand an attacker a stable identifier they can later
        # correlate with audit-log scrapes / admin URLs / public
        # screenshots. Belt-and-braces on top of the constant
        # ``status`` + ``email_sent`` values above — even a future
        # change that loosens those constants can't accidentally
        # re-expose the row id through this path.
        return (
            SignupOutcome.success,
            existing,
            UserStatus.pending,
            config.email_enabled,
            send_verify_email,
            str(uuid4()),
        )

    user = User(
        email=email_normalised,
        name=name,
        password_hash=hash_password(password),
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
        winner = session.exec(select(User).where(User.email == email_normalised)).first()
        if winner is not None:
            # No bcrypt burn needed here — hash_password already ran
            # before the failing commit, so this path's timing
            # naturally matches the fresh-signup path's bcrypt cost.
            # Re-send the verify link if the winner is still pending +
            # unverified — same #314 logic as the pre-check branch above.
            send_verify_email = _resend_verify_for_pending(
                winner,
                config=config,
                email_transport=email_transport,
                templates=templates,
                verify_url_prefix=verify_url_prefix,
            )
            log_event(
                "signup.duplicate_suppressed",
                redact_pii=config.log_redact_pii,
                user_id=str(winner.id),
                email=winner.email,
                ip=ip,
                extra={
                    "reason": ("race_pending_resend" if send_verify_email is not None else "race"),
                },
            )
            # Same id-randomisation as the pre-check duplicate branch
            # above (#636) — the race-loser path is just the
            # concurrent-write shape of the same "duplicate signup"
            # case, so it has to apply the same defense-in-depth
            # against leaking the persistent row id.
            return (
                SignupOutcome.success,
                winner,
                UserStatus.pending,
                config.email_enabled,
                send_verify_email,
                str(uuid4()),
            )
        raise
    session.refresh(user)

    # Email the user a verification magic link. The admin doesn't get
    # notified until the user actually clicks through — that's how we
    # filter out junk signups before they reach the admin queue. In
    # no-email mode we already marked the user verified above and
    # skip this send entirely.
    #
    # We construct the message + send callable here (so the caller never
    # sees ``email_transport`` / ``templates``) but DO NOT dispatch — the
    # caller decides whether to background it (HTTP) or run it inline
    # (CLI / MCP). HTTP keeps the timing-equalisation invariant by
    # threading the callable through ``BackgroundTasks.add_task`` so the
    # response returns before the ~200-500ms Resend HTTP call completes
    # — otherwise the fresh path would take ~300ms (bcrypt + HTTP) while
    # the duplicate path takes ~100ms (bcrypt only), an attacker-
    # measurable difference that defeats the bcrypt-equalised timing
    # closure (#179, Devin). Returning the callable instead of taking a
    # ``BackgroundTasks`` parameter keeps the service framework-agnostic
    # (#261 item 2). Transport failures inside ``safe_send`` land in the
    # warning log; the audit event below records dispatch intent only.
    send_verify_email: Callable[[], None] | None = None
    if config.email_enabled:
        verify_token = create_verify_token(user.id, config)
        verify_url = f"{config.app_url.rstrip('/')}{verify_url_prefix}/verify/{verify_token}"
        verify_message = templates.user_verify_email(user, verify_url, config)

        def send_verify_email() -> None:
            safe_send(email_transport, verify_message)

    log_event(
        "signup",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        email=user.email,
        ip=ip,
        extra={
            "email_dispatched": config.email_enabled,
            "email_enabled": config.email_enabled,
        },
    )
    hooks.fire("signup", user)
    # ``email_sent`` reflects email-mode, not the transport's actual
    # success — otherwise a broken Resend key would let an attacker
    # enumerate accounts by probing one fresh address first (fresh →
    # False, duplicate → True). The real outcome is in the audit event
    # above + the warning log.
    # Fresh signup: report the real row id so the caller can
    # correlate the verify-email click with this user. The
    # randomisation in #636 applies only to the duplicate branches
    # above — a legitimate first-signup needs the actual id back so
    # the consumer can persist it / show it in a confirmation UI.
    return (
        SignupOutcome.success,
        user,
        user.status,
        config.email_enabled,
        send_verify_email,
        str(user.id),
    )


_INVITE_INVALID = "This invite is invalid, expired or no longer available."


def load_signup_invite(session: Session, config: ParbakedConfig, token: str) -> InviteLink:
    jti, email = verify_invite_token(token, config)
    invite = session.get(InviteLink, jti)
    if (
        invite is None
        or invite.used_at is not None
        or invite.expires_at.replace(tzinfo=UTC) <= datetime.now(UTC)
        or invite.email != email
    ):
        raise InvalidInviteToken(_INVITE_INVALID)
    return invite


def redeem_invite_signup(
    session: Session,
    config: ParbakedConfig,
    *,
    token: str,
    email: str,
    name: str,
    password: str,
    hooks: Hooks | None = None,
) -> tuple[User, str]:
    invite = load_signup_invite(session, config, token)
    jti, bound_email = invite.jti, invite.email
    email = email.lower()
    now = datetime.now(UTC)
    if bound_email is not None and bound_email != email:
        raise InvalidInviteToken(_INVITE_INVALID)
    if not _is_valid_email_shape(email) or not 8 <= len(password) <= 128:
        raise ValueError("Enter a valid email and a password of at least 8 characters.")
    if _password_too_long_for_bcrypt(password):
        raise ValueError("Password must be at most 72 bytes.")
    if is_pwned_password(password):
        raise ValueError(PWNED_PASSWORD_ERROR_MESSAGE)
    if session.exec(select(User.id).where(User.email == email)).first() is not None:
        raise InvalidInviteToken(_INVITE_INVALID)

    user = User(
        email=email,
        name=name,
        password_hash=hash_password(password),
        status=UserStatus.active,
        created_at=now,
        password_changed_at=now,
        approved_at=now,
        email_verified_at=now,
    )
    access_token = create_jwt(user.id, config, pwd_iat=_password_generation(user))
    claimed = session.exec(
        update(InviteLink)
        .where(
            InviteLink.jti == jti,
            InviteLink.email == bound_email,
            InviteLink.used_at.is_(None),
            InviteLink.expires_at > datetime.now(UTC),
        )
        .values(used_at=now, used_by_user_id=user.id)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        session.rollback()
        raise InvalidInviteToken(_INVITE_INVALID)
    session.add(user)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if session.exec(select(User.id).where(User.email == email)).first() is not None:
            raise InvalidInviteToken(_INVITE_INVALID) from exc
        raise

    if hooks is not None:
        hooks.fire("signup", user)
        hooks.fire("approve", user)
    log_event(
        "signup",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        email=user.email,
        extra={"via": "invite"},
    )
    log_event(
        "approve",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        email=user.email,
        extra={"via": "invite"},
    )
    return user, access_token


def request_magic_link(
    session: Session,
    config: ParbakedConfig,
    email_backend: EmailTransport,
    *,
    email: str,
    dispatch: Callable[[Callable[[], None]], None] | None = None,
    templates: Templates | None = None,
    prefix: str = "/auth",
) -> None:
    if not config.magic_link_login_enabled:
        return
    email = email.strip().lower()
    user = session.exec(
        select(User).where(User.email == email, User.status == UserStatus.active)
    ).first()
    if user is None:
        return

    nonce = _fresh_magic_link_nonce()
    issued = session.exec(
        update(User)
        .where(User.id == user.id, User.email == email, User.status == UserStatus.active)
        .values(magic_link_nonce=nonce)
    )
    if issued.rowcount != 1:
        session.rollback()
        return
    token = create_magic_link_token(user.id, nonce, config)
    url = f"{config.app_url.rstrip('/')}{prefix}/magic-link/{token}"
    message = (templates or Templates()).magic_link(user, url, config)
    session.commit()

    def send() -> None:
        safe_send(email_backend, message)

    if dispatch is None:
        send()
    else:
        dispatch(send)


def validate_magic_link(session: Session, config: ParbakedConfig, *, token: str) -> User:
    message = "Invalid or expired sign-in link."
    if not config.magic_link_login_enabled:
        raise InvalidMagicLinkToken(message)
    user_id, nonce = verify_magic_link_token(token, config)
    user = session.get(User, user_id)
    if (
        user is None
        or user.status != UserStatus.active
        or not user.magic_link_nonce
        or not hmac.compare_digest(user.magic_link_nonce, nonce)
    ):
        raise InvalidMagicLinkToken(message)
    return user


def verify_magic_link(
    session: Session, config: ParbakedConfig, *, token: str, ip: str | None = None
) -> str:
    user = validate_magic_link(session, config, token=token)
    user_id, nonce = user.id, user.magic_link_nonce
    consumed = session.exec(
        update(User)
        .where(User.id == user_id, User.status == UserStatus.active, User.magic_link_nonce == nonce)
        .values(magic_link_nonce=_fresh_magic_link_nonce())
    )
    if consumed.rowcount != 1:
        session.rollback()
        raise InvalidMagicLinkToken("Invalid or expired sign-in link.")
    access_token = create_jwt(user_id, config, pwd_iat=_password_generation(user))
    session.commit()
    log_event(
        "login.success",
        redact_pii=config.log_redact_pii,
        user_id=str(user_id),
        email=user.email,
        ip=ip,
    )
    return access_token


class VerifyOutcome(enum.StrEnum):
    """Result of :func:`verify_email` — what page/response the caller should render.

    The orchestration lives in the service; HTML rendering / JSON
    formatting is the caller's job. Each variant maps 1:1 to the
    branches the old route handler emitted directly.
    """

    invalid_token = "invalid_token"
    user_not_found = "user_not_found"
    already_verified = "already_verified"
    verified = "verified"


def verify_email(
    token: str,
    *,
    session: Session,
    config: ParbakedConfig,
    email_transport: EmailTransport,
    templates: Templates,
    hooks: Hooks,
    approval_url_prefix: str,
    ip: str | None = None,
) -> tuple[VerifyOutcome, User | None]:
    """Verify a signup-token. Returns ``(outcome, user)``.

    ``user`` is the User row on the ``already_verified`` and
    ``verified`` outcomes (so callers can name them in the response
    page), and ``None`` on the failure outcomes.

    On a fresh verification, the user's ``email_verified_at`` is set
    and the admin is notified out-of-band via the approval-request
    email (#130). Tokens that don't decode, don't match a live user,
    or were already burned each have a distinct outcome so the caller
    can render the right message — but no flow leaks "this email is
    registered" because callers funnel both invalid_token and
    user_not_found into the same generic error UX.
    """
    try:
        user_id = verify_verify_token(token, config)
    except InvalidVerifyToken as exc:
        logger.info("verify rejected: %s", exc)
        log_event(
            "verify.fail",
            redact_pii=config.log_redact_pii,
            ip=ip,
            success=False,
            extra={"reason": "invalid_token", "detail": str(exc)},
        )
        return VerifyOutcome.invalid_token, None

    user = session.get(User, user_id)
    if user is None:
        return VerifyOutcome.user_not_found, None
    if user.email_verified_at is not None:
        return VerifyOutcome.already_verified, user

    user.email_verified_at = datetime.now(UTC)
    # Mint ONE per-user approval-decision nonce and bake it into BOTH the
    # approve and reject tokens for this email (#629). The shared nonce
    # is the key insight — the first successful click rotates the row in
    # ``approve_user`` / ``reject_user`` and burns its peer, so clicking
    # Reject after Approve (or Approve after Reject) from the SAME email
    # returns 400 "superseded" instead of silently flipping the decision.
    # Persist BEFORE the mint + send so a concurrent click sees the
    # column populated.
    if config.admin_email:
        user.approval_decision_nonce = _fresh_approval_decision_nonce()
    session.add(user)
    session.commit()
    session.refresh(user)

    # Now that we've proven the email is real, notify the admin.
    if config.admin_email:
        nonce = user.approval_decision_nonce
        approve = create_approval_token(user.id, "approve", nonce, config)
        reject = create_approval_token(user.id, "reject", nonce, config)
        approve_url = f"{config.app_url.rstrip('/')}{approval_url_prefix}/approve/{approve}"
        reject_url = f"{config.app_url.rstrip('/')}{approval_url_prefix}/reject/{reject}"
        safe_send(
            email_transport,
            templates.admin_approval_request(user, approve_url, reject_url, config),
        )

    log_event(
        "verify",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        email=user.email,
        ip=ip,
    )
    hooks.fire("verify", user)
    return VerifyOutcome.verified, user


class AuthenticateOutcome(enum.StrEnum):
    """Result of :func:`authenticate_user` — which login branch ran.

    The HTTP layer translates each outcome to a 401/403 with the right
    detail string; CLI / MCP / future admin-API surfaces consume the
    enum directly without a ``try/except HTTPException`` (#425).
    """

    success = "success"
    """Credentials verified, account is active + verified. Caller gets
    a freshly-minted JWT in the third tuple slot."""

    invalid_credentials = "invalid_credentials"
    """Unknown email OR wrong password. Both branches burn a bcrypt
    hash so the response times match — exposing the precise reason
    would leak which addresses are registered (#133). HTTP layer
    returns 401."""

    not_verified = "not_verified"
    """Correct credentials, but ``email_verified_at`` is still ``None``.
    The user hasn't clicked their verify magic link yet — the recovery
    path is user-actionable so the HTTP layer surfaces an explicit
    message. 403 at the HTTP boundary."""

    not_active = "not_active"
    """Correct credentials + email verified, but the user's ``status``
    is pending or rejected. The two states deliberately collapse
    into one outcome (#136 option 3) — exposing the precise admin
    decision offers no recovery and leaks moderation state. 403 at
    the HTTP boundary with the generic ``Account not active`` copy."""


def authenticate_user(
    email: str,
    password: str,
    *,
    session: Session,
    config: ParbakedConfig,
    email_transport: EmailTransport | None = None,
    templates: Templates | None = None,
    dispatch: Callable[[Callable[[], None]], None] | None = None,
    ip: str | None = None,
) -> tuple[AuthenticateOutcome, User | None, str | None]:
    """Authenticate an email + password.

    Returns ``(outcome, user, jwt_token)``.

    On :attr:`AuthenticateOutcome.success` both ``user`` and ``jwt_token``
    are populated. On every refusal outcome ``jwt_token`` is ``None``;
    ``user`` is ``None`` for :attr:`AuthenticateOutcome.invalid_credentials`
    (since the row may not exist) and populated for the post-credential
    branches (``not_verified``, ``not_active``).

    Pre-#425 this function raised :class:`fastapi.HTTPException` (401
    for invalid_credentials, 403 for not_verified / not_active). The
    outcome enum carries the same information without forcing CLI /
    MCP callers to catch FastAPI exceptions; the HTTP layer in
    :func:`parbaked.auth.router.login` translates outcomes back to the
    same status codes + detail strings.
    """
    # Lookup is case-insensitive — emails are stored lower-cased at
    # signup (#164) so "Foo@X.com" and "foo@x.com" resolve to the same
    # account.
    lock_text = cast(User.locked_until, String)
    account = session.exec(
        select(User, lock_text.label("stored_lock")).where(User.email == email.lower())
    ).first()
    user, stored_lock = account if account is not None else (None, None)
    # Same response for "no user" and "wrong password" to avoid
    # enumeration. When the email is unknown we still run bcrypt against
    # a fixed dummy hash so the response time matches the wrong-password
    # path — otherwise a timing side channel reveals which emails are
    # registered (#133).
    now = datetime.now(UTC)
    password_ok = verify_password(
        password, user.password_hash if user is not None else _dummy_password_hash()
    )
    locked = user is not None and user.locked_until is not None and as_utc(user.locked_until) > now

    def invalid_credentials() -> tuple[AuthenticateOutcome, None, None]:
        log_event(
            "login.fail",
            redact_pii=config.log_redact_pii,
            email=email,
            ip=ip,
            success=False,
            extra={"reason": "invalid_credentials"},
        )
        return AuthenticateOutcome.invalid_credentials, None, None

    if user is None or locked:
        return invalid_credentials()

    eligible = (
        update(User)
        .where(
            User.id == user.id,
            User.password_hash == user.password_hash,
            # Expiry is checked above; here only check that the stored lock did not change.
            lock_text.is_not_distinct_from(stored_lock),
        )
        .execution_options(synchronize_session=False)
    )
    if not password_ok:
        attempts = User.failed_login_attempts + 1
        threshold = config.login_failure_threshold
        locked_until = None
        if threshold > 0:
            deadline = now + timedelta(minutes=config.login_lockout_duration_minutes)
            locked_until = case((attempts >= threshold, literal(deadline, type_=DateTime())))
        failed = session.exec(
            eligible.values(failed_login_attempts=attempts, locked_until=locked_until)
        )
        locked_now = (
            threshold > 0
            and failed.rowcount == 1
            and session.exec(select(User.failed_login_attempts).where(User.id == user.id)).one()
            >= threshold
        )
        session.commit()
        if (
            locked_now
            and user.email_verified_at is not None
            and config.email_enabled
            and email_transport is not None
        ):
            message = (templates or Templates()).account_locked(user, config)

            def send_notice() -> None:
                safe_send(email_transport, message)

            if dispatch is None:
                send_notice()
            else:
                dispatch(send_notice)
        return invalid_credentials()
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
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "unverified"},
        )
        return AuthenticateOutcome.not_verified, user, None
    if user.status == UserStatus.pending:
        log_event(
            "login.fail",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "pending_approval"},
        )
        return AuthenticateOutcome.not_active, user, None
    if user.status == UserStatus.rejected:
        log_event(
            "login.fail",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "rejected"},
        )
        return AuthenticateOutcome.not_active, user, None

    generation = _password_generation(user)
    cleared = session.exec(
        eligible.where(User.status == UserStatus.active).values(
            failed_login_attempts=0, locked_until=None
        )
    )
    if cleared.rowcount != 1:
        session.rollback()
        return invalid_credentials()
    token = create_jwt(user.id, config, pwd_iat=generation)
    session.commit()
    session.refresh(user)
    log_event(
        "login.success",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        email=user.email,
        ip=ip,
    )
    return AuthenticateOutcome.success, user, token


class ResetOutcome(enum.StrEnum):
    """Result of :func:`complete_password_reset` — what the caller should render.

    Mirrors the branches the old route emitted directly: a bad
    token / unknown user goes to the generic "Link invalid or expired"
    error page; a password-mismatch or oversize-password re-renders the
    form with an inline error; the happy path updates the hash, kicks
    every JWT (#37), and returns ``success``.
    """

    invalid_token = "invalid_token"
    password_mismatch = "password_mismatch"
    password_too_long = "password_too_long"
    pwned_password = "pwned_password"
    """Submitted password appears in the bundled top-10K breached
    passwords list (#824). Caller re-renders the reset form with the
    canonical anti-enumeration error message; no DB write happens."""
    success = "success"


def complete_password_reset(
    token: str,
    password: str,
    confirm: str,
    *,
    session: Session,
    config: ParbakedConfig,
    ip: str | None = None,
) -> tuple[ResetOutcome, User | None]:
    """Verify a password-reset token and rotate the user's password.

    Returns ``(outcome, user)``. ``user`` is the resolved row on every
    outcome where one was identified (mismatch / too_long / success) so
    the caller can re-render the reset form with the user's email
    pre-filled. On ``invalid_token`` ``user`` may still be ``None`` if
    the token didn't even decode to a known sub.

    Forgot-password is the canonical "I think my account is
    compromised" signal — on success we rotate the hash AND set
    ``revoked_at`` to now() so every outstanding JWT is invalidated
    server-side (#37).
    """
    user = user_from_unverified_token(token, session)
    if user is None:
        log_event(
            "password_reset.fail",
            redact_pii=config.log_redact_pii,
            ip=ip,
            success=False,
            extra={"reason": "unknown_user"},
        )
        return ResetOutcome.invalid_token, None

    user_id, expected_hash = user.id, user.password_hash
    expected_email, expected_change = user.email, user.email_changed_at
    try:
        verify_password_reset_token(
            token, expected_hash, config, email=expected_email, email_changed_at=expected_change
        )
    except InvalidPasswordResetToken as exc:
        log_event(
            "password_reset.fail",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "invalid_token", "detail": str(exc)},
        )
        return ResetOutcome.invalid_token, user

    if password != confirm:
        return ResetOutcome.password_mismatch, user

    # bcrypt truncates past 72 bytes — reject in the password-change path
    # too, otherwise a user resetting from a 100-char password would have
    # their tail silently dropped (#167).
    if len(password.encode("utf-8")) > _BCRYPT_MAX_BYTES:
        return ResetOutcome.password_too_long, user

    # Reject reuse of any password in the bundled top-10K most-commonly-
    # breached passwords list (#824). Mirrors the signup-side
    # field-validator gate in :class:`SignupRequest`; the reset surface
    # can't use a pydantic field-validator because the ``/auth/reset/{token}``
    # POST takes ``Form(...)`` parameters directly, not a body model we
    # own. The check runs AFTER the mismatch + too-long checks so the
    # user's UX gets the most-specific refusal possible — e.g. a
    # confirm-mismatch is reported as a mismatch even if the candidate
    # also happens to be in the breached list. Anti-enumeration: the
    # caller surfaces the canonical PWNED_PASSWORD_ERROR_MESSAGE
    # without naming the underlying list. Audit event records the
    # refusal so operators can see the gate firing.
    if is_pwned_password(password):
        log_event(
            "password_reset.fail",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "pwned_password"},
        )
        return ResetOutcome.pwned_password, user

    rotated = session.exec(
        update(User)
        .where(
            User.id == user_id,
            User.password_hash == expected_hash,
            User.email == expected_email,
            User.email_changed_at.is_not_distinct_from(expected_change),
        )
        .values(
            password_hash=hash_password(password),
            magic_link_nonce="",
            failed_login_attempts=0,
            locked_until=None,
        )
        .execution_options(synchronize_session=False)
    )
    if rotated.rowcount != 1:
        session.rollback()
        log_event(
            "password_reset.fail",
            redact_pii=config.log_redact_pii,
            user_id=str(user_id),
            email=expected_email,
            ip=ip,
            success=False,
            extra={"reason": "invalid_token"},
        )
        return ResetOutcome.invalid_token, None

    session.refresh(user)
    # Forgot-password is the canonical "I think my account is compromised"
    # signal. Revoke every existing session at the same time we rotate
    # the password (#37) so the attacker holding a stolen JWT is kicked.
    revoke_user_sessions(user)
    from parbaked.operations.api_keys import revoke_all_user_api_keys

    revoke_all_user_api_keys(session, user.id, now=user.revoked_at, commit=False)
    session.add(user)
    session.commit()
    # Rotating the hash invalidates this token and any other outstanding
    # reset links for the same user. No state to clean up.

    log_event(
        "password_reset.success",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        email=user.email,
        ip=ip,
    )
    return ResetOutcome.success, user


# ---------------------------------------------------------------------------
# GDPR account self-service (#275)
# ---------------------------------------------------------------------------

# Sentinel password_hash value written to the row by :func:`delete_user`.
# Picked so :func:`verify_password` can never accept any submitted password
# — bcrypt's ``checkpw`` raises ``ValueError`` for non-2b-formatted hashes,
# which is converted to ``False`` in :func:`parbaked.auth.passwords.verify_password`.
# Don't pick the empty string here: that's the default for newly-instantiated
# rows in a few migration code paths, and conflating "deleted" with "uninitialised"
# would let a half-migrated row pass the deletion check.
_DELETED_PASSWORD_HASH = "!deleted!"

# Reserved domain for scrubbed email addresses (#275). RFC 6761 §6.4 carves
# out ``.invalid`` as a name that "is intended for use in online construction
# of domain names that are sure to be invalid" — no DNS resolver will ever
# return an A/MX record for it, no mail transport will ever route a message
# to it. Safe to write into the UNIQUE-constrained ``email`` column without
# any chance of colliding with a real user later.
_DELETED_EMAIL_DOMAIN = "parbaked.invalid"


def _scrubbed_email_for(user_id: UUID) -> str:
    """Deterministic per-user scrubbed email (#275).

    Uses the user's UUID so two deleted accounts can't collide on the
    UNIQUE(email) index — important because soft-delete leaves the row
    in place forever, and we'd otherwise hit a second-deletion conflict
    the moment the same scrubbed value was reused.
    """
    return f"deleted-{user_id}@{_DELETED_EMAIL_DOMAIN}"


class DeleteOutcome(enum.StrEnum):
    """Result of :func:`delete_user`.

    Single-outcome enum today — the soft-delete flow doesn't have
    refusal branches (the caller has already proven they own the
    row via :func:`current_user` before this service is called). The
    enum exists for shape consistency with the rest of the service
    (#425) and to leave room for future branches (e.g. "row already
    deleted" once we add a guard against double-delete races).
    """

    deleted = "deleted"
    """Scrub committed; ``revoked_at`` set, row marked rejected,
    audit event emitted, ``on_delete`` hook fired."""


def delete_user(
    user: User,
    *,
    session: Session,
    config: ParbakedConfig,
    hooks: Hooks,
    ip: str | None = None,
) -> tuple[DeleteOutcome, User]:
    """Soft-delete the authenticated user (#275, GDPR Article 17).

    Cascade scrub on the parbaked-owned row:

    - ``revoked_at = now()`` — kills every outstanding JWT for this account
      (the ``current_user`` dependency rejects tokens whose ``iat`` is at
      or before ``revoked_at``).
    - ``status = rejected`` — reuses the existing "blocked from login" path
      so downstream UX stays consistent. Login attempts after delete hit
      the same 403 "Account not active" branch a rejected signup would.
    - ``email = deleted-{uuid}@parbaked.invalid`` — frees the original
      email slot for re-signup. ``.invalid`` is RFC 6761 reserved so the
      scrubbed value can never route real mail.
    - ``name = ""`` — wipes the display name from any audit/exports that
      surface user-facing strings.
    - ``password_hash = "!deleted!"`` — poisoned value; bcrypt's
      ``checkpw`` rejects non-2b hashes so no password matches.

    Audit event ``user.deleted`` is emitted AFTER the scrub commits, with
    the unchanged UUID as ``user_id``. The ``on_delete`` hook receives a
    scrubbed snapshot before any update, allowing it to write through
    its own session. A hook failure aborts the scrub and success audit.

    The row is NOT removed: foreign keys from consumer tables onto
    ``users.id`` would otherwise be orphaned. parbaked's contract (see
    AGENTS.md "GDPR account self-service") tells consumers to register
    an ``on_delete`` hook to cascade-clean their own tables.

    Returns ``(DeleteOutcome.deleted, user)`` — the second slot is the
    scrubbed :class:`User` so callers can pass it into additional
    logging / response bodies.
    """
    revoked_at = datetime.now(UTC)
    scrubbed_fields = {
        "revoked_at": revoked_at,
        "status": UserStatus.rejected,
        "email": _scrubbed_email_for(user.id),
        "magic_link_nonce": "",
        "name": "",
        "password_hash": _DELETED_PASSWORD_HASH,
    }
    if hooks.on_delete is not None:
        tz = user.created_at.tzinfo
        snapshot_revoked_at = (
            revoked_at.replace(tzinfo=None) if tz is None else revoked_at.astimezone(tz)
        )
        snapshot = user.model_dump() | scrubbed_fields | {"revoked_at": snapshot_revoked_at}
        hooks.fire("delete", User(**snapshot))

    user.sqlmodel_update(scrubbed_fields)
    session.add(user)
    from parbaked.operations.api_keys import delete_user_api_keys

    delete_user_api_keys(session, user.id, commit=False)
    session.commit()
    session.refresh(user)

    log_event(
        "user.deleted",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        ip=ip,
    )
    return DeleteOutcome.deleted, user


class EmailChangeOutcome(enum.StrEnum):
    """Result of :func:`request_email_change` — what the caller should render.

    pydantic catches malformed emails at the HTTP boundary, so this enum
    only carries the post-validation branches: collision, same-as-current,
    no-email-mode refusal, or success.
    """

    sent = "sent"
    """Verify link minted + sent to the new address. 202 Accepted."""

    same_email = "same_email"
    """The user submitted their current email. No-op; 400 at the HTTP layer."""

    conflict = "conflict"
    """Another active user already owns this email. The HTTP layer
    returns the same opaque 202 + ``verify_sent`` shape as a fresh
    request (#654) so an authenticated caller can't probe registration
    status by inspecting the response code. No verify-email is sent on
    this branch (we don't want to spam the other user about a stranger's
    change request), and the row's ``email_change_nonce`` is NOT rotated
    — the conflict path is observably indistinguishable from a fresh
    accept. The unique-email DB constraint at verify-click time + the
    ``conflict_race`` branch in :func:`complete_email_change` remain the
    actual gate."""

    email_disabled = "email_disabled"
    """No email transport configured — the verify-the-new-inbox round-trip
    can't happen, so the flow is refused at the HTTP layer (#305).

    Unlike forgot-password, email-change has no useful "ask your admin
    for a link" fallback: the whole point is to prove the user can read
    the destination inbox before we move the account onto it, and no
    out-of-band channel can substitute for that. The admin must rotate
    the row directly (``parbaked users`` CLI / DB edit). Surfaces as
    409 Conflict with explicit copy at the HTTP layer.
    """


def request_email_change(
    user: User,
    new_email: str,
    *,
    session: Session,
    config: ParbakedConfig,
    email_transport: EmailTransport,
    templates: Templates,
    change_url_prefix: str,
    ip: str | None = None,
) -> tuple[EmailChangeOutcome, Callable[[], bool] | None]:
    """Mint + send a verify link for an email-change request (#275).

    Returns ``(outcome, send_verify)``. ``send_verify`` is a zero-arg
    callable the caller dispatches inline (#573 — authed endpoint, so
    delivery status is exposed in the response) or via BackgroundTasks.
    Returns ``True`` when the transport accepted the message, ``False``
    on transport failure (still logged). ``None`` on the non-sending
    branches (same_email / conflict).

    The verify link is sent to the NEW address — GDPR-correct flow: prove
    you can read the destination inbox before we move the account onto it.
    The current email is unchanged until the user clicks through.

    Uniqueness is case-insensitive (same normalisation rule as signup,
    #164). The ``same_email`` branch is kept distinct from ``conflict``
    so the HTTP layer can return 400 "no change needed" instead of a
    misleading 409 when a user submits their own current address.

    In dashboard-only / no-email mode (``config.email_enabled`` is False,
    i.e. no ``resend_key``, ``smtp_host``, or ``admin_email`` is configured) the
    function refuses up front with :attr:`EmailChangeOutcome.email_disabled`
    rather than minting a verify token nobody will receive (#305). The
    parallel forgot-password flow has a "ask your admin for a reset link"
    fallback, but email-change has no such fallback — the verify-the-new-
    inbox proof is the whole point of the flow.
    """
    if not config.email_enabled:
        # Dashboard-only mode: no transport to send the verify-new-inbox
        # email through. Refuse the request rather than minting a token
        # that lands in the dev server's stdout but nowhere the user can
        # see it. The pre-#305 code returned ``sent`` here and made the
        # API lie about a "verify_sent" status when nothing was sent.
        log_event(
            "user.email_change.request",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "no_email_configured"},
        )
        return EmailChangeOutcome.email_disabled, None

    normalised = new_email.lower()
    if normalised == user.email.lower():
        log_event(
            "user.email_change.request",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "same_email"},
        )
        return EmailChangeOutcome.same_email, None

    # Uniqueness check. The unique constraint on ``users.email`` would
    # ultimately catch this too, but failing here means the user gets a
    # clear 409 instead of a 500 on the eventual swap.
    collision = session.exec(select(User).where(User.email == normalised)).first()
    if collision is not None:
        log_event(
            "user.email_change.request",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "conflict", "new_email": normalised},
        )
        return EmailChangeOutcome.conflict, None

    # Rotate the per-user email-change nonce BEFORE minting — every new
    # request burns every in-flight token (#542). Mirrors the per-admin
    # nonce-rotation pattern from #205, but here the rotation is the
    # request-side burn (admin-signin rotates on verify because there's
    # one admin and one canonical "last successful signin"; here a user
    # can issue many overlapping requests for different destinations and
    # the latest one wins). The mint snapshots this fresh nonce into the
    # token; ``complete_email_change`` later compares the token's claim
    # against the live column value. Persist the rotation before mint
    # so concurrent verifies of any older token see the new nonce.
    user.email_change_nonce = _fresh_email_change_nonce()
    session.add(user)
    session.commit()
    session.refresh(user)

    token = create_email_change_token(
        user.id, normalised, user.password_hash, user.email_change_nonce, config
    )
    verify_url = f"{config.app_url.rstrip('/')}{change_url_prefix}/me/email/verify/{token}"
    message = templates.email_change_verify(user, normalised, verify_url, config)

    def send_verify() -> bool:
        # Returns the underlying ``safe_send`` boolean so the
        # authenticated ``POST /auth/me/email`` caller can surface an
        # honest ``email_delivered`` field (#573). Pre-existing call
        # sites that ignore the return (no-op pattern from #275) stay
        # correct — bool is just a stricter ``None``.
        return safe_send(email_transport, message)

    log_event(
        "user.email_change.request",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        email=user.email,
        ip=ip,
        extra={"new_email": normalised},
    )
    return EmailChangeOutcome.sent, send_verify


class EmailChangeCompleteOutcome(enum.StrEnum):
    """Result of :func:`complete_email_change` — what page the caller should render.

    Token problems share the generic ``invalid_token`` outcome so the
    rendered HTML doesn't leak which user the link was for. ``conflict``
    handles the rare race where another user grabbed the destination
    address between mint and click. ``superseded`` is the #542 branch:
    the token's nonce claim no longer matches the user's live
    ``email_change_nonce`` because a subsequent ``request_email_change``
    rotated the row — i.e. this token was burned by a newer request.
    Distinct from ``invalid_token`` so the caller can render a copy
    line the user can act on ("you've already started a newer change —
    use that link instead").
    """

    invalid_token = "invalid_token"
    user_not_found = "user_not_found"
    already_completed = "already_completed"
    conflict = "conflict"
    superseded = "superseded"
    changed = "changed"


def complete_email_change(
    token: str,
    *,
    session: Session,
    config: ParbakedConfig,
    email_transport: EmailTransport,
    templates: Templates,
    ip: str | None = None,
) -> tuple[EmailChangeCompleteOutcome, User | None]:
    """Verify the email-change token and swap the user's email (#275).

    Returns ``(outcome, user)``. ``user`` is the affected row on the
    ``already_completed``, ``conflict``, and ``changed`` outcomes (so the
    route handler can name the user in the response page); ``None`` on
    the invalid-token / user-not-found branches.

    On the happy path:

    - The user's ``email`` is replaced with the new address.
    - ``revoked_at`` is set to ``now()`` to invalidate outstanding sessions.
    - ``email_changed_at`` advances so prior password-reset links cannot be reused.
    - A courtesy notice is sent to BOTH the OLD and the NEW email so
      either inbox-owner notices an unauthorised change and can ping
      their admin (#906 — widened from old-only).
    - Audit event ``user.email_changed`` records both addresses in
      ``extra``.

    One-shot replay: a second click against the same token sees the
    user's ``email`` already equal to the token's ``new_email`` claim
    and returns ``already_completed`` (400 at the HTTP layer).
    """
    # Peek at the subject without verifying so we can fetch the live
    # ``password_hash`` for the fingerprint check (same pattern as the
    # password-reset flow).
    user = user_from_unverified_token(token, session)
    if user is None:
        log_event(
            "user.email_change.fail",
            redact_pii=config.log_redact_pii,
            ip=ip,
            success=False,
            extra={"reason": "unknown_user"},
        )
        return EmailChangeCompleteOutcome.invalid_token, None

    try:
        _, claimed_new_email, claimed_nonce = verify_email_change_token(
            token, user.password_hash, config
        )
    except InvalidEmailChangeToken as exc:
        log_event(
            "user.email_change.fail",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "invalid_token", "detail": str(exc)},
        )
        return EmailChangeCompleteOutcome.invalid_token, user

    # Per-user nonce check (#542): the token's mint-time nonce snapshot
    # must equal the user's live ``email_change_nonce``. Mismatch means
    # this token was superseded by a newer ``request_email_change`` call
    # — that rotation burned this token along with every other in-flight
    # one. Without this check, a user issuing T1 (typo destination) then
    # T2 (correct destination) could see T2 verify, then T1 click later
    # silently revert the account to the typo address. The empty-string
    # default on legacy rows reads as a mismatch against any token's
    # non-empty nonce (and ``verify_email_change_token`` rejects tokens
    # whose nonce claim is empty up-front), so legacy rows can't be
    # exploited by minting an empty-nonce token. Mirrors the per-admin
    # nonce-mismatch check in :func:`verify_admin_signin_token`.
    if claimed_nonce != user.email_change_nonce:
        log_event(
            "user.email_change.fail",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "superseded"},
        )
        return EmailChangeCompleteOutcome.superseded, user

    # Defense-in-depth shape revalidation (#651). ``verify_email_change_token``
    # already rejects malformed ``new_email`` claims via the same
    # ``EmailStr`` validator the request model uses, but we re-check here
    # before mutating the user row — same belt-and-braces pattern as the
    # per-user nonce check above. Any future refactor that loosens
    # ``verify_email_change_token`` (or any direct caller that constructs
    # a claims dict and skips the token verify entirely) can't write a
    # malformed string to ``user.email``.
    if not _is_valid_email_shape(claimed_new_email):
        log_event(
            "user.email_change.fail",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "invalid_new_email_claim"},
        )
        return EmailChangeCompleteOutcome.invalid_token, user

    normalised_new = claimed_new_email.lower()

    # Replay defence: if the user's current email already matches the
    # token's destination, the change has happened. A second click is
    # treated as a 400 rather than silently no-op'ing.
    if user.email.lower() == normalised_new:
        log_event(
            "user.email_change.fail",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "already_completed"},
        )
        return EmailChangeCompleteOutcome.already_completed, user

    # Race: another user may have grabbed the destination address
    # between mint and click. The DB unique constraint would also catch
    # this on commit, but checking up-front means the route returns a
    # readable 409 instead of a 500.
    collision = session.exec(select(User).where(User.email == normalised_new)).first()
    if collision is not None and collision.id != user.id:
        log_event(
            "user.email_change.fail",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=user.email,
            ip=ip,
            success=False,
            extra={"reason": "conflict", "new_email": normalised_new},
        )
        return EmailChangeCompleteOutcome.conflict, user

    old_email = user.email
    user.email = normalised_new
    user.magic_link_nonce = _fresh_magic_link_nonce()
    # Kick every outstanding JWT — the user just proved control of a new
    # inbox; anything that authenticated under the old address should
    # have to re-login.
    now = datetime.now(UTC)
    user.revoked_at = now
    previous_change = user.email_changed_at
    user.email_changed_at = (
        max(now, as_utc(previous_change) + timedelta(microseconds=1)) if previous_change else now
    )
    from parbaked.operations.api_keys import revoke_all_user_api_keys

    session.add(user)
    try:
        revoke_all_user_api_keys(session, user.id, now=user.revoked_at, commit=False)
        session.commit()
    except IntegrityError:
        # TOCTOU: another user grabbed the destination email between
        # the pre-check SELECT above and this commit. The DB UNIQUE
        # constraint won the race; return the same 409 outcome the
        # pre-check would have produced (mirrors signup_user's pattern
        # for the same race — #275 Devin).
        session.rollback()
        log_event(
            "user.email_change.fail",
            redact_pii=config.log_redact_pii,
            user_id=str(user.id),
            email=old_email,
            ip=ip,
            success=False,
            extra={
                "reason": "conflict_race",
                "new_email": normalised_new,
            },
        )
        return EmailChangeCompleteOutcome.conflict, user
    session.refresh(user)

    # Courtesy notification to BOTH the OLD and the NEW inbox (#906).
    # The OLD-only design catches the typical attacker scenario (attacker
    # changes a legitimate user's email, the rightful owner notices the
    # signal at the OLD address). The symmetric scenario — legitimate
    # user moved to a NEW address recently, attacker then compromises
    # and changes again — is only caught if the NEW address also gets
    # the notice. Send to both for defense-in-depth. The template
    # renders the same subject/body/html for either recipient; we render
    # once and ``dataclasses.replace`` the ``to`` field for the second
    # send so both inboxes see byte-identical copy.
    notice = templates.email_changed_notice(user, old_email, user.email, config)
    safe_send(email_transport, notice)
    safe_send(email_transport, replace(notice, to=user.email))

    log_event(
        "user.email_changed",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        email=user.email,
        ip=ip,
        extra={"old_email": old_email, "new_email": user.email},
    )
    return EmailChangeCompleteOutcome.changed, user


# ---------------------------------------------------------------------------
# Re-export shim (#427) — cross-surface ops moved to ``operations/``.
# ---------------------------------------------------------------------------
#
# Pre-#427 ``approve_user`` / ``reject_user`` / ``request_password_reset`` /
# ``admin_signin_request`` were defined HERE, but they're consumed from CLI,
# MCP, AND HTTP — i.e. canonically cross-surface. #427 moved them into
# :mod:`parbaked.operations.users` and :mod:`parbaked.operations.admin` so
# the ``operations/`` layer is applied consistently with the rest of the
# cross-surface API (``list_users``, ``email_status``, ``scaffold``,
# ``deploy``). HTTP-only flows (``signup_user`` / ``authenticate_user`` /
# ``delete_user`` / ``request_email_change`` / ``complete_email_change``)
# stay defined above.
#
# The imports below sit at module bottom on purpose: ``operations.users``
# and ``operations.admin`` depend on ``safe_send`` (defined above) at
# function-call time via lazy ``from parbaked.auth.service import
# safe_send`` inside each function. That ordering is what breaks the
# otherwise-circular load — by the time these shim imports run, every
# top-level name above is already bound on this module, so the operations
# modules can complete their own load.
#
# Source-compat guarantee: ``from parbaked.auth.service import approve_user``
# (and the other three) MUST keep resolving so consumer code written
# against the pre-#427 service-layer API doesn't break. New code should
# import from :mod:`parbaked.operations.users` / :mod:`parbaked.operations.admin`
# directly.
from parbaked.operations.admin import (  # noqa: E402 — late import is load-bearing
    admin_signin_request,
)
from parbaked.operations.users import (  # noqa: E402 — late import is load-bearing
    ApproveOutcome,
    RejectOutcome,
    approve_user,
    reject_user,
    request_password_reset,
)

__all__ = [
    "ApproveOutcome",
    "AuthenticateOutcome",
    "DeleteOutcome",
    "EmailChangeCompleteOutcome",
    "EmailChangeOutcome",
    "RejectOutcome",
    "ResetOutcome",
    "SignupOutcome",
    "VerifyOutcome",
    "admin_signin_request",
    "approve_user",
    "authenticate_user",
    "complete_email_change",
    "complete_password_reset",
    "delete_user",
    "reject_user",
    "request_email_change",
    "request_password_reset",
    "safe_send",
    "signup_user",
    "user_from_unverified_token",
    "verify_email",
]
