"""Migration 0012: persist single-use signup invites and login nonces."""

from sqlalchemy import text
from sqlalchemy.engine import Connection

from parbaked.auth.models import InviteLink
from parbaked.migrations._runner import existing_columns


def up(conn: Connection) -> None:
    if "magic_link_nonce" not in existing_columns(conn):
        conn.execute(
            text("ALTER TABLE users ADD COLUMN magic_link_nonce VARCHAR(64) NOT NULL DEFAULT ''")
        )
    InviteLink.__table__.create(conn, checkfirst=True)
