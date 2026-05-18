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
