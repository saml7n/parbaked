"""Admin dashboard + login form tests."""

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


def _sign_in(client: TestClient, password: str = "testadminpass") -> None:
    """Convenience: hit the login form so subsequent requests have the cookie."""
    r = client.post(
        "/auth/admin/login",
        data={"password": password},
        follow_redirects=False,
    )
    assert r.status_code == 303
    # TestClient persists Set-Cookie automatically for subsequent requests
    assert "parbaked_admin_session" in client.cookies


# -------------------- login form --------------------


def test_login_form_renders(setup) -> None:
    client, _ = setup
    r = client.get("/auth/admin/login")
    assert r.status_code == 200
    assert 'name="password"' in r.text
    assert "<form" in r.text
    assert "parbaked admin" in r.text


def test_login_with_correct_password_sets_cookie_and_redirects(setup) -> None:
    client, _ = setup
    r = client.post(
        "/auth/admin/login",
        data={"password": "testadminpass"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/admin"
    # Cookie set, HttpOnly
    set_cookie = r.headers.get("set-cookie", "")
    assert "parbaked_admin_session=" in set_cookie
    assert "HttpOnly" in set_cookie


def test_login_with_wrong_password_returns_form_with_error(setup) -> None:
    client, _ = setup
    r = client.post(
        "/auth/admin/login",
        data={"password": "wrong"},
        follow_redirects=False,
    )
    assert r.status_code == 401
    assert "Incorrect password" in r.text
    # No session cookie issued
    assert "parbaked_admin_session" not in r.headers.get("set-cookie", "")


def test_logout_clears_cookie(setup) -> None:
    client, _ = setup
    _sign_in(client)
    r = client.post("/auth/admin/logout", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/admin/login"


# -------------------- dashboard access control --------------------


def test_dashboard_without_cookie_redirects_to_login(setup) -> None:
    client, _ = setup
    r = client.get("/auth/admin", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/admin/login"


def test_dashboard_with_valid_cookie_renders(setup) -> None:
    client, _ = setup
    _sign_in(client)
    r = client.get("/auth/admin")
    assert r.status_code == 200
    assert "parbaked admin" in r.text
    assert "Pending" in r.text


def test_dashboard_with_forged_cookie_redirects_to_login(setup) -> None:
    client, _ = setup
    client.cookies.set("parbaked_admin_session", "not-a-real-jwt")
    r = client.get("/auth/admin", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/admin/login"


def test_approve_without_cookie_returns_401(setup) -> None:
    """POST endpoints don't redirect — they 401 so clients see auth required."""
    client, _ = setup
    # Make a user to target
    signup = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]
    r = client.post(f"/auth/admin/{user_id}/approve", follow_redirects=False)
    assert r.status_code == 401


# -------------------- approve / reject via dashboard --------------------


def test_admin_can_approve_pending_user(setup) -> None:
    client, _ = setup
    _sign_in(client)

    signup = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]

    r = client.post(
        f"/auth/admin/{user_id}/approve",
        follow_redirects=False,
    )
    assert r.status_code == 303

    login = client.post(
        "/auth/login",
        json={"email": "u@example.com", "password": "longenoughpassword"},
    )
    assert login.status_code == 200


def test_admin_can_reject_pending_user(setup) -> None:
    client, _ = setup
    _sign_in(client)

    signup = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]

    r = client.post(
        f"/auth/admin/{user_id}/reject",
        follow_redirects=False,
    )
    assert r.status_code == 303

    login = client.post(
        "/auth/login",
        json={"email": "u@example.com", "password": "longenoughpassword"},
    )
    assert login.status_code == 403


def test_admin_dashboard_hides_unverified_users(setup) -> None:
    """Bot signups (unverified) should NOT clutter the admin queue.

    The whole point of the verification step is to keep noise out of the
    pending list. Unverified users only appear as a count in the header.
    """
    client, _ = setup
    _sign_in(client)

    for email in ("a@example.com", "b@example.com", "c@example.com"):
        client.post(
            "/auth/signup",
            json={"email": email, "name": email, "password": "longenoughpassword"},
        )

    page = client.get("/auth/admin").text
    pending_section = page.split("<h2>Pending</h2>")[1].split("<h2>Active</h2>")[0]

    # No unverified user should appear in the Pending table
    assert "a@example.com" not in pending_section
    assert "b@example.com" not in pending_section
    assert "c@example.com" not in pending_section
    # ...but the header should call out the hidden count
    assert "3 unverified (hidden)" in page
