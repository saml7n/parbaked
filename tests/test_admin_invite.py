"""Admins-as-Users + invite flow (#38, v0.9 cut).

v0.9 ships the column + the invite plumbing:
- ``User.is_admin`` column (migration 0002)
- ``invite_admin`` service function
- ``/auth/admin/claim/{token}`` GET + POST endpoints
- ``POST /auth/admin/invite`` (dashboard, CSRF-gated)
- ``parbaked admin invite EMAIL`` CLI

v1.0 will rewire admin auth to use the ``is_admin`` flag (currently the
shared admin_password still gates the dashboard). For now the column is
foundation, not yet load-bearing on the auth path.
"""

from __future__ import annotations

import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from parbaked.app import Parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.email import ConsoleEmail
from tests._admin_helpers import admin_login, admin_post


@pytest.fixture
def setup(tmp_path: Path):
    buf = StringIO()
    app = FastAPI()
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    return TestClient(app), pb, buf


# -------------------- migration --------------------


def test_is_admin_column_exists_after_install(setup) -> None:
    """The 0002 migration adds the column on a fresh install."""
    _, pb, _ = setup
    from sqlalchemy import text
    with pb.engine.connect() as conn:
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(users)"))}
    assert "is_admin" in cols


# -------------------- invite_admin service --------------------


def test_invite_admin_creates_placeholder_user(setup) -> None:
    """Inviting a fresh email creates a User with is_admin=True."""
    from parbaked.auth.service import invite_admin
    from parbaked.email.templates import Templates

    client, pb, buf = setup
    with Session(pb.engine) as s:
        user, claim_url = invite_admin(
            "new-admin@example.com", s,
            config=pb.config, email=pb.email, templates=Templates(),
        )
    assert user.is_admin is True
    assert user.email == "new-admin@example.com"
    assert user.status == UserStatus.active
    assert claim_url.startswith("http://localhost:8000/auth/admin/claim/")
    # Invite email landed in the Console buffer
    assert "new-admin@example.com" in buf.getvalue()


def test_invite_admin_promotes_existing_user(setup) -> None:
    """Inviting an existing user flips is_admin=True + clears password."""
    from parbaked.auth.service import invite_admin
    from parbaked.email.templates import Templates

    client, pb, _ = setup
    # Sign up a regular user
    client.post(
        "/auth/signup",
        json={"email": "existing@example.com", "name": "X", "password": "longenoughpassword"},
    )
    with Session(pb.engine) as s:
        invite_admin(
            "existing@example.com", s,
            config=pb.config, email=pb.email, templates=Templates(),
        )
        user = s.exec(select(User).where(User.email == "existing@example.com")).first()
        assert user.is_admin is True
        assert user.password_hash == ""  # cleared, forces fresh claim


def test_invite_admin_unblocks_pending_user_so_they_can_log_in_after_claim(
    setup,
) -> None:
    """Regression for Devin catch on PR #72.

    Inviting a still-pending user to admin should also flip them to
    active + email_verified, otherwise after they claim the invite
    they're locked out by ``Account awaiting approval`` at /auth/login.
    An admin invite is an implicit approval.
    """
    from parbaked.auth.service import invite_admin
    from parbaked.email.templates import Templates

    client, pb, buf = setup
    # Sign up but don't verify or approve — user is in status=pending
    client.post(
        "/auth/signup",
        json={"email": "pendinguser@example.com", "name": "P", "password": "pw1longenough"},
    )
    with Session(pb.engine) as s:
        invite_admin(
            "pendinguser@example.com", s,
            config=pb.config, email=pb.email, templates=Templates(),
        )
        user = s.exec(
            select(User).where(User.email == "pendinguser@example.com")
        ).first()
        assert user.status == UserStatus.active
        assert user.email_verified_at is not None

    # And the claim → login flow really works end-to-end
    claim_url = _claim_url_from_buf(buf)
    client.post(
        claim_url,
        data={
            "password": "freshadminpassword2",
            "confirm": "freshadminpassword2",
            "name": "Claimed",
        },
    )
    r = client.post(
        "/auth/login",
        json={
            "email": "pendinguser@example.com",
            "password": "freshadminpassword2",
        },
    )
    assert r.status_code == 200, r.text


# -------------------- claim form --------------------


def _claim_url_from_buf(buf: StringIO) -> str:
    matches = re.findall(
        r"http://[^/]+/(auth/admin/claim/[A-Za-z0-9._-]+)", buf.getvalue()
    )
    assert matches, "no claim URL found"
    return "/" + matches[-1]


def test_claim_form_renders_for_valid_token(setup) -> None:
    from parbaked.auth.service import invite_admin
    from parbaked.email.templates import Templates

    client, pb, buf = setup
    with Session(pb.engine) as s:
        invite_admin(
            "claimee@example.com", s,
            config=pb.config, email=pb.email, templates=Templates(),
        )
    claim_url = _claim_url_from_buf(buf)
    r = client.get(claim_url)
    assert r.status_code == 200
    assert "claimee@example.com" in r.text
    assert "Set up admin account" in r.text


def test_claim_completes_and_marks_user_is_admin(setup) -> None:
    from parbaked.auth.service import invite_admin
    from parbaked.email.templates import Templates

    client, pb, buf = setup
    with Session(pb.engine) as s:
        invite_admin(
            "claimee@example.com", s,
            config=pb.config, email=pb.email, templates=Templates(),
        )
    claim_url = _claim_url_from_buf(buf)
    r = client.post(
        claim_url,
        data={
            "password": "freshadminpassword",
            "confirm": "freshadminpassword",
            "name": "Claimed Admin",
        },
    )
    assert r.status_code == 200
    assert "Admin account ready" in r.text

    with Session(pb.engine) as s:
        user = s.exec(select(User).where(User.email == "claimee@example.com")).first()
        assert user.is_admin is True
        assert user.password_hash != ""  # set to the bcrypt hash
        assert user.name == "Claimed Admin"


def test_claim_link_dies_after_use(setup) -> None:
    from parbaked.auth.service import invite_admin
    from parbaked.email.templates import Templates

    client, pb, buf = setup
    with Session(pb.engine) as s:
        invite_admin(
            "single-use@example.com", s,
            config=pb.config, email=pb.email, templates=Templates(),
        )
    claim_url = _claim_url_from_buf(buf)
    client.post(
        claim_url,
        data={
            "password": "fpasswordone1",
            "confirm": "fpasswordone1",
            "name": "First",
        },
    )
    # Same link a second time should fail (fingerprint mismatch)
    r = client.get(claim_url)
    assert r.status_code == 400


def test_claim_rejects_password_mismatch(setup) -> None:
    from parbaked.auth.service import invite_admin
    from parbaked.email.templates import Templates

    client, pb, buf = setup
    with Session(pb.engine) as s:
        invite_admin(
            "mismatch@example.com", s,
            config=pb.config, email=pb.email, templates=Templates(),
        )
    claim_url = _claim_url_from_buf(buf)
    r = client.post(
        claim_url,
        data={
            "password": "passwordone1",
            "confirm": "passwordtwo2",
            "name": "M",
        },
    )
    assert r.status_code == 400
    assert "didn&#x27;t match" in r.text or "didn't match" in r.text


# -------------------- dashboard invite endpoint --------------------


def test_dashboard_invite_button_renders_in_html(setup) -> None:
    client, _, _ = setup
    admin_login(client, "testadminpass")
    page = client.get("/auth/admin").text
    assert "Invite another admin" in page
    assert 'name="email"' in page


def test_dashboard_invite_endpoint_creates_user_and_sends_email(setup) -> None:
    client, pb, buf = setup
    admin_login(client, "testadminpass")
    buf.truncate(0)
    buf.seek(0)
    r = admin_post(client, "/auth/admin/invite", data={"email": "via-dash@example.com"})
    assert r.status_code == 303
    with Session(pb.engine) as s:
        user = s.exec(select(User).where(User.email == "via-dash@example.com")).first()
        assert user is not None
        assert user.is_admin is True
    assert "via-dash@example.com" in buf.getvalue()


def test_dashboard_invite_requires_csrf(setup) -> None:
    client, _, _ = setup
    admin_login(client, "testadminpass")
    # Send without _csrf field — FastAPI Form validation 422s
    r = client.post(
        "/auth/admin/invite",
        data={"email": "csrf-test@example.com"},
        follow_redirects=False,
    )
    assert r.status_code == 422
