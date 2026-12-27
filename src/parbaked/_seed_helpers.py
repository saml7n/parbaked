"""Fixture helpers shared by the kernel and standalone exports."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeVar
from unicodedata import normalize

from sqlalchemy import func
from sqlmodel import Session, SQLModel, select

if TYPE_CHECKING:
    from parbaked.auth.models import User

T = TypeVar("T", bound=SQLModel)


def ensure_user(
    session: Session,
    email: str,
    *,
    name: str = "",
    password: str = "password123",
    status: str = "active",
    verified: bool = True,
) -> tuple[User, bool]:
    """Find or create a fixture user by email without changing existing users."""
    from parbaked.auth.models import User, UserStatus
    from parbaked.auth.passwords import hash_password

    email = normalize("NFC", email.strip()).lower()
    user = session.exec(select(User).where(func.lower(User.email) == email)).one_or_none()
    if user is not None:
        return user, False
    resolved_status = UserStatus(status)
    password_hash = hash_password(password)
    now = datetime.now(UTC)
    user = User(
        email=email,
        name=name,
        password_hash=password_hash,
        status=resolved_status,
        created_at=now,
        email_verified_at=now if verified else None,
        approved_at=now if resolved_status == UserStatus.active else None,
    )
    session.add(user)
    session.flush()
    return user, True


def get_or_create(
    session: Session, model: type[T], *, defaults: dict[str, Any] | None = None, **lookup: Any
) -> tuple[T, bool]:
    """Find a row by its lookup fields, or create it with the supplied defaults."""
    instance = session.exec(select(model).filter_by(**lookup)).one_or_none()
    if instance is not None:
        return instance, False
    instance = model(**{**(defaults or {}), **lookup})
    session.add(instance)
    session.flush()
    return instance, True
