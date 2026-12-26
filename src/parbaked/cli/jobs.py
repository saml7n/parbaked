"""``parbaked jobs <sub-command>`` — inspect + intervene on the durable queue.

a3 (#445) shipped the read-only ``list`` verb so an operator could see
what's pending / running / done / failed. a4 (#446) adds the
intervention surface: ``retry`` resets a terminal-status row to pending
with a fresh attempt budget; ``cancel`` flips a pending row to a new
``cancelled`` terminal status so the worker skips it; ``purge`` deletes
old terminal rows so the table stays bounded.

The operations themselves live in :mod:`parbaked.queue` so the CLI and
the MCP surface (:mod:`parbaked.mcp.server`) call into one source of
truth — same precedent set by ``parbaked.operations.users.approve_user``
for the user CLI / MCP / dashboard parity (#228 / #356).

Mirrors the ``parbaked users <sub-command>`` shape so the surface feels
familiar — same ``--json`` flag, same envelope shape, same rich-table
default output.
"""

from __future__ import annotations

import json as _json
import sys as _sys

import typer
from pydantic import ValidationError
from rich.markup import escape as _rich_escape
from rich.table import Table
from sqlalchemy.exc import InvalidRequestError, OperationalError
from sqlmodel import select

from parbaked.cli._console import console, error, info
from parbaked.cli._db import open_engine, open_session
from parbaked.cli._project import NoDoubleSuggestionGroup, require_in_project
from parbaked.operations.recurring_jobs import recurring_jobs_operation
from parbaked.queue import (
    JobRecord,
    _load_job_records,
    _record_to_dict,
)
from parbaked.queue import (
    cancel_job as _cancel_job,
)
from parbaked.queue import (
    parse_older_than as _parse_older_than,
)
from parbaked.queue import (
    purge_jobs as _purge_jobs,
)
from parbaked.queue import (
    retry_job as _retry_job,
)

jobs_app = typer.Typer(
    help="Inspect the durable job queue.",
    no_args_is_help=True,
    # ``-h`` mirrors ``--help`` on this group too — convention across
    # every other parbaked subcommand group.
    context_settings={"help_option_names": ["-h", "--help"]},
    # Suppress the doubled "Did you mean X?" on subgroup-level typos
    # (#557) — see :class:`parbaked.cli._project.NoDoubleSuggestionGroup`.
    cls=NoDoubleSuggestionGroup,
)


_VALID_STATUS_FILTERS = frozenset(
    {
        "pending",
        "running",
        "done",
        "failed",
        "cancelled",
    }
)


# Family of exceptions that can fire when SQLAlchemy materialises a
# ``_parbaked_jobs`` row whose on-disk data was corrupted off the
# normal in-band write path (a raw-sqlite ``INSERT`` / hand-edit).
# Per [[feedback-structural-over-spot-fix]] — collapse the whole
# row-deserialisation-failure family at one catch site rather than
# spot-fixing each shape (#896).
#
# Concretely (verified empirically on a3 wheel under
# pydantic 2.13 / sqlalchemy 2.0):
#
# - ``ValueError`` — bad ISO timestamp in ``enqueued_at`` /
#   ``started_at`` / ``completed_at`` / ``run_after`` leaks from
#   SQLAlchemy's ``str_to_datetime`` cyextension processor. This is
#   the headline shape from TESTER's C5 reproducer; the issue text
#   calls it ``pydantic.ValidationError`` but the actual leak is
#   built-in ``ValueError`` (sqlalchemy raises before pydantic gets
#   a turn).
# - ``ValidationError`` — pydantic v2 type-validation failure on
#   field shapes the sqlalchemy decoder lets through (e.g. an
#   integer where a string is expected for ``function_ref``). Held
#   defensively in case a future SQLAlchemy version starts routing
#   row materialisation through ``model_validate``.
# - ``InvalidRequestError`` — sqlalchemy session decoder leak on
#   oversized / pathological string columns (TESTER's C6 shape).
# - ``OperationalError`` — the existing "no such table" case kept
#   first so its specific recovery hint still fires; everything
#   else falls into the generic corruption envelope.
_CORRUPT_ROW_EXC = (ValueError, ValidationError, InvalidRequestError)


def _corrupt_row_error(exc: Exception) -> str:
    """Build the friendly envelope string for a row-corruption failure.

    Shared across ``jobs list`` / ``retry`` / ``cancel`` / ``purge`` so
    every CLI surface emits the same recovery wording when a
    ``_parbaked_jobs`` row's on-disk data doesn't deserialise. The
    advice (open SQLite directly + inspect / fix) is the only path
    available — parbaked can't auto-repair a hand-edited row.

    Mirrors the :class:`MigrationStateCorrupt` discipline from
    ``_current_version`` (#807 / #850 / a31 #12) — same family of
    corruption-envelope hardening, just at the jobs surface.
    """
    return (
        "_parbaked_jobs row failed to deserialise — likely off-band "
        "row corruption (hand-edited DB or raw SQL write). Open the "
        'DB directly to inspect: `sqlite3 parbaked.db "SELECT * FROM '
        f'_parbaked_jobs"`. Underlying error: {type(exc).__name__}: '
        f"{exc}"
    )


@jobs_app.command("list")
def list_jobs(
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON structure the MCP `jobs_list` tool returns.",
    ),
    status: str | None = typer.Option(
        None,
        "--status",
        help=(
            "Filter to one status: pending, running, done, failed, "
            "or cancelled. Default: all statuses."
        ),
    ),
) -> None:
    """Print every row in ``_parbaked_jobs`` ordered by enqueue time.

    Default output is a rich table — colour-coded status, truncated
    error column, signup-style ISO timestamps. ``--json`` emits the
    exact ``{"ok": true, "jobs": [...]}`` envelope the MCP
    ``tool_jobs_list`` returns so the CLI and MCP surfaces stay
    lockstep — same keys, same value types, byte-for-byte
    interchangeable for any consumer that ``jq``'s either.

    ``--status <s>`` narrows the output to a single lifecycle bucket —
    operators chasing failed jobs don't have to grep through the rest.

    On a fresh project that's never been booted (no
    ``_parbaked_jobs`` table yet), surface a friendly hint instead of
    a raw SQLAlchemy traceback — same translation
    ``parbaked users list`` does for the same class of error.

    Run outside a parbaked project (no ``parbaked.toml`` in cwd) →
    the standard "No parbaked.toml found" error rather than the
    misleading "table not initialised" one.
    """
    require_in_project("jobs list", as_json=as_json)
    if status is not None and status not in _VALID_STATUS_FILTERS:
        # Align wording with the MCP ``tool_jobs_list`` envelope so the
        # CLI ``--json`` and MCP responses are textually identical for
        # the same input — agents grepping either surface match the
        # same string. Tester filed as #516.
        msg = f"unknown status {status!r}. Allowed: pending, running, done, failed, cancelled."
        if as_json:
            print(_json.dumps({"ok": False, "error": msg}), file=_sys.stderr)
            raise typer.Exit(1)
        error(msg)
        raise typer.Exit(1)
    session = next(open_session(as_json=as_json))
    try:
        query = select(JobRecord)
        if status is not None:
            query = query.where(JobRecord.status == status)
        rows = _load_job_records(session, query.order_by(JobRecord.enqueued_at))
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            if as_json:
                print(
                    _json.dumps(
                        {
                            "ok": False,
                            "error": (
                                "_parbaked_jobs table not initialized — run "
                                "`parbaked dev` once to apply migrations"
                            ),
                        }
                    ),
                    file=_sys.stderr,
                )
                raise typer.Exit(1) from exc
            error(
                "_parbaked_jobs table not initialized — run "
                "`parbaked dev` once to apply migrations."
            )
            raise typer.Exit(1) from exc
        raise
    except _CORRUPT_ROW_EXC as exc:
        # #896 — off-band row corruption (raw-sqlite tampering of
        # ``_parbaked_jobs``) used to leak the underlying ``ValueError``
        # / ``ValidationError`` / ``InvalidRequestError`` traceback to
        # stderr. Surface the same friendly-envelope shape the
        # ``no such table`` branch above uses. Same family as #12 /
        # a31's ``_current_version`` widening — collapse the whole
        # row-deserialisation-failure family at one catch site rather
        # than spot-fixing each corruption shape.
        msg = _corrupt_row_error(exc)
        if as_json:
            print(
                _json.dumps({"ok": False, "error": msg}),
                file=_sys.stderr,
            )
            raise typer.Exit(1) from exc
        error(msg)
        raise typer.Exit(1) from exc

    if as_json:
        # Mirror ``tool_jobs_list``'s envelope exactly. Use plain
        # ``print`` rather than ``console.print`` so rich's
        # terminal-width line-wrapping doesn't break
        # ``parbaked jobs list --json | jq`` on narrow terminals / CI.
        payload = {
            "ok": True,
            "jobs": [_record_to_dict(row) for row in rows],
        }
        print(_json.dumps(payload, indent=2))
        return

    if not rows:
        info("(no jobs yet)")
        return

    # Rich table for legibility — colour-codes status, truncates
    # ``last_error`` so a stack-trace-style repr doesn't blow the table
    # width. Falls back to plain ASCII when stdout is piped (the
    # CliRunner used by tests captures non-TTY output, so substring
    # assertions on the rendered text keep working).
    table = Table(
        title=None,
        header_style="bold",
        show_lines=False,
        pad_edge=False,
    )
    table.add_column("ID", justify="right")
    table.add_column("STATUS", style="cyan")
    table.add_column("ATTEMPTS", justify="right")
    table.add_column("FUNCTION")
    table.add_column("ENQUEUED")
    table.add_column("LAST ERROR")
    for row in rows:
        status_value = row.status
        if status_value == "done":
            status_cell = f"[green]{status_value}[/green]"
        elif status_value == "failed":
            status_cell = f"[red]{status_value}[/red]"
        elif status_value == "running":
            status_cell = f"[blue]{status_value}[/blue]"
        else:
            status_cell = f"[yellow]{status_value}[/yellow]"
        enqueued = row.enqueued_at.strftime("%Y-%m-%d %H:%M")
        last_error = (row.last_error or "")[:60]
        # Escape user-supplied / repr-style values so rich doesn't
        # render an exception message containing ``[red]...[/red]``
        # as styled markup — same #221 discipline the users table
        # already lives by.
        table.add_row(
            str(row.id),
            status_cell,
            str(row.attempts),
            _rich_escape(row.function_ref),
            enqueued,
            _rich_escape(last_error),
        )
    console.print(table)


def _emit_envelope(envelope: dict, *, as_json: bool, success_template: str | None = None) -> None:
    """Render an ops-shared envelope to stdout in CLI or JSON mode.

    Centralises the ``--json`` printing + the human-friendly fallback
    so ``retry`` / ``cancel`` / ``purge`` all surface results the same
    way. ``success_template`` is a printf-style string interpolated
    against the envelope for the human path; the JSON path is the
    envelope verbatim regardless of the template. On failure we
    always echo ``envelope["error"]`` and exit non-zero — same shape
    the user commands use.

    Stream discipline (#643, extends #627): under ``--json``, success
    envelopes go to stdout, error envelopes go to stderr. Keeps
    ``parbaked jobs <verb> --json | jq`` from choking on error output
    that ``jq`` would otherwise try to parse.

    RC discipline (#11, Sam 2026-05-25 RC-parity sweep): when the
    envelope carries ``ok: false`` we ALWAYS ``raise typer.Exit(1)``
    regardless of ``as_json`` so an agent branching on ``$?`` after
    ``parbaked jobs retry/cancel/purge --json`` correctly detects the
    failure — same contract ``admin migrate --json`` already honours.
    """
    ok = bool(envelope.get("ok", False))
    if as_json:
        # #720: compact single-line JSON to match the rest of the CLI's
        # --json envelopes (status, users *, eject, admin signin). The
        # previous indent=2 broke `parbaked jobs ... --json | jq` pipeline
        # consistency (other verbs emitted single-line).
        rendered = _json.dumps(envelope)
        if ok:
            print(rendered)
            return
        # #11 RC parity: ``{"ok": false}`` → stderr + RC=1. Same
        # contract every other ``--json`` CLI verb honours.
        print(rendered, file=_sys.stderr)
        raise typer.Exit(1)
    if not ok:
        error(envelope.get("error", "operation failed"))
        raise typer.Exit(1)
    if success_template:
        info(success_template.format(**envelope))


@jobs_app.command("recurring")
def recurring_jobs(as_json: bool = typer.Option(False, "--json")) -> None:
    """List recurring job schedules."""
    require_in_project("jobs recurring", as_json=as_json)
    result = recurring_jobs_operation(lambda: open_engine(as_json=as_json))
    _emit_envelope(result, as_json=as_json)
    if as_json:
        return
    if not result["jobs"]:
        info("No recurring jobs registered.")
        return
    table = Table("Function / key", "Schedule", "Status", "Next run (UTC)", "Last run (UTC)")
    for row in result["jobs"]:
        table.add_row(
            _rich_escape(row["recurring_key"]),
            _rich_escape(row["schedule"]),
            "paused" if row["paused"] else "active",
            row["next_run_at"] or "—",
            row["last_run_at"] or "—",
        )
    console.print(table)


def _change_recurring_job(key: str, *, paused: bool, as_json: bool) -> None:
    action = "pause" if paused else "resume"
    require_in_project(f"jobs {action}", as_json=as_json)
    result = recurring_jobs_operation(lambda: open_engine(as_json=as_json), paused=paused, key=key)
    _emit_envelope(
        result, as_json=as_json, success_template=f"{action}d recurring job {{recurring_key}}"
    )


@jobs_app.command("pause")
def pause_recurring(key: str, as_json: bool = typer.Option(False, "--json")) -> None:
    """Pause a recurring schedule and cancel its pending run."""
    _change_recurring_job(key, paused=True, as_json=as_json)


@jobs_app.command("resume")
def resume_recurring(key: str, as_json: bool = typer.Option(False, "--json")) -> None:
    """Resume a recurring schedule at its next future run."""
    _change_recurring_job(key, paused=False, as_json=as_json)


@jobs_app.command("retry")
def retry_job(
    id: int = typer.Argument(..., help="Job id (from `parbaked jobs list`)."),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON envelope the MCP `jobs_retry` tool returns.",
    ),
) -> None:
    """Reset a terminal-status job to ``pending`` with a fresh attempt budget.

    Works for ``done`` / ``failed`` / ``cancelled``. A ``running`` job
    is rejected (the worker is holding it; resetting under the worker
    would race). A ``pending`` job is a no-op — the envelope reports
    ``changed: false`` so an operator scripting this knows the request
    was idempotent rather than effective.
    """
    require_in_project("jobs retry", as_json=as_json)
    engine = open_engine(as_json=as_json)
    try:
        envelope = _retry_job(id, engine)
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            envelope = {
                "ok": False,
                "error": (
                    "_parbaked_jobs table not initialized — run "
                    "`parbaked dev` once to apply migrations"
                ),
            }
            _emit_envelope(envelope, as_json=as_json)
            return
        raise
    except OverflowError:
        # #718: an out-of-range id (huge int) overflows SQLite's INTEGER
        # binding. Surface the standard envelope instead of leaking the
        # raw traceback. Same family as #662 / #643. Split out of the
        # ``(OverflowError, ValueError)`` tuple in #896 so the ValueError
        # branch can route through the row-corruption envelope below
        # (the two cases now diverge: id-out-of-range vs row-deserialise-
        # failure).
        envelope = {"ok": False, "error": f"job id {id} is out of range"}
        _emit_envelope(envelope, as_json=as_json)
        return
    except _CORRUPT_ROW_EXC as exc:
        # #896 — off-band corruption of the ``_parbaked_jobs`` row this
        # retry would touch (raw-sqlite tampering) used to leak a
        # ``ValueError`` / ``ValidationError`` / ``InvalidRequestError``
        # traceback from ``session.get(JobRecord, id)``'s row decoder.
        # Same family-collapse as the ``list`` site above (#896).
        envelope = {"ok": False, "error": _corrupt_row_error(exc)}
        _emit_envelope(envelope, as_json=as_json)
        return
    if not envelope.get("ok", False):
        _emit_envelope(envelope, as_json=as_json)
        return
    if envelope.get("changed"):
        template = "retried job {id} (was {previous_status})"
    else:
        template = "job {id} is already pending — nothing to do"
    _emit_envelope(envelope, as_json=as_json, success_template=template)


@jobs_app.command("cancel")
def cancel_job(
    id: int = typer.Argument(..., help="Job id (from `parbaked jobs list`)."),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON envelope the MCP `jobs_cancel` tool returns.",
    ),
) -> None:
    """Mark a ``pending`` job as ``cancelled`` so the worker skips it.

    Only ``pending`` rows are cancellable. The new ``cancelled`` status
    is terminal — the worker's pickup query filters ``status='pending'``
    so the row becomes invisible to every future tick. Run
    ``parbaked jobs purge --status cancelled`` to sweep cancelled rows
    later if you don't want them in the audit trail forever.
    """
    require_in_project("jobs cancel", as_json=as_json)
    engine = open_engine(as_json=as_json)
    try:
        envelope = _cancel_job(id, engine)
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            envelope = {
                "ok": False,
                "error": (
                    "_parbaked_jobs table not initialized — run "
                    "`parbaked dev` once to apply migrations"
                ),
            }
            _emit_envelope(envelope, as_json=as_json)
            return
        raise
    except OverflowError:
        # #718: huge-int id overflows SQLite INTEGER binding. Same
        # envelope-discipline family as #662 / #643. Split out of the
        # ``(OverflowError, ValueError)`` tuple in #896 — see ``retry``
        # above for the reasoning.
        envelope = {"ok": False, "error": f"job id {id} is out of range"}
        _emit_envelope(envelope, as_json=as_json)
        return
    except _CORRUPT_ROW_EXC as exc:
        # #896 — off-band corruption of the ``_parbaked_jobs`` row this
        # cancel would touch leaked a raw row-decoder traceback. Route
        # through the shared row-corruption envelope.
        envelope = {"ok": False, "error": _corrupt_row_error(exc)}
        _emit_envelope(envelope, as_json=as_json)
        return
    _emit_envelope(
        envelope,
        as_json=as_json,
        success_template="cancelled job {id}",
    )


@jobs_app.command("purge")
def purge_jobs(
    status: str | None = typer.Option(
        None,
        "--status",
        help=(
            "Comma-separated terminal statuses to sweep "
            "(done/failed/cancelled). Default: done,failed. "
            "Cancelled is excluded by default so an audit trail of "
            "'things I asked to stop' isn't silently wiped."
        ),
    ),
    older_than: str = typer.Option(
        "7d",
        "--older-than",
        help=(
            "Cutoff age — e.g. '7d' (days), '24h' (hours), '30m' "
            "(minutes), '60s' (seconds). Default: 7d."
        ),
    ),
    include_corrupt: bool = typer.Option(
        False,
        "--include-corrupt",
        help=(
            "Also delete terminal-status rows whose ``completed_at`` "
            "failed to parse as ISO 8601 (off-band corruption, e.g. "
            "a raw-sqlite hand-edit). Without this flag, such rows "
            "are surfaced in the envelope as ``corrupt_skipped`` and "
            "left in place. #968 — sibling of #913 / #952 on the "
            "purge path."
        ),
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON envelope the MCP `jobs_purge` tool returns.",
    ),
) -> None:
    """Delete terminal-status rows older than the cutoff.

    Anchored on ``completed_at`` — a job that just finished is
    considered fresh even if it was enqueued ages ago. ``running`` and
    ``pending`` rows are NEVER touched; deleting in-flight work would
    race the worker and lose state.

    Corrupt-timestamp rows (off-band hand-edit / raw-sqlite write that
    landed a non-ISO value in ``completed_at``) are surfaced in the
    envelope as ``corrupt_skipped`` rather than silently ignored (the
    pre-#968 behaviour). Pass ``--include-corrupt`` to delete them too;
    the count of deleted corrupt rows lands in ``corrupt_deleted``.
    """
    require_in_project("jobs purge", as_json=as_json)
    try:
        older_than_seconds = _parse_older_than(older_than)
    except (OverflowError, ValueError) as exc:
        # #718: a huge ``--older-than`` value parses fine in Python
        # (arbitrary-precision ints) but overflows ``timedelta`` /
        # SQLite later. Catch at the boundary so the envelope shape
        # stays consistent with the #643 stream-discipline contract.
        envelope = {"ok": False, "error": str(exc) or "--older-than is out of range"}
        _emit_envelope(envelope, as_json=as_json)
        return

    if status is not None:
        # CSV split — ``--status done,failed`` is the same as the default
        # but ``--status cancelled`` opts the operator in to sweeping
        # the audit trail.
        raw_statuses = {s.strip() for s in status.split(",") if s.strip()}
        if not raw_statuses:
            envelope = {
                "ok": False,
                "error": "--status was empty after splitting on commas",
            }
            _emit_envelope(envelope, as_json=as_json)
            return
        statuses = frozenset(raw_statuses)
    else:
        statuses = None  # purge_jobs picks its own default

    engine = open_engine(as_json=as_json)
    try:
        envelope = _purge_jobs(
            engine,
            statuses=statuses,
            older_than_seconds=older_than_seconds,
            include_corrupt=include_corrupt,
        )
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            envelope = {
                "ok": False,
                "error": (
                    "_parbaked_jobs table not initialized — run "
                    "`parbaked dev` once to apply migrations"
                ),
            }
            _emit_envelope(envelope, as_json=as_json)
            return
        raise
    except OverflowError:
        # #718: huge ``--older-than`` overflows ``timedelta(seconds=...)``
        # inside ``purge_jobs``. Surface the envelope instead of the
        # raw traceback. Same family as #662 / #643. Split out of the
        # ``(OverflowError, ValueError)`` tuple in #896 — see ``retry``
        # above for the reasoning.
        envelope = {"ok": False, "error": "--older-than is out of range"}
        _emit_envelope(envelope, as_json=as_json)
        return
    except _CORRUPT_ROW_EXC as exc:
        # #896 — pre-#968 the purge ORM-materialised the candidate
        # rows; any one whose ``completed_at`` failed to deserialise
        # tripped this family. The #968 rewrite walks rows via raw
        # SQL so the ``completed_at`` shape can't trip the row decoder
        # any more, but the catch stays for the sibling shapes
        # (``enqueued_at`` etc. — those don't currently load on the
        # raw-SQL path, but a future column add could). Same envelope
        # as the ``list`` / ``retry`` / ``cancel`` sites above.
        envelope = {"ok": False, "error": _corrupt_row_error(exc)}
        _emit_envelope(envelope, as_json=as_json)
        return
    # Augment the success template with the corruption-noted skip /
    # delete counts so an operator running ``parbaked jobs purge``
    # without ``--json`` still sees the corrupt-row situation rather
    # than the pre-#968 silent skip. Only mention them when non-zero
    # so the common-case output stays the familiar one-liner.
    template = "purged {deleted} row(s)"
    if envelope.get("ok") and envelope.get("corrupt_skipped"):
        template += (
            "; {corrupt_skipped} corrupt-timestamp row(s) skipped "
            "(re-run with --include-corrupt to delete them)"
        )
    elif envelope.get("ok") and envelope.get("corrupt_deleted"):
        template += " (including {corrupt_deleted} corrupt-timestamp row(s))"
    _emit_envelope(
        envelope,
        as_json=as_json,
        success_template=template,
    )
