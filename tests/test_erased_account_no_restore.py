"""Regression tests: GDPR-erased account placeholders cannot be restored or approved.

Accounts erased via ``DELETE /auth/me`` leave a tombstoned placeholder row
(``status="rejected"``, ``password_hash="!deleted!"``). None of the approval
surfaces (admin dashboard UI, dashboard POST, admin HTTP API, CLI, MCP, or
email magic-link) may reactivate that placeholder or trigger ``on_approve``
hooks or welcome email. Ordinary admin-rejected accounts must still be
restorable across every surface.
"""

from __future__ import annotations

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
from sqlmodel import Session, select

from parbaked.app import Parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.auth.tokens import create_admin_session_token, create_approval_token
from parbaked.email import ConsoleEmail
from parbaked.mcp import server as mcp
from parbaked.operations.users import ApproveOutcome, approve_user, is_erased_user


@pytest.fixture(autouse=True)
def _clear_ambient_email_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.casefold() == "parbaked_admin_email" or "resend" in key.casefold():
            monkeypatch.delenv(key)


def _bootstrap_app(tmp_path: Path):
    """Create a fresh Parbaked app with hook + email recorders."""
    email_buf = StringIO()
    approved_hooks: list[str] = []

    app = FastAPI()
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'parbaked.db'}",
        admin_password="testadminpassword",
        email=ConsoleEmail(buffer=email_buf),
        banner=False,
    )

    pb.hooks.on_approve = lambda user: approved_hooks.append(user.email)

    client = TestClient(app)
    return app, pb, client, email_buf, approved_hooks


def _create_erased_and_rejected_users(pb: Parbaked, client: TestClient) -> tuple[User, User]:
    """Seed one active user then erase via ``DELETE /auth/me``, plus one ordinary rejected user."""
    for email_addr, name in (
        ("erased@example.com", "Erased User"),
        ("rejected@example.com", "Rejected User"),
    ):
        r = client.post(
            "/auth/signup",
            json={
                "email": email_addr,
                "name": name,
                "password": "longenoughpassword",
            },
        )
        assert r.status_code in (200, 201), r.text

    with Session(pb.engine) as session:
        erased_u = session.exec(select(User).where(User.email == "erased@example.com")).one()
        erased_u.status = UserStatus.active
        erased_u.email_verified_at = datetime.now(UTC)
        rejected_u = session.exec(select(User).where(User.email == "rejected@example.com")).one()
        rejected_u.status = UserStatus.rejected
        session.add(erased_u)
        session.add(rejected_u)
        session.commit()

    # Log in as erased@example.com and erase via DELETE /auth/me
    login = client.post(
        "/auth/login",
        json={"email": "erased@example.com", "password": "longenoughpassword"},
    )
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]
    erase_resp = client.delete(
        "/auth/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert erase_resp.status_code == 204, erase_resp.text

    with Session(pb.engine) as session:
        erased_row = session.exec(select(User).where(User.password_hash == "!deleted!")).one()
        rejected_row = session.exec(select(User).where(User.email == "rejected@example.com")).one()
        session.expunge(erased_row)
        session.expunge(rejected_row)
    return erased_row, rejected_row


def _admin_login_dashboard(client: TestClient) -> str:
    """Log into the HTML admin dashboard and return the active CSRF token."""
    page = client.get("/auth/admin/login")
    assert page.status_code == 200
    m = re.search(r'name="_csrf"\s+value="([^"]+)"', page.text)
    assert m is not None
    r = client.post(
        "/auth/admin/login",
        data={"password": "testadminpassword", "_csrf": m.group(1)},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    dash = client.get("/auth/admin")
    assert dash.status_code == 200
    m2 = re.search(r'name="_csrf"\s+value="([^"]+)"', dash.text)
    assert m2 is not None
    return m2.group(1)


def test_core_approve_user_blocks_erased_and_allows_rejected(tmp_path: Path) -> None:
    _app, pb, client, email_buf, hooks = _bootstrap_app(tmp_path)
    erased_u, rejected_u = _create_erased_and_rejected_users(pb, client)
    assert is_erased_user(erased_u)
    assert not is_erased_user(rejected_u)

    email_buf.truncate(0)
    email_buf.seek(0)
    hooks.clear()

    with Session(pb.engine) as session:
        erased_db = session.get(User, erased_u.id)
        assert erased_db is not None
        outcome = approve_user(
            erased_db,
            session,
            config=pb.config,
            email=pb.email,
            templates=pb.templates,
            hooks=pb.hooks,
            via="test",
        )
        assert outcome is ApproveOutcome.erased
        session.refresh(erased_db)
        assert erased_db.status == UserStatus.rejected
    assert hooks == []
    assert email_buf.getvalue() == ""

    # Ordinary rejected user can still be restored
    with Session(pb.engine) as session:
        rejected_db = session.get(User, rejected_u.id)
        assert rejected_db is not None
        outcome2 = approve_user(
            rejected_db,
            session,
            config=pb.config,
            email=pb.email,
            templates=pb.templates,
            hooks=pb.hooks,
            via="test",
        )
        assert outcome2 is ApproveOutcome.approved
        session.refresh(rejected_db)
        assert rejected_db.status == UserStatus.active
    assert hooks == ["rejected@example.com"]
    assert "rejected@example.com" in email_buf.getvalue()


def test_dashboard_hides_and_blocks_erased_restore_but_restores_rejected(
    tmp_path: Path,
) -> None:
    _app, pb, client, email_buf, hooks = _bootstrap_app(tmp_path)
    erased_u, rejected_u = _create_erased_and_rejected_users(pb, client)
    csrf = _admin_login_dashboard(client)

    email_buf.truncate(0)
    email_buf.seek(0)
    hooks.clear()

    dash = client.get("/auth/admin")
    assert dash.status_code == 200
    m = re.search(r'name="_csrf"\s+value="([^"]+)"', dash.text)
    assert m is not None
    csrf = m.group(1)
    assert f"/auth/admin/{erased_u.id}/approve" not in dash.text
    assert f"/auth/admin/{rejected_u.id}/approve" in dash.text

    # Direct POST to restore erased placeholder is rejected with 409
    r_erased = client.post(
        f"/auth/admin/{erased_u.id}/approve",
        data={"_csrf": csrf},
        follow_redirects=False,
    )
    assert r_erased.status_code == 409, r_erased.text
    assert r_erased.json()["detail"] == "Cannot restore an erased account"
    with Session(pb.engine) as session:
        assert session.get(User, erased_u.id).status == UserStatus.rejected
    assert hooks == []
    assert email_buf.getvalue() == ""

    # Ordinary rejected user still restores via dashboard POST
    r_rejected = client.post(
        f"/auth/admin/{rejected_u.id}/approve",
        data={"_csrf": csrf},
        follow_redirects=False,
    )
    assert r_rejected.status_code == 303, r_rejected.text
    with Session(pb.engine) as session:
        assert session.get(User, rejected_u.id).status == UserStatus.active
    assert hooks == ["rejected@example.com"]


def test_admin_api_blocks_erased_and_allows_rejected(tmp_path: Path) -> None:
    _app, pb, client, email_buf, hooks = _bootstrap_app(tmp_path)
    erased_u, rejected_u = _create_erased_and_rejected_users(pb, client)
    bearer = create_admin_session_token(pb.config, ttl_hours=1)
    headers = {"Authorization": f"Bearer {bearer}"}

    email_buf.truncate(0)
    email_buf.seek(0)
    hooks.clear()

    # The scrubbed .invalid sentinel is rejected up front (400), and even if an
    # erased placeholder carried a syntactically valid email the 409 guard blocks it.
    r_erased = client.post(f"/admin/api/users/{erased_u.email}/approve", headers=headers)
    assert r_erased.status_code in (400, 409), r_erased.text
    with Session(pb.engine) as session:
        row = session.get(User, erased_u.id)
        assert row is not None
        assert row.status == UserStatus.rejected
        row.email = "erased-valid@example.com"
        session.add(row)
        session.commit()
    r_erased_valid = client.post(
        "/admin/api/users/erased-valid@example.com/approve", headers=headers
    )
    assert r_erased_valid.status_code == 409, r_erased_valid.text
    assert r_erased_valid.json()["detail"] == "Cannot approve an erased account"
    with Session(pb.engine) as session:
        assert session.get(User, erased_u.id).status == UserStatus.rejected
    assert hooks == []
    assert email_buf.getvalue() == ""

    r_rejected = client.post(f"/admin/api/users/{rejected_u.email}/approve", headers=headers)
    assert r_rejected.status_code == 200, r_rejected.text
    assert r_rejected.json()["fired_hooks"] == ["on_approve"]
    with Session(pb.engine) as session:
        assert session.get(User, rejected_u.id).status == UserStatus.active
    assert hooks == ["rejected@example.com"]


def test_magic_link_blocks_erased_without_activating(tmp_path: Path) -> None:
    _app, pb, client, email_buf, hooks = _bootstrap_app(tmp_path)
    erased_u, _rejected_u = _create_erased_and_rejected_users(pb, client)

    with Session(pb.engine) as session:
        row = session.get(User, erased_u.id)
        assert row is not None
        row.approval_decision_nonce = "nonce-for-test"
        session.add(row)
        session.commit()

    token = create_approval_token(erased_u.id, "approve", "nonce-for-test", pb.config)
    email_buf.truncate(0)
    email_buf.seek(0)
    hooks.clear()

    resp = client.get(f"/auth/approve/{token}")
    assert resp.status_code == 400, resp.text
    assert "Approved" not in resp.text
    with Session(pb.engine) as session:
        assert session.get(User, erased_u.id).status == UserStatus.rejected
    assert hooks == []
    assert email_buf.getvalue() == ""


def test_cli_and_mcp_block_erased_and_allow_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = f"sqlite:///{tmp_path / 'parbaked.db'}"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", db_url)
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    _app, pb, client, _email_buf, _hooks = _bootstrap_app(tmp_path)
    erased_u, rejected_u = _create_erased_and_rejected_users(pb, client)

    sub_env = {key: value for key, value in os.environ.items() if "resend" not in key.casefold()}

    def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", "from parbaked.cli.main import app; app()", *args],
            cwd=tmp_path,
            env=sub_env,
            capture_output=True,
            text=True,
            check=False,
        )

    # CLI plain + --json reject the scrubbed .invalid address
    cli_plain = _run_cli("users", "approve", erased_u.email, "--no-email")
    assert cli_plain.returncode == 1, cli_plain.stdout + cli_plain.stderr
    cli_json = _run_cli("users", "approve", erased_u.email, "--no-email", "--json")
    assert cli_json.returncode == 1, cli_json.stdout + cli_json.stderr
    assert cli_json.stdout.strip() == ""
    assert json.loads(cli_json.stderr)["ok"] is False

    # Also exercise the post-lookup ApproveOutcome.erased branch directly on CLI and MCP
    with Session(pb.engine) as session:
        row = session.get(User, erased_u.id)
        assert row is not None
        row.email = "erased-valid@example.com"
        session.add(row)
        session.commit()

    cli_erased_json = _run_cli(
        "users", "approve", "erased-valid@example.com", "--no-email", "--json"
    )
    assert cli_erased_json.returncode == 1, cli_erased_json.stdout + cli_erased_json.stderr
    assert cli_erased_json.stdout.strip() == ""
    err_payload = json.loads(cli_erased_json.stderr)
    assert err_payload["ok"] is False
    assert err_payload["error"] == "cannot approve erased account erased-valid@example.com"

    # MCP rejects erased placeholder via ApproveOutcome.erased
    mcp_erased = mcp.tool_users_approve("erased-valid@example.com")
    assert mcp_erased["ok"] is False
    assert mcp_erased["error"] == "cannot approve erased account erased-valid@example.com"
    with Session(pb.engine) as session:
        assert session.get(User, erased_u.id).status == UserStatus.rejected

    # MCP still restores ordinary rejected user
    mcp_rejected = mcp.tool_users_approve(rejected_u.email)
    assert mcp_rejected["ok"] is True
    assert mcp_rejected["status"] == "active"
    assert mcp_rejected["changed"] is True
    with Session(pb.engine) as session:
        restored = session.get(User, rejected_u.id)
        assert restored is not None
        assert restored.status == UserStatus.active
        restored.status = UserStatus.rejected
        session.add(restored)
        session.commit()

    cli_rejected = _run_cli("users", "approve", rejected_u.email, "--json")
    assert cli_rejected.returncode == 0, cli_rejected.stdout + cli_rejected.stderr
    assert json.loads(cli_rejected.stdout) == {
        "ok": True,
        "email": rejected_u.email,
        "status": "active",
        "changed": True,
    }
    with Session(pb.engine) as session:
        assert session.get(User, rejected_u.id).status == UserStatus.active
