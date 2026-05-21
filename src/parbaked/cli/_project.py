"""Shared "not in a parbaked project" guard for every project-scoped CLI command.

Pre-#499 the same guard was open-coded in five places — ``cli/jobs.py``,
``cli/users.py``, inline in ``cli/admin.py``, ``cli/email.py``,
``cli/ops.py``. Worse, the duplicates had drifted: some printed
``"Run \`parbaked status\`"`` regardless of which subcommand the user
actually typed, others self-referenced correctly, one
(``admin reset-password``) used a different phrasing entirely (``"in
this directory"`` instead of ``"found"``), and one (``admin signin``)
didn't have the guard at all and ran the JWT-secret check first.

Centralising the message lets every project-scoped command name the
action the user actually typed in the remediation hint — so an agent
reading the error knows ``parbaked jobs purge`` is the command to
re-run from the project root, not ``parbaked status``.
"""

from __future__ import annotations

import json as _json
from pathlib import Path

import typer

from parbaked.cli._console import error


def require_in_project(cmd_name: str, *, as_json: bool = False) -> None:
    """Raise the standard "not in a parbaked project" error if cwd has
    no ``parbaked.toml``.

    ``cmd_name`` is the bare command shape (e.g. ``"users list"``,
    ``"jobs purge"``, ``"admin signin"``) — the remediation hint then
    reads ``Run `parbaked <cmd_name>` at your project root``. Without
    this, an agent following the hint would re-run ``parbaked status``
    regardless of which subcommand they actually typed (#499).

    ``as_json=True`` emits the same ``{"ok": false, "error": "..."}``
    envelope the MCP tool surface returns, to stdout — matching the
    in-project ``--json`` failure path of every other CLI command and
    keeping the CLI / MCP envelope contract byte-for-byte
    interchangeable.
    """
    if Path("parbaked.toml").exists():
        return
    msg = (
        f"No parbaked.toml found. Run `parbaked {cmd_name}` at your project root."
    )
    if as_json:
        print(_json.dumps({"ok": False, "error": msg}))
        raise typer.Exit(1)
    error(msg)
    raise typer.Exit(1)
