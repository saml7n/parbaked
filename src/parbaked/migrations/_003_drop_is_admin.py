"""Migration 0003: drop ``users.is_admin`` (#130).

v1.3 retired the multi-admin invite/claim plumbing that introduced
``is_admin`` in #38. Admin auth is now mode-conditional (magic-link in
email mode, shared password in no-email mode) and reads no per-user
flag at sign-in. The column is dead weight — drop it.

Forward-only, no downgrade. Existing rows survive: SQLite's
``ALTER TABLE DROP COLUMN`` rewrites the table preserving every other
column verbatim. The flag was never load-bearing on the login path so
no application invariant is violated by losing it.

Idempotent via PRAGMA — safe to re-run against fresh v1.3 DBs (which
were created at the post-drop shape by SQLModel ``create_all``) and
upgraded v1.2 DBs alike.

SQLite ``ALTER TABLE DROP COLUMN`` is supported from 3.35 (2021). The
parbaked baseline (Python 3.11+) ships with 3.40+ — well past the
floor.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection


def _existing_columns(conn: Connection) -> set[str]:
    rows = conn.execute(text("PRAGMA table_info(users)")).fetchall()
    return {row[1] for row in rows}


def up(conn: Connection) -> None:
    cols = _existing_columns(conn)
    if "is_admin" in cols:
        conn.execute(text("ALTER TABLE users DROP COLUMN is_admin"))
