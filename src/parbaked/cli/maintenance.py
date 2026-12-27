"""Inspect or change maintenance mode without connecting to the database."""

from __future__ import annotations

import json
from enum import StrEnum

import typer
from sqlalchemy.exc import ArgumentError

from parbaked.cli._console import get_verbosity
from parbaked.cli._db import _emit_load_error, _load_config_or_envelope
from parbaked.cli._project import NoDoubleSuggestionGroup, require_in_project
from parbaked.maintenance import MaintenanceMode, MaintenanceOptions, MaintenanceStore

maintenance_app = typer.Typer(
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    cls=NoDoubleSuggestionGroup,
)


class _OnMode(StrEnum):
    full = "full"
    signups = "signups"


def _run(verb: str, as_json: bool, options: MaintenanceOptions | None = None) -> None:
    require_in_project(f"maintenance {verb}", as_json=as_json)
    config = _load_config_or_envelope(as_json)
    try:
        store = MaintenanceStore(config.database_url)
    except ArgumentError:
        _emit_load_error("PARBAKED_DATABASE_URL is not a valid database URL.", as_json=as_json)
        return
    if not store.file_backed:
        _emit_load_error("Maintenance CLI requires file-backed SQLite.", as_json=as_json)
    try:
        state = store.read(strict=True) if options is None else store.update(options)
    except (OSError, RuntimeError, ValueError, TypeError):
        _emit_load_error("Could not read or write the maintenance state file.", as_json=as_json)
        return
    if as_json:
        typer.echo(json.dumps({"ok": True, **state.model_dump(mode="json")}))
    elif get_verbosity() != "quiet":
        typer.echo(f"Maintenance mode: {state.mode}")
        if state.message is not None:
            typer.echo(f"Message: {state.message}")
        if state.retry_after is not None:
            typer.echo(f"Retry after: {state.retry_after} seconds")


@maintenance_app.command("status")
def status(
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable state."),
) -> None:
    """Show the current maintenance mode."""
    _run("status", as_json)


@maintenance_app.command("on")
def on(
    mode: _OnMode = typer.Option(_OnMode.full, help="Block app traffic or pause signups only."),
    message: str | None = typer.Option(None, help="Custom message shown to affected visitors."),
    retry_after: int | None = typer.Option(None, min=0, help="Retry-After delay in seconds."),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable state."),
) -> None:
    """Enable maintenance mode."""
    _run(
        "on",
        as_json,
        MaintenanceOptions(
            enabled=True, mode=MaintenanceMode(mode), message=message, retry_after=retry_after
        ),
    )


@maintenance_app.command("off")
def off(
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable state."),
) -> None:
    """Disable maintenance mode."""
    _run("off", as_json, MaintenanceOptions(enabled=False))
