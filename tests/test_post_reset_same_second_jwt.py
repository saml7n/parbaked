"""Regression tests for same-second post-reset JWT revocation.

Verifies that logging in immediately after a password reset within the same
wall-clock second yields an accepted JWT while pre-reset tokens remain revoked.
"""

from __future__ import annotations

from datetime import UTC, datetime
from io import StringIO
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from parbaked.app import Parbaked
from parbaked.auth.jwt import decode_jwt
from parbaked.auth.models import User, UserStatus
from parbaked.auth.tokens import create_password_reset_token
from parbaked.email import ConsoleEmail


def _bootstrap_app(tmp_path: Path):
    app = FastAPI()
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'parbaked.db'}",
        admin_password="testadminpassword",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)
    return pb, client


def test_same_second_post_reset_login_jwt_is_accepted_and_pre_reset_is_revoked(
    tmp_path: Path,
) -> None:
    pb, client = _bootstrap_app(tmp_path)

    r_signup = client.post(
        "/auth/signup",
        json={
            "email": "resetuser@example.com",
            "name": "Reset User",
            "password": "oldpassword123",
        },
    )
    assert r_signup.status_code in (200, 201), r_signup.text

    with Session(pb.engine) as session:
        user = session.exec(select(User).where(User.email == "resetuser@example.com")).one()
        user.status = UserStatus.active
        user.email_verified_at = datetime.now(UTC)
        session.add(user)
        session.commit()
        user_id = user.id

    # 1. Mint a pre-reset session JWT
    r_login_before = client.post(
        "/auth/login",
        json={"email": "resetuser@example.com", "password": "oldpassword123"},
    )
    assert r_login_before.status_code == 200, r_login_before.text
    pre_reset_token = r_login_before.json()["access_token"]
    assert (
        client.get("/auth/me", headers={"Authorization": f"Bearer {pre_reset_token}"}).status_code
        == 200
    )

    # 2. Reset password (sets user.revoked_at = datetime.now(UTC))
    with Session(pb.engine) as session:
        user = session.get(User, user_id)
        assert user is not None
        reset_token = create_password_reset_token(user.id, user.password_hash, pb.config)

    r_reset = client.post(
        f"/auth/reset/{reset_token}",
        data={"password": "newpassword456", "confirm": "newpassword456"},
    )
    assert r_reset.status_code == 200, r_reset.text

    # 3. Immediately log in within the same wall-clock second
    r_login_after = client.post(
        "/auth/login",
        json={"email": "resetuser@example.com", "password": "newpassword456"},
    )
    assert r_login_after.status_code == 200, r_login_after.text
    post_reset_token = r_login_after.json()["access_token"]

    # Pre-reset JWT is revoked (401)
    r_me_before = client.get("/auth/me", headers={"Authorization": f"Bearer {pre_reset_token}"})
    assert r_me_before.status_code == 401, r_me_before.text

    # Post-reset JWT is accepted (200) and keeps the exact {sub, iat, exp, iss} claim set
    r_me_after = client.get("/auth/me", headers={"Authorization": f"Bearer {post_reset_token}"})
    assert r_me_after.status_code == 200, r_me_after.text
    assert r_me_after.json()["email"] == "resetuser@example.com"
    claims = decode_jwt(post_reset_token, pb.config)
    assert set(claims.keys()) == {"sub", "iat", "exp", "iss"}
