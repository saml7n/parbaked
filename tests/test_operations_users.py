"""Direct unit tests for :mod:`parbaked.operations.users` (#228).

The CLI ``parbaked users list`` command and the MCP ``tool_users_list``
tool both wrap :func:`list_users`. Pre-#228 each surface re-implemented
the ``select(User).order_by(...)`` query; the duplication was a small
drift risk and the kind of "we have three surfaces sharing logic by
coincidence" pattern #228 closes.

These tests exercise the operation directly against an in-memory DB —
no typer, no MCP, no FastAPI — so the contract holds independent of
the surface that calls it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlmodel import Session, SQLModel, create_engine

from parbaked.auth.models import User, UserStatus
from parbaked.operations.users import list_users


@pytest.fixture
def session() -> Session:
    """In-memory SQLite session with the parbaked schema applied."""
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    return Session(engine)


def _make_user(
    email: str,
    *,
    name: str | None = None,
    status: UserStatus = UserStatus.pending,
    created_at: datetime | None = None,
    email_verified_at: datetime | None = None,
) -> User:
    return User(
        id=uuid4(),
        email=email,
        name=name or email.split("@")[0].title(),
        password_hash="not-a-real-hash",
        status=status,
        created_at=created_at or datetime.now(UTC),
        email_verified_at=email_verified_at,
    )


def test_list_users_returns_empty_list_on_fresh_db(session: Session) -> None:
    """No signups yet → ``list_users`` returns ``[]``. Surfaces format
    that as "(no users yet)" (CLI) or ``{"users": []}`` (MCP).
    """
    assert list_users(session) == []


def test_list_users_newest_first(session: Session) -> None:
    """The ordering contract: most recent ``created_at`` at index 0.
    Admins scanning a beta want to see the latest signup first; both
    surfaces depend on the operation respecting that ordering.
    """
    now = datetime.now(UTC)
    older = _make_user("alice@example.com", created_at=now - timedelta(hours=2))
    middle = _make_user("bob@example.com", created_at=now - timedelta(hours=1))
    newest = _make_user("carol@example.com", created_at=now)
    session.add_all([older, middle, newest])
    session.commit()

    rows = list_users(session)

    assert [u.email for u in rows] == [
        "carol@example.com",
        "bob@example.com",
        "alice@example.com",
    ]


def test_list_users_returns_full_user_rows(session: Session) -> None:
    """The operation MUST return :class:`User` instances, not dicts —
    the typer table reads ``user.status.value``, ``user.email_verified_at``,
    etc., and the MCP wrapper does its own JSON projection. If the
    operation pre-projected, both surfaces would have to undo that.
    """
    verified_at = datetime.now(UTC)
    session.add(
        _make_user(
            "alice@example.com",
            name="Alice",
            status=UserStatus.active,
            email_verified_at=verified_at,
        )
    )
    session.commit()

    rows = list_users(session)

    assert len(rows) == 1
    user = rows[0]
    assert isinstance(user, User)
    assert user.email == "alice@example.com"
    assert user.name == "Alice"
    assert user.status is UserStatus.active
    assert user.email_verified_at is not None


def test_list_users_does_not_print(session: Session, capsys) -> None:
    """The operation MUST be silent — surfaces own the printing. If
    anything gets piped to stdout/stderr we'd contaminate MCP's
    JSON-RPC transport.
    """
    session.add(_make_user("alice@example.com"))
    session.commit()

    list_users(session)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
