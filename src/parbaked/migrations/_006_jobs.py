"""Migration 0006: add ``_parbaked_jobs`` (#308 part 1 / #445).

Adds the durable + retrying job queue's persistence table.
:class:`parbaked.queue.JobRecord` is the SQLModel; the table is
created by ``SQLModel.metadata.create_all`` on a fresh DB, and the
``CREATE IF NOT EXISTS`` here is the explicit-step path for upgrades
that have an existing v1.3 / v1.4-pre-a3 DB without the new table.

The model column order is kept stable here so a hand-loading
operator (sqlite3 < schema.sql, restored CSV) reproduces the same
shape ``create_all`` emits. Lengths come from the model's
``Field(max_length=...)`` declarations.

Idempotent — same contract as the earlier migrations (#205 / #424):

- Fresh DB → ``create_all`` already planted the table, this is a no-op.
- v1.4-pre-a3 DB → the table doesn't exist yet, this migration creates it.
- Re-run of this migration → no-op.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection


def up(conn: Connection) -> None:
    # ``CREATE TABLE IF NOT EXISTS`` is the upgrade path; a fresh DB
    # gets the table from ``SQLModel.metadata.create_all`` ahead of
    # the migration runner. The column types mirror the JobRecord
    # model's Field declarations — keep them in sync if the model
    # gains a column (additive only per the data-format guarantees;
    # renames / removes are major-version moves).
    conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS _parbaked_jobs ("
            "id INTEGER PRIMARY KEY, "
            "function_ref VARCHAR(512) NOT NULL, "
            "args_json TEXT NOT NULL, "
            "enqueued_at TIMESTAMP NOT NULL, "
            "attempts INTEGER NOT NULL DEFAULT 0, "
            "status VARCHAR(16) NOT NULL DEFAULT 'pending', "
            "last_error VARCHAR(500), "
            "started_at TIMESTAMP, "
            "completed_at TIMESTAMP"
            ")"
        )
    )
