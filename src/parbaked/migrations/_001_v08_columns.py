"""Migration 0001: add the columns v0.8 introduced.

Brings a v0.7 ``users`` table up to the v0.8 schema:

- ``revoked_at TIMESTAMP`` (#37)
- ``google_sub VARCHAR`` (#41) + unique index

Idempotent — safe to run against a DB that already has the columns
(virgin v0.9+ installs, or v0.8 deployments upgrading). We check
``PRAGMA table_info`` rather than catching duplicate-column errors so
the operation is observable to anyone tailing the migration log.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection


def _existing_columns(conn: Connection) -> set[str]:
    rows = conn.execute(text("PRAGMA table_info(users)")).fetchall()
    return {row[1] for row in rows}


def up(conn: Connection) -> None:
    cols = _existing_columns(conn)
    if "revoked_at" not in cols:
        conn.execute(text("ALTER TABLE users ADD COLUMN revoked_at TIMESTAMP"))
    if "google_sub" not in cols:
        conn.execute(text("ALTER TABLE users ADD COLUMN google_sub VARCHAR"))
        # SQLAlchemy doesn't surface a "CREATE INDEX IF NOT EXISTS"
        # helper portably; SQLite supports the syntax directly.
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "ix_users_google_sub ON users(google_sub)"
            )
        )
