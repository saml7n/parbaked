"""Run a project's fixture hook over MCP."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from parbaked.mcp._shared import load_config, with_config_error_envelope


@with_config_error_envelope
def tool_seed(file: str | None = None, force: bool = False) -> dict[str, Any]:
    """Run seed.py (or another seed file inside the project root)."""
    from parbaked.mcp import server
    from parbaked.seed import run_seed

    if not server._in_parbaked_project():
        return server._outside_project("seed")
    config = load_config()
    root = Path.cwd()
    try:
        target = (root / (file if file is not None else "seed.py")).resolve()
        if not target.is_relative_to(root):
            return {"ok": False, "error": "The MCP seed file must be inside the project root."}
        payload = run_seed(
            root,
            config=config,
            seed_file=target,
            force=force,
            suppress_output=True,
            inherit_stdin=False,
        )
    except (ValueError, OSError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, **payload}
