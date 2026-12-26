"""SQLModel definitions for parbaked's auth tables.

parbaked owns the ``users`` table. Consumers wanting per-user app data should
add a related table keyed on ``users.id`` rather than extending this model —
SQLModel ``table=True`` subclassing is awkward.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlmodel import Field, SQLModel


class UserStatus(StrEnum):
    """Admin-approval state for a parbaked account.

    Independent of email verification: a user has both a ``status`` (this enum)
    and an ``email_verified`` flag. They can only log in when status==active.
    The admin only sees the signup *after* the user has verified their email.
    """

    pending = "pending"  # signed up, awaiting admin approval
    active = "active"  # approved, can log in
    rejected = "rejected"  # admin rejected — cannot log in


def _utcnow() -> datetime:
    return datetime.now(UTC)


class User(SQLModel, table=True):
    __tablename__ = "users"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    email: str = Field(unique=True, index=True, max_length=255)
    name: str = Field(max_length=255)
    password_hash: str
    password_changed_at: datetime = Field(
        default_factory=_utcnow,
        nullable=False,
        sa_column_kwargs={"server_default": text("CURRENT_TIMESTAMP")},
    )
    failed_login_attempts: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    locked_until: datetime | None = Field(default=None)
    status: UserStatus = Field(default=UserStatus.pending)
    email_verified_at: datetime | None = Field(
        default=None,
        description=(
            "When the user proved they own this email (clicked the verification "
            "link). Until then they're invisible to the admin queue."
        ),
    )
    created_at: datetime = Field(default_factory=_utcnow)
    approved_at: datetime | None = None
    revoked_at: datetime | None = Field(
        default=None,
        description=(
            "When the user's existing sessions were invalidated. Any JWT "
            "issued at or before this timestamp is rejected by current_user. "
            "Set by: admin reject (dashboard + magic-link), password reset "
            "success. Not the same as ``status == rejected`` — that blocks "
            "*new* logins; this kills *existing* sessions immediately."
        ),
    )
    email_changed_at: datetime | None = Field(default=None)
    email_change_nonce: str = Field(
        default="",
        max_length=64,
        sa_column_kwargs={"server_default": ""},
        description=(
            "Per-user nonce that gates email-change verify-link replay (#542). "
            "Rotated on every ``request_email_change`` call; every minted "
            "email-change token carries the current value as a ``nonce`` claim. "
            "A second request burns every in-flight token for this account — "
            "mirrors the per-admin :class:`AdminSigninNonce` pattern from #205. "
            "Empty string on legacy rows (column added by migration _010); the "
            "verify path treats the empty value as a hard fail so a forged "
            "missing-claim token can't bypass the check. ``server_default`` is "
            "set so a raw SQL INSERT (e.g. operator ad-hoc fix-up or a fresh-DB "
            "``create_all`` followed by direct-DDL seeding) doesn't fail the "
            "NOT NULL constraint when no value is supplied."
        ),
    )
    approval_decision_nonce: str = Field(
        default="",
        max_length=64,
        sa_column_kwargs={"server_default": ""},
        description=(
            "Per-user nonce that gates admin approve/reject magic-link replay "
            "(#629). Minted into BOTH the approve and the reject token at the "
            "same time when the admin-notification email goes out — the "
            "approve and reject links share the nonce by design, so the first "
            "click rotates the row and burns its peer. Mirrors the per-user "
            "``email_change_nonce`` (#542) and per-admin "
            ":class:`AdminSigninNonce` (#205) patterns. Pre-fix, clicking "
            "Approve and then the still-outstanding Reject link from the "
            "same email silently flipped the user to ``rejected`` (both "
            "tokens shared ``aud=parbaked-approval`` by design — same family "
            "as #205 admin-signin and #542 email-change). Empty string on "
            "legacy rows (column added by migration _011); the verify path "
            "treats the empty value as a hard fail so a forged missing-claim "
            "token can't bypass the check. ``server_default`` is set so a raw "
            "SQL INSERT doesn't fail the NOT NULL constraint when no value "
            "is supplied."
        ),
    )

    magic_link_nonce: str = Field(
        default="", max_length=64, sa_column_kwargs={"server_default": ""}
    )


class InviteLink(SQLModel, table=True):
    __tablename__ = "_parbaked_invites"

    jti: str = Field(primary_key=True, max_length=64)
    email: str | None = Field(default=None, max_length=255)
    created_at: datetime = Field(default_factory=_utcnow)
    expires_at: datetime
    used_at: datetime | None = None
    used_by_user_id: UUID | None = None


class ApiKey(SQLModel, table=True):
    """Per-user scoped API key for scripts, CLIs, and ops dashboards (#1028).

    Only the SHA-256 hex digest (``key_hash``) and non-secret display prefix
    (``key_prefix``) are persisted; the raw ``pbk_...`` secret is returned once
    at creation time and never stored or retrievable afterward.
    """

    __tablename__ = "_parbaked_api_keys"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    name: str = Field(max_length=100)
    key_prefix: str = Field(index=True, max_length=24)
    key_hash: str = Field(unique=True, index=True, max_length=64)
    scopes: str = Field(default="", max_length=1000)
    created_at: datetime = Field(default_factory=_utcnow)
    expires_at: datetime | None = Field(default=None)
    last_used_at: datetime | None = Field(default=None)
    revoked_at: datetime | None = Field(default=None)


class SchemaVersion(SQLModel, table=True):
    """One-row table that records the highest applied migration index (#10).

    Read on every boot by :func:`parbaked.migrations.apply_migrations` —
    cheap enough that the alternative (storing it in ``.parbaked.json`` or
    a pragma) wasn't worth the divergence from the rest of the data model.
    """

    __tablename__ = "_parbaked_schema_version"

    id: int = Field(default=1, primary_key=True)
    version: int = Field(default=0)


class AdminSigninNonce(SQLModel, table=True):
    """One-row table holding the current admin-signin magic-link nonce (#205).

    The nonce is embedded in every ``parbaked-admin-signin`` JWT minted by
    :func:`parbaked.auth.tokens.create_admin_signin_token`. On a successful
    :func:`parbaked.auth.tokens.verify_admin_signin_token` call the row's
    ``nonce`` is rotated to a fresh random value — that single rotation
    invalidates the just-used token AND any other outstanding signin links
    that were minted off the same prior nonce.

    Effect: the magic link is genuinely one-shot. Replay attempts within
    the 15-minute TTL fail because the embedded ``nonce`` claim no longer
    matches the row. Same defence-in-depth as the password-reset link's
    ``_hash_fingerprint`` binding, but per-admin (parbaked has exactly
    one admin) rather than per-user.
    """

    __tablename__ = "_parbaked_admin_signin_nonce"

    id: int = Field(default=1, primary_key=True)
    nonce: str = Field(max_length=64)


class AdminRevocation(SQLModel, table=True):
    """Persistent JTI revocation set for admin session JWTs (#424).

    Each row records that a specific admin-session ``jti`` was revoked
    (via ``POST /auth/admin/logout``) and must not be honoured again
    even though the token's ``exp`` claim may still be in the future.

    Why persist (and not just hold it in module memory like pre-#424):
    a parbaked restart (deploy, machine cycle, OS reboot) used to clear
    the in-memory dict, so a previously-captured cookie could be
    replayed for up to 12 hours after the legitimate operator logged
    out. The single-instance contract still holds — this table doesn't
    add multi-node support, it just makes single-node restart safe.

    GC: rows whose ``exp`` is already in the past are deleted on every
    ``_is_revoked`` lookup. That keeps the table tiny — bounded by the
    live-token population (logout rate × 12-hour TTL ceiling), not the
    cumulative all-time logout count.

    Mirror of the ``_parbaked_admin_signin_nonce`` precedent: kernel-
    internal table name prefixed with ``_parbaked_`` so it's visually
    distinct from app-owned tables.
    """

    __tablename__ = "_parbaked_admin_revocations"

    jti: str = Field(primary_key=True, max_length=64)
    exp: float = Field(
        description=(
            "Unix-epoch seconds; the row is GC'd once ``exp`` has passed "
            "because any cookie with this jti would already fail JWT exp "
            "validation by then."
        ),
    )
