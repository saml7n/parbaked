"""Migration 0007: add ``_parbaked_jobs.run_after`` (#308 part 2 / #446).

Adds the optional ISO 8601 scheduling column that backs the
``enqueue(fn, run_after=<datetime>)`` recipe from the durable queue's
a4 visibility + scheduling work. A row with ``run_after`` set is held
out of the worker's pickup query until ``run_after <= now()`` — see
:meth:`parbaked.queue.JobWorker._is_run_after_satisfied`.

Idempotent — same PRAGMA-guarded shape as :mod:`._001_v08_columns`:

- Fresh DB → ``create_all`` already planted the column from the
  updated :class:`parbaked.queue.JobRecord` model, this is a no-op.
- v1.4.0a3 DB (the a3 release shipped without ``run_after``) → the
  column doesn't exist yet, this migration adds it.
- Re-run → PRAGMA check sees the column already present, no-op.

We PRAGMA-check rather than catching ``OperationalError`` on the ALTER
so the path is observable to anyone tailing the migration log — same
discipline migration ``_001`` follows for ``revoked_at`` and the rest
of the chain follows for their column adds.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection


def _jobs_columns(conn: Connection) -> set[str]:
    """Return the column names of ``_parbaked_jobs``.

    Mirrors :func:`parbaked.migrations._runner.existing_columns` (which
    is hard-coded for the ``users`` table) — we keep this scoped to the
    jobs table so the helper can't drift when a future ``users``
    migration changes the runner's helper signature.
    """
    rows = conn.execute(text("PRAGMA table_info(_parbaked_jobs)")).fetchall()
    return {row[1] for row in rows}


def up(conn: Connection) -> None:
    cols = _jobs_columns(conn)
    if "run_after" not in cols:
        # Stored as TIMESTAMP (matches the existing time columns on the
        # table). SQLite stores TIMESTAMP as ISO 8601 text via the
        # SQLAlchemy adapter, so the round-trip with the Python
        # ``datetime`` on :class:`JobRecord.run_after` stays type-safe
        # — same shape as ``started_at`` / ``completed_at``.
        conn.execute(
            text("ALTER TABLE _parbaked_jobs ADD COLUMN run_after TIMESTAMP")
        )
