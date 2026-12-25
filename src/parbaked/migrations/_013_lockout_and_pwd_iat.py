"""Migration 0013: persist account lockouts and password session generations."""

from sqlalchemy import text
from sqlalchemy.engine import Connection

from parbaked.migrations._runner import existing_columns


def up(conn: Connection) -> None:
    columns = existing_columns(conn)
    if "failed_login_attempts" not in columns:
        conn.execute(
            text("ALTER TABLE users ADD COLUMN failed_login_attempts INTEGER NOT NULL DEFAULT 0")
        )
    if "locked_until" not in columns:
        conn.execute(text("ALTER TABLE users ADD COLUMN locked_until DATETIME"))
    if "password_changed_at" not in columns:
        conn.execute(
            text(
                "ALTER TABLE users ADD COLUMN password_changed_at DATETIME NOT NULL "
                "DEFAULT '1970-01-01 00:00:00'"
            )
        )
    conn.execute(
        text(
            "UPDATE users SET password_changed_at = COALESCE(created_at, CURRENT_TIMESTAMP) "
            "WHERE password_changed_at = '1970-01-01 00:00:00'"
        )
    )
    # SQLite ADD COLUMN needs a constant default on existing tables.
    conn.execute(
        text(
            "CREATE TRIGGER IF NOT EXISTS users_password_changed_at_default "
            "AFTER INSERT ON users FOR EACH ROW "
            "WHEN NEW.password_changed_at = '1970-01-01 00:00:00' "
            "BEGIN "
            "UPDATE users SET password_changed_at = CURRENT_TIMESTAMP WHERE id = NEW.id; "
            "END"
        )
    )
