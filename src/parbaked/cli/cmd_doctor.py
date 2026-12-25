"""``parbaked doctor`` — preflight project health check (#1026)."""

from __future__ import annotations

import json as _json
import sys
from pathlib import Path

import typer

from parbaked.cli._console import console, error

_STATUS_ICON = {
    "pass": "✓",
    "warn": "⚠",
    "fail": "✗",
}


def doctor(
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON structure the MCP `doctor` tool returns.",
    ),
) -> None:
    """Run preflight health checks on the current parbaked project.

    Checks SQLite integrity, model-vs-DB schema drift, disk headroom,
    missing or insecure secrets, pending migrations, email config, and
    Fly.io readiness. Exits non-zero if any check fails.
    """
    if as_json:
        if not Path("parbaked.toml").exists():
            from parbaked.cli._project import outside_project_envelope

            print(_json.dumps(outside_project_envelope("doctor")), file=sys.stderr)
            raise typer.Exit(1)
        from parbaked.cli._db import load_config as _load_config_for_json

        _load_config_for_json(as_json=True)
        from parbaked.mcp.server import tool_doctor as _tool_doctor

        payload = _tool_doctor()
        if "checks" not in payload and not payload.get("ok"):
            print(_json.dumps(payload), file=sys.stderr)
            raise typer.Exit(1)
        print(_json.dumps(payload, indent=2))
        if not payload.get("ok"):
            raise typer.Exit(1)
        return

    if not Path("parbaked.toml").exists():
        error("No parbaked.toml found. Run `parbaked doctor` at your project root.")
        raise typer.Exit(1)

    from parbaked.cli._db import load_config
    from parbaked.operations.doctor import run_doctor

    config = load_config(as_json=False)
    report = run_doctor(config)

    for check in report.checks:
        icon = _STATUS_ICON[check.status]
        console.print(
            f"{icon} {check.name:18s} {check.message}",
            markup=False,
            highlight=False,
        )

    if not report.healthy:
        raise typer.Exit(1)
