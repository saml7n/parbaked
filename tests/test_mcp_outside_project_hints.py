"""Regression tests: MCP-only tools do not suggest nonexistent CLI subcommands outside a project."""

from __future__ import annotations

from pathlib import Path

import pytest

from parbaked.mcp import server as mcp


def test_mcp_only_tools_outside_project_do_not_reference_nonexistent_cli_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    cases = [
        ("add_route", lambda: mcp.tool_add_route("/api/ping")),
        ("add_model", lambda: mcp.tool_add_model("Note", [{"name": "body", "type": "str"}])),
        ("admin_bearer", lambda: mcp.tool_admin_bearer()),
    ]
    for tool_name, call in cases:
        res = call()
        assert res.keys() == {"ok", "error"}
        assert res["ok"] is False
        err = res["error"]
        assert "No parbaked.toml found" in err
        assert tool_name in err
        assert f"parbaked {tool_name}" not in err
        assert "parbaked admin bearer" not in err


def test_deploy_status_outside_project_hints_at_the_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    assert mcp.tool_deploy_status() == {
        "ok": False,
        "error": "No parbaked.toml found. Run `parbaked deploy status` at your project root.",
    }
