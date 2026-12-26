"""Migration 0016: add ``_parbaked_worker_heartbeat`` table for worker liveness (#701)."""

from sqlalchemy.engine import Connection

from parbaked.queue import WorkerHeartbeat


def up(conn: Connection) -> None:
    WorkerHeartbeat.__table__.create(conn, checkfirst=True)
