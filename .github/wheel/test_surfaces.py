"""Exercise the installed console entry point and MCP handlers with disposable data."""

import asyncio
import csv
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from sqlmodel import Session

from parbaked import __version__
from parbaked.app import Parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.auth.tokens import create_admin_session_token
from parbaked.config import EmailSubjects
from parbaked.eject import _deserialize_cell
from parbaked.email import ConsoleEmail
from parbaked.queue import JobRecord

CLI = Path(sys.executable).with_name("parbaked")
ADDRESS = "fixture@example.com"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in list(os.environ):
        if key.startswith("PARBAKED_") or key in {"DATABASE_URL", "RESEND_API_KEY"}:
            monkeypatch.delenv(key)


def cli(*args, expected=0, stream="stdout"):
    result = subprocess.run([CLI, *args], text=True, capture_output=True, timeout=45)
    assert result.returncode == expected, f"unexpected CLI exit {result.returncode}"
    return getattr(result, stream)


def rpc(tool_name, **params):
    async def call():
        # Only pass synthetic project settings to the installed MCP server.
        env = {
            k: os.environ[k] for k in ("HOME", "PATH", "PARBAKED_DATABASE_URL") if k in os.environ
        }
        server = StdioServerParameters(command=str(CLI), args=["mcp"], env=env)
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            info = await session.initialize()
            assert info.serverInfo.version == __version__
            assert tool_name in {tool.name for tool in (await session.list_tools()).tools}
            result = await session.call_tool(tool_name, arguments=params)
            assert not result.isError
            return result.structuredContent or json.loads(result.content[0].text)

    return asyncio.run(asyncio.wait_for(call(), timeout=45))


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "parbaked.toml").write_text('app_name = "fixture"\n')
    db = f"sqlite:///{tmp_path / 'fixture.db'}"
    monkeypatch.setenv("PARBAKED_DATABASE_URL", db)
    app = FastAPI()
    pb = Parbaked(
        app,
        database_url=db,
        admin_password="test-only-password",
        secrets_file=tmp_path / ".parbaked.json",
        banner=False,
        email=ConsoleEmail(buffer=StringIO()),
    )
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    with Session(pb.engine) as session:
        session.add(
            User(
                email=ADDRESS,
                name="Fixture",
                password_hash="unused",
                status=UserStatus.active,
                email_verified_at=now,
                created_at=now,
                approved_at=now,
            )
        )
        session.add(
            JobRecord(
                function_ref="demo.run",
                args_json="{}",
                status="done",
                enqueued_at=now,
                started_at=now,
                completed_at=now,
            )
        )
        session.commit()
    return app, pb


@pytest.mark.parametrize("surface", ["CLI", "MCP"])
def test_scaffold(surface, tmp_path):
    if surface == "CLI":
        cli("new", "sample", "--no-install")
    else:
        assert rpc("scaffold", name="sample")["ok"]
    example = (tmp_path / "sample/routes/_example.py").read_text()
    assert "from models import Note" in example and "absolute imports" in example
    assert "parbaked add-route" not in example and "tool_add_route" in example
    for text in (
        "from parbaked import ratelimit",
        "from fastapi import Request",
        "def submit(request: Request",
        '@ratelimit("5/minute")',
        "429",
        "Depends(require_admin)",
        "Python identifier",
        "/foo-bar",
        "/foo_bar",
    ):
        assert text in example


@pytest.mark.parametrize("surface", ["CLI", "MCP"])
def test_export(surface, project, tmp_path):
    if surface == "CLI":
        cli("eject", "--output", "out")
    else:
        assert rpc("eject", target_dir="out")["ok"]
    out = tmp_path / "out"
    with (out / "data/users.csv").open(newline="") as handle:
        (row,) = csv.DictReader(handle)
    assert row["revoked_at"] == r"\N"
    restored = User.model_validate({k: _deserialize_cell(v) for k, v in row.items()})
    assert restored.revoked_at is None and restored.email == ADDRESS
    manifest = (out / "MANIFEST.md").read_text()
    assert "Portable today" in manifest and "Not yet" in manifest
    assert "parbaked.runtime:create_app" in manifest
    assert re.search(r"\biss\b", manifest) and "HS256" in manifest
    env = (out / ".env.example").read_text()
    assert "PARBAKED_PASSWORD_RESET_EXPIRY_HOURS=1" in env
    assert "PARBAKED_RATELIMIT_PASSWORD_RESET=5/minute" in env
    assert "EmailSubjects(" not in env and "FrontendConfig(" not in env
    for name in EmailSubjects.model_fields:
        assert f"PARBAKED_EMAIL_SUBJECTS_{name.upper()}=" in env


@pytest.mark.parametrize("surface", ["CLI", "MCP"])
def test_duration_examples(surface, project):
    if surface == "CLI":
        result = json.loads(
            cli("jobs", "purge", "--older-than", "bogus", "--json", expected=1, stream="stderr")
        )
    else:
        result = rpc("jobs_purge", older_than="bogus")
    assert result["ok"] is False
    for sample in ("7d", "24h", "30m", "60s"):
        assert sample in result["error"]


@pytest.mark.parametrize("surface", ["CLI", "MCP"])
def test_job_times(surface, project):
    result = json.loads(cli("jobs", "list", "--json")) if surface == "CLI" else rpc("jobs_list")
    (job,) = result["jobs"]
    for field in ("enqueued_at", "started_at", "completed_at"):
        assert job[field] == "2026-01-02T03:04:05+00:00"


@pytest.mark.parametrize("surface", ["CLI", "MCP", "HTTP"])
def test_user_times(surface, project):
    app, pb = project
    if surface == "CLI":
        detail = json.loads(cli("users", "show", ADDRESS, "--json"))
        listing = json.loads(cli("users", "list", "--json"))
    elif surface == "MCP":
        detail, listing = rpc("users_show", email=ADDRESS), rpc("users_list")
    else:
        with TestClient(app) as client:
            token = create_admin_session_token(pb.config, ttl_hours=1)
            headers = {"Authorization": f"Bearer {token}"}
            detail = client.get("/admin/api/users/" + ADDRESS, headers=headers).json()
            listing = client.get("/admin/api/users", headers=headers).json()
    user = detail["user"]
    assert user["email"] == listing["users"][0]["email"] == ADDRESS
    for field in ("created_at", "approved_at", "email_verified_at"):
        assert user[field] == "2026-01-02T03:04:05+00:00"
    assert listing["users"][0]["created_at"] == user["created_at"]


def test_repository_docs():
    root = Path(__file__).resolve().parents[1]
    contributing = (root / "CONTRIBUTING.md").read_text()
    assert "External PRs" in contributing and "open an issue" in contributing
    conduct = (root / "CODE_OF_CONDUCT.md").read_text()
    assert "Contributor Covenant" in conduct and "Reporting" in conduct


def test_dependency_updates():
    import yaml

    root = Path(__file__).resolve().parents[1]
    config = yaml.safe_load((root / ".github/dependabot.yml").read_text())
    assert config["version"] == 2
    ecosystems = {
        item["package-ecosystem"]
        for item in config["updates"]
        if item["directory"] == "/" and item["schedule"]["interval"] == "weekly"
    }
    assert {"pip", "github-actions"} <= ecosystems


def test_normalized_lookup(project):
    from parbaked.auth._email_shape import normalize_email

    padded = "  " + ADDRESS + " "
    assert normalize_email(padded) == ADDRESS
    assert normalize_email("a b@example.com") == "a b@example.com"
    assert json.loads(cli("users", "show", padded, "--json"))["user"]["email"] == ADDRESS
    assert rpc("users_show", email=padded)["user"]["email"] == ADDRESS


def test_mcp_missing_parent(tmp_path):
    result = rpc("scaffold", name="sample", parent="missing")
    assert result["ok"] and (tmp_path / "missing/sample/parbaked.toml").is_file()


def test_mcp_invalid_config(tmp_path):
    (tmp_path / "parbaked.toml").write_text("not valid = [")
    result = rpc("dev")
    assert result["ok"] is False and "toml" in result["error"].lower()
    assert "pid" not in result


def test_mcp_export_error(project, tmp_path):
    import sqlite3

    with sqlite3.connect(tmp_path / "fixture.db") as db:
        db.execute("UPDATE _parbaked_jobs SET enqueued_at = 'invalid date'")
    result = rpc("eject", target_dir="out")
    assert result["ok"] is False
    assert "_parbaked_jobs" in result["error"] and "Traceback" not in result["error"]


def test_invalid_app_url(project, monkeypatch):
    monkeypatch.setenv("PARBAKED_APP_URL", "not a url")
    result = json.loads(cli("users", "list", "--json", expected=1))
    assert result["ok"] is False and "app_url" in result["error"].lower()


def test_email_cli_transport(tmp_path, monkeypatch, capsys):
    """Exercise real CLI parsing, request serialization and errors without sending mail."""
    from io import BytesIO
    from urllib import request
    from urllib.error import HTTPError

    from parbaked.cli.main import cli_entry

    (tmp_path / "parbaked.toml").write_text('app_name = "fixture"\n')
    key = "re_" + "fixture" * 4
    monkeypatch.setenv("PARBAKED_RESEND_KEY", key)
    monkeypatch.setattr(sys, "argv", ["parbaked", "email", "test", ADDRESS, "--json"])
    seen = []

    def receive(req, **kwargs):
        assert req.full_url == "https://api.resend.com/emails"
        assert req.get_method() == "POST"
        assert req.get_header("Authorization") == "Bearer " + key
        seen.append(json.loads(req.data)["to"])
        raise HTTPError(req.full_url, 502, "offline", {}, BytesIO(b"temporary\r\nfailure"))

    monkeypatch.setattr(request, "urlopen", receive)
    with pytest.raises(SystemExit) as exit_info:
        cli_entry()
    assert exit_info.value.code == 1 and seen == [[ADDRESS]]
    stdout, stderr = capsys.readouterr()
    assert not stdout and key not in stderr
    error = json.loads(stderr)["error"]
    assert "temporary failure" in error and len(error.splitlines()) == 1


def test_no_package_publication():
    root = Path(__file__).resolve().parents[1]
    workflows = root / ".github/workflows"
    assert not (workflows / "publish-mcp.yml").exists()
    assert not (workflows / "release.yml").exists()
    for path in workflows.glob("*.y*ml"):
        assert not re.search(
            r"pypa/gh-action-pypi-publish|\b(?:uv|twine|mcp-publisher)\s+(?:publish|upload)\b",
            path.read_text(),
        )
