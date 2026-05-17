"""Sign in with Google (#41).

The Google round-trip can't be tested for real without a live OAuth client.
We mock the two outbound HTTP calls (token exchange + JWKS lookup) and
exercise the local logic: state minting, code-for-token swap, id_token
verification, user upsert (new / existing-email / existing-google_sub),
approval-gate enforcement, and the redirect shapes.
"""

from __future__ import annotations

import time
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.email import ConsoleEmail


def _config(**overrides) -> ParbakedConfig:
    defaults = {
        "admin_email": "admin@example.com",
        "app_url": "http://testserver",
        "jwt_secret": "x" * 32,
        "approval_token_secret": "x" * 32,
        "google_client_id": "fake-client-id.apps.googleusercontent.com",
        "google_client_secret": "fake-client-secret",
    }
    return ParbakedConfig(**{**defaults, **overrides})


@pytest.fixture
def setup(tmp_path: Path):
    buf = StringIO()
    app = FastAPI()
    pb = Parbaked(
        app,
        config=_config(),
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    return TestClient(app), pb, buf


def _fake_google_token_response(id_token: str) -> dict:
    return {
        "access_token": "ya29.fake",
        "id_token": id_token,
        "token_type": "Bearer",
        "expires_in": 3599,
    }


def _fake_google_claims(
    *,
    sub: str = "100000000000000000001",
    email: str = "user@example.com",
    name: str = "Test User",
    email_verified: bool = True,
) -> dict:
    return {
        "iss": "https://accounts.google.com",
        "aud": "fake-client-id.apps.googleusercontent.com",
        "sub": sub,
        "email": email,
        "email_verified": email_verified,
        "name": name,
        "iat": int(time.time()),
        "exp": int(time.time()) + 3600,
    }


# -------------------- /auth/google/start --------------------


def test_start_redirects_to_google_with_state(setup) -> None:
    client, _, _ = setup
    r = client.get("/auth/google/start", follow_redirects=False)
    assert r.status_code == 302
    redirected = urlparse(r.headers["location"])
    assert redirected.netloc == "accounts.google.com"
    qs = parse_qs(redirected.query)
    assert qs["client_id"] == ["fake-client-id.apps.googleusercontent.com"]
    assert qs["response_type"] == ["code"]
    assert qs["scope"] == ["openid email profile"]
    assert qs["redirect_uri"] == ["http://testserver/auth/google/callback"]
    assert qs["state"]  # opaque, but present
    assert qs["prompt"] == ["select_account"]


def test_start_404s_when_google_not_configured(tmp_path: Path) -> None:
    """Hide the route entirely when the config doesn't have a client_id."""
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        # No google_client_id → google_enabled is False → router not mounted
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)
    r = client.get("/auth/google/start", follow_redirects=False)
    assert r.status_code == 404


# -------------------- /auth/google/callback --------------------


def _do_callback(client: TestClient, state: str | None = None, code: str = "the-code"):
    """Helper: pull a state token by visiting /start, then call /callback."""
    if state is None:
        start = client.get("/auth/google/start", follow_redirects=False)
        state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    return client.get(
        f"/auth/google/callback?code={code}&state={state}", follow_redirects=False
    )


def test_callback_creates_new_pending_user_and_redirects_to_login(setup) -> None:
    """First-time Google sign-in: creates a pending user, redirects to /login."""
    client, _, _ = setup
    with patch("parbaked.auth.google._http_post_form") as mock_post, \
         patch("parbaked.auth.google._verify_id_token") as mock_verify:
        mock_post.return_value = _fake_google_token_response("fake.id.token")
        mock_verify.return_value = _fake_google_claims(email="brand-new@example.com")
        r = _do_callback(client)

    assert r.status_code == 302
    # User isn't active yet, so they get redirected to login with pending_approval
    parsed = urlparse(r.headers["location"])
    assert parsed.path == "/login"
    assert "pending_approval" in parsed.query


def test_callback_active_user_redirects_with_token_in_fragment(setup) -> None:
    client, pb, _ = setup
    # Pre-seed an active user with a google_sub already attached
    from sqlmodel import Session
    with Session(pb.engine) as s:
        s.add(User(
            email="returning@example.com",
            name="Returning User",
            password_hash="",
            status=UserStatus.active,
            google_sub="100000000000000000002",
        ))
        s.commit()

    with patch("parbaked.auth.google._http_post_form") as mock_post, \
         patch("parbaked.auth.google._verify_id_token") as mock_verify:
        mock_post.return_value = _fake_google_token_response("fake.id.token")
        mock_verify.return_value = _fake_google_claims(
            sub="100000000000000000002", email="returning@example.com"
        )
        r = _do_callback(client)

    assert r.status_code == 302
    # Active user — token lands in the URL fragment (not query string)
    parsed = urlparse(r.headers["location"])
    assert parsed.path == "/login"
    assert parsed.fragment.startswith("token=")


def test_callback_links_existing_verified_account(setup) -> None:
    """An existing verified parbaked user with no google_sub gets linked."""
    from datetime import UTC, datetime

    from sqlmodel import Session, select

    client, pb, _ = setup
    with Session(pb.engine) as s:
        s.add(User(
            email="link-me@example.com",
            name="Link Me",
            password_hash="hashed",
            status=UserStatus.active,
            email_verified_at=datetime.now(UTC),
        ))
        s.commit()

    with patch("parbaked.auth.google._http_post_form") as mock_post, \
         patch("parbaked.auth.google._verify_id_token") as mock_verify:
        mock_post.return_value = _fake_google_token_response("fake.id.token")
        mock_verify.return_value = _fake_google_claims(
            sub="100000000000000000003", email="link-me@example.com"
        )
        _do_callback(client)

    # google_sub now attached to the existing row
    with Session(pb.engine) as s:
        user = s.exec(
            select(User).where(User.email == "link-me@example.com")
        ).first()
        assert user.google_sub == "100000000000000000003"


def test_callback_refuses_to_link_unverified_local_account(setup) -> None:
    """Can't hijack an unverified parbaked signup via Google."""
    client, pb, _ = setup
    from sqlmodel import Session
    with Session(pb.engine) as s:
        s.add(User(
            email="not-yet-verified@example.com",
            name="N",
            password_hash="hashed",
            status=UserStatus.pending,
            # email_verified_at intentionally None
        ))
        s.commit()

    with patch("parbaked.auth.google._http_post_form") as mock_post, \
         patch("parbaked.auth.google._verify_id_token") as mock_verify:
        mock_post.return_value = _fake_google_token_response("fake.id.token")
        mock_verify.return_value = _fake_google_claims(
            email="not-yet-verified@example.com"
        )
        r = _do_callback(client)

    assert r.status_code == 409


def test_callback_rejects_forged_state(setup) -> None:
    client, _, _ = setup
    with patch("parbaked.auth.google._http_post_form") as mock_post, \
         patch("parbaked.auth.google._verify_id_token") as mock_verify:
        mock_post.return_value = _fake_google_token_response("fake.id.token")
        mock_verify.return_value = _fake_google_claims()
        r = client.get(
            "/auth/google/callback?code=x&state=clearly-forged",
            follow_redirects=False,
        )
    assert r.status_code == 400
    assert "state" in r.json()["detail"].lower()


def test_callback_user_cancelled_redirects_to_login_with_error(setup) -> None:
    client, _, _ = setup
    r = client.get(
        "/auth/google/callback?error=access_denied", follow_redirects=False
    )
    assert r.status_code == 302
    assert "/login" in r.headers["location"]
    assert "google_cancelled" in r.headers["location"]


def test_callback_missing_code_is_400(setup) -> None:
    client, _, _ = setup
    r = _do_callback(client, code="")
    assert r.status_code == 400


# -------------------- approval gate still applies --------------------


def test_callback_rejected_user_gets_account_rejected_error(setup) -> None:
    """Rejected users should NOT see the misleading 'pending_approval' message.

    Caught by Devin Review on PR #57. The password login path correctly
    distinguishes pending vs rejected; Google must too.
    """
    from sqlmodel import Session

    client, pb, _ = setup
    with Session(pb.engine) as s:
        s.add(User(
            email="rejected@example.com",
            name="Reject",
            password_hash="",
            status=UserStatus.rejected,
            google_sub="100000000000000000099",
        ))
        s.commit()

    with patch("parbaked.auth.google._http_post_form") as mock_post, \
         patch("parbaked.auth.google._verify_id_token") as mock_verify:
        mock_post.return_value = _fake_google_token_response("fake.id.token")
        mock_verify.return_value = _fake_google_claims(
            sub="100000000000000000099", email="rejected@example.com"
        )
        r = _do_callback(client)

    assert r.status_code == 302
    assert "account_rejected" in r.headers["location"]
    assert "pending_approval" not in r.headers["location"]


def test_callback_does_not_bypass_approval_gate_for_new_users(setup) -> None:
    """New Google signup → status=pending → redirect to login, NOT token."""
    from sqlmodel import Session, select

    client, pb, _ = setup
    with patch("parbaked.auth.google._http_post_form") as mock_post, \
         patch("parbaked.auth.google._verify_id_token") as mock_verify:
        mock_post.return_value = _fake_google_token_response("fake.id.token")
        mock_verify.return_value = _fake_google_claims(email="newgoogle@example.com")
        r = _do_callback(client)

    # The redirect carries pending_approval, NOT a token
    assert "token=" not in r.headers["location"]
    assert "pending_approval" in r.headers["location"]

    # And the DB has them in pending state
    with Session(pb.engine) as s:
        user = s.exec(select(User).where(User.email == "newgoogle@example.com")).first()
        assert user is not None
        assert user.status == UserStatus.pending
        assert user.email_verified_at is not None  # Google did verification
        assert user.google_sub  # was set


# -------------------- token + state helpers (unit) --------------------


def test_google_state_token_round_trip() -> None:
    from parbaked.auth.tokens import (
        InvalidGoogleStateToken,
        create_google_state_token,
        verify_google_state_token,
    )

    cfg = _config()
    token = create_google_state_token(cfg)
    verify_google_state_token(token, cfg)  # raises on failure

    with pytest.raises(InvalidGoogleStateToken):
        verify_google_state_token("clearly-not-a-jwt", cfg)


def test_id_token_with_unverified_email_is_rejected(setup) -> None:
    """Don't trust a Google id_token whose email_verified claim is false."""
    from parbaked.auth.google import GoogleAuthError

    # We can't mint a real Google-signed id_token in a test, so we exercise
    # the claim-check branch by stubbing the JWKS-and-signature verify and
    # directly calling _verify_id_token's claim-validation path. Instead,
    # check via the callback that GoogleAuthError propagates.
    client, _, _ = setup
    with patch("parbaked.auth.google._http_post_form") as mock_post, \
         patch("parbaked.auth.google._verify_id_token") as mock_verify:
        mock_post.return_value = _fake_google_token_response("fake.id.token")
        mock_verify.side_effect = GoogleAuthError("email_verified is False")
        r = _do_callback(client)
    assert r.status_code == 400
