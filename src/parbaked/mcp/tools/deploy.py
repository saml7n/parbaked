"""``tool_deploy`` + ``tool_deploy_status`` — fly.io deploy surface (#760 split).

Pre-#760 these lived inside ``parbaked.mcp.server``; the split moves the
definitions here. ``server.py`` re-exports the functions so
``from parbaked.mcp.server import tool_deploy`` /
``tool_deploy_status`` still resolve.

Like :mod:`parbaked.mcp.tools.dev`, ``tool_deploy`` resolves
``subprocess`` and ``shutil`` through ``parbaked.mcp.server`` at call
time so existing monkeypatches (``monkeypatch.setattr(mcp.shutil,
"which", ...)``) land on the binding the tool reads.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from parbaked.mcp._shared import with_config_error_envelope


def tool_deploy_status() -> dict[str, Any]:
    """Report whether ``parbaked deploy`` has run, with the fly URL if so."""
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project("deploy_status", mcp_only=True)
    state_path = Path(".parbaked/deploy.json")
    if not state_path.exists():
        return {"ok": True, "deployed": False}
    try:
        state = json.loads(state_path.read_text())
    except json.JSONDecodeError:
        return {"ok": True, "deployed": False}
    app_name = state.get("fly_app_name")
    return {
        "ok": True,
        "deployed": bool(app_name),
        "fly_app_name": app_name,
        "url": f"https://{app_name}.fly.dev" if app_name else None,
        "first_deploy_at": state.get("first_deploy_at"),
    }


@with_config_error_envelope
def tool_deploy() -> dict[str, Any]:
    """Run the deploy operation synchronously. Returns the live URL on
    success. This is the "ship it" tool — assumes ``parbaked init`` has
    already onboarded the project to fly.

    Pre-#228 this tool shelled out to the CLI binary
    (``subprocess.run(["parbaked", "deploy"])``) because there was no
    Python entry point for "deploy". Now both surfaces call
    :func:`parbaked.operations.deploy.run_deploy` directly so the MCP
    and CLI surfaces can't drift.
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project('deploy')
    # Reuse the wizard's state to grab the fly app name.
    from parbaked.cli.deploy_wizard import _load_state, already_onboarded
    if not already_onboarded():
        return {
            "ok": False,
            "error": (
                "Project hasn't been onboarded to fly yet. Run "
                "`parbaked init` from a terminal first — it handles the "
                "fly auth + launch flow which doesn't fit cleanly into "
                "the MCP model (it opens a browser, prompts for input)."
            ),
        }
    if _srv.shutil.which("fly") is None:
        return {
            "ok": False,
            "error": (
                "flyctl is not installed. Install it from "
                "https://fly.io/docs/flyctl/install/ "
                "(or `brew install flyctl` on macOS) and try again."
            ),
        }
    from parbaked.cli._db import load_config
    from parbaked.exceptions import ParbakedError
    from parbaked.operations.deploy import run_deploy

    try:
        config = load_config()
        rc = run_deploy(config)
    except (ParbakedError, ValueError) as exc:
        # ``ValueError`` covers malformed parbaked.toml — pydantic-settings'
        # toml source raises ``tomllib.TOMLDecodeError`` (a ``ValueError``
        # subclass) on syntax errors. ``ParbakedError`` covers the
        # generator's own friendly-error path (#121, #193, #221). Devin
        # caught that narrowing to only ParbakedError dropped malformed-
        # toml back into an unhandled exception inside MCP.
        return {"ok": False, "error": str(exc)}
    if rc != 0:
        return {"ok": False, "error": f"fly deploy exited {rc}"}
    state = _load_state()
    app_name = state.get("fly_app_name", "")
    return {
        "ok": True,
        "url": f"https://{app_name}.fly.dev" if app_name else None,
        "fly_app_name": app_name,
    }
