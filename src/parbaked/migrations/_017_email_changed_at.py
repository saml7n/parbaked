"""Migration 0017: record the last verified address change."""

from sqlalchemy import text
from sqlalchemy.engine import Connection

from parbaked.migrations._runner import existing_columns


def up(conn: Connection) -> None:
    if "email_changed_at" not in existing_columns(conn):
        conn.execute(text("ALTER TABLE users ADD COLUMN email_changed_at DATETIME"))
