"""``tool_doctor`` — MCP preflight health check (#1026)."""

from __future__ import annotations

from typing import Any

from parbaked.mcp._shared import with_config_error_envelope


@with_config_error_envelope
def tool_doctor() -> dict[str, Any]:
    """Run preflight health checks for the current parbaked project (#1026).

    Checks SQLite integrity, model-vs-DB schema drift, disk headroom,
    secrets configuration, pending migrations, email config, and Fly
    readiness. Mirrors ``parbaked doctor --json``.
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project("doctor")

    from parbaked.cli._db import load_config
    from parbaked.operations.doctor import run_doctor

    config = load_config()
    return run_doctor(config).to_dict()
