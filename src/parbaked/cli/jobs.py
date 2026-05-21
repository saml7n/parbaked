"""``parbaked jobs <sub-command>`` — inspect the durable job queue (#445).

Read-only at a3: list every row in ``_parbaked_jobs`` so an operator can
see what's pending / running / done / failed. Retry / delete / purge
verbs land in a4 (#446) alongside the admin-dashboard view.

Mirrors the ``parbaked users <sub-command>`` shape so the surface feels
familiar — same ``--json`` flag, same envelope shape, same rich-table
default output.
"""

from __future__ import annotations

import json as _json

import typer
from rich.markup import escape as _rich_escape
from rich.table import Table
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from parbaked.cli._console import console, error, info
from parbaked.cli._db import open_session
from parbaked.queue import JobRecord, _record_to_dict

jobs_app = typer.Typer(
    help="Inspect the durable job queue.",
    no_args_is_help=True,
    # ``-h`` mirrors ``--help`` on this group too — convention across
    # every other parbaked subcommand group.
    context_settings={"help_option_names": ["-h", "--help"]},
)


@jobs_app.command("list")
def list_jobs(
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON structure the MCP `jobs_list` tool returns.",
    ),
) -> None:
    """Print every row in ``_parbaked_jobs`` ordered by enqueue time.

    Default output is a rich table — colour-coded status, truncated
    error column, signup-style ISO timestamps. ``--json`` emits the
    exact ``{"ok": true, "jobs": [...]}`` envelope the MCP
    ``tool_jobs_list`` returns so the CLI and MCP surfaces stay
    lockstep — same keys, same value types, byte-for-byte
    interchangeable for any consumer that ``jq``'s either.

    On a fresh project that's never been booted (no
    ``_parbaked_jobs`` table yet), surface a friendly hint instead of
    a raw SQLAlchemy traceback — same translation
    ``parbaked users list`` does for the same class of error.
    """
    session = next(open_session())
    try:
        rows = session.exec(
            select(JobRecord).order_by(JobRecord.enqueued_at)
        ).all()
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            if as_json:
                print(
                    _json.dumps({
                        "ok": False,
                        "error": (
                            "_parbaked_jobs table not initialized — run "
                            "`parbaked dev` once to apply migrations"
                        ),
                    })
                )
                raise typer.Exit(1) from exc
            error(
                "_parbaked_jobs table not initialized — run "
                "`parbaked dev` once to apply migrations."
            )
            raise typer.Exit(1) from exc
        raise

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
