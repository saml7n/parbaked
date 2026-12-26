"""``parbaked status`` — one-screen project summary (#426 split).

Pre-#426 lived inline in ``cli/main.py``. Reuses the same data sources
the MCP ``tool_status`` / ``tool_email_setup_status`` /
``tool_deploy_status`` tools return so the human read-out matches what
the agent sees. ``main.py`` re-exports :func:`status` for legacy import
paths.
"""

from __future__ import annotations

import sys
from pathlib import Path

import typer

from parbaked import __version__
from parbaked.cli._console import console, error, info


def status(
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON structure the MCP `tool_status` returns.",
    ),
) -> None:
    """Print a one-screen summary of the current parbaked project .

    Pulls config + deploy state + migration status + secrets presence into
    a single text screen so the operator can answer "is everything wired
    up?" without grepping three files. Reuses the same data sources the
    MCP server's ``email_setup_status`` / ``deploy_status`` tools return,
    so the human read-out matches what the agent sees.

    Default output is human-readable rows. ``--json`` emits the exact
    dict the MCP ``tool_status`` returns — same field names, same value
    types — so shell pipelines and agents that don't speak MCP can read
    parbaked deploy / runtime state structurally. On
    not-in-a-project ``--json`` writes the same envelope shape the MCP
    tool does on error (``{"ok": false, "error": "not in a parbaked
    project (no parbaked.toml)"}``) to stderr with exit 1, keeping
    stdout empty so ``parbaked status --json | jq`` doesn't parse human
    prose by accident. ANSI styling is suppressed in JSON mode.

    Names of secrets in ``.parbaked.json`` are listed, but values are
    never printed — even partial values give attackers a head start on
    brute-forcing the rest, and admin tooling that prints secrets is
    how secrets leak into shell history / screenshots / pair sessions.
    """
    import json as _json

    if as_json:
        # Delegate to the canonical MCP tool implementation so the CLI
        # JSON surface and the MCP tool surface can't drift — same keys,
        # same value types, byte-for-byte interchangeable. Use ``print``
        # rather than ``console.print`` so rich's terminal-width
        # line-wrapping doesn't insert newlines mid-string and break
        # ``parbaked status --json | jq`` on narrow terminals / CI.
        #
        # Pre-validate via ``load_config(as_json=True)`` so an invalid
        # ``PARBAKED_*`` env var surfaces as the standard ``{"ok": false,
        # "error": "..."}`` envelope on stdout rather than a raw pydantic
        # / sqlalchemy traceback leaking through ``tool_status``'s own
        # ``load_config()`` call (#734).
        from parbaked.cli._db import load_config as _load_config_for_json

        _load_config_for_json(as_json=True)
        from parbaked.mcp.server import tool_status as _tool_status

        payload = _tool_status()
        if not payload.get("ok"):
            # Error envelope (``{"ok": false, "error": "..."}``) — same
            # shape ``tool_status`` returns on missing parbaked.toml,
            # mirrored to stderr per the precedent set by
            # ``users show --json`` (#380): error payload to stderr,
            # stdout empty, exit 1, so a consumer branching on
            # ``payload["ok"]`` against either surface works.
            print(_json.dumps(payload), file=sys.stderr)
            raise typer.Exit(1)
        print(_json.dumps(payload, indent=2))
        return

    if not Path("parbaked.toml").exists():
        error("No parbaked.toml found. Run `parbaked status` at your project root.")
        raise typer.Exit(1)

    from parbaked.cli._db import load_config
    from parbaked.operations.email_status import get_email_status

    config = load_config(as_json=as_json)

    # ``markup=False`` because user-supplied values (database URLs with
    # square-bracketed IPv6 hosts, app names containing brackets, etc.)
    # must not be parsed as rich markup.
    def _row(label: str, value: str) -> None:
        console.print(f"{label:13s}{value}", markup=False, highlight=False)

    _row("parbaked", str(__version__))
    _row("app_name", config.app_name)
    _row("app_url", config.app_url)
    _row("env", config.env)
    _row("database", str(config.database_url))
    info("")

    # Email mode — mirrors mcp.tool_email_setup_status.
    email_status = get_email_status(config)
    if not email_status.enabled:
        _row("email", "disabled (dashboard-only)")
    else:
        _row("email", "console (stdout)" if email_status.mode == "console" else email_status.mode)
        if email_status.mode in {"resend", "smtp"}:
            _row("  from", email_status.sender or "(not configured)")
        _row("  admin", str(email_status.admin_email))
    info("")

    # Deploy state — mirrors mcp.tool_deploy_status.
    state_path = Path(".parbaked/deploy.json")
    if state_path.exists():
        try:
            state = _json.loads(state_path.read_text())
        except (OSError, _json.JSONDecodeError):
            state = {}
        fly_app_name = state.get("fly_app_name")
        if fly_app_name:
            _row("deploy", "onboarded")
            _row("  fly app", fly_app_name)
            _row("  url", f"https://{fly_app_name}.fly.dev")
            first = state.get("first_deploy_at")
            if first:
                _row("  first", first)
        else:
            _row("deploy", "not yet (no fly_app_name cached)")
    else:
        _row("deploy", "not yet (no .parbaked/deploy.json)")
    info("")

    # Migration status — read SchemaVersion if the DB exists. Best-effort:
    # a brand-new project that hasn't booted yet has no DB, and that's
    # fine — we just say "no DB yet" rather than crashing.
    try:
        from parbaked.migrations import LATEST_VERSION

        latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
    except ImportError:
        latest = None
    try:
        from sqlalchemy import inspect as _sa_inspect

        from parbaked.cli._db import open_engine
        from parbaked.migrations import MigrationStateCorrupt, current_version

        engine = open_engine()
        inspector = _sa_inspect(engine)
        if inspector.has_table("_parbaked_schema_version"):
            from sqlmodel import Session

            with Session(engine) as session:
                try:
                    current: int | None = current_version(session)
                except MigrationStateCorrupt as exc:
                    current = None
                    _row("migrations", f"CORRUPT — {exc}")
            if current is not None:
                if latest is None:
                    _row("migrations", f"applied version {current}")
                else:
                    _row(
                        "migrations",
                        f"applied {current} / latest {latest}"
                        + ("  (up to date)" if current == latest else "  (pending)"),
                    )
        else:
            _row("migrations", "no DB yet (run `parbaked dev` once)")
    except Exception as exc:  # noqa: BLE001 — status must never crash
        _row("migrations", f"unknown ({exc.__class__.__name__})")
    info("")

    # Local secrets — names only, never values .
    secrets_path = Path(".parbaked.json")
    if secrets_path.exists():
        try:
            stored = _json.loads(secrets_path.read_text())
        except (OSError, _json.JSONDecodeError):
            stored = {}
        names = sorted(stored.keys())
        if names:
            _row("secrets", ".parbaked.json")
            for n in names:
                _row("", f"  - {n}")
        else:
            _row("secrets", ".parbaked.json (empty)")
    else:
        _row("secrets", "no .parbaked.json")
