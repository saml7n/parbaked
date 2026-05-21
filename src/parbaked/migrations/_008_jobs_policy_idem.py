"""Migration 0008: per-function policy + idempotency keys (#308 part 3 / #447).

Adds two nullable columns + one composite index to ``_parbaked_jobs``,
backing the a5 ergonomics work:

- ``policy_json`` — JSON-serialised :class:`parbaked.queue.JobPolicy`
  captured at enqueue time. Snapshot semantic: the worker reads the
  per-row policy, not the live ``@register(...)`` decoration, so
  changing the decorator between enqueue and pickup does NOT
  retroactively re-tune in-flight rows.
- ``idempotency_key`` — operator-supplied dedupe key. The :func:`enqueue`
  surface checks for an existing row with the same ``function_ref`` +
  ``idempotency_key`` whose status is non-terminal-failure (``pending``
  / ``running`` / ``done``) and returns the existing row instead of
  writing a duplicate. Failed / cancelled rows do NOT immortalise the
  key — the operator may want to re-run after fixing the underlying
  cause.

Idempotent — same PRAGMA-guarded shape as :mod:`._007_jobs_run_after`:

- Fresh DB → ``create_all`` already planted both columns from the
  updated :class:`parbaked.queue.JobRecord` model, this is a no-op.
- v1.4.0a4 DB (the a4 release shipped without the columns) → neither
  column exists yet, this migration adds them.
- Re-run → PRAGMA check sees the columns already present, no-op.

The composite index ``(function_ref, idempotency_key)`` is the
load-bearing piece for :func:`parbaked.queue.enqueue`'s dedupe lookup —
without it the lookup would degenerate into a full-table scan once the
queue grows. ``CREATE INDEX IF NOT EXISTS`` is naturally idempotent so
no PRAGMA guard is required around it.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection


def _jobs_columns(conn: Connection) -> set[str]:
    """Return the column names of ``_parbaked_jobs``.

    Mirrors the helper in :mod:`._007_jobs_run_after` — kept scoped to
    the jobs table so a future ``users`` migration's helper signature
    change can't drift this one.
    """
    rows = conn.execute(text("PRAGMA table_info(_parbaked_jobs)")).fetchall()
    return {row[1] for row in rows}


def up(conn: Connection) -> None:
    cols = _jobs_columns(conn)
    if "policy_json" not in cols:
        # TEXT (not VARCHAR(N)) because the JSON payload is small but
        # bounded by the dataclass field set, not by an arbitrary
        # column-length cap. SQLite stores TEXT inline; no advantage to
        # the VARCHAR ceiling for a serialised policy.
        conn.execute(
            text("ALTER TABLE _parbaked_jobs ADD COLUMN policy_json TEXT")
        )
    if "idempotency_key" not in cols:
        # VARCHAR(255) is the conventional dedupe-key shape — long
        # enough for the spec's recipes (``welcome-{user_id}``,
        # ``order-{uuid}``, ``housekeeping-{date}``) without inviting
        # operators to stuff a 64KB payload into the key field.
        conn.execute(
            text("ALTER TABLE _parbaked_jobs ADD COLUMN idempotency_key VARCHAR(255)")
        )
    # Composite index for the dedupe lookup in :func:`enqueue`. Both
    # columns are nullable; SQLite's index will skip rows where either
    # side is NULL during a ``WHERE function_ref=? AND idempotency_key=?``
    # query, which is the right behaviour — a row with ``idempotency_key
    # IS NULL`` is by definition not a dedupe candidate.
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS idx_jobs_idem "
            "ON _parbaked_jobs (function_ref, idempotency_key)"
        )
    )
