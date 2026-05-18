"""Tests for the password-reset flow (#7).

Covers:
- POST /auth/forgot-password is always 202 (no email enumeration)
- Reset email is sent only when the address actually has an account
- GET /auth/reset/{token} renders a form for valid tokens
- POST /auth/reset/{token} rotates the password
- Once used, the same token (and any other outstanding ones) no longer work
- Audit events are emitted with IP captured
"""

from __future__ import annotations

import logging
import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail


@pytest.fixture
def setup(tmp_path: Path):
    buf = StringIO()
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        password_reset_expiry_hours=1,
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
    return TestClient(app), buf, pb


def _signup_and_approve(
    client: TestClient, buf: StringIO, pb, email: str, password: str
) -> str:
    r = client.post(
        "/auth/signup", json={"email": email, "name": "U", "password": password}
    )
    user_id = r.json()["user_id"]
    verify_url = re.search(r"http://[^/]+/(auth/verify/\S+)", buf.getvalue()).group(1)
    client.get("/" + verify_url)
    from tests._admin_helpers import admin_force_session, admin_post
    # admin_email is set → email-mode admin auth (#130). Drop the cookie
    # straight in rather than exercising the magic-link round-trip.
    admin_force_session(client, pb.config)
    admin_post(client, f"/auth/admin/{user_id}/approve")
    return user_id


def _reset_url_from_buffer(buf: StringIO) -> str:
    # JWTs use [A-Za-z0-9._-] only — stop the match before HTML noise (`"`).
    matches = re.findall(r"http://[^/]+/(auth/reset/[A-Za-z0-9._-]+)", buf.getvalue())
    assert matches, "No reset link found in email log"
    return "/" + matches[-1]


# -------------------- /auth/forgot-password --------------------


def test_forgot_password_unknown_email_returns_202_silently(setup) -> None:
    """No enumeration: response for unknown email looks identical to success."""
    client, buf, _ = setup
    r = client.post(
        "/auth/forgot-password", json={"email": "ghost@example.com"}
    )
    assert r.status_code == 202
    # ForgotPasswordResponse carries an ``email_enabled`` flag since
    # #74; the ``status: "ok"`` field is the original promise. Compare
    # just the status so later non-breaking additions don't fire here.
    body = r.json()
    assert body["status"] == "ok"
    assert body["email_enabled"] is True  # setup fixture has admin_email set
    # And no email was sent — the buffer should NOT contain a reset link
    assert "auth/reset/" not in buf.getvalue()


def test_forgot_password_known_email_returns_202_and_sends_email(setup) -> None:
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword")
    buf.truncate(0)
    buf.seek(0)
    r = client.post("/auth/forgot-password", json={"email": "u@example.com"})
    assert r.status_code == 202
    # Email body should now contain a reset link
    assert "auth/reset/" in buf.getvalue()


# -------------------- /auth/reset/{token} GET form --------------------


def test_reset_form_renders_for_valid_token(setup) -> None:
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword")
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    reset_url = _reset_url_from_buffer(buf)
    r = client.get(reset_url)
    assert r.status_code == 200
    assert "Choose a new password" in r.text
    assert "u@example.com" in r.text


def test_reset_form_labels_have_for_attribute(setup) -> None:
    """Both reset-form inputs (new password + confirm) must have a
    matching ``<label for="…">`` so tapping the label focuses the
    input on mobile (#241). The implicit wrapping-association is
    unreliable across assistive-tech stacks — explicit for= is the
    fix.
    """
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword")
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    reset_url = _reset_url_from_buffer(buf)
    r = client.get(reset_url)
    assert r.status_code == 200
    # New password input + its label.
    assert 'id="password"' in r.text, r.text
    assert '<label for="password">' in r.text, r.text
    # Confirm input + its label.
    assert 'id="confirm"' in r.text, r.text
    assert '<label for="confirm">' in r.text, r.text


def test_reset_form_rejects_bogus_token(setup) -> None:
    client, _, _ = setup
    r = client.get("/auth/reset/not.a.real.token")
    assert r.status_code == 400
    assert "Link invalid or expired" in r.text


# -------------------- /auth/reset/{token} POST --------------------


def test_reset_rotates_password_and_invalidates_link(setup) -> None:
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword")
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    reset_url = _reset_url_from_buffer(buf)

    # Login with old password works
    r = client.post(
        "/auth/login", json={"email": "u@example.com", "password": "originalpassword"}
    )
    assert r.status_code == 200

    # Submit reset
    r = client.post(reset_url, data={"password": "brandnewpassword", "confirm": "brandnewpassword"})
    assert r.status_code == 200
    assert "Password updated" in r.text

    # Old password no longer works
    r = client.post(
        "/auth/login", json={"email": "u@example.com", "password": "originalpassword"}
    )
    assert r.status_code == 401

    # New password works
    r = client.post(
        "/auth/login", json={"email": "u@example.com", "password": "brandnewpassword"}
    )
    assert r.status_code == 200

    # Reset link is now invalid (password rotated → fingerprint mismatch)
    r = client.get(reset_url)
    assert r.status_code == 400
    r = client.post(reset_url, data={"password": "anotherpw1", "confirm": "anotherpw1"})
    assert r.status_code == 400


def test_reset_rejects_mismatched_confirm(setup) -> None:
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword")
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    reset_url = _reset_url_from_buffer(buf)
    r = client.post(reset_url, data={"password": "newpasswordone", "confirm": "newpasswordtwo"})
    assert r.status_code == 400
    assert "didn&#x27;t match" in r.text or "didn't match" in r.text


def test_reset_rejects_short_password(setup) -> None:
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword")
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    reset_url = _reset_url_from_buffer(buf)
    r = client.post(reset_url, data={"password": "short", "confirm": "short"})
    # FastAPI Form min_length kicks back a 422
    assert r.status_code == 422


def test_two_outstanding_reset_links_first_use_invalidates_second(setup) -> None:
    """A user requesting twice should not get two independently-usable links."""
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword")

    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    first = _reset_url_from_buffer(buf)
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    second = _reset_url_from_buffer(buf)

    # Use the second one
    r = client.post(second, data={"password": "secondtimegood", "confirm": "secondtimegood"})
    assert r.status_code == 200

    # First link must now be invalid (same fingerprint, hash has rotated)
    r = client.get(first)
    assert r.status_code == 400


# -------------------- audit logging --------------------


def _audit_events(caplog) -> list[dict]:
    return [
        {**rec.__dict__, "message": rec.getMessage()}
        for rec in caplog.records
        if rec.name == "parbaked.audit"
    ]


def test_password_reset_emits_audit_events_with_ip(setup, caplog) -> None:
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword")
    buf.truncate(0)
    buf.seek(0)

    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        client.post("/auth/forgot-password", json={"email": "u@example.com"})
        reset_url = _reset_url_from_buffer(buf)
        client.post(reset_url, data={"password": "newpassword1", "confirm": "newpassword1"})

    events = _audit_events(caplog)
    by_name = {e["event"]: e for e in events}
    assert "password_reset.request" in by_name
    assert by_name["password_reset.request"].get("ip") == "testclient"
    assert by_name["password_reset.request"].get("success") is True
    assert "password_reset.success" in by_name
    assert by_name["password_reset.success"].get("ip") == "testclient"


def test_forgot_password_unknown_email_audits_with_reason(setup, caplog) -> None:
    client, _, _ = setup
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        client.post("/auth/forgot-password", json={"email": "ghost@example.com"})
    events = _audit_events(caplog)
    e = next(e for e in events if e["event"] == "password_reset.request")
    assert e["success"] is False
    assert e["reason"] == "unknown_email"
    assert e.get("ip") == "testclient"
