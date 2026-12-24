"""Shared user-view projection: tz-aware timestamps on every surface (#1009).

The missed sibling of the #1005 jobs-projection fix: the user-view
JSON shape was built inline at SIX sites (admin API view + list-item,
MCP show + list, CLI show + list) — byte-identical by docstring
contract, none tz-coercing, so all three surfaces emitted naive
``created_at`` / ``approved_at`` / ``revoked_at`` / ``email_verified_at``
for rows read back from SQLite. Same cure as #1005: ONE projection
(``parbaked.operations.users.user_view_dict`` / ``user_list_item_dict``),
``as_utc``-coerced, consumed everywhere. These tests pin the
projection's emission contract AND that all six consumer sites build
from it (the precondition that makes the fix reach every surface by
construction).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from parbaked.auth.models import User, UserStatus
from parbaked.operations.users import user_list_item_dict, user_view_dict


def _user(naive: bool) -> User:
    ts = datetime(2026, 1, 2, 3, 4, 5)
    if not naive:
        ts = ts.replace(tzinfo=UTC)
    return User(
        id=uuid.uuid4(),
        email="alice@example.com",
        name="Alice",
        password_hash="x",
        status=UserStatus.active,
        email_verified_at=ts,
        created_at=ts,
        approved_at=ts,
        revoked_at=ts,
    )


def test_user_view_dict_emits_tz_aware_for_naive_rows() -> None:
    """The SQLite read-back case: naive stored timestamps must emit
    ``+00:00`` on every timestamp field."""
    d = user_view_dict(_user(naive=True))
    for field in ("created_at", "approved_at", "revoked_at", "email_verified_at"):
        assert d[field] is not None, field
        assert d[field].endswith("+00:00"), (field, d[field])


def test_user_view_dict_idempotent_for_aware_rows() -> None:
    """Already-aware values (fresh in-session rows) pass through
    unchanged — coercion only re-attaches UTC to naive values."""
    d = user_view_dict(_user(naive=False))
    assert d["created_at"] == "2026-01-02T03:04:05+00:00"


def test_user_list_item_dict_is_the_view_dict_subset() -> None:
    """The list projection is exactly the six-field subset of the full
    view — the cross-surface field contract both shapes promise."""
    user = _user(naive=True)
    view = user_view_dict(user)
    item = user_list_item_dict(user)
    assert set(item) == {
        "id",
        "email",
        "name",
        "status",
        "email_verified",
        "created_at",
    }
    for k, v in item.items():
        assert view[k] == v, k


def test_all_six_sites_consume_the_shared_projection() -> None:
    """Source-level pin that the admin API, MCP, and CLI all build
    their user envelopes from the shared projection — a field add or
    format change reaches all three surfaces by construction, and the
    #1009 naive-emission class can't silently return at one site.
    """
    import inspect

    from parbaked import admin_api
    from parbaked.cli import users as cli_users
    from parbaked.mcp.tools import users as mcp_users

    # admin API binds the shared functions under its historical names.
    assert admin_api._user_view_dict is user_view_dict
    assert admin_api._user_list_item_dict is user_list_item_dict

    # MCP + CLI call them at their list/show sites.
    for mod, fns in (
        (mcp_users, ("tool_users_list", "tool_users_show")),
        (cli_users, ("list_users", "show_user")),
    ):
        for fname in fns:
            src = inspect.getsource(getattr(mod, fname))
            assert "_user_list_item_dict(" in src or "_user_view_dict(" in src, (
                f"{mod.__name__}.{fname} no longer consumes the shared user projection (#1009)"
            )
