"""``parbaked mcp`` — start the MCP server over stdio (#426 split).

Pre-#426 lived inline in ``cli/main.py``. ``main.py`` re-exports
:func:`mcp` so the legacy import path resolves.
"""

from __future__ import annotations

import typer

from parbaked.cli._console import error


def mcp() -> None:
    """Run the parbaked MCP server (AI tool surface).

    Speaks the Model Context Protocol over stdio so AI agents (Claude
    Desktop, Cursor, Codex, etc.) can scaffold, develop, and deploy a
    parbaked project as tool calls. Requires the ``mcp`` extra::

        pip install 'parbaked[mcp]'

    See AGENTS.md for the Claude Desktop config snippet.
    """
    try:
        from parbaked.mcp.server import run as _run
    except ImportError:
        error(
            "parbaked MCP server requires the optional 'mcp' extra.\n"
            "  Install with: uv add 'parbaked[mcp]'\n"
            "  Or, for a tool install: uv tool install 'parbaked[mcp]' --prerelease=allow"
        )
        raise typer.Exit(1) from None
    try:
        _run([])
    except ImportError:
        # build_server() raises ImportError when ``mcp`` isn't installed
        # — same friendly hint as the top-level import failure.
        error(
            "parbaked MCP server requires the optional 'mcp' extra.\n"
            "  Install with: uv add 'parbaked[mcp]'\n"
            "  Or, for a tool install: uv tool install 'parbaked[mcp]' --prerelease=allow"
        )
        raise typer.Exit(1) from None
