"""Token revocation via ``User.revoked_at`` (#37).

JWTs are stateless and valid for ``jwt_expiry_days`` (default 7). Rejection
only blocks *new* logins via ``status``, leaving any existing session
valid for up to a week. This is unacceptable for the "I just noticed
my account was compromised" persona.

The fix: each User row carries a ``revoked_at`` timestamp. ``current_user``
checks the token's ``iat`` against it — older tokens get 401. Admin reject
and password-reset success both set ``revoked_at = now()``.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.models import User
from parbaked.email import ConsoleEmail
from tests._admin_helpers import admin_force_session, admin_post

ADMIN_PASSWORD = "testadminpass"


@pytest.fixture
def setup(tmp_path: Path):
    buf = StringIO()
    config = ParbakedConfig(
        admin_email="admin@example.com",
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
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )

    # Tiny protected route to test the dependency
    @app.get("/protected")
    def protected(user: User = Depends(pb.current_user)) -> dict:
        return {"email": user.email}

    return TestClient(app), pb, buf


def _signup_and_approve(client: TestClient, pb, buf: StringIO, email: str) -> str:
    """Sign up + verify + admin-approve. Returns the user_id."""
    import re

    r = client.post(
        "/auth/signup",
        json={"email": email, "name": "U", "password": "longenoughpassword"},
    )
    user_id = r.json()["user_id"]
    verify_url = "/" + re.search(r"http://[^/]+/(auth/verify/\S+)", buf.getvalue()).group(1)
    client.get(verify_url)
    # admin_email is set → email-mode admin auth (#130). Plant the session
    # cookie directly rather than chase the magic-link round-trip.
    admin_force_session(client, pb.config)
    admin_post(client, f"/auth/admin/{user_id}/approve")
    return user_id


def _login(client: TestClient, email: str) -> str:
    """Log in, return the JWT."""
    r = client.post(
        "/auth/login",
        json={"email": email, "password": "longenoughpassword"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    return body["access_token"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# -------------------- happy paths --------------------


def test_non_revoked_user_can_use_token(setup) -> None:
    client, pb, buf = setup
    _signup_and_approve(client, pb, buf, "u@example.com")
    token = _login(client, "u@example.com")
    r = client.get("/protected", headers=_auth(token))
    assert r.status_code == 200
    assert r.json()["email"] == "u@example.com"


# -------------------- admin reject kills existing sessions --------------------


def test_admin_reject_revokes_existing_token(setup) -> None:
    """The persona: admin rejects user → their valid JWT stops working NOW."""
    client, pb, buf = setup
    user_id = _signup_and_approve(client, pb, buf, "u@example.com")
    token = _login(client, "u@example.com")

    # Token works before rejection
    assert client.get("/protected", headers=_auth(token)).status_code == 200

    # Admin rejects via dashboard. (Login is already done from signup_and_approve;
    # cookie still set on TestClient.)
    # Sleep 1s so the new revoked_at is strictly > token.iat (both are
    # second-resolution unix timestamps).
    time.sleep(1.1)
    r = admin_post(client, f"/auth/admin/{user_id}/reject")
    assert r.status_code == 303

    # Token is now dead
    r = client.get("/protected", headers=_auth(token))
    assert r.status_code == 401


def test_magic_link_reject_revokes_existing_token(setup) -> None:
    """Same as above but via the email magic link path."""

    from uuid import UUID

    from sqlmodel import Session, select

    from parbaked.auth.models import User
    from parbaked.auth.tokens import (
        _fresh_approval_decision_nonce,
        create_approval_token,
    )

    client, pb, buf = setup
    user_id = _signup_and_approve(client, pb, buf, "u@example.com")
    token = _login(client, "u@example.com")

    # Mint a reject magic-link manually (avoid scraping email body).
    # Post-#629 the approve/reject route checks the token's nonce against
    # ``user.approval_decision_nonce``; plant a fresh nonce on the row
    # AND bake it into the token so the verify-time match succeeds.
    nonce = _fresh_approval_decision_nonce()
    with Session(pb.engine) as s:
        u = s.exec(select(User).where(User.id == UUID(user_id))).first()
        u.approval_decision_nonce = nonce
        s.add(u)
        s.commit()
    reject_link = create_approval_token(UUID(user_id), "reject", nonce, pb.config)
    time.sleep(1.1)
    r = client.get(f"/auth/reject/{reject_link}")
    assert r.status_code == 200

    r = client.get("/protected", headers=_auth(token))
    assert r.status_code == 401


# -------------------- password reset kills existing sessions --------------------


def test_password_reset_revokes_existing_token(setup) -> None:
    """Forgot-password is "I think I'm compromised" — kick everyone."""
    import re

    client, pb, buf = setup
    _signup_and_approve(client, pb, buf, "u@example.com")
    token = _login(client, "u@example.com")
    assert client.get("/protected", headers=_auth(token)).status_code == 200

    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    reset_url = "/" + re.findall(
        r"http://[^/]+/(auth/reset/[A-Za-z0-9._-]+)", buf.getvalue()
    )[-1]

    time.sleep(1.1)
    r = client.post(
        reset_url, data={"password": "freshpassword1", "confirm": "freshpassword1"}
    )
    assert r.status_code == 200

    # Pre-reset token must now be dead
    r = client.get("/protected", headers=_auth(token))
    assert r.status_code == 401


# -------------------- boundary: token issued AFTER revoked_at still works --------------------


def test_token_issued_after_revocation_is_accepted(setup) -> None:
    """A user who is unrejected (or completes a fresh login after reset)
    gets a token whose iat > revoked_at and that token is good.
    """
    client, pb, buf = setup
    _signup_and_approve(client, pb, buf, "u@example.com")

    # Force a revoked_at directly in the DB
    from sqlmodel import Session, select

    _, pb, _ = setup
    # Setup gives us a fresh fixture each time — refetch from THIS client's pb
    # Actually fixture only returns once; reuse the same one
    # (`pb` above is unused — pull it from the original tuple)
    client, pb, buf = setup
    with Session(pb.engine) as s:
        user = s.exec(select(User).where(User.email == "u@example.com")).first()
        user.revoked_at = datetime.now(UTC) - timedelta(seconds=2)
        s.add(user)
        s.commit()

    # New login → fresh JWT issued AFTER the revoked_at
    time.sleep(1.1)
    new_token = _login(client, "u@example.com")
    r = client.get("/protected", headers=_auth(new_token))
    assert r.status_code == 200


# -------------------- error shape --------------------


def test_revoked_token_returns_401_with_clear_message(setup) -> None:
    client, pb, buf = setup
    user_id = _signup_and_approve(client, pb, buf, "u@example.com")
    token = _login(client, "u@example.com")
    time.sleep(1.1)
    admin_post(client, f"/auth/admin/{user_id}/reject")

    r = client.get("/protected", headers=_auth(token))
    assert r.status_code == 401
    assert "revoked" in r.json()["detail"].lower()
