from __future__ import annotations

import json
import os
import stat
import sys
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from typer.testing import CliRunner

from parbaked.app import Parbaked
from parbaked.auth.tokens import create_admin_session_token
from parbaked.cli.main import app as cli_app
from parbaked.config import ParbakedConfig
from parbaked.email import ConsoleEmail
from parbaked.maintenance import MaintenanceOptions, MaintenanceStore
from parbaked.runtime import create_app
from tests._admin_helpers import admin_login, admin_post

API = "/admin/api/maintenance"
FORM = "/auth/admin/maintenance"
RUNNER = CliRunner()


def _app(root: Path) -> tuple[FastAPI, Parbaked]:
    app = FastAPI()
    app.get("/custom")(lambda: {"working": True})
    pb = Parbaked(
        app,
        project_root=root,
        config=ParbakedConfig(
            app_url="http://testserver",
            admin_email=None,
            ratelimit_admin_login="1000/minute",
        ),
        database_url="sqlite:///test.db",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return app, pb


@pytest.fixture
def setup(tmp_path):
    app, pb = _app(tmp_path)
    return TestClient(app), pb, app.state.maintenance


def _bearer(pb: Parbaked) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_admin_session_token(pb.config, ttl_hours=1)}"}


def test_file_store_defaults_and_replacement_without_sqlite(tmp_path):
    db = tmp_path / "app.db"
    store = MaintenanceStore(f"sqlite+pysqlite:///{db}")
    assert store.read().model_dump() == {
        "enabled": False,
        "mode": "off",
        "message": None,
        "retry_after": None,
        "updated_at": None,
    }
    state = store.update(MaintenanceOptions(enabled=True, message="Backup", retry_after=30))
    assert state.enabled and state.mode == "full"
    assert datetime.fromisoformat(state.updated_at).utcoffset() == timedelta(0)
    assert json.loads((tmp_path / "app.db.maintenance.json").read_text()) == state.model_dump()
    assert not db.exists()
    with pytest.raises(ValidationError):
        MaintenanceOptions(enabled=True, retry_after=-1)
    assert store.read() == state
    store.update(MaintenanceOptions(enabled=False))
    assert store.read().mode == "off"
    assert list(tmp_path.iterdir()) == []
    assert store.update(MaintenanceOptions(enabled=False)) == store.read()


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_sidecar_is_readable_by_server_running_as_a_different_user(tmp_path):
    store = MaintenanceStore(f"sqlite:///{tmp_path / 'app.db'}")
    store.update(MaintenanceOptions(enabled=True))
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o644


@pytest.mark.parametrize("uri_flag", ["true", "TRUE"])
def test_localhost_sqlite_uri_shares_state_with_plain_path(tmp_path, uri_flag):
    db = tmp_path / "app with spaces.db"
    store = MaintenanceStore(f"sqlite:///{db}")
    localhost = db.as_uri().replace("file://", "file://localhost", 1)
    uri_store = MaintenanceStore(f"sqlite:///{localhost}?uri={uri_flag}")
    assert uri_store.path == store.path
    enabled = uri_store.update(MaintenanceOptions(enabled=True))
    assert store.read() == enabled


def test_windows_drive_sqlite_uri_shares_state_with_plain_path(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    store = MaintenanceStore("sqlite:///C:/maintenance-test/app.db")
    uri_store = MaintenanceStore("sqlite:///file:///C:/maintenance-test/app.db?uri=true")
    assert uri_store.path == store.path


@pytest.mark.parametrize("failure", ["corrupt_json", "read_error"])
def test_unreadable_sidecar_fails_cli_but_not_requests(
    setup, tmp_path, monkeypatch, caplog, failure
):
    client, pb, store = setup
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").touch()
    monkeypatch.setenv("PARBAKED_DATABASE_URL", "sqlite:///test.db")
    store.update(MaintenanceOptions(enabled=True))
    if failure == "corrupt_json":
        store.path.write_text('{"message":"private input",')
    else:
        read_bytes = Path.read_bytes
        sidecar = store.path

        def fail_for_sidecar(path):
            if path == sidecar:
                raise PermissionError("private input")
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", fail_for_sidecar)

    result = RUNNER.invoke(cli_app, ["maintenance", "status", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {
        "ok": False,
        "error": "Could not read or write the maintenance state file.",
    }
    assert client.get("/custom").status_code == 200
    assert client.get(API, headers=_bearer(pb)).json()["mode"] == "off"
    assert admin_login(client).status_code == 303
    assert '<option value="off" selected>' in client.get("/auth/admin").text
    assert "Could not read maintenance state" in caplog.text
    assert "private input" not in caplog.text


@pytest.mark.parametrize(
    "url", ["sqlite://", "sqlite:///:memory:", "sqlite:///file::memory:?uri=true"]
)
def test_in_memory_state_is_per_store(url):
    first, second = MaintenanceStore(url), MaintenanceStore(url)
    assert first.path is second.path is None
    first.update(MaintenanceOptions(enabled=True, mode="signups"))
    assert first.read().mode == "signups"
    assert not second.read().enabled


def test_full_mode_keeps_health_and_admin_reachable(setup):
    client, pb, store = setup
    assert client.get("/custom").json() == {"working": True}
    store.update(MaintenanceOptions(enabled=True))
    for method, path in (
        ("GET", "/custom"),
        ("GET", "/healthcheck"),
        ("GET", "/admin/apicalypse"),
        ("POST", "/auth/signup"),
        ("POST", "/auth/login"),
    ):
        response = client.request(method, path)
        assert response.status_code == 503
        assert response.json()["mode"] == "full"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert "retry-after" not in response.headers

    for path in ("/health", "/healthz"):
        assert client.get(path).status_code == 200
    assert admin_login(client).status_code == 303
    for path in ("/auth/admin", "/auth/admin/jobs"):
        assert client.get(path).status_code == 200
    assert client.get("/admin/api/users", headers=_bearer(pb)).status_code == 200
    store.update(MaintenanceOptions(enabled=False))
    assert client.get("/custom").status_code == 200


def test_signup_pause_only_blocks_signup_posts(setup):
    client, _, store = setup
    store.update(MaintenanceOptions(enabled=True, mode="signups"))
    for path in ("/auth/signup", "/auth/signup/"):
        response = client.post(path)
        assert response.status_code == 503
        assert response.json() == {
            "detail": "Signups are temporarily paused.",
            "maintenance": True,
            "mode": "signups",
        }
    assert client.get("/auth/signup").status_code == 405
    assert client.post("/auth/login", json={}).status_code == 422
    assert client.get("/custom").status_code == 200
    store.update(MaintenanceOptions(enabled=False))
    assert client.post("/auth/signup", json={}).status_code == 422


def test_signup_pause_blocks_invite_redemption_but_not_invite_pages(setup):
    client, pb, store = setup
    signup = {
        "email": "invitee@example.com",
        "name": "Invitee",
        "password": "Example-parbaked-534!",
    }
    invite = client.post(
        "/admin/api/users/invite", headers=_bearer(pb), json={"email": signup["email"]}
    )
    assert invite.status_code == 200
    url = invite.json()["invite_url"]
    store.update(MaintenanceOptions(enabled=True, mode="signups"))
    assert client.get(url).status_code == 200
    assert client.post(url, json=signup).status_code == 503
    assert client.post(f"{url}/", data=signup).status_code == 503
    store.update(MaintenanceOptions(enabled=False))
    assert client.post(url, json=signup).status_code == 201


@pytest.mark.parametrize(
    ("accept", "html"),
    [
        ("text/html,application/xhtml+xml,*/*;q=0.8", True),
        ("text/html, */*", True),
        ("text/html;q=0, */*;q=1", False),
        ("text/html;q=0.5, application/json", False),
        ("text/html;q=invalid, application/json", False),
        ("application/json", False),
        ("text/*, application/json;q=0.1", True),
        ("text/html;q=0, text/*, application/json;q=0.1", False),
        ("text/*, application/json", False),
        ("text/*, */*", True),
        ("*/*", False),
    ],
)
def test_negotiation_retry_after_and_html_escaping(setup, accept, html):
    client, _, store = setup
    message = '<script>alert("maintenance")</script>'
    store.update(MaintenanceOptions(enabled=True, message=message, retry_after=0))
    response = client.get("/custom", headers={"Accept": accept})
    assert response.status_code == 503
    assert response.headers["retry-after"] == "0"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["vary"] == "Accept"
    if html:
        assert response.headers["content-type"].startswith("text/html")
        assert "content-security-policy" in response.headers
        assert message not in response.text
        assert "&lt;script&gt;alert(&quot;maintenance&quot;)&lt;/script&gt;" in response.text
    else:
        assert response.json() == {"detail": message, "maintenance": True, "mode": "full"}


def test_admin_api_requires_bearer_and_updates_live_state(setup, caplog):
    client, pb, _ = setup
    assert client.get(API).status_code == 401
    assert client.post(API, json={"enabled": True}).status_code == 401
    headers = _bearer(pb)
    assert client.get(API, headers=headers).json()["mode"] == "off"

    with caplog.at_level("INFO", logger="parbaked.audit"):
        response = client.post(API, headers=headers, json={"enabled": True})
    assert response.status_code == 200
    assert response.json()["mode"] == "full"
    assert client.get(API, headers=headers).json() == response.json()
    assert client.get("/custom").status_code == 503
    assert any(record.message == "admin.maintenance.update" for record in caplog.records)

    response = client.post(API, headers=headers, json={"enabled": True, "mode": "signups"})
    assert response.json()["mode"] == "signups"
    assert client.get("/custom").status_code == 200
    assert client.post("/auth/signup").status_code == 503
    response = client.post(API, headers=headers, json={"enabled": False})
    assert response.json()["mode"] == "off"
    assert client.post("/auth/signup", json={}).status_code == 422


def test_admin_write_failures_return_safe_json_and_html(setup, monkeypatch):
    client, pb, store = setup

    def deny_write(*args, **kwargs):
        raise PermissionError("private filesystem path")

    monkeypatch.setattr("parbaked.maintenance.NamedTemporaryFile", deny_write)
    response = client.post(API, headers=_bearer(pb), json={"enabled": True})
    assert response.status_code == 500
    assert response.json() == {"detail": "Could not update maintenance mode."}

    assert admin_login(client).status_code == 303
    response = admin_post(client, FORM, {"mode": "full"})
    assert response.status_code == 500
    assert response.headers["content-type"].startswith("text/html")
    assert "Could not update maintenance mode." in response.text
    assert "private filesystem path" not in response.text
    assert store.read().mode == "off"


@pytest.mark.parametrize("payload", [{}, {"mode": "unknown"}, {"retry_after": -1}])
def test_invalid_api_updates_leave_state_unchanged(setup, payload):
    client, pb, store = setup
    original = store.read()
    if payload:
        payload = {"enabled": True, **payload}
    assert client.post(API, headers=_bearer(pb), json=payload).status_code == 422
    assert store.read() == original


def test_enabling_with_mode_off_is_rejected_without_changing_live_state(setup):
    client, pb, store = setup
    original = store.update(MaintenanceOptions(enabled=True))
    response = client.post(API, headers=_bearer(pb), json={"enabled": True, "mode": "off"})
    assert response.status_code == 422
    assert "mode cannot be 'off' when enabled is True" in response.json()["detail"][0]["msg"]
    assert store.read() == original


def test_dashboard_requires_session_and_csrf_and_can_switch_modes(setup):
    client, _, store = setup
    assert client.post(FORM, data={"mode": "full", "_csrf": "wrong"}).status_code == 401
    assert admin_login(client).status_code == 303
    dashboard = client.get("/auth/admin")
    assert f'action="{FORM}"' in dashboard.text
    assert '<option value="off" selected>' in dashboard.text
    assert client.post(FORM, data={"mode": "full", "_csrf": "wrong"}).status_code == 403
    assert admin_post(client, FORM, {"mode": "unknown"}).status_code == 422
    assert store.read().mode == "off"

    for mode in ("full", "signups", "off"):
        response = admin_post(client, FORM, {"mode": mode})
        assert response.status_code == 303
        assert response.headers["location"] == "/auth/admin"
        assert f'<option value="{mode}" selected>' in client.get("/auth/admin").text
        assert store.read().mode == mode


def test_cli_live_toggle_and_kernel_restart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "Test"\n')
    monkeypatch.setenv("PARBAKED_DATABASE_URL", "sqlite:///test.db")

    def boot():
        app = create_app(config_path=tmp_path, banner=False)
        app.get("/custom")(lambda: {"working": True})
        return TestClient(app)

    def cli(*args):
        result = RUNNER.invoke(cli_app, ["maintenance", *args])
        assert result.exit_code == 0, result.output
        return result.stdout

    assert cli("status").strip() == "Maintenance mode: off"
    first = boot()
    assert first.get("/custom").status_code == 200
    enabled = json.loads(
        cli("on", "--mode", "full", "--message", "Backup", "--retry-after", "120", "--json")
    )
    assert enabled["ok"] and enabled["mode"] == "full"
    assert first.get("/custom").status_code == 503

    second = boot()
    response = second.get("/custom")
    assert response.status_code == 503
    assert response.json()["detail"] == "Backup"
    assert response.headers["retry-after"] == "120"
    assert json.loads(cli("status", "--json")) == enabled

    assert cli("on", "--mode", "signups").strip() == "Maintenance mode: signups"
    assert second.get("/custom").status_code == 200
    assert second.post("/auth/signup").status_code == 503
    assert json.loads(cli("off", "--json"))["mode"] == "off"
    assert second.post("/auth/signup", json={}).status_code == 422
    assert boot().get("/custom").status_code == 200


def test_cli_quiet_maintenance_toggle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "Test"\n')
    monkeypatch.setenv("PARBAKED_DATABASE_URL", "sqlite:///test.db")

    result = RUNNER.invoke(
        cli_app, ["--quiet", "maintenance", "on", "--message", "Backup", "--retry-after", "120"]
    )
    assert result.exit_code == 0, result.output
    assert result.stdout == ""

    result = RUNNER.invoke(cli_app, ["-q", "maintenance", "status", "--json"])
    assert result.exit_code == 0, result.output
    state = json.loads(result.stdout)
    assert (state["mode"], state["message"], state["retry_after"]) == ("full", "Backup", 120)

    result = RUNNER.invoke(cli_app, ["-q", "maintenance", "off"])
    assert result.exit_code == 0, result.output
    assert result.stdout == ""

    result = RUNNER.invoke(cli_app, ["maintenance", "status"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "Maintenance mode: off"


def test_cli_rejects_invalid_options_and_unsupported_context(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = RUNNER.invoke(cli_app, ["maintenance", "status", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stderr)["ok"] is False

    (tmp_path / "parbaked.toml").touch()
    for args in (["--mode", "off"], ["--retry-after", "-1"]):
        result = RUNNER.invoke(cli_app, ["maintenance", "on", *args])
        assert result.exit_code == 2
    monkeypatch.setenv("PARBAKED_DATABASE_URL", "sqlite:///:memory:")
    result = RUNNER.invoke(cli_app, ["maintenance", "on", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {
        "ok": False,
        "error": "Maintenance CLI requires file-backed SQLite.",
    }


def test_cli_via_sqlite_symlink_updates_running_app(setup, tmp_path, monkeypatch):
    client, _, store = setup
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").touch()
    try:
        (tmp_path / "alias.db").symlink_to("test.db")
    except (NotImplementedError, OSError) as exc:
        if os.name != "nt":
            raise
        pytest.skip(f"SQLite symlink unavailable: {exc}")
    monkeypatch.setenv("PARBAKED_DATABASE_URL", "sqlite:///alias.db")

    result = RUNNER.invoke(cli_app, ["maintenance", "on", "--json"])
    assert result.exit_code == 0, result.output
    assert client.get("/custom").status_code == 503
    assert store.path.exists()
    assert not (tmp_path / "alias.db.maintenance.json").exists()

    result = RUNNER.invoke(cli_app, ["maintenance", "off", "--json"])
    assert result.exit_code == 0, result.output
    assert client.get("/custom").status_code == 200
    assert not store.path.exists()


def test_repointed_sqlite_symlink_is_resolved_on_every_operation(tmp_path):
    link = tmp_path / "app.db"
    try:
        link.symlink_to("first.db")
    except (NotImplementedError, OSError) as exc:
        if os.name != "nt":
            raise
        pytest.skip(f"SQLite symlink unavailable: {exc}")
    database_url = f"sqlite:///{link}"
    running = MaintenanceStore(database_url)
    original = running.update(MaintenanceOptions(enabled=True, message="First database"))
    assert running.path == tmp_path / "first.db.maintenance.json"

    link.unlink()
    link.symlink_to("second.db")
    cli = MaintenanceStore(database_url)
    assert not running.read().enabled
    changed = cli.update(MaintenanceOptions(enabled=True, message="Second database"))
    assert running.read() == changed
    running.update(MaintenanceOptions(enabled=False))
    assert not cli.read().enabled
    assert MaintenanceStore(f"sqlite:///{tmp_path / 'first.db'}").read() == original
