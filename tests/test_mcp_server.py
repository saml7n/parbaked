"""parbaked MCP server tools (#81, v1.1).

Tests every tool's input contract + output schema directly — no MCP
transport involved, since the transport is just a thin wrapper. Pins
that the tool surface stays stable across releases (the data format
guarantees apply to the MCP shapes too).
"""

from __future__ import annotations

import json
import os
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail
from parbaked.mcp import server as mcp


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)


def _make_project(tmp_path: Path) -> ParbakedConfig:
    """Scaffold a fake parbaked project + bring up the kernel once so
    the DB exists. Returns the live config."""
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        admin_email="admin@example.com",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return config


# -------------------- scaffold --------------------


def test_scaffold_creates_kernel_layout(tmp_path: Path) -> None:
    result = mcp.tool_scaffold("agentapp", parent=str(tmp_path))
    assert result["ok"] is True
    proj = Path(result["path"])
    assert (proj / "parbaked.toml").exists()
    assert (proj / "routes" / "__init__.py").exists()  # routes/ kept by __init__
    assert (proj / "models.py").exists()
    assert (proj / "web" / "index.html").exists()  # v1.3 placeholder
    # The agent gets a chained next-step plan in the response
    assert any("parbaked dev" in step for step in result["next"])


def test_scaffold_refuses_to_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "agentapp"
    target.mkdir()
    result = mcp.tool_scaffold("agentapp", parent=str(tmp_path))
    assert result["ok"] is False
    assert "already exists" in result["error"]


# -------------------- add_route --------------------


def test_add_route_writes_file_with_correct_method(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/leaderboard", http_method="post")
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "@router.post" in body
    assert "router = APIRouter()" in body


def test_add_route_with_auth_imports_current_user(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/me", requires_auth=True)
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "from parbaked import current_user" in body
    assert "Depends(current_user)" in body


def test_add_route_path_must_start_with_slash(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("nope")
    assert result["ok"] is False
    assert "/" in result["error"]


def test_add_route_outside_project_fails(tmp_path: Path) -> None:
    result = mcp.tool_add_route("/foo")
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]


def test_add_route_refuses_overwrite(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    mcp.tool_add_route("/foo")
    result = mcp.tool_add_route("/foo")
    assert result["ok"] is False


def test_add_route_nested_path(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/api/users")
    assert result["ok"] is True
    assert "routes/api/users.py" in result["file"]


def test_add_route_rejects_unknown_http_method(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/foo", http_method="OPTIONS")
    assert result["ok"] is False


# -------------------- add_model --------------------


def test_add_model_appends_class_to_models_py(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Note", {"body": "str", "score": "int | None"})
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "class Note(SQLModel, table=True):" in body
    assert 'user_id: UUID = Field(foreign_key="users.id")' in body
    assert "body: str" in body
    assert "score: int | None" in body


def test_add_model_rejects_lowercase_name(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("note", {"body": "str"})
    assert result["ok"] is False


def test_add_model_rejects_bad_field_names(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Note", {"123-bad": "str"})
    assert result["ok"] is False


# -------------------- users_list / users_approve --------------------


def test_users_list_returns_structured_rows(tmp_path: Path, monkeypatch) -> None:
    _make_project(tmp_path)
    # Seed a signup via the kernel
    from fastapi.testclient import TestClient

    from parbaked.runtime import create_app
    runtime_app = create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    TestClient(runtime_app).post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "Alice", "password": "longenoughpassword"},
    )

    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_users_list()
    assert result["ok"] is True
    assert len(result["users"]) == 1
    user = result["users"][0]
    assert user["email"] == "alice@example.com"
    assert user["name"] == "Alice"
    assert "id" in user
    assert "created_at" in user
    # ``is_admin`` was dropped in #130 (mode-conditional admin auth) —
    # the MCP user row should not carry the field anymore.
    assert "is_admin" not in user


# -------------------- email_setup_status --------------------


def test_email_setup_status_reports_disabled(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    result = mcp.tool_email_setup_status()
    assert result["ok"] is True
    assert result["mode"] == "disabled"


def test_email_setup_status_reports_console_when_admin_email_set(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "ops@example.com")
    result = mcp.tool_email_setup_status()
    assert result["ok"] is True
    assert result["mode"] == "console"


def test_email_setup_status_reports_resend_when_key_set(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    monkeypatch.setenv("PARBAKED_RESEND_KEY", "re_xxx")
    result = mcp.tool_email_setup_status()
    assert result["ok"] is True
    assert result["mode"] == "resend"


# -------------------- deploy_status --------------------


def test_deploy_status_false_before_first_deploy(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_deploy_status()
    assert result["ok"] is True
    assert result["deployed"] is False


def test_deploy_status_returns_url_after_wizard(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(json.dumps({
        "fly_app_name": "myapp",
        "first_deploy_at": "2026-05-18T00:00:00+00:00",
    }))
    result = mcp.tool_deploy_status()
    assert result["ok"] is True
    assert result["deployed"] is True
    assert result["fly_app_name"] == "myapp"
    assert result["url"] == "https://myapp.fly.dev"


def test_deploy_status_handles_corrupt_state(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text("not json")
    result = mcp.tool_deploy_status()
    assert result["ok"] is True
    assert result["deployed"] is False


# -------------------- deploy --------------------


def test_deploy_refuses_before_onboarding(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_deploy()
    assert result["ok"] is False
    assert "parbaked init" in result["error"]


# -------------------- build_server --------------------


def test_build_server_registers_every_tool() -> None:
    """The MCP server must surface every TOOLS entry — if a new tool is
    added in TOOLS but forgotten in build_server, this catches it."""
    pytest.importorskip("mcp")
    server = mcp.build_server()
    # FastMCP exposes registered tools via _tool_manager._tools
    registered = set(server._tool_manager._tools.keys())
    assert registered == set(mcp.TOOLS.keys())


def test_build_server_errors_cleanly_without_mcp_extra(monkeypatch) -> None:
    """If ``mcp`` isn't installed, the CLI must surface the install
    hint rather than a raw ImportError."""
    import importlib.util as _util

    original = _util.find_spec
    monkeypatch.setattr(
        _util,
        "find_spec",
        lambda name: None if name == "mcp" else original(name),
    )
    # _have_mcp returns False but build_server still tries the direct
    # import; we simulate the missing extra by stubbing sys.modules.
    import sys
    saved = sys.modules.pop("mcp.server.fastmcp", None)
    sys.modules["mcp.server.fastmcp"] = None  # type: ignore[assignment]
    try:
        with pytest.raises(ImportError) as exc_info:
            mcp.build_server()
        assert "parbaked[mcp]" in str(exc_info.value)
    finally:
        if saved is not None:
            sys.modules["mcp.server.fastmcp"] = saved
        else:
            sys.modules.pop("mcp.server.fastmcp", None)
