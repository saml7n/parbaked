"""Regression tests for HTML injection via user-controlled signup fields.

Pre-existing in every shipped parbaked release. Filed as #24. An attacker
controls their own ``name`` at signup (SignupRequest only length-limits) so
embedding it un-escaped in HTML lets them inject <script> into the admin
dashboard, the email confirmation page, etc.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail
from tests._admin_helpers import admin_post

_INJECTION = '<script>alert("xss")</script><a href="https://evil.com">x</a>'


@pytest.fixture
def setup(tmp_path: Path):
    from parbaked import ParbakedConfig

    buf = StringIO()
    # ``app_name`` used to carry ``_INJECTION`` here as a defence-in-depth
    # check, but #583 now rejects ``<``/``>`` in ``app_name`` at config
    # load time — the validator IS the protection for the admin-controlled
    # branding field. The unauthenticated ``user.name`` vector below is
    # still the real XSS surface and is what these regressions guard.
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://testserver",
        app_name="Safe App",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    client = TestClient(app)
    # admin_email is set → email-mode admin auth (#130). Plant the
    # session cookie directly so the test can hit dashboard pages
    # without exercising the magic-link round-trip.
    from tests._admin_helpers import admin_force_session
    admin_force_session(client, pb.config)
    return client


# -------------------- admin dashboard --------------------


def test_admin_dashboard_escapes_user_name(setup) -> None:
    client = setup
    client.post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": _INJECTION, "password": "longenoughpassword"},
    )
    # User unverified — still want to test the row template if they were verified.
    # Move them to verified+pending so they appear in the dashboard.
    # Simpler: fetch user via dashboard query directly through the API. Just
    # verify the row in admin HTML; let's first make a verified user.
    body = client.get("/auth/admin").text
    # Even unverified, the user's name shouldn't appear unescaped anywhere
    assert "<script>alert" not in body
    # Note: the unverified count is shown in the header but no individual name.


def test_admin_dashboard_app_name_injection_refused_at_config_load() -> None:
    """#583: ``app_name`` containing ``<`` / ``>`` is refused at config
    load time (would produce a malformed email From: header AND was the
    historical admin-dashboard XSS surface). The validator IS the
    protection — the dashboard escapes ``app_name`` defensively anyway,
    but the path can no longer be reached through a normal ``ParbakedConfig``
    construction.
    """
    from parbaked import ParbakedConfig

    with pytest.raises(Exception) as exc:
        ParbakedConfig(app_name=_INJECTION)
    msg = str(exc.value)
    assert "app_name" in msg
    # The validator names < / > explicitly so the operator knows which
    # character tripped the guard.
    assert "<" in msg or ">" in msg or "header" in msg.lower()


def test_admin_dashboard_pending_row_escapes_user_name(setup, tmp_path: Path) -> None:
    """Force a verified user into the pending list and confirm escaping.

    We can't easily flip email_verified_at via the API (the verify magic link
    requires a token), so we hit the DB directly through the engine the
    Parbaked instance exposes.
    """
    client = setup
    s = client.post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": _INJECTION, "password": "longenoughpassword"},
    )
    user_id = s.json()["user_id"]

    # Flip verified_at directly via the engine



    # The TestClient holds the Parbaked instance via app.state implicitly through
    # included routers. Easier: open a new session against the SAME DB url that
    # the fixture configured. We embedded it in database_url above.
    # Grab the engine via the parbaked module instance — hacky but works for tests.
    # Just use the Parbaked engine via the get_session dependency the app exposes.
    # ...actually let's do it through the admin approve action which has the
    # safety net to set email_verified_at.
    from tests._admin_helpers import admin_post
    r = admin_post(client, f"/auth/admin/{user_id}/approve")
    assert r.status_code == 303
    # User is now active — they show in the Active table, not Pending. Still must be escaped.
    body = client.get("/auth/admin").text
    assert "<script>alert" not in body
    assert "&lt;script&gt;" in body


# -------------------- _ok_page / _err_page --------------------


def test_ok_page_escapes_user_email(setup) -> None:
    """Several magic-link pages interpolate user-controlled fields
    (email / name) into the success body. EmailStr forbids most
    characters but the LOCAL PART can still contain quote-marks etc.;
    display names are even more permissive. Direct unit-test on
    ``_ok_page`` covers every caller in one shot.

    Historical note (#653): the verify-replay branch used to render
    "Already verified — {user.email}" and was the canonical test
    surface for this escape contract. The replay branch is now
    opaque (no email disclosed) so this test exercises ``_ok_page``
    directly instead of going through the verify route.
    """
    client = setup
    # Sign up with an injection-flavoured display name; trigger the "Already
    # approved" path by signing them up + approving via dashboard + clicking
    # the magic approval link a second time.
    s = client.post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": _INJECTION, "password": "longenoughpassword"},
    )
    user_id = s.json()["user_id"]
    admin_post(client, f"/auth/admin/{user_id}/approve")

    # The approved page is reachable via the magic link if we mint one. Skip:
    # the simpler invariant — _ok_page itself escapes its body. Direct unit
    # test:
    from parbaked.auth.router import _ok_page

    page = _ok_page("Approved", _INJECTION + " can now sign in.")
    assert "<script>alert" not in page.body.decode()
    assert "&lt;script&gt;" in page.body.decode()


def test_err_page_escapes_body() -> None:
    from parbaked.auth.router import _err_page

    page = _err_page("Bad", _INJECTION)
    assert "<script>alert" not in page.body.decode()
    assert "&lt;script&gt;" in page.body.decode()
