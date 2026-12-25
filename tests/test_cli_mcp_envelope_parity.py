"""Contract tests for CLI ``--json`` and MCP user-management envelopes.

Verifies shared core envelope fields AND preserves intentional transport /
data-minimization differences between CLI stdout and MCP responses:

- ``users approve --json`` / ``users reject --json`` (#627): CLI stdout emits
  minimal JSON (``ok``, ``email``, ``status``, ``changed``) with no email body
  (console email renders to stderr), whereas MCP includes ``email_preview``
  because MCP has no separate stderr stream.
- ``users issue-reset --json`` / ``tool_users_issue_reset`` (#841): CLI stdout
  does not add a raw ``token`` field, and MCP defaults to ``include_url=False``
  (emitting ``token_issued=True`` without ``url`` or ``token``).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked.app import Parbaked
from parbaked.email import resend
from parbaked.mcp import server as mcp


def _unexpected_resend(*args, **kwargs) -> None:
    pytest.fail("envelope contract tests must not use Resend")


def _setup_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Parbaked, TestClient]:
    db_url = f"sqlite:///{tmp_path / 'parbaked.db'}"
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.casefold().startswith(("parbaked_", "resend_")) or key.casefold() in {
            "database_url",
            "web_concurrency",
        }:
            monkeypatch.delenv(key)
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", db_url)
    monkeypatch.setattr(resend, "post_json", _unexpected_resend)
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    (tmp_path / "parbaked.toml").write_text('app_name = "parity-app"\n', encoding="utf-8")

    app = FastAPI()
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=db_url,
        admin_password="testadminpassword",
        banner=False,
    )
    client = TestClient(app)
    for email_addr in ("cli-user@example.com", "mcp-user@example.com"):
        r = client.post(
            "/auth/signup",
            json={"email": email_addr, "name": "Test User", "password": "longenoughpassword"},
        )
        assert r.status_code in (200, 201), r.text
    return pb, client


def _run_cli_json(tmp_path: Path, *args: str) -> tuple[dict, str]:
    cli_with_blocked_resend = """
import sys
from unittest.mock import patch
from parbaked.cli.main import cli_entry

sys.argv[0] = "parbaked"
with patch("parbaked.email.resend.post_json", side_effect=SystemExit("unexpected Resend call")):
    cli_entry()
"""
    res = subprocess.run(
        [sys.executable, "-c", cli_with_blocked_resend, *args, "--json"],
        cwd=tmp_path,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    return json.loads(res.stdout), res.stderr


def test_mcp_user_parity_tools_are_registered() -> None:
    tools = asyncio.run(mcp.build_server().list_tools())
    assert {"users_issue_reset", "users_approve", "users_reject"} <= {tool.name for tool in tools}


def test_cli_and_mcp_user_envelopes_preserve_core_parity_and_data_minimization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_project(tmp_path, monkeypatch)

    # 1. users_approve: shared core keys; CLI keeps email body off stdout (#627)
    cli_approve, cli_approve_err = _run_cli_json(
        tmp_path, "users", "approve", "cli-user@example.com"
    )
    mcp_approve = mcp.tool_users_approve("mcp-user@example.com")
    assert set(cli_approve.keys()) == {"ok", "email", "status", "changed"}
    assert "email_preview" not in cli_approve
    assert "Subject:" in cli_approve_err
    assert {"ok", "email", "status", "changed"}.issubset(mcp_approve.keys())
    assert cli_approve["ok"] is mcp_approve["ok"] is True
    assert cli_approve["status"] == mcp_approve["status"] == "active"
    assert cli_approve["changed"] is mcp_approve["changed"] is True
    assert "email_preview" in mcp_approve

    # 2. users_issue_reset: CLI omits raw `token`; MCP defaults to no url/token (#841)
    cli_reset, _ = _run_cli_json(tmp_path, "users", "issue-reset", "cli-user@example.com")
    mcp_reset_default = mcp.tool_users_issue_reset("mcp-user@example.com")
    assert cli_reset["ok"] is True
    assert "token" not in cli_reset
    assert set(cli_reset.keys()) == {"ok", "email", "url", "valid_for_hours"}
    assert mcp_reset_default["ok"] is True
    assert set(mcp_reset_default.keys()) == {"ok", "email", "token_issued", "valid_for_hours"}
    assert mcp_reset_default["token_issued"] is True
    assert cli_reset["valid_for_hours"] == mcp_reset_default["valid_for_hours"]
    assert "url" not in mcp_reset_default
    assert "token" not in mcp_reset_default

    # 3. users_reject: shared core keys; CLI keeps email body off stdout (#627)
    cli_reject, cli_reject_err = _run_cli_json(tmp_path, "users", "reject", "cli-user@example.com")
    mcp_reject = mcp.tool_users_reject("mcp-user@example.com")
    assert set(cli_reject.keys()) == {"ok", "email", "status", "changed"}
    assert "email_preview" not in cli_reject
    assert "Subject:" in cli_reject_err
    assert {"ok", "email", "status", "changed"}.issubset(mcp_reject.keys())
    assert cli_reject["ok"] is mcp_reject["ok"] is True
    assert cli_reject["status"] == mcp_reject["status"] == "rejected"
    assert cli_reject["changed"] is mcp_reject["changed"] is True
    assert "email_preview" in mcp_reject
