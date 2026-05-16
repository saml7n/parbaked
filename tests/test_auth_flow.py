"""End-to-end signup → approval → login flow tests."""

from __future__ import annotations

from io import StringIO


def _signup(client, email: str = "alice@example.com", name: str = "Alice") -> dict:
    r = client.post(
        "/auth/signup",
        json={"email": email, "name": name, "password": "correcthorsebatterystaple"},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _extract_approval_url(buffer: StringIO, action: str) -> str:
    """Pull the approve/reject magic link out of the ConsoleEmail capture buffer."""
    body = buffer.getvalue()
    marker = f"{action}/"
    idx = body.find(marker)
    assert idx >= 0, f"no {action} link in admin email:\n{body}"
    # Token runs to the next whitespace
    start = idx + len(marker)
    end = start
    while end < len(body) and not body[end].isspace():
        end += 1
    return f"/auth/{action}/{body[start:end]}"


# -------------------- signup --------------------


def test_signup_creates_pending_user_and_emails_admin(client, email_buffer) -> None:
    resp = _signup(client)
    assert resp["status"] == "pending"
    # Admin got an email with both approve and reject links
    body = email_buffer.getvalue()
    assert "admin@example.com" in body
    assert "/auth/approve/" in body
    assert "/auth/reject/" in body


def test_signup_rejects_duplicate_email(client) -> None:
    _signup(client)
    r = client.post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "Alice", "password": "anotherlongpassword"},
    )
    assert r.status_code == 409


def test_signup_rejects_short_password(client) -> None:
    r = client.post(
        "/auth/signup",
        json={"email": "x@y.z", "name": "X", "password": "short"},
    )
    assert r.status_code == 422


# -------------------- approval gating --------------------


def test_pending_user_cannot_login(client) -> None:
    _signup(client)
    r = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "correcthorsebatterystaple"},
    )
    assert r.status_code == 403
    assert "approval" in r.json()["detail"].lower()


def test_approve_link_activates_user_and_emails_them(client, email_buffer) -> None:
    _signup(client)
    approve_url = _extract_approval_url(email_buffer, "approve")
    r = client.get(approve_url)
    assert r.status_code == 200
    assert "Approved" in r.text

    # Now the user can log in
    login = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "correcthorsebatterystaple"},
    )
    assert login.status_code == 200, login.text
    assert "token" in login.json()
    assert login.json()["user"]["status"] == "active"

    # Welcome email arrived
    assert "You're in" in email_buffer.getvalue()


def test_reject_link_blocks_user(client, email_buffer) -> None:
    _signup(client)
    reject_url = _extract_approval_url(email_buffer, "reject")
    r = client.get(reject_url)
    assert r.status_code == 200
    assert "Rejected" in r.text

    login = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "correcthorsebatterystaple"},
    )
    assert login.status_code == 403


def test_approve_link_is_idempotent(client, email_buffer) -> None:
    _signup(client)
    approve_url = _extract_approval_url(email_buffer, "approve")
    assert client.get(approve_url).status_code == 200
    second = client.get(approve_url)
    assert second.status_code == 200
    assert "Already approved" in second.text


def test_tampered_approval_token_is_rejected(client) -> None:
    r = client.get("/auth/approve/totally-made-up-token")
    assert r.status_code == 400


# -------------------- /me + JWT --------------------


def test_me_returns_user_for_valid_jwt(client, email_buffer) -> None:
    _signup(client)
    approve_url = _extract_approval_url(email_buffer, "approve")
    client.get(approve_url)
    login = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "correcthorsebatterystaple"},
    ).json()

    r = client.get("/auth/me", headers={"Authorization": f"Bearer {login['token']}"})
    assert r.status_code == 200
    assert r.json()["email"] == "alice@example.com"


def test_me_rejects_missing_token(client) -> None:
    r = client.get("/auth/me")
    assert r.status_code == 401


def test_me_rejects_bad_token(client) -> None:
    r = client.get("/auth/me", headers={"Authorization": "Bearer not-a-jwt"})
    assert r.status_code == 401
