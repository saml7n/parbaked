"""Spec-vs-implementation lockstep for the MCP tool surface.

The PM's a16 verdict flagged six spec-named MCP tools that didn't exist
in the registered surface — `tool_admin_csrf_token`,
`tool_admin_session_login`, `tool_admin_migrate`, `tool_email_status`,
`tool_email_test`, `tool_version`. The watertight read: "an agent
reading the spec will be misled" is itself a violation, regardless of
which side moved.

This test pins the authoritative list documented in AGENTS.md's "MCP
tool surface" section to the live registered names in
``parbaked.mcp.server.TOOLS``. Drift in either direction — a name in
the doc that isn't registered, or a registered name not documented —
fails here.

The companion test in ``test_mcp_server.py``
(``test_build_server_registers_every_tool``) already pins ``TOOLS`` to
the live ``build_server`` registration. This file pins the *prose* to
``TOOLS``. Together they make the three surfaces — spec table, TOOLS
dict, FastMCP registration — a single source of truth.
"""

from __future__ import annotations

import re
from pathlib import Path

from parbaked.mcp import server as mcp

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS_MD = REPO_ROOT / "AGENTS.md"


def _parse_mcp_tool_table() -> set[str]:
    """Extract tool names from the AGENTS.md "MCP tool surface" table.

    The section starts at ``## MCP tool surface`` and ends at the next
    ``## `` heading. Tool rows have the shape
    ``| `tool_name` | description |``. The header rows
    (``| Tool | Purpose |`` and ``|---|---|``) don't carry a backtick
    name, so the regex naturally skips them.
    """
    text = AGENTS_MD.read_text()
    start = text.find("## MCP tool surface")
    assert start != -1, "AGENTS.md missing 'MCP tool surface' section"
    rest = text[start + len("## MCP tool surface") :]
    end = rest.find("\n## ")
    section = rest if end == -1 else rest[:end]

    row_re = re.compile(r"^\|\s*`([a-z_]+)`\s*\|", re.MULTILINE)
    return set(row_re.findall(section))


def test_agents_md_spec_matches_registered_tools() -> None:
    """Every tool in the AGENTS.md "MCP tool surface" table must be
    registered in ``TOOLS``, and every registered tool must appear in
    the table. Bidirectional — neither side can drift silently."""
    spec_names = _parse_mcp_tool_table()
    registered = set(mcp.TOOLS.keys())

    spec_only = spec_names - registered
    impl_only = registered - spec_names

    assert not spec_only, (
        "Names documented in AGENTS.md but not registered in "
        f"parbaked.mcp.server.TOOLS: {sorted(spec_only)}. An agent "
        "reading the spec would call these and get an unknown-tool "
        "error. Either implement them or remove from the spec."
    )
    assert not impl_only, (
        "Names registered in parbaked.mcp.server.TOOLS but not "
        f"documented in AGENTS.md: {sorted(impl_only)}. Add a row to "
        "the 'MCP tool surface' table so agents discover the tool."
    )


def test_spec_table_is_nonempty() -> None:
    """Sanity guard — if the parser silently returns ``set()`` (because
    the heading was renamed or the table format changed) the lockstep
    test above would pass vacuously when ``TOOLS`` is also empty (which
    it never is, but defence-in-depth). Pin a floor."""
    spec_names = _parse_mcp_tool_table()
    assert len(spec_names) >= 15, (
        f"AGENTS.md MCP tool table parsed to {len(spec_names)} names — "
        "expected at least 15. The parser or the table format probably "
        "drifted; re-check the regex against the live section."
    )
