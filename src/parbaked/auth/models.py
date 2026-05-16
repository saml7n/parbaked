"""SQLModel definitions for parbaked's auth tables.

parbaked owns the ``users`` table. Consumers wanting per-user app data should
add a related table keyed on ``users.id`` rather than extending this model —
SQLModel ``table=True`` subclassing is awkward.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlmodel import Field, SQLModel


class UserStatus(StrEnum):
    """Lifecycle states for a parbaked account."""

    pending = "pending"  # signed up, awaiting admin approval
    active = "active"    # approved, can log in
    rejected = "rejected"  # admin rejected — cannot log in


def _utcnow() -> datetime:
    return datetime.now(UTC)


class User(SQLModel, table=True):
    __tablename__ = "users"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    email: str = Field(unique=True, index=True, max_length=255)
    name: str = Field(max_length=255)
    password_hash: str
    status: UserStatus = Field(default=UserStatus.pending)
    created_at: datetime = Field(default_factory=_utcnow)
    approved_at: datetime | None = None
