"""Migration 0009: turn the idempotency index UNIQUE (#475 (1)).

Replaces the non-unique ``idx_jobs_idem`` from :mod:`._008_jobs_policy_idem`
with a *partial* UNIQUE index that enforces the dedupe contract at the
DB layer rather than purely in Python. Tester review on #473 caught the
race: :func:`parbaked.queue.enqueue` does a SELECT-then-INSERT inside
one ``Session``, but two concurrent ``enqueue(fn, idempotency_key="X")``
calls (two FastAPI request handlers on the same uvicorn worker, or a
route plus a ``BackgroundTasks`` enqueue) can both see the SELECT miss
and both INSERT before either commits — the non-unique index admits the
duplicate. With this migration in place, the second INSERT trips a
``sqlite3.IntegrityError`` and ``enqueue`` re-runs the dedupe lookup to
return the winner, which is the correctness guarantee the spec promised
all along.

The index is **partial** on purpose::

    CREATE UNIQUE INDEX idx_jobs_idem_unique
    ON _parbaked_jobs (function_ref, idempotency_key)
    WHERE idempotency_key IS NOT NULL
      AND status IN ('pending', 'running', 'done');

Two pieces of the spec fall out naturally from the ``WHERE`` clause:

- ``idempotency_key IS NOT NULL`` — a row that opted OUT of dedupe by
  not passing a key must NOT collide with any other row. SQLite's
  per-column NULL handling would technically permit duplicate NULLs in
  a unique index, but being explicit costs nothing and makes the intent
  unmistakable for anyone reading the schema (or porting it to Postgres
  during eject).
- ``status IN ('pending', 'running', 'done')`` — the spec is explicit
  that failed/cancelled rows do NOT immortalise the key (an operator
  who fixed the upstream may legitimately want to re-enqueue under the
  same key and get a fresh row). The partial predicate is exactly the
  same set of statuses :func:`parbaked.queue.enqueue` uses for its
  dedupe SELECT, so the Python-level check and the DB-level constraint
  agree by construction.

Why a new migration rather than mutating ``_008``: ``_008`` is in the
wild via v1.4.0a5, and forward-only migrations are the contract
(`docs/data-format-guarantees.md`). Mutating an applied migration would
mean operators who already booted a5 silently get the old index, while
fresh DBs get the new one — exactly the kind of "two DBs, different
shapes" hazard the migration runner is designed to prevent.

Pre-existing duplicates policy: **fail loud, don't paper over data.**
``CREATE UNIQUE INDEX`` against a table that already contains rows
violating the new constraint raises ``IntegrityError`` (SQLite spells
this as "UNIQUE constraint failed"). We catch that one specific
failure, log a clear warning naming the conflicting ``(function_ref,
idempotency_key)`` pair, and fall back to recreating the non-unique
index so the queue stays functional. The operator can then ``parbaked
jobs list`` to find + cancel the duplicates and re-run migrations to
graduate to the unique index. The alternative — silently cancelling
the older duplicates inside the migration — would be a sharper edge:
migrations that mutate data are harder to audit and a forgetful
operator might not notice rows had been retired underneath them. The
"fail loud" stance matches the rest of the migration chain's
preference for "refuse to corrupt rather than guess".
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError, OperationalError

logger = logging.getLogger("parbaked.migrations")


#: Statuses for which the partial unique constraint applies. Kept in
#: sync with :data:`parbaked.queue._IDEMPOTENT_STATUSES`; if either side
#: drifts the dedupe-vs-constraint asymmetry would re-open the race the
#: migration is meant to close.
_ACTIVE_STATUSES = ("pending", "running", "done")


def _build_unique_index_sql() -> str:
    """The partial UNIQUE index DDL.

    Pulled into a helper so the success path and the conflict-recovery
    log line below share one source of truth for the exact statement —
    if the operator runs into the loud-warning case, the log line
    reproduces the DDL verbatim so they can `sqlite3` into the DB and
    inspect what would have been created.
    """
    status_list = ", ".join(f"'{s}'" for s in _ACTIVE_STATUSES)
    return (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idem_unique "
        "ON _parbaked_jobs (function_ref, idempotency_key) "
        "WHERE idempotency_key IS NOT NULL "
        f"AND status IN ({status_list})"
    )


def _find_conflicting_pairs(conn: Connection) -> list[tuple[str, str, int]]:
    """Return ``(function_ref, idempotency_key, count)`` triples that
    already violate the new partial unique constraint.

    Used by the conflict-recovery path so the warning message can name
    the offending rows. Bounded by ``LIMIT 10`` because a pathological
    DB could in principle have thousands of duplicates and we don't
    want the migration to spend a minute formatting a log line.
    """
    status_list = ", ".join(f"'{s}'" for s in _ACTIVE_STATUSES)
    rows = conn.execute(
        text(
            "SELECT function_ref, idempotency_key, COUNT(*) AS n "
            "FROM _parbaked_jobs "
            "WHERE idempotency_key IS NOT NULL "
            f"AND status IN ({status_list}) "
            "GROUP BY function_ref, idempotency_key "
            "HAVING COUNT(*) > 1 "
            "ORDER BY n DESC "
            "LIMIT 10"
        )
    ).fetchall()
    return [(r[0], r[1], r[2]) for r in rows]


def up(conn: Connection) -> None:
    """Apply migration _009.

    Steps:

    1. ``DROP INDEX IF EXISTS idx_jobs_idem`` — the non-unique index
       from _008. Safe on fresh DBs (no-op) and on upgraded ones (the
       partial unique index supersedes it).
    2. Attempt ``CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idem_unique``
       with the partial predicate. On a clean DB this succeeds and we're
       done — concurrent enqueues are now atomic via the constraint.
    3. If step 2 trips an ``IntegrityError`` (pre-existing duplicates),
       log a loud WARNING naming the conflicting rows, and recreate the
       non-unique ``idx_jobs_idem`` index so the queue stays functional
       in degraded mode. The operator's next ``parbaked jobs list`` will
       show the duplicates; once they cancel the older ones they can
       force the migration runner to re-apply by clearing
       ``_parbaked_schema_version`` (or by writing a small one-off
       script). The version row is NOT advanced by the runner unless
       this function returns normally — so we DO return normally even
       in the degraded path; the alternative (re-raising) would block
       boot on a DB that's otherwise serviceable.
    """
    # Drop the old non-unique index. ``IF EXISTS`` makes this idempotent
    # on fresh DBs (the index was never created) and re-runs (the
    # CREATE below already supersedes it).
    conn.execute(text("DROP INDEX IF EXISTS idx_jobs_idem"))

    sql = _build_unique_index_sql()
    try:
        conn.execute(text(sql))
    except (IntegrityError, OperationalError) as exc:
        # SQLite raises ``OperationalError("index already exists")`` if
        # the unique index can't be built because of duplicate rows in
        # some driver paths; the ``IF NOT EXISTS`` clause should rule
        # that out but we belt-and-braces both. The actionable signal
        # for the operator is the names of the conflicting rows.
        conflicts = _find_conflicting_pairs(conn)
        formatted = (
            ", ".join(f"({r[0]!r}, key={r[1]!r}, count={r[2]})" for r in conflicts)
            or "(unable to enumerate — inspect _parbaked_jobs by hand)"
        )
        logger.warning(
            "Migration _009: cannot create UNIQUE partial index on "
            "_parbaked_jobs(function_ref, idempotency_key) because of "
            "%d pre-existing duplicate (function_ref, idempotency_key) "
            "pair(s) in active status. Conflicts: %s. Falling back to "
            "the non-unique index so the queue stays functional; the "
            "concurrent-enqueue dedupe race (#475) remains open until "
            "the duplicates are reconciled. Operator action: "
            "``parbaked jobs list``, cancel the older row(s) of each "
            "pair, then re-run migrations. Raw DDL the migration would "
            "have run: %s. Underlying error: %r",
            len(conflicts),
            formatted,
            sql,
            exc,
        )
        # Recreate the non-unique index so dedupe lookups still hit an
        # index rather than degenerating to a full-table scan.
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_jobs_idem "
                "ON _parbaked_jobs (function_ref, idempotency_key)"
            )
        )
