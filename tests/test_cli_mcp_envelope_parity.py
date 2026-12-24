"""Regression tests for CLI ``--json`` and MCP envelope parity.

Verifies that ``parbaked users approve --json``, ``parbaked users reject --json``,
and ``parbaked users issue-reset --json`` emit the same envelope keys as their
MCP counterparts (``tool_users_approve``, ``tool_users_reject``, and
``tool_users_issue_reset(include_url=True)``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked.app import Parbaked
from parbaked.mcp import server as mcp


def _setup_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Parbaked, TestClient]:
    db_url = f"sqlite:///{tmp_path / 'parbaked.db'}"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", db_url)
    monkeypatch.delenv("PARBAKED_RESEND_KEY", raising=False)
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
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


def _run_cli_json(tmp_path: Path, *args: str) -> dict:
    res = subprocess.run(
        [sys.executable, "-c", "from parbaked.cli.main import app; app()", *args, "--json"],
        cwd=tmp_path,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    return json.loads(res.stdout)


def test_users_approve_reject_and_issue_reset_cli_mcp_envelope_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_project(tmp_path, monkeypatch)

    # 1. users_approve: CLI --json and MCP return the same keys (including email_preview)
    cli_approve = _run_cli_json(tmp_path, "users", "approve", "cli-user@example.com")
    mcp_approve = mcp.tool_users_approve("mcp-user@example.com")
    assert cli_approve["ok"] is True
    assert mcp_approve["ok"] is True
    assert set(cli_approve.keys()) == set(mcp_approve.keys())
    assert "email_preview" in cli_approve

    # 2. users_issue_reset: CLI --json matches tool_users_issue_reset(include_url=True)
    cli_reset = _run_cli_json(tmp_path, "users", "issue-reset", "cli-user@example.com")
    mcp_reset = mcp.tool_users_issue_reset("mcp-user@example.com", include_url=True)
    assert cli_reset["ok"] is True
    assert mcp_reset["ok"] is True
    assert cli_reset["token_issued"] is True
    assert isinstance(cli_reset["token"], str) and len(cli_reset["token"]) > 10
    assert set(cli_reset.keys()) == set(mcp_reset.keys())

    # 3. users_reject: CLI --json and MCP return the same keys (including email_preview)
    cli_reject = _run_cli_json(tmp_path, "users", "reject", "cli-user@example.com")
    mcp_reject = mcp.tool_users_reject("mcp-user@example.com")
    assert cli_reject["ok"] is True
    assert mcp_reject["ok"] is True
    assert set(cli_reject.keys()) == set(mcp_reject.keys())
    assert "email_preview" in cli_reject
