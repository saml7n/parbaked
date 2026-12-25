"""Standalone eject surfaces and PostgreSQL idempotency constraints."""

import ast
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from sqlmodel import SQLModel
from typer.testing import CliRunner

from parbaked.cli.main import app as cli_app
from parbaked.eject import eject
from parbaked.exceptions import EjectError
from parbaked.mcp.server import tool_eject

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'source.db'}")
    (tmp_path / "parbaked.toml").write_text('app_name = "export-test"\n')
    previous_tables = set(SQLModel.metadata.tables)
    yield tmp_path
    for table in set(SQLModel.metadata.tables) - previous_tables:
        SQLModel.metadata.remove(SQLModel.metadata.tables[table])
    for name in ("models", "models.note"):
        sys.modules.pop(name, None)


def test_postgres_export_has_partial_unique_job_index(project: Path) -> None:
    out = eject(project / "default")
    ddl = (out / "schema.postgres.sql").read_text()
    statement = (
        "CREATE UNIQUE INDEX idx_jobs_idem_unique "
        "ON _parbaked_jobs (function_ref, idempotency_key) "
        "WHERE idempotency_key IS NOT NULL AND status IN ('pending', 'running', 'done');"
    )
    assert ddl.count(statement) == 1
    assert ddl.index("CREATE TABLE _parbaked_jobs") < ddl.index(statement)
    assert "COLLATE NOCASE" not in ddl
    assert not (out / "main.py").exists()
    assert not (out / "requirements.txt").exists()
    assert "parbaked.runtime:create_app" in (out / "Dockerfile").read_text()


@pytest.mark.parametrize("surface", ["python", "mcp", "cli", "json"])
def test_standalone_eject_surfaces(project: Path, surface: str) -> None:
    out = project / "export"
    payload = None
    if surface == "python":
        assert eject(out, standalone=True) == out
    elif surface == "mcp":
        payload = tool_eject(target_dir="export", standalone=True)
    else:
        args = ["eject", "--output", "export", "--standalone"]
        if surface == "json":
            args.append("--json")
        result = CliRunner().invoke(cli_app, args)
        assert result.exit_code == 0, result.output
        if surface == "json":
            payload = json.loads(result.stdout)
    if payload is not None:
        assert payload["ok"] is True
        assert {"main.py", "requirements.txt", "pyproject.toml"} <= set(payload["files"])

    tree = ast.parse((out / "main.py").read_text())
    imports = [
        name
        for node in ast.walk(tree)
        for name in (
            [alias.name for alias in node.names]
            if isinstance(node, ast.Import)
            else [node.module]
            if isinstance(node, ast.ImportFrom)
            else []
        )
    ]
    assert not any(name and name.split(".")[0] == "parbaked" for name in imports)
    metadata = tomllib.loads((out / "pyproject.toml").read_text())["project"]
    requirements = (out / "requirements.txt").read_text().splitlines()
    assert metadata["name"] == "export-test"
    assert metadata["dependencies"] == requirements
    assert all("parbaked" not in requirement.lower() for requirement in requirements)
    assert len(requirements) >= 8
    dockerfile = (out / "Dockerfile").read_text()
    assert "pip install --no-cache-dir -r requirements.txt" in dockerfile
    assert '"uvicorn", "main:app"' in dockerfile
    assert '"--port", "8080"' in dockerfile
    assert "parbaked" not in dockerfile
    assert "internal_port = 8080" in (out / "fly.toml").read_text()
    assert "data/" in (out / ".dockerignore").read_text()
    manifest = (out / "MANIFEST.md").read_text()
    assert all(name in manifest for name in ("main.py", "requirements.txt", "uvicorn main:app"))
    assert "de-parbaked project metadata" in manifest


@pytest.mark.parametrize("value", [None, "true", 1])
def test_mcp_rejects_non_boolean_standalone(project: Path, value: object) -> None:
    assert tool_eject(target_dir="invalid", standalone=value) == {
        "ok": False,
        "error": f"standalone must be a bool, got {type(value).__name__}",
    }
    assert not (project / "invalid").exists()


def test_standalone_rejects_invalid_consumer_toml(project: Path) -> None:
    (project / "pyproject.toml").write_text("[project")
    with pytest.raises(EjectError, match="Cannot convert pyproject.toml"):
        eject(project / "export", standalone=True)


def test_standalone_retains_consumer_dependencies_and_metadata(project: Path) -> None:
    (project / "pyproject.toml").write_text(
        """\
[project]
name = "custom-project"
version = "1.2.3"
dependencies = [
    "ParBaked[mcp]==1.4.1",
    "fastapi>=0.130",
    "httpx>=0.27", # needed by consumer routes
]
authors = [{name = "Consumer"}]

[project.optional-dependencies]
extra = ["parbaked @ https://example.com/build.whl", "rich~=13.0"]

[dependency-groups]
dev = [{include-group = "test"}, "parbaked"]
test = ["pytest"]

[tool.uv.sources]
parbaked = {path = "../kernel"}
"""
    )
    out = eject(project / "export", standalone=True)
    metadata = tomllib.loads((out / "pyproject.toml").read_text())
    package = metadata["project"]
    assert (package["name"], package["version"]) == ("custom-project", "1.2.3")
    assert package["authors"] == [{"name": "Consumer"}]
    assert package["dependencies"] == (out / "requirements.txt").read_text().splitlines()
    assert package["dependencies"][:2] == ["fastapi>=0.130", "httpx>=0.27"]
    assert package["optional-dependencies"] == {"extra": ["rich~=13.0"]}
    assert metadata["dependency-groups"] == {"dev": [{"include-group": "test"}], "test": ["pytest"]}
    assert metadata["tool"]["uv"]["sources"] == {}
    assert "parbaked" not in (out / "pyproject.toml").read_text().lower()
    assert "ParBaked[mcp]" in (project / "pyproject.toml").read_text()


_RUNTIME_CHECK = """\
import importlib.abc
import sqlite3
import sys
from pathlib import Path

class NoKernel(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "parbaked" or fullname.startswith("parbaked."):
            raise AssertionError(f"kernel import: {fullname}")

sys.meta_path.insert(0, NoKernel())
from fastapi.testclient import TestClient
from main import app

account = {"email": "reader@example.com", "name": "Reader", "password": "local-test-pass"}
with TestClient(app) as client:
    health = client.get("/health")
    assert health.json() == {"status": "ok"}
    assert health.headers["x-content-type-options"] == "nosniff"
    assert app.title == "Independent"
    assert client.get("/").json() == {"home": True}
    assert client.get("/status/").json() == {"ready": True}
    assert client.get("/_hidden/").status_code == 404
    assert client.get("/api/profile/").status_code == 401
    page = client.get("/frontend/page", headers={"Accept": "text/html"})
    assert page.status_code == 200
    nonce = page.text.split('nonce="')[1].split('"')[0]
    assert f"'nonce-{nonce}'" in page.headers["content-security-policy"]
    assert client.get("/auth/unknown", headers={"Accept": "text/html"}).status_code == 404
    assert client.get("/admin/api/users").status_code == 401
    assert client.post("/auth/admin/login", json={"password": "wrong"}).status_code == 401
    with sqlite3.connect("standalone.db") as conn:
        assert conn.execute("SELECT count(*) FROM notes").fetchone() == (0,)

    admin = client.post("/auth/admin/login", json={"password": "test-admin-only"})
    assert admin.status_code == 200, admin.text
    admin_auth = {"Authorization": "Bearer " + admin.json()["access_token"]}
    assert client.get("/admin/api/users", headers=admin_auth).json() == {"users": []}
    assert client.post("/admin/api/users/missing/approve", headers=admin_auth).status_code == 404

    signup = client.post("/auth/signup", json=account)
    assert signup.status_code == 201, signup.text
    user_id = signup.json()["user_id"]
    assert signup.json() == {"user_id": user_id, "status": "pending", "email_sent": False}
    duplicate = client.post("/auth/signup", json=account)
    assert duplicate.status_code == 201 and duplicate.json()["user_id"] != user_id
    login = {"email": account["email"], "password": account["password"]}
    assert client.post("/auth/login", json=login).status_code == 403
    assert client.get("/admin/api/users?status=pending", headers=admin_auth).json()["users"][0][
        "id"
    ] == user_id
    approved = client.post(f"/admin/api/users/{user_id}/approve", headers=admin_auth)
    assert approved.json()["status"] == "active"
    signed_in = client.post("/auth/login", json=login)
    assert signed_in.status_code == 200, signed_in.text
    user_auth = {"Authorization": "Bearer " + signed_in.json()["access_token"]}
    assert client.get("/auth/me", headers=user_auth).json()["email"] == account["email"]
    assert client.get("/api/profile/", headers=user_auth).json() == {"email": account["email"]}
    assert client.get("/admin/api/users", headers=user_auth).status_code == 403
    assert client.post(f"/admin/api/users/{user_id}/reject", headers=admin_auth).json()[
        "status"
    ] == "rejected"
    assert client.get("/auth/me", headers=user_auth).status_code == 401
    assert client.post("/auth/login", json=login).status_code == 403
    assert Path("events.txt").read_text().splitlines() == ["signup", "approve", "reject"]
    for _ in range(3):
        assert client.post("/auth/signup", json=account).status_code == 201
    assert client.post("/auth/signup", json=account).status_code == 429
assert not any(name == "parbaked" or name.startswith("parbaked.") for name in sys.modules)
"""


@pytest.mark.parametrize("package_models", [False, True])
def test_ejected_runtime_boots_with_kernel_imports_blocked(
    project: Path, package_models: bool
) -> None:
    (project / "routes/api").mkdir(parents=True)
    (project / "routes/index.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
        '@router.get("/")\ndef index():\n    return {"home": True}\n'
    )
    (project / "routes/status.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
        '@router.get("/")\ndef status():\n    return {"ready": True}\n'
    )
    (project / "routes/api/profile.py").write_text(
        "from fastapi import APIRouter, Depends\n"
        "from parbaked import (current_user as user_dependency, BackgroundTasks)\n"
        "router = APIRouter()\n"
        '@router.get("/")\ndef profile(tasks: BackgroundTasks, user=Depends(user_dependency)):\n'
        '    return {"email": user.email}\n'
    )
    (project / "routes/_hidden.py").write_text('raise AssertionError("private route imported")\n')
    model_file = Path("models.py")
    if package_models:
        Path("models").mkdir()
        model_file = Path("models/__init__.py")
    model_file.write_text(
        "from sqlmodel import Field, SQLModel\n"
        "class Note(SQLModel, table=True):\n"
        '    __tablename__ = "notes"\n'
        "    id: int | None = Field(default=None, primary_key=True)\n"
    )
    (project / "hooks.py").write_text(
        "from pathlib import Path\n"
        'def event(name):\n    with Path("events.txt").open("a") as out:\n'
        '        out.write(name + "\\n")\n'
        'def on_signup(user): event("signup")\n'
        'def on_approve(user): event("approve")\n'
        'def on_reject(user): event("reject")\n'
    )
    (project / "web").mkdir()
    (project / "web/index.html").write_text('<script nonce="{{__CSP_NONCE__}}"></script>')

    out = eject(project / "export", standalone=True)
    assert (out / model_file).read_bytes() == model_file.read_bytes()
    for name in ("hooks.py", "routes/index.py", "web/index.html"):
        assert (out / name).read_bytes() == (project / name).read_bytes()
    assert "from main import" in (out / "routes/api/profile.py").read_text()
    assert "from parbaked import" in (project / "routes/api/profile.py").read_text()
    env = {
        **os.environ,
        "PYTHONPATH": "",
        "PARBAKED_DATABASE_URL": "sqlite:///./standalone.db",
        "JWT_SECRET": "test-secret-only-at-least-32-bytes",
        "PARBAKED_ADMIN_PASSWORD": "test-admin-only",
        "APP_NAME": "Independent",
        "ENV": "production",
    }
    env.pop("DATABASE_URL", None)
    env.pop("ADMIN_PASSWORD", None)
    proc = subprocess.run(
        [sys.executable, "-c", _RUNTIME_CHECK], cwd=out, env=env, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
