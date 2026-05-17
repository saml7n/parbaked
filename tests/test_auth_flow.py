"""End-to-end signup → verify → admin approval → login flow tests."""

from __future__ import annotations

from io import StringIO


def _signup(client, email: str = "alice@example.com", name: str = "Alice") -> dict:
    r = client.post(
        "/auth/signup",
        json={"email": email, "name": name, "password": "correcthorsebatterystaple"},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _extract_link(buffer: StringIO, segment: str) -> str:
    """Pull the magic link for ``segment`` (verify/approve/reject) out of the buffer."""
    body = buffer.getvalue()
    marker = f"{segment}/"
    idx = body.find(marker)
    assert idx >= 0, f"no {segment} link in email buffer:\n{body}"
    start = idx + len(marker)
    end = start
    while end < len(body) and not body[end].isspace():
        end += 1
    return f"/auth/{segment}/{body[start:end]}"


def _signup_and_verify(client, email_buffer) -> None:
    """Signup + click verify link. Leaves user in verified+pending state."""
    _signup(client)
    client.get(_extract_link(email_buffer, "verify"))


# -------------------- signup → verification --------------------


def test_signup_emails_user_a_verify_link(client, email_buffer) -> None:
    resp = _signup(client)
    assert resp["status"] == "pending"
    body = email_buffer.getvalue()
    # User got a verification email — NOT the admin.
    assert "alice@example.com" in body
    assert "Confirm your email" in body
    assert "/auth/verify/" in body
    # Admin did NOT get an email yet (verification hasn't happened).
    assert "admin@example.com" not in body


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


def test_verify_link_marks_email_verified_and_notifies_admin(client, email_buffer) -> None:
    _signup(client)
    verify_url = _extract_link(email_buffer, "verify")
    r = client.get(verify_url)
    assert r.status_code == 200
    assert "Email verified" in r.text

    # After verification the admin is notified.
    body = email_buffer.getvalue()
    assert "admin@example.com" in body
    assert "/auth/approve/" in body
    assert "/auth/reject/" in body


def test_tampered_verify_token_is_rejected(client) -> None:
    r = client.get("/auth/verify/totally-made-up-token")
    assert r.status_code == 400


def test_invalid_token_error_pages_do_not_leak_jwt_internals(client) -> None:
    """Verify / approve / reject / reset all show a user-friendly error body
    when the magic-link token is bad — not PyJWT's raw exception text
    ("Not enough segments", "Signature has expired", "Invalid audience", …).
    A user seeing those strings has no idea what to do.
    """
    # PyJWT exception messages we explicitly DO NOT want surfaced.
    jwt_jargon = (
        "Not enough segments",
        "Signature has expired",
        "Signature verification failed",
        "Invalid audience",
        "Invalid header",
        "audience claim",
    )
    for path in (
        "/auth/verify/not-a-token",
        "/auth/approve/not-a-token",
        "/auth/reject/not-a-token",
        "/auth/reset/not-a-token",
    ):
        r = client.get(path)
        body = r.text
        assert r.status_code in (400, 404), f"{path} → {r.status_code}"
        for needle in jwt_jargon:
            assert needle not in body, f"{path} leaked PyJWT text {needle!r}"
        # Sanity: the friendly heading is still there.
        assert "Link invalid or expired" in body, f"{path} missing user heading"


def test_verify_is_idempotent(client, email_buffer) -> None:
    _signup(client)
    verify_url = _extract_link(email_buffer, "verify")
    assert client.get(verify_url).status_code == 200
    second = client.get(verify_url)
    assert second.status_code == 200
    assert "Already verified" in second.text


# -------------------- approval gating --------------------


def test_unverified_user_cannot_login(client) -> None:
    _signup(client)
    r = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "correcthorsebatterystaple"},
    )
    assert r.status_code == 403
    assert "verif" in r.json()["detail"].lower()


def test_verified_but_unapproved_user_cannot_login(client, email_buffer) -> None:
    _signup_and_verify(client, email_buffer)
    r = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "correcthorsebatterystaple"},
    )
    assert r.status_code == 403
    assert "approval" in r.json()["detail"].lower()


def test_approve_link_activates_user_and_emails_them(client, email_buffer) -> None:
    _signup_and_verify(client, email_buffer)
    approve_url = _extract_link(email_buffer, "approve")
    r = client.get(approve_url)
    assert r.status_code == 200
    assert "Approved" in r.text

    login = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "correcthorsebatterystaple"},
    )
    assert login.status_code == 200, login.text
    assert "token" in login.json()
    assert login.json()["user"]["status"] == "active"
    assert "You're in" in email_buffer.getvalue()


def test_welcome_email_links_to_get_able_login_page(client, email_buffer) -> None:
    """Regression: welcome email used to link to /auth/login (POST-only) so
    clicking the link in any mail client returned 405 Method Not Allowed."""
    _signup_and_verify(client, email_buffer)
    client.get(_extract_link(email_buffer, "approve"))
    body = email_buffer.getvalue()
    # Welcome email body should reference the configurable login page (/login
    # by default), NOT the parbaked POST endpoint /auth/login.
    welcome = body.split("You're in", 1)[1]
    assert "/login\n" in welcome or "/login " in welcome or "/login$" in welcome
    assert "/auth/login" not in welcome


def test_reject_link_blocks_user(client, email_buffer) -> None:
    _signup_and_verify(client, email_buffer)
    reject_url = _extract_link(email_buffer, "reject")
    r = client.get(reject_url)
    assert r.status_code == 200
    assert "Rejected" in r.text

    login = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "correcthorsebatterystaple"},
    )
    assert login.status_code == 403


def test_approve_link_is_idempotent(client, email_buffer) -> None:
    _signup_and_verify(client, email_buffer)
    approve_url = _extract_link(email_buffer, "approve")
    assert client.get(approve_url).status_code == 200
    second = client.get(approve_url)
    assert second.status_code == 200
    assert "Already approved" in second.text


def test_tampered_approval_token_is_rejected(client) -> None:
    r = client.get("/auth/approve/totally-made-up-token")
    assert r.status_code == 400


# -------------------- /me + JWT --------------------


def test_me_returns_user_for_valid_jwt(client, email_buffer) -> None:
    _signup_and_verify(client, email_buffer)
    client.get(_extract_link(email_buffer, "approve"))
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
