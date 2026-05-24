"""Per-tool MCP files (#760 split).

Each module under ``parbaked.mcp.tools`` defines one family of MCP
tools (scaffold/eject, add_*, dev/deploy, users, jobs, status, admin).
The thin :mod:`parbaked.mcp.server` shell imports the tool functions
from these modules and registers them with FastMCP.

Pre-split, ``parbaked.mcp.server`` was a 3K-LOC single file holding all
20 tools — see #760 for the rationale. Post-split, the tool functions
still re-export from ``parbaked.mcp.server`` for source-compat (every
existing ``from parbaked.mcp.server import tool_X`` import keeps
working), but new code SHOULD prefer the per-tool module path so the
per-fix × cross-tool review-velocity collapse the tester flagged
finally bottoms out.
"""
