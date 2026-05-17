"""Approve / reject service helpers (#35).

Three call sites — admin dashboard, magic-link route, CLI — used to each
re-implement the same idempotency check + DB writes + email send + audit
event + hook firing. This module is the one source of truth they all
delegate to. Changing the audit shape (or adding a new side-effect like
the ``revoked_at`` writeback in #37) now happens in one place.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlmodel import Session

from parbaked.auth.models import User, UserStatus
from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailMessage, EmailTransport
from parbaked.email.templates import Templates
from parbaked.hooks import Hooks
from parbaked.logging import log_event

logger = logging.getLogger("parbaked.auth")


def invite_admin(
    email_addr: str,
    session: Session,
    *,
    config: ParbakedConfig,
    email: EmailTransport,
    templates: Templates,
    app_url_prefix: str = "/auth",
) -> tuple[User, str]:
    """Create-or-upgrade a User and mint an admin invite link (#38).

    Returns (user, claim_url). The caller decides whether to surface
    the URL (CLI prints it for the Console transport, dashboard relies
    on the email landing). The invite email is sent best-effort via
    :func:`safe_send`.

    Idempotent on the email: re-inviting a pending admin re-mints the
    token and re-sends the email. The bound password_hash fingerprint
    means the previous outstanding invite stops working.
    """
    from sqlmodel import select

    from parbaked.auth.tokens import create_admin_invite_token

    user = session.exec(select(User).where(User.email == email_addr)).first()
    if user is None:
        # Placeholder row — invitee fills in the rest at claim time.
        user = User(
            email=email_addr,
            name=email_addr,           # placeholder until they pick one
            password_hash="",           # empty until claimed
            status=UserStatus.active,   # admins skip the approval queue
            is_admin=True,
            email_verified_at=datetime.now(UTC),  # admin invite implies verified
        )
        session.add(user)
        session.commit()
        session.refresh(user)
    else:
        # Existing User → promote to admin. Even if they had a password,
        # the invite forces them through a fresh claim so the token is
        # auditable as "admin onboarding" rather than a silent flip.
        user.is_admin = True
        # An admin invite is an implicit approval — make sure the
        # promotee can actually log in after claiming, regardless of
        # what status they were in (caught by Devin on PR #72).
        user.status = UserStatus.active
        if user.email_verified_at is None:
            user.email_verified_at = datetime.now(UTC)
        # Clear password_hash so the fingerprint check in
        # verify_admin_invite_token starts from a known empty state and
        # any previous outstanding admin-invite to this email is killed.
        user.password_hash = ""
        session.add(user)
        session.commit()
        session.refresh(user)

    token = create_admin_invite_token(user.id, user.password_hash, config)
    claim_url = (
        f"{config.app_url.rstrip('/')}{app_url_prefix}/admin/claim/{token}"
    )
    safe_send(email, templates.admin_invite(user, claim_url, config))
    log_event(
        "admin.invite",
        user_id=str(user.id),
        email=user.email,
    )
    return user, claim_url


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
    except Exception:  # noqa: BLE001 — best-effort by design
        logger.exception("Email send failed; continuing with auth flow.")
        return False
    return True


def approve_user(
    user: User,
    session: Session,
    *,
    config: ParbakedConfig,
    email: EmailTransport,
    templates: Templates,
    hooks: Hooks,
    via: str,
    ip: str | None = None,
) -> bool:
    """Approve a user. Idempotent — re-approving an active user is a no-op.

    Returns True if the user was newly approved (DB write + side-effects
    fired), False if they were already active.

    ``via`` is recorded as ``extra={"via": via}`` on the audit event so the
    operator can see which entry point triggered the action (magic_link,
    dashboard, cli).
    """
    if user.status == UserStatus.active:
        return False

    now = datetime.now(UTC)
    user.status = UserStatus.active
    user.approved_at = now
    # Safety net: a human clicking approve implicitly attests to the email.
    # The magic-link path also enforces this — having it here means CLI and
    # dashboard get the same forgiveness.
    if user.email_verified_at is None:
        user.email_verified_at = now
    session.add(user)
    session.commit()
    session.refresh(user)

    login_url = f"{config.app_url.rstrip('/')}{config.login_path}"
    safe_send(email, templates.user_approved(user, login_url, config))

    log_event(
        "approve",
        user_id=str(user.id),
        email=user.email,
        ip=ip,
        extra={"via": via},
    )
    hooks.fire("approve", user)
    return True


def reject_user(
    user: User,
    session: Session,
    *,
    config: ParbakedConfig,
    email: EmailTransport,
    templates: Templates,
    hooks: Hooks,
    via: str,
    ip: str | None = None,
) -> bool:
    """Reject a user. Idempotent — re-rejecting is a no-op.

    Returns True if the user was newly rejected, False if already rejected.

    Sets ``revoked_at = now()`` so any outstanding JWT for the user is
    immediately invalidated (#37).
    """
    if user.status == UserStatus.rejected:
        return False

    user.status = UserStatus.rejected
    user.revoked_at = datetime.now(UTC)
    session.add(user)
    session.commit()
    session.refresh(user)

    safe_send(email, templates.user_rejected(user, config))

    log_event(
        "reject",
        user_id=str(user.id),
        email=user.email,
        ip=ip,
        extra={"via": via},
    )
    hooks.fire("reject", user)
    return True
