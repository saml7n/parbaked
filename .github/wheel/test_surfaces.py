"""Exercise the installed console entry point and MCP handlers with disposable data."""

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
from sqlmodel import Session

from parbaked.app import Parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.auth.tokens import create_admin_session_token
from parbaked.config import EmailSubjects
from parbaked.eject import _deserialize_cell
from parbaked.email import ConsoleEmail
from parbaked.mcp import server as mcp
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


def cli(*args, expected=0):
    result = subprocess.run([CLI, *args], text=True, capture_output=True, timeout=45)
    assert result.returncode == expected, f"unexpected CLI exit {result.returncode}"
    return result.stdout if not expected else result.stderr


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
        assert mcp.tool_scaffold("sample")["ok"]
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
        assert mcp.tool_eject(target_dir="out")["ok"]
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
        result = json.loads(cli("jobs", "purge", "--older-than", "bogus", "--json", expected=1))
    else:
        result = mcp.tool_jobs_purge(older_than="bogus")
    assert result["ok"] is False
    for sample in ("7d", "24h", "30m", "60s"):
        assert sample in result["error"]


@pytest.mark.parametrize("surface", ["CLI", "MCP"])
def test_job_times(surface, project):
    result = json.loads(cli("jobs", "list", "--json")) if surface == "CLI" else mcp.tool_jobs_list()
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
        detail, listing = mcp.tool_users_show(ADDRESS), mcp.tool_users_list()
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
