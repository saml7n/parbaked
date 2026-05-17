"""CSRF protection on admin dashboard POSTs (#39).

Double-submit cookie: every admin form embeds a hidden ``_csrf`` value
that must match the ``parbaked_admin_csrf`` cookie on POST. Belt-and-braces
with SameSite=Lax on the session cookie.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail
from tests._admin_helpers import admin_login, admin_post

ADMIN_PASSWORD = "testadminpass"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password=ADMIN_PASSWORD,
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app)


# -------------------- cookie + form plumbing --------------------


def test_login_form_sets_csrf_cookie_on_get(client) -> None:
    """GET /auth/admin/login should plant the CSRF cookie + embed the token."""
    r = client.get("/auth/admin/login")
    assert r.status_code == 200
    assert "parbaked_admin_csrf" in r.cookies
    # And the same value is rendered in the form
    cookie_val = r.cookies["parbaked_admin_csrf"]
    assert f'value="{cookie_val}"' in r.text


def test_csrf_cookie_is_httponly_and_path_scoped(client) -> None:
    """Defense in depth: cookie isn't readable from JS, scoped to admin tree."""
    r = client.get("/auth/admin/login")
    set_cookie = r.headers.get("set-cookie", "")
    assert "parbaked_admin_csrf=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "Path=/auth/admin" in set_cookie
    assert "SameSite=lax" in set_cookie


def test_dashboard_sets_fresh_csrf_cookie(client) -> None:
    """The dashboard render is also a form-rendering GET — it sets the cookie."""
    admin_login(client, ADMIN_PASSWORD)
    r = client.get("/auth/admin")
    assert r.status_code == 200
    assert "parbaked_admin_csrf" in r.cookies
    # Embedded into the approve/reject + sign-out forms
    assert 'name="_csrf"' in r.text


# -------------------- reject without / with mismatch --------------------


def test_login_post_without_csrf_is_unprocessable(client) -> None:
    """No ``_csrf`` field → FastAPI's Form validation 422s."""
    r = client.post(
        "/auth/admin/login",
        data={"password": ADMIN_PASSWORD},
        follow_redirects=False,
    )
    assert r.status_code == 422


def test_login_post_with_mismatched_csrf_is_403(client) -> None:
    """``_csrf`` form value doesn't match the cookie → 403."""
    client.get("/auth/admin/login")  # plant the cookie
    r = client.post(
        "/auth/admin/login",
        data={"password": ADMIN_PASSWORD, "_csrf": "absolutely-not-the-right-token"},
        follow_redirects=False,
    )
    assert r.status_code == 403
    assert "CSRF" in r.text or "csrf" in r.text.lower()


def test_approve_post_without_csrf_is_blocked(client) -> None:
    """Even with a valid session cookie, missing CSRF blocks the mutation."""
    admin_login(client, ADMIN_PASSWORD)
    signup = client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]
    # No _csrf in form → 422
    r = client.post(f"/auth/admin/{user_id}/approve", follow_redirects=False)
    assert r.status_code == 422


def test_approve_post_with_forged_csrf_is_403(client) -> None:
    """Forged ``_csrf`` value is the attack we're guarding against."""
    admin_login(client, ADMIN_PASSWORD)
    signup = client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]
    client.get("/auth/admin")  # refresh CSRF cookie
    r = client.post(
        f"/auth/admin/{user_id}/approve",
        data={"_csrf": "forged-by-the-attacker"},
        follow_redirects=False,
    )
    assert r.status_code == 403


# -------------------- happy paths --------------------


def test_login_with_matching_csrf_succeeds(client) -> None:
    r = admin_login(client, ADMIN_PASSWORD)
    assert r.status_code == 303
    assert "parbaked_admin_session" in client.cookies


def test_approve_with_matching_csrf_succeeds(client) -> None:
    admin_login(client, ADMIN_PASSWORD)
    signup = client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]
    r = admin_post(client, f"/auth/admin/{user_id}/approve")
    assert r.status_code == 303


def test_logout_with_matching_csrf_succeeds(client) -> None:
    admin_login(client, ADMIN_PASSWORD)
    r = admin_post(client, "/auth/admin/logout")
    assert r.status_code == 303
    # Both cookies cleared
    assert r.headers["set-cookie"].count("=;") >= 1 or "parbaked_admin_session" not in dict(
        client.cookies
    )


# -------------------- token freshness --------------------


def test_each_form_render_rotates_csrf_token(client) -> None:
    """The cookie value changes on each GET (no stale-token attacks)."""
    r1 = client.get("/auth/admin/login")
    t1 = r1.cookies["parbaked_admin_csrf"]
    r2 = client.get("/auth/admin/login")
    t2 = r2.cookies["parbaked_admin_csrf"]
    assert t1 != t2
