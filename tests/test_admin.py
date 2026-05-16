"""Admin dashboard tests."""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import Parbaked
from parbaked.email import ConsoleEmail


@pytest.fixture
def setup(tmp_path: Path):
    app = FastAPI()
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app), pb


def test_admin_dashboard_requires_auth(setup) -> None:
    client, _ = setup
    r = client.get("/auth/admin")
    assert r.status_code == 401


def test_admin_dashboard_with_correct_creds(setup) -> None:
    client, _ = setup
    r = client.get("/auth/admin", auth=("admin", "testadminpass"))
    assert r.status_code == 200
    assert "parbaked admin" in r.text
    assert "Pending" in r.text


def test_admin_dashboard_wrong_password(setup) -> None:
    client, _ = setup
    r = client.get("/auth/admin", auth=("admin", "wrong"))
    assert r.status_code == 401


def test_admin_can_approve_pending_user(setup) -> None:
    client, _ = setup

    # Create a pending user
    signup = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]

    # Approve via admin
    r = client.post(
        f"/auth/admin/{user_id}/approve",
        auth=("admin", "testadminpass"),
        follow_redirects=False,
    )
    assert r.status_code == 303

    # User can now log in
    login = client.post(
        "/auth/login",
        json={"email": "u@example.com", "password": "longenoughpassword"},
    )
    assert login.status_code == 200


def test_admin_can_reject_pending_user(setup) -> None:
    client, _ = setup

    signup = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]

    r = client.post(
        f"/auth/admin/{user_id}/reject",
        auth=("admin", "testadminpass"),
        follow_redirects=False,
    )
    assert r.status_code == 303

    login = client.post(
        "/auth/login",
        json={"email": "u@example.com", "password": "longenoughpassword"},
    )
    assert login.status_code == 403


def test_admin_dashboard_lists_users_by_status(setup) -> None:
    client, _ = setup

    for email in ("a@example.com", "b@example.com", "c@example.com"):
        client.post(
            "/auth/signup",
            json={"email": email, "name": email, "password": "longenoughpassword"},
        )

    page = client.get("/auth/admin", auth=("admin", "testadminpass")).text
    assert "a@example.com" in page
    assert "b@example.com" in page
    assert "c@example.com" in page
    # All three should currently appear under Pending
    pending_section = page.split("<h2>Pending</h2>")[1].split("<h2>Active</h2>")[0]
    assert "a@example.com" in pending_section
    assert "b@example.com" in pending_section
    assert "c@example.com" in pending_section
