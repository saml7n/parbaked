"""User-domain cross-surface operations (#228, expanded under #427).

The single Python entry point for user operations that run from all
three surfaces parbaked exposes — CLI, MCP, and HTTP. Pre-#427 only
the read-side ``list_users`` lived here; write-ops like
``approve_user`` / ``reject_user`` / ``request_password_reset`` sat in
:mod:`parbaked.auth.service` despite being called from CLI, MCP, AND
HTTP. #427 (Option A) moves them in so the ``operations/`` layer is
applied consistently — read-ops + write-ops alike.

:mod:`parbaked.auth.service` keeps a re-export shim
(``from parbaked.operations.users import approve_user, ...``) so any
existing import path like ``from parbaked.auth.service import
approve_user`` still resolves. New code should import from here
directly.

HTTP-only flows (``signup_user``, ``authenticate_user``,
``delete_user``, ``request_email_change``, ``complete_email_change``)
stay in :mod:`parbaked.auth.service` — only the route layer consumes
them and they carry HTTP-specific signal (BackgroundTasks-shaped
callable returns, etc.).

Contract:

- Functions take an injected ``Session`` and explicit kwargs; they
  never read module-level state.
- Outcome enums are the return shape (#425). Callers translate them
  to typer.Exit / HTTPException / MCP envelope at their surface.
- No imports of typer / FastAPI / mcp here — the package stays
  framework-agnostic.
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pydantic.networks import validate_email
from sqlalchemy import delete
from sqlmodel import Session, select

from parbaked.auth._email_shape import email_shape_error_envelope
from parbaked.auth.models import InviteLink, User, UserStatus
from parbaked.auth.tokens import create_invite_token, create_password_reset_token
from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailTransport
from parbaked.email.templates import Templates
from parbaked.hooks import Hooks
from parbaked.logging import log_event


def create_invite_link(
    session: Session,
    config: ParbakedConfig,
    *,
    email: str | None = None,
    expiry_hours: int | None = None,
) -> dict:
    if email is not None:
        email = email.strip()
        if error := email_shape_error_envelope(email):
            raise ValueError(error["error"])
        _, email = validate_email(email)
        email = email.lower()
    hours = config.invite_token_expiry_hours if expiry_hours is None else expiry_hours
    if not 1 <= hours <= 720:
        raise ValueError("Invite expiry must be between 1 and 720 hours.")

    now = datetime.now(UTC).replace(microsecond=0)
    jti = uuid4().hex
    expires_at = now + timedelta(hours=hours)
    token = create_invite_token(jti, email, config, expiry_hours=hours)
    session.add(InviteLink(jti=jti, email=email, created_at=now, expires_at=expires_at))
    session.commit()
    return {
        "jti": jti,
        "email": email,
        "token": token,
        "invite_url": f"{config.app_url.rstrip('/')}/auth/invite/{token}",
        "expires_at": _iso_utc(expires_at),
    }


class InviteLinkNotFoundError(LookupError):
    pass


class InviteLinkAlreadyUsedError(ValueError):
    pass


def revoke_invite_link(session: Session, *, jti: str) -> dict:
    jti = jti.strip()
    if not jti:
        raise ValueError("Invite ID cannot be empty.")
    invite = session.get(InviteLink, jti)
    if invite is None:
        raise InviteLinkNotFoundError("Invite not found.")
    if invite.used_at is not None:
        raise InviteLinkAlreadyUsedError("Invite has already been used.")

    email = invite.email
    deleted = session.exec(
        delete(InviteLink).where(InviteLink.jti == jti, InviteLink.used_at.is_(None))
    )
    if deleted.rowcount != 1:
        session.rollback()
        if session.get(InviteLink, jti) is None:
            raise InviteLinkNotFoundError("Invite not found.")
        raise InviteLinkAlreadyUsedError("Invite has already been used.")
    session.commit()
    return {"jti": jti, "email": email, "revoked": True}


def list_users(session: Session) -> list[User]:
    """Return every user, newest signup first.

    The ordering matches what an admin scanning a beta wants — most
    recent activity at the top. Surfaces that need a different shape
    (the MCP JSON dict, the typer table) format the rows themselves.
    """
    return list(session.exec(select(User).order_by(User.created_at.desc())).all())


class ApproveOutcome(enum.StrEnum):
    """Result of :func:`approve_user` — was this a real transition?

    The boolean equivalent (``True`` if newly approved, ``False`` if
    already-active no-op) lives in :attr:`changed` on the helper return
    below — pre-#425 the function returned that bool directly; the enum
    formalises the outcome shape for consistency with the rest of the
    service. Mapping to the prior bool: ``approved`` → True,
    ``already_active`` → False.
    """

    approved = "approved"
    """User was pending/rejected and is now active. Side-effects fired."""

    already_active = "already_active"
    """No-op — user was already active. No side-effects fired (#336)."""

    erased = "erased"
    """Blocked — user is an erased GDPR placeholder. No side-effects fired."""


def is_erased_user(user: User) -> bool:
    """Return True if *user* is a GDPR-erased placeholder row."""
    return user.password_hash == "!deleted!"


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
) -> ApproveOutcome:
    """Approve a user. Idempotent — re-approving an active user is a no-op.

    Returns :attr:`ApproveOutcome.approved` if the user was newly approved
    (DB write + side-effects fired), :attr:`ApproveOutcome.already_active`
    if they were already active.

    ``via`` is recorded as ``extra={"via": via}`` on the audit event so the
    operator can see which entry point triggered the action (magic_link,
    dashboard, cli).

    Side-effects (welcome email, audit event, ``on_approve`` hook) ONLY fire
    on a real transition. The early-return False below is the load-bearing
    line: it sits BEFORE the email send / log_event / hooks.fire so a
    duplicate call (admin clicks Approve twice, or the CLI is re-run after
    the row already flipped) does not re-mail the user, double-log, or
    re-fire downstream hooks. Without this gating a "you're in!" welcome
    email would re-send on every duplicate call — confusing for the user
    and bad for sender reputation at Resend / SendGrid (#336).
    """
    # Imported lazily so this module can be imported before
    # :mod:`parbaked.auth.service` finishes loading — service.py's bottom
    # of file re-exports the moved functions defined here (#427 shim).
    from parbaked.auth.service import safe_send

    if is_erased_user(user):
        return ApproveOutcome.erased

    if user.status == UserStatus.active:
        # No-op. Side-effects intentionally skipped — see docstring.
        return ApproveOutcome.already_active

    now = datetime.now(UTC)
    user.status = UserStatus.active
    user.approved_at = now
    # Safety net: a human clicking approve implicitly attests to the email.
    # The magic-link path also enforces this — having it here means CLI and
    # dashboard get the same forgiveness.
    if user.email_verified_at is None:
        user.email_verified_at = now
    # Rotate the per-user approval-decision nonce (#629) so the peer
    # reject token from the SAME admin-notification email burns the
    # moment this approve commits. Empty string here matches the
    # "no decision in flight" state — any subsequent click of an
    # outstanding token sees ``user.approval_decision_nonce == ""``
    # while its own claim is non-empty, and the service-layer compare
    # rejects the mismatch. CLI / dashboard callers don't pass a nonce
    # so the rotation is harmless for them (no in-flight email links
    # to burn).
    user.approval_decision_nonce = ""
    session.add(user)
    session.commit()
    session.refresh(user)

    login_url = f"{config.app_url.rstrip('/')}{config.login_path}"
    safe_send(email, templates.user_approved(user, login_url, config))

    log_event(
        "approve",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        email=user.email,
        ip=ip,
        extra={"via": via},
    )
    hooks.fire("approve", user)
    return ApproveOutcome.approved


class RejectOutcome(enum.StrEnum):
    """Result of :func:`reject_user` — was this a real transition?

    Symmetric to :class:`ApproveOutcome`. Pre-#425 the function returned
    a bool; the enum formalises the shape so non-HTTP callers don't have
    to reverse-engineer truthy/falsy semantics. Mapping: ``rejected`` →
    True, ``already_rejected`` → False.
    """

    rejected = "rejected"
    """User was pending/active and is now rejected. Side-effects fired."""

    already_rejected = "already_rejected"
    """No-op — user was already rejected. No side-effects fired (#336)."""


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
    on_revoked: Callable[[], None] | None = None,
) -> RejectOutcome:
    """Reject a user. Idempotent — re-rejecting is a no-op.

    Returns :attr:`RejectOutcome.rejected` if the user was newly rejected,
    :attr:`RejectOutcome.already_rejected` if they were already rejected.

    Sets ``revoked_at = now()`` so any outstanding JWT for the user is
    immediately invalidated (#37).

    Side-effects (rejection email, audit event, ``on_reject`` hook) ONLY
    fire on a real transition. The early-return False below is the
    load-bearing line: it sits BEFORE the email send / log_event /
    hooks.fire so re-running ``parbaked users reject bob@example.com``
    against an already-rejected user does not re-mail Bob a second
    "About your signup" notice (#336).
    """
    # Imported lazily so this module can be imported before
    # :mod:`parbaked.auth.service` finishes loading — service.py's bottom
    # of file re-exports the moved functions defined here (#427 shim).
    from parbaked.auth.service import safe_send

    if user.status == UserStatus.rejected:
        # No-op. Side-effects intentionally skipped — see docstring.
        return RejectOutcome.already_rejected

    user.status = UserStatus.rejected
    user.revoked_at = datetime.now(UTC)
    user.magic_link_nonce = ""
    # Rotate the per-user approval-decision nonce (#629). See the same
    # comment block in :func:`approve_user` for the rationale — the
    # peer approve token from the SAME admin-notification email is
    # burned the moment this reject commits.
    user.approval_decision_nonce = ""
    session.add(user)
    from parbaked.operations.api_keys import revoke_all_user_api_keys

    revoke_all_user_api_keys(session, user.id, now=user.revoked_at, commit=False)
    session.commit()
    if on_revoked is not None:
        on_revoked()
    session.refresh(user)

    safe_send(email, templates.user_rejected(user, config))

    log_event(
        "reject",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        email=user.email,
        ip=ip,
        extra={"via": via},
    )
    hooks.fire("reject", user)
    return RejectOutcome.rejected


def request_password_reset(
    email: str,
    *,
    session: Session,
    config: ParbakedConfig,
    email_transport: EmailTransport,
    templates: Templates,
    reset_url_prefix: str,
    ip: str | None = None,
) -> bool:
    """Send a password-reset email if the address is registered. Returns
    ``email_enabled`` — True in normal mode, False in dashboard-only mode.

    Always returns successfully (no exception) regardless of whether the
    address exists, so the endpoint can't be used to discover which
    addresses are registered. The audit log records the precise reason
    (no_email_configured / unknown_email / sent) — that's where the
    admin sees what actually happened.

    In dashboard-only mode (#74) the function is a no-op for sending
    purposes; the boolean lets the caller (HTTP route / CLI) surface
    "ask your admin for a reset link" instead of lying about an inbox.
    """
    # Lazy import of ``safe_send`` — see :func:`approve_user` for the
    # rationale (#427 shim cycle break).
    from parbaked.auth.service import safe_send

    if not config.email_enabled:
        # Dashboard-only mode (#74). No transport configured — the
        # endpoint still pretends success to preserve the no-enumeration
        # invariant, but the boolean lets the front-end surface the
        # "ask your admin for a reset link" message instead of
        # "check your inbox" gaslighting.
        log_event(
            "password_reset.request",
            redact_pii=config.log_redact_pii,
            email=email,
            ip=ip,
            success=False,
            extra={"reason": "no_email_configured"},
        )
        return False

    # Case-insensitive lookup — signup stores lower-cased (#164).
    user = session.exec(select(User).where(User.email == email.lower())).first()
    if user is None:
        log_event(
            "password_reset.request",
            redact_pii=config.log_redact_pii,
            email=email,
            ip=ip,
            success=False,
            extra={"reason": "unknown_email"},
        )
        return True

    reset_token = create_password_reset_token(
        user.id,
        user.password_hash,
        config,
        email=user.email,
        email_changed_at=user.email_changed_at,
    )
    reset_url = f"{config.app_url.rstrip('/')}{reset_url_prefix}/reset/{reset_token}"
    safe_send(email_transport, templates.password_reset(user, reset_url, config))
    log_event(
        "password_reset.request",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        email=user.email,
        ip=ip,
    )
    return True


# ---------------------------------------------------------------- projection
#
# #1009: the user-view JSON shape used to be built inline at SIX sites
# (admin API view + list-item, MCP show + list, CLI show + list) — all
# byte-identical by docstring contract, none tz-coercing, so every
# surface emitted naive ``created_at``/``approved_at``/``revoked_at``
# while the jobs surface had just been fixed (#1005). Same cure as
# #1005: ONE projection, ``as_utc``-coerced, consumed everywhere — a
# field add or format change now reaches all three surfaces by
# construction instead of by six-way copy discipline.


def _iso_utc(dt: datetime | None) -> str | None:
    """ISO-8601, tz-aware (``+00:00``), or ``None`` — the #1005/#1009
    timestamp emission contract."""
    from parbaked._time import as_utc

    return as_utc(dt).isoformat() if dt is not None else None


def user_list_item_dict(user: User) -> dict:
    """Trimmed six-field projection for the list surfaces — same field
    names + value types on CLI ``users list --json``, MCP
    ``tool_users_list``, and ``GET /admin/api/users``.
    """
    return {
        "id": str(user.id),
        "email": user.email,
        "name": user.name,
        "status": user.status.value,
        "email_verified": user.email_verified_at is not None,
        "created_at": _iso_utc(user.created_at),
    }


def user_view_dict(user: User) -> dict:
    """Full single-user projection — the list-item fields plus the
    lifecycle timestamps (#279). Shared by CLI ``users show --json``,
    MCP ``tool_users_show``, and the admin API user view.
    """
    return {
        **user_list_item_dict(user),
        "email_verified_at": _iso_utc(user.email_verified_at),
        "approved_at": _iso_utc(user.approved_at),
        "revoked_at": _iso_utc(user.revoked_at),
    }
