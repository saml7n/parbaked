"""Migration 0014: add ``_parbaked_api_keys`` table for per-user API keys (#1028)."""

from sqlalchemy.engine import Connection

from parbaked.auth.models import ApiKey


def up(conn: Connection) -> None:
    ApiKey.__table__.create(conn, checkfirst=True)
