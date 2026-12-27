"""Run a project's fixture hook from the CLI."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer

from parbaked.cli._console import error, get_verbosity, success
from parbaked.cli._db import load_config
from parbaked.cli._project import require_in_project


def seed(
    file: Path | None = typer.Option(None, "--file", "-f", help="Seed file (default: seed.py)."),
    force: bool = typer.Option(False, "--force", help="Allow seeding in production."),
    as_json: bool = typer.Option(False, "--json", help="Emit a JSON envelope."),
) -> None:
    """Run the project's idempotent fixture hook against its configured database."""
    from parbaked.seed import SeedError, run_seed

    require_in_project("seed", as_json=as_json)
    config = load_config(as_json=as_json)
    try:
        payload = run_seed(
            Path.cwd(),
            config=config,
            seed_file=file,
            force=force,
            suppress_output=as_json,
            suppress_stdout=get_verbosity() == "quiet",
        )
    except SeedError as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        else:
            error(str(exc))
        raise typer.Exit(1) from None

    if as_json:
        print(json.dumps({"ok": True, **payload}))
    else:
        success(f"Ran seed hook from {payload['seed_file']}.")
