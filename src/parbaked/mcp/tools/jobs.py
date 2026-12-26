"""``tool_jobs_*`` family — list / retry / cancel / purge (#760 split).

Pre-#760 these lived inside ``parbaked.mcp.server``; the split moves
the definitions here. ``server.py`` re-exports each so
``from parbaked.mcp.server import tool_jobs_list`` (etc.) still
resolves.

The ``_VALID_JOBS_LIST_STATUSES`` constant is only used by
``tool_jobs_list``, so it sits beside the definition.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field, ValidationError
from sqlalchemy.exc import InvalidRequestError as _InvalidRequestError

from parbaked.mcp._shared import with_config_error_envelope
from parbaked.operations.recurring_jobs import recurring_jobs_operation

_VALID_JOBS_LIST_STATUSES = frozenset(
    {
        "pending",
        "running",
        "done",
        "failed",
        "cancelled",
    }
)


# Mirrors :data:`parbaked.cli.jobs._CORRUPT_ROW_EXC` — kept in sync so
# the CLI and MCP surfaces collapse the same row-deserialisation
# family at their respective ``session.exec`` / ``session.get`` sites
# (#896). ``ValueError`` is the headline shape from TESTER's C5
# reproducer (SQLAlchemy's ``str_to_datetime`` processor raises plain
# ``ValueError`` for a bad ISO timestamp); ``ValidationError`` and
# ``InvalidRequestError`` are held defensively for the other shapes
# the issue text names. See the CLI module for the empirical
# verification on the a3 wheel.
_CORRUPT_ROW_EXC = (ValueError, ValidationError, _InvalidRequestError)


def _corrupt_row_envelope(exc: Exception, *, verb: str) -> dict[str, Any]:
    """Build the MCP envelope for a ``_parbaked_jobs`` row corruption.

    Mirrors :func:`parbaked.cli.jobs._corrupt_row_error` byte-for-byte
    so the CLI and MCP surfaces emit textually-identical recovery
    wording for the same corruption — agents grepping either surface
    match the same string. ``verb`` differentiates the four tool
    surfaces in the prose (``list`` / ``retry`` / ``cancel`` /
    ``purge``).
    """
    return {
        "ok": False,
        "error": (
            f"_parbaked_jobs row failed to deserialise during jobs "
            f"{verb} — likely off-band row corruption (hand-edited "
            f"DB or raw SQL write). Open the DB directly to inspect: "
            f'`sqlite3 parbaked.db "SELECT * FROM _parbaked_jobs"`. '
            f"Underlying error: {type(exc).__name__}: {exc}"
        ),
    }


def _recurring_operation(
    verb: str, *, paused: bool | None = None, key: str | None = None
) -> dict[str, Any]:
    from parbaked.cli._db import open_engine
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project(f"jobs {verb}")
    return recurring_jobs_operation(open_engine, paused=paused, key=key)


@with_config_error_envelope
def tool_jobs_recurring() -> dict[str, Any]:
    return _recurring_operation("recurring")


@with_config_error_envelope
def tool_jobs_pause(key: Annotated[str, Field(strict=True)]) -> dict[str, Any]:
    return _recurring_operation("pause", paused=True, key=key)


@with_config_error_envelope
def tool_jobs_resume(key: Annotated[str, Field(strict=True)]) -> dict[str, Any]:
    return _recurring_operation("resume", paused=False, key=key)


@with_config_error_envelope
def tool_jobs_list(status: str | None = None) -> dict[str, Any]:
    """Return every row of ``_parbaked_jobs`` as structured JSON (#445).

    Mirrors ``parbaked jobs list --json`` — same ``{"ok": True,
    "jobs": [...]}`` envelope, same per-row fields. The CLI and MCP
    surfaces share :func:`parbaked.queue._record_to_dict` so a future
    column addition lands in both surfaces in lockstep.

    ``status`` narrows the result to a single lifecycle bucket
    (``pending`` / ``running`` / ``done`` / ``failed`` / ``cancelled``).
    ``None`` (the default) returns every row. The filter mirrors the
    CLI ``--status`` flag added in #487 — pre-#497 the MCP surface
    silently lacked the option even though the CLI advertised
    "byte-for-byte interchangeable" in its own help text. An unknown
    status returns the same error-envelope shape every other
    validation failure uses.
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project("jobs list")
    # #676: type-guard ``status`` up front. Pre-fix, ``tool_jobs_list(42)``
    # leaked a raw SQLAlchemy ``InvalidRequestError`` from the
    # ``JobRecord.status == status`` filter (same #661 family, different
    # exception type — #661 excluded the jobs tools because their leak
    # shape was ``InvalidRequestError``, not ``TypeError`` / ``AttributeError``).
    if status is not None and not isinstance(status, str):
        return {
            "ok": False,
            "error": f"status must be a str, got {type(status).__name__}",
        }
    if status is not None and status not in _VALID_JOBS_LIST_STATUSES:
        return {
            "ok": False,
            "error": (
                f"unknown status {status!r}. Allowed: pending, running, done, failed, cancelled."
            ),
        }
    from sqlalchemy.exc import OperationalError
    from sqlmodel import select

    from parbaked.cli._db import open_session
    from parbaked.queue import JobRecord, _load_job_records, _record_to_dict

    session = next(open_session())
    try:
        query = select(JobRecord)
        if status is not None:
            query = query.where(JobRecord.status == status)
        rows = _load_job_records(session, query.order_by(JobRecord.enqueued_at))
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return {
                "ok": False,
                "error": (
                    "_parbaked_jobs table not initialized — run `parbaked dev` "
                    "once to apply migrations"
                ),
            }
        raise
    except _CORRUPT_ROW_EXC as exc:
        # #896 — off-band row corruption (raw-sqlite tampering of
        # ``_parbaked_jobs``) used to leak a ``ValueError`` /
        # ``ValidationError`` / ``InvalidRequestError`` traceback. Route
        # through the shared row-corruption envelope. Same family-
        # collapse as the CLI ``jobs list`` site (#896).
        return _corrupt_row_envelope(exc, verb="list")
    except (TypeError, AttributeError) as exc:
        # Defence-in-depth — same #676 rationale as ``tool_jobs_retry``.
        # ``InvalidRequestError`` was moved to ``_CORRUPT_ROW_EXC`` in
        # #896; the #676 typeguard kept ``TypeError`` /
        # ``AttributeError`` as catches for the type-error family.
        return {"ok": False, "error": f"jobs list failed: {exc}"}
    return {
        "ok": True,
        "jobs": [_record_to_dict(row) for row in rows],
    }


@with_config_error_envelope
def tool_jobs_retry(id: Annotated[int, Field(strict=True)]) -> dict[str, Any]:
    """Reset a terminal-status job back to ``pending`` (#446).

    Mirrors ``parbaked jobs retry`` byte-for-byte: same envelope shape
    (``{"ok": True, "id": N, "status": "pending", "changed": True,
    "previous_status": "..."}``), same semantics (``done`` / ``failed``
    / ``cancelled`` are retryable; ``running`` is rejected; ``pending``
    is an idempotent no-op).

    Calls into :func:`parbaked.queue.retry_job` so the CLI and MCP
    surfaces can't drift — same precedent as ``tool_users_approve``
    sharing :func:`parbaked.operations.users.approve_user` (#228 / #356 /
    #427).
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project("jobs retry")
    # #676: type-guard ``id`` up front. Pre-fix, ``tool_jobs_retry(None)``
    # / ``tool_jobs_retry("abc")`` leaked a raw SQLAlchemy
    # ``InvalidRequestError`` from ``session.get(JobRecord, id)`` instead
    # of the standard envelope (same #661 family). ``bool`` is rejected
    # explicitly so ``True``/``False`` don't silently coerce to ``1``/``0``.
    if isinstance(id, bool) or not isinstance(id, int):
        return {
            "ok": False,
            "error": f"id must be an int, got {type(id).__name__}",
        }
    from sqlalchemy.exc import OperationalError

    from parbaked.cli._db import open_engine
    from parbaked.queue import retry_job

    engine = open_engine()
    try:
        return retry_job(id, engine)
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return {
                "ok": False,
                "error": (
                    "_parbaked_jobs table not initialized — run "
                    "`parbaked dev` once to apply migrations"
                ),
            }
        raise
    except OverflowError:
        # #725: an out-of-range id (huge int) overflows SQLite's INTEGER
        # binding. Surface the standard envelope instead of leaking the
        # raw traceback. Mirrors the #718 CLI fix on the MCP side; same
        # envelope-discipline family as #661 / #676. Split out of the
        # ``(OverflowError, ValueError)`` tuple in #896 so the
        # ValueError branch can route through the row-corruption
        # envelope below (the two cases diverge: id-out-of-range vs
        # row-deserialise-failure).
        return {"ok": False, "error": f"job id {id} is out of range"}
    except _CORRUPT_ROW_EXC as exc:
        # #896 — off-band corruption of the ``_parbaked_jobs`` row this
        # retry would touch leaked a raw row-decoder traceback. Route
        # through the shared row-corruption envelope. Mirrors the CLI
        # ``jobs retry`` site.
        return _corrupt_row_envelope(exc, verb="retry")
    except (TypeError, AttributeError) as exc:
        # Defence-in-depth in case a non-int slips past the typeguard
        # (e.g. a subclass that satisfies ``isinstance(int)`` but breaks
        # SQLAlchemy's PK lookup). Same #661 envelope discipline.
        # ``InvalidRequestError`` was moved to ``_CORRUPT_ROW_EXC`` in
        # #896 — those leaks were specifically the oversized-string /
        # row-deserialise family the issue named.
        return {"ok": False, "error": f"jobs retry failed: {exc}"}


@with_config_error_envelope
def tool_jobs_cancel(id: Annotated[int, Field(strict=True)]) -> dict[str, Any]:
    """Mark a pending job as cancelled (#446).

    Mirrors ``parbaked jobs cancel`` — same envelope, same semantics
    (only ``pending`` rows are cancellable; everything else is
    rejected with a clear error). Shares the
    :func:`parbaked.queue.cancel_job` implementation with the CLI.
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project("jobs cancel")
    # #676: type-guard ``id`` up front. Same #661 family as
    # ``tool_jobs_retry`` — a non-int leaked ``InvalidRequestError`` from
    # the ``session.get(JobRecord, id)`` PK lookup.
    if isinstance(id, bool) or not isinstance(id, int):
        return {
            "ok": False,
            "error": f"id must be an int, got {type(id).__name__}",
        }
    from sqlalchemy.exc import OperationalError

    from parbaked.cli._db import open_engine
    from parbaked.queue import cancel_job

    engine = open_engine()
    try:
        return cancel_job(id, engine)
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return {
                "ok": False,
                "error": (
                    "_parbaked_jobs table not initialized — run "
                    "`parbaked dev` once to apply migrations"
                ),
            }
        raise
    except OverflowError:
        # #725: huge-int id overflows SQLite INTEGER binding. Same
        # envelope-discipline family as #661 / #676; mirrors the #718
        # CLI fix on the MCP side. Split out of the
        # ``(OverflowError, ValueError)`` tuple in #896 — see
        # ``tool_jobs_retry`` for the reasoning.
        return {"ok": False, "error": f"job id {id} is out of range"}
    except _CORRUPT_ROW_EXC as exc:
        # #896 — off-band corruption of the ``_parbaked_jobs`` row this
        # cancel would touch leaked a raw row-decoder traceback. Same
        # family-collapse as ``tool_jobs_retry`` above.
        return _corrupt_row_envelope(exc, verb="cancel")
    except (TypeError, AttributeError) as exc:
        # Defence-in-depth — same rationale as ``tool_jobs_retry``.
        # ``InvalidRequestError`` moved to ``_CORRUPT_ROW_EXC`` in #896.
        return {"ok": False, "error": f"jobs cancel failed: {exc}"}


@with_config_error_envelope
def tool_jobs_purge(
    status: str | None = None,
    older_than: str = "7d",
    include_corrupt: bool = False,
) -> dict[str, Any]:
    """Delete terminal-status rows older than a cutoff (#446).

    Mirrors ``parbaked jobs purge``. ``status`` is a comma-separated
    list of terminal statuses (``done`` / ``failed`` / ``cancelled``);
    ``None`` (the default) means ``done,failed`` — ``cancelled`` is
    deliberately not swept unless an operator explicitly opts in, so
    the audit trail of "things I asked to stop" isn't silently wiped.

    ``older_than`` parses the same ``Nd`` / ``Nh`` shapes the CLI
    accepts. Returns ``{"ok": True, "deleted": N, "statuses": [...],
    "cutoff": "...", "corrupt_skipped": K, "corrupt_deleted": M}`` on
    success, ``{"ok": False, "error": "..."}`` on a parse or filter
    rejection.

    ``include_corrupt`` (default ``False``) controls handling of
    corrupt-timestamp terminal rows — rows whose ``completed_at``
    failed to parse as ISO 8601 (a raw-sqlite hand-edit etc.). Pre-#968
    those rows were silently skipped by the SQL string-vs-datetime
    cutoff comparison and only removable via manual SQL; now they're
    surfaced as ``corrupt_skipped`` by default, and
    ``include_corrupt=True`` deletes them by id (count lands in
    ``corrupt_deleted``). Sibling-fix of #913 / #952 on the purge path.
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project("jobs purge")
    # #676: type-guard ``status`` and ``older_than`` up front. Pre-fix,
    # ``tool_jobs_purge(status=42)`` leaked raw ``AttributeError`` from
    # ``status.split(",")`` and ``tool_jobs_purge(older_than=None)``
    # leaked raw ``TypeError`` from inside ``parse_older_than`` (same
    # #661 family).
    if status is not None and not isinstance(status, str):
        return {
            "ok": False,
            "error": f"status must be a str, got {type(status).__name__}",
        }
    if not isinstance(older_than, str):
        return {
            "ok": False,
            "error": f"older_than must be a str, got {type(older_than).__name__}",
        }
    # #968: same type-guard family as ``status`` / ``older_than`` —
    # an agent calling ``tool_jobs_purge(include_corrupt="yes")``
    # otherwise leaks the truthy-string footgun (any non-empty string
    # is ``True``). Reject up front with a clear error envelope.
    if not isinstance(include_corrupt, bool):
        return {
            "ok": False,
            "error": (f"include_corrupt must be a bool, got {type(include_corrupt).__name__}"),
        }
    from sqlalchemy.exc import OperationalError

    from parbaked.cli._db import open_engine
    from parbaked.queue import parse_older_than, purge_jobs

    try:
        older_than_seconds = parse_older_than(older_than)
    except (OverflowError, ValueError) as exc:
        # #725: a huge ``older_than`` value parses fine in Python
        # (arbitrary-precision ints) but overflows ``timedelta`` later.
        # Mirrors the #718 CLI fix on the MCP side.
        return {
            "ok": False,
            "error": str(exc) or "older_than out of range; use <= 36500d (100 years)",
        }

    if status is not None:
        raw_statuses = {s.strip() for s in status.split(",") if s.strip()}
        if not raw_statuses:
            return {
                "ok": False,
                "error": "status was empty after splitting on commas",
            }
        statuses = frozenset(raw_statuses)
    else:
        statuses = None

    engine = open_engine()
    try:
        return purge_jobs(
            engine,
            statuses=statuses,
            older_than_seconds=older_than_seconds,
            include_corrupt=include_corrupt,
        )
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return {
                "ok": False,
                "error": (
                    "_parbaked_jobs table not initialized — run "
                    "`parbaked dev` once to apply migrations"
                ),
            }
        raise
    except OverflowError:
        # #725: huge ``older_than`` overflows ``timedelta(seconds=...)``
        # inside ``purge_jobs``. Surface the standard envelope instead
        # of the raw traceback. Mirrors the #718 CLI fix on the MCP side.
        # Split out of the ``(OverflowError, ValueError)`` tuple in #896.
        return {
            "ok": False,
            "error": "older_than out of range; use <= 36500d (100 years)",
        }
    except _CORRUPT_ROW_EXC as exc:
        # #896 — ``purge_jobs`` materialises the candidate rows so the
        # ``delete(row)`` loop has IDs to drop; any one of them could
        # trip the row-deserialisation family. Same envelope as the
        # CLI ``jobs purge`` site.
        return _corrupt_row_envelope(exc, verb="purge")
    except (TypeError, AttributeError) as exc:
        # Defence-in-depth — same rationale as ``tool_jobs_retry``.
        # ``InvalidRequestError`` moved to ``_CORRUPT_ROW_EXC`` in #896.
        return {"ok": False, "error": f"jobs purge failed: {exc}"}
