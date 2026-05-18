"""Defence-in-depth security headers + admin-logout JWT revocation (#200).

Two related fixes covered in one test module:

1. HTML responses (admin login, dashboard, claim pages) carry a small
   bouquet of browser-honoured headers: ``X-Content-Type-Options``,
   ``X-Frame-Options``, ``Referrer-Policy``, ``Content-Security-Policy``.
   JSON API responses do *not* — the headers are pointless there and
   the CSP would just be cargo-culted into clients' logs.

2. ``POST /auth/admin/logout`` now drops the current cookie's ``jti``
   into an in-memory revocation set so an attacker who captured the
   cookie before logout can no longer replay it against the admin
   surface until ``exp``.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail
from tests._admin_helpers import admin_login, admin_post

ADMIN_PASSWORD = "testadminpass"


@pytest.fixture
def setup(tmp_path: Path):
    """No-email-mode parbaked app — the password login form is reachable
    so we can drive the full login → logout flow against it.
    """
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password=ADMIN_PASSWORD,
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app), pb


# -------------------- security headers --------------------


def test_html_response_has_all_security_headers(setup) -> None:
    """The admin login form is HTML — every defence-in-depth header
    should be present on the response.
    """
    client, _ = setup
    r = client.get("/auth/admin/login")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    csp = r.headers["Content-Security-Policy"]
    # Must lock down the default and explicitly allow inline styles
    # (the dashboard inlines its CSS) plus data: image URIs.
    assert "default-src 'self'" in csp
    assert "style-src 'self' 'unsafe-inline'" in csp
    assert "img-src 'self' data:" in csp
    assert "frame-ancestors 'none'" in csp


def test_json_response_does_not_have_html_only_headers(setup) -> None:
    """``POST /auth/signup`` returns JSON. The CSP and ``X-Frame-Options``
    would be pointless on a JSON body (no browser ever renders it as a
    document) and could noise up logging in API clients. Skip them.
    """
    client, _ = setup
    r = client.post(
        "/auth/signup",
        json={
            "email": "u@example.com",
            "name": "U",
            "password": "longenoughpassword",
        },
    )
    # The exact status code isn't load-bearing — what matters is the
    # response is JSON and didn't pick up the HTML-only headers.
    assert r.headers["content-type"].startswith("application/json")
    assert "Content-Security-Policy" not in r.headers
    assert "X-Frame-Options" not in r.headers


# -------------------- logout JWT revocation --------------------


def test_logout_revokes_the_jwt_for_subsequent_requests(setup) -> None:
    """The fix for #200.2: after ``POST /auth/admin/logout``, an
    attacker who copied the session cookie can't reuse it. We simulate
    the capture by reading the cookie out of the test client's jar,
    logging out (which clears the jar), then re-planting the captured
    cookie on a *fresh* client and confirming the dashboard rejects it.
    """
    client, _ = setup
    r = admin_login(client, ADMIN_PASSWORD)
    assert r.status_code == 303
    captured_jwt = client.cookies.get("parbaked_admin_session")
    assert captured_jwt, "expected a session cookie after successful login"

    # Sanity: cookie works before logout.
    pre = client.get("/auth/admin", follow_redirects=False)
    assert pre.status_code == 200, "pre-logout dashboard access should succeed"

    # Logout — this should add the cookie's jti to the revocation set.
    logout = admin_post(client, "/auth/admin/logout")
    assert logout.status_code == 303

    # Replay the captured cookie on a fresh client. The cookie is still
    # cryptographically valid (signature OK, exp in future) but the
    # server-side revocation set should reject it.
    attacker_app = client.app
    attacker = TestClient(attacker_app)
    attacker.cookies.set(
        "parbaked_admin_session", captured_jwt, path="/auth/admin"
    )
    replay = attacker.get("/auth/admin", follow_redirects=False)
    # GET endpoints redirect to login when the session is rejected
    # (matches the path an expired or forged cookie would take).
    assert replay.status_code == 303
    assert replay.headers["location"] == "/auth/admin/login"


def test_unrevoked_session_still_works(setup) -> None:
    """Sanity check the revocation set isn't a hammer that kills every
    session: a separate, never-logged-out cookie minted from the same
    secret continues to authenticate even after another session has
    been revoked.
    """
    client, _ = setup

    # Session A: logs in and immediately logs out → its jti is revoked.
    a = TestClient(client.app)
    r = admin_login(a, ADMIN_PASSWORD)
    assert r.status_code == 303
    admin_post(a, "/auth/admin/logout")

    # Session B: logs in fresh — different jti, never logged out.
    b = TestClient(client.app)
    r = admin_login(b, ADMIN_PASSWORD)
    assert r.status_code == 303

    # B's cookie must still authenticate against the dashboard.
    dash = b.get("/auth/admin", follow_redirects=False)
    assert dash.status_code == 200
    assert "parbaked admin" in dash.text
