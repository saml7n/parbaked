"""``parbaked deploy`` group + ``parbaked deploy status`` subcommand (#426 split).

Pre-#426 lived inline in ``cli/main.py``. ``main.py`` imports
:data:`deploy_app` and adds it to the root typer via
``app.add_typer(deploy_app, name="deploy")``; the ``deploy_status``
function is re-exported off ``cli.main`` so callers that imported it
directly keep resolving.

The deploy *group* (typer ``invoke_without_command=True``) runs the
underlying ``ops.deploy`` when no subcommand is given; the ``status``
subcommand mirrors the MCP ``tool_deploy_status``.
"""

from __future__ import annotations

import sys
from pathlib import Path

import typer

from parbaked.cli import ops
from parbaked.cli._console import console, info
from parbaked.cli._project import NoDoubleSuggestionGroup

# ``-h`` mirrors ``--help`` on this group too (#318 partial). The list
# duplicates the one in ``cli/main.py`` — keep both in sync if either
# grows another alias.
_HELP_OPTION_NAMES = ["-h", "--help"]


# ``parbaked deploy`` is the headline verb (``parbaked deploy`` with no
# args runs the actual ``fly deploy``), but it also needs to grow a
# ``status`` subcommand mirroring the MCP ``tool_deploy_status`` so the
# CLI surface stays aligned with the MCP surface (#318). Typer's
# ``invoke_without_command=True`` pattern lets a group's own callback
# run when no subcommand is given — so ``parbaked deploy`` keeps doing
# the deploy and ``parbaked deploy status`` is the new structural
# read-out.
deploy_app = typer.Typer(
    invoke_without_command=True,
    context_settings={"help_option_names": _HELP_OPTION_NAMES},
    # Suppress the doubled "Did you mean X?" on subgroup-level typos
    # (#557) — same shape applied to every subcommand group below.
    cls=NoDoubleSuggestionGroup,
)


@deploy_app.callback(invoke_without_command=True)
def _deploy_callback(
    ctx: typer.Context,
    skip_frontend_preflight: bool = typer.Option(
        False,
        "--skip-frontend-preflight",
        help=(
            "Skip the local `npm run build` pre-flight that catches "
            "frontend build errors before the fly upload. Use when "
            "you've already built `web/dist` on another machine or in CI."
        ),
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help=(
            "Emit a structured JSON envelope on stdout for pre-flight "
            "gate failures and a trailing envelope after `fly deploy` "
            "exits — same ``{\"ok\": true|false, \"exit_code\": N, "
            "\"fly_app_name\": \"...\"}`` shape every other ``--json`` "
            "verb honours. Live fly output streams to stderr in this "
            "mode (no JSON parser would parse it anyway); the final "
            "stdout envelope is what agents branch on."
        ),
    ),
) -> None:
    """Run ``fly deploy``, generating Dockerfile + fly.toml from parbaked.toml.

    Running ``parbaked deploy`` with no subcommand runs the deploy itself.
    Add ``status`` (``parbaked deploy status``) for a structural read-out
    of whether the project has been deployed yet — mirrors the MCP
    ``tool_deploy_status``.

    If neither ``Dockerfile`` nor ``fly.toml`` exists at project root,
    parbaked renders both from templates into ``.parbaked/build/`` (driven
    by ``parbaked.toml``) and points ``fly deploy`` at them. The generated
    ``fly.toml`` carries the volume mount + env vars for SQLite persistence.

    If you have a hand-written ``Dockerfile`` or ``fly.toml`` at project
    root (v0.7-era projects, or post-eject custom setups), parbaked defers
    to your files — never clobbers them.

    Frontend build errors used to only surface 30-60s into the fly
    upload, after the docker context had been shipped. ``parbaked
    deploy`` now runs ``npm run build`` locally first whenever the
    project carries a ``web/package.json`` (or whichever ``source_dir``
    the ``[frontend]`` block names) — failures land in ~5s instead.
    ``--skip-frontend-preflight`` bypasses this for the
    "built on another machine" case.

    ``--json`` routes pre-flight gate failures (missing flyctl,
    no parbaked.toml, not onboarded, bad config, bad generator output)
    through the standard ``{"ok": false, "error": "..."}`` envelope on
    stderr + exit 1 — same shape every other ``--json`` verb on this
    CLI uses. On success the trailing envelope on stdout reports
    ``{"ok": true, "exit_code": 0, "fly_app_name": "..."}`` so agents
    can branch on the final outcome without parsing fly's text.

    Orchestration lives in ``parbaked.operations.deploy.run_deploy``;
    this command is the typer wrapper that prints progress banners and
    translates exceptions to ``typer.Exit``. The MCP ``tool_deploy``
    tool calls the same operation directly so the two surfaces don't drift.
    """
    if ctx.invoked_subcommand is None:
        ops.deploy(
            skip_frontend_preflight=skip_frontend_preflight,
            as_json=as_json,
        )


@deploy_app.command("status")
def deploy_status(
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON structure the MCP `deploy_status` tool returns.",
    ),
) -> None:
    """Report whether ``parbaked deploy`` has been run for this project.

    Mirrors the MCP ``tool_deploy_status`` so the agent and human
    surfaces answer the same question with the same data source —
    ``.parbaked/deploy.json``, the cache the deploy wizard writes on
    first deploy. Default output is a human-readable summary;
    ``--json`` emits the exact dict the MCP tool returns
    (``{"ok": true, "deployed": <bool>, "fly_app_name": "...", "url":
    "...", "first_deploy_at": "..."}``) so shell pipelines and agents
    that don't speak MCP can read deploy state structurally.

    On not-in-a-project ``--json`` writes the same envelope shape the
    MCP tool does on error (``{"ok": false, "error": "not in a
    parbaked project (no parbaked.toml)"}``) to stderr with exit 1,
    keeping stdout empty so ``parbaked deploy status --json | jq``
    doesn't parse human prose by accident. ANSI styling is suppressed
    in JSON mode.
    """
    import json as _json

    if as_json:
        # Delegate to the canonical MCP tool implementation so the CLI
        # JSON surface and the MCP tool surface stay lockstep — same
        # keys, same value types, byte-for-byte interchangeable. Use
        # plain ``print`` rather than ``console.print`` so rich's
        # terminal-width line-wrapping doesn't break
        # ``parbaked deploy status --json | jq`` on narrow terminals /
        # CI.
        from parbaked.mcp.server import tool_deploy_status as _tool_deploy_status

        payload = _tool_deploy_status()
        if not payload.get("ok"):
            # Error envelope (``{"ok": false, "error": "..."}``) — same
            # shape ``tool_deploy_status`` returns on missing
            # parbaked.toml, mirrored to stderr per the precedent set
            # by ``users show --json`` (#380) and ``status --json``
            # (#383): error payload to stderr, stdout empty, exit 1,
            # so a consumer branching on ``payload["ok"]`` against
            # either surface works.
            print(_json.dumps(payload), file=sys.stderr)
            raise typer.Exit(1)
        print(_json.dumps(payload, indent=2))
        return

    from parbaked.cli._db import _load_config_or_envelope
    from parbaked.cli._project import require_in_project

    require_in_project("deploy status")
    # #770 / #755 Lift 2: pre-flight config so a bad ``PARBAKED_*`` env
    # var surfaces as the friendly envelope BEFORE the cached deploy
    # state read — without this, an operator with a typo in their
    # ``PARBAKED_ENV`` would see "not yet deployed" even though the
    # config itself is what's broken. Returned config is discarded;
    # we just need the validation gate. JSON path delegates to
    # ``tool_deploy_status`` which catches ``ParbakedConfigError`` via
    # the MCP-side ``@_with_config_error_envelope`` decorator already.
    _load_config_or_envelope(as_json=False)

    state_path = Path(".parbaked/deploy.json")
    if not state_path.exists():
        info("not yet deployed (no .parbaked/deploy.json)")
        info("Run `parbaked init` to walk through the first-deploy wizard.")
        return
    try:
        state = _json.loads(state_path.read_text())
    except (OSError, _json.JSONDecodeError):
        info("not yet deployed (could not read .parbaked/deploy.json)")
        return
    fly_app_name = state.get("fly_app_name")
    if not fly_app_name:
        info("not yet deployed (no fly_app_name cached)")
        return

    # ``markup=False`` because the fly app name comes from the wizard
    # cache and could in principle contain brackets — render it as the
    # literal string rather than parsing as rich markup.
    def _row(label: str, value: str) -> None:
        console.print(f"{label:14s}{value}", markup=False, highlight=False)

    _row("deployed:", "yes")
    _row("fly app:", fly_app_name)
    _row("url:", f"https://{fly_app_name}.fly.dev")
    first = state.get("first_deploy_at")
    if first:
        _row("first deploy:", str(first))
