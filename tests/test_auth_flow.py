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


def test_signup_rejects_case_variant_of_existing_email(client) -> None:
    """#164: ``Foo@x.com`` and ``foo@x.com`` are the same account, not two."""
    _signup(client, email="Alice@Example.com")
    r = client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "anotherlongpassword",
        },
    )
    assert r.status_code == 409, r.text


def test_signup_concurrent_duplicate_returns_409_not_500(app) -> None:
    """#189: two parallel signups for the same email don't 500.

    Before the fix, the loser of the race tripped the UNIQUE constraint on
    ``users.email`` and FastAPI propagated SQLAlchemy's ``IntegrityError``
    as a 500. We now catch it at insert time and convert to a 409 with the
    same body as the pre-check.

    The TestClient is synchronous so we drive two requests from threads in
    a ``ThreadPoolExecutor``; the StaticPool engine shares a single SQLite
    connection across them so the UNIQUE constraint actually fires. One
    winner (201), one loser (409) — neither 500.
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.testclient import TestClient

    # Two clients, one barrier — both threads stop just before the POST so
    # they hit the DB as close to simultaneously as the GIL allows.
    barrier = threading.Barrier(2)

    def go(name: str):
        # Fresh TestClient per thread: TestClient isn't thread-safe.
        c = TestClient(app)
        barrier.wait(timeout=5)
        return c.post(
            "/auth/signup",
            json={
                "email": "race@example.com",
                "name": name,
                "password": "correcthorsebatterystaple",
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(go, "A")
        f2 = pool.submit(go, "B")
        resp1 = f1.result(timeout=10)
        resp2 = f2.result(timeout=10)

    codes = sorted((resp1.status_code, resp2.status_code))
    assert codes == [201, 409], (
        f"expected (201, 409), got {codes}: "
        f"{resp1.text!r} / {resp2.text!r}"
    )


def test_login_is_case_insensitive(client, email_buffer) -> None:
    """#164: signup with mixed-case email, log in with any casing. Both
    spellings must resolve to the same account.
    """
    # Sign up as Foo@X.com, then walk the verify + approve magic links so
    # the row is in a loggable state.
    _signup(client, email="Foo@X.com", name="Foo")
    client.get(_extract_link(email_buffer, "verify"))
    client.get(_extract_link(email_buffer, "approve"))

    # Lower-cased login resolves to the same account, and the stored
    # email is lower-cased.
    r_lower = client.post(
        "/auth/login",
        json={"email": "foo@x.com", "password": "correcthorsebatterystaple"},
    )
    assert r_lower.status_code == 200, r_lower.text
    assert r_lower.json()["user"]["email"] == "foo@x.com"

    # Any casing on the submitted email also resolves — we lower-case at
    # the lookup site.
    r_mixed = client.post(
        "/auth/login",
        json={"email": "FOO@x.com", "password": "correcthorsebatterystaple"},
    )
    assert r_mixed.status_code == 200, r_mixed.text


def test_forgot_password_is_case_insensitive(client, email_buffer) -> None:
    """#164: forgot-password lookup matches any casing of a known address."""
    _signup(client, email="bob@example.com", name="Bob")
    email_buffer.truncate(0)
    email_buffer.seek(0)

    r = client.post("/auth/forgot-password", json={"email": "BOB@EXAMPLE.COM"})
    assert r.status_code == 202
    # The reset email should be addressed to the (lower-cased) stored row.
    assert "bob@example.com" in email_buffer.getvalue()
    assert "/auth/reset/" in email_buffer.getvalue()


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
    # Generic message (option 3 of #136): we intentionally don't reveal that
    # the account is specifically *pending* admin approval.
    assert "not active" in r.json()["detail"].lower()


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


# -------------------- #136: account-state leak on login --------------------


def _force_user_state(engine, email: str, *, verified: bool, status_name: str) -> None:
    """Flip a user to a specific (verified, status) combo via direct DB update.

    The full happy-path flows are covered elsewhere; here we just want the
    resulting state so we can probe the login response.
    """
    from datetime import UTC, datetime

    from sqlmodel import Session, select

    from parbaked.auth.models import User, UserStatus

    with Session(engine) as s:
        u = s.exec(select(User).where(User.email == email)).first()
        assert u is not None, f"user {email!r} not found"
        u.email_verified_at = datetime.now(UTC) if verified else None
        u.status = UserStatus(status_name)
        s.add(u)
        s.commit()


def test_pending_and_rejected_login_return_same_message(client, engine) -> None:
    """Regression for #136 (option 3): collapse pending + rejected into one
    generic 403 so the response doesn't leak the admin moderation state. The
    distinct "email not verified" message is preserved separately because it
    is user-actionable.
    """
    # User A: verified, status=pending (default after verify).
    _signup(client, email="alice@example.com", name="Alice")
    _force_user_state(engine, "alice@example.com", verified=True, status_name="pending")
    pending_login = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "correcthorsebatterystaple"},
    )
    assert pending_login.status_code == 403
    pending_detail = pending_login.json()["detail"]

    # User B: verified, status=rejected.
    _signup(client, email="bob@example.com", name="Bob")
    _force_user_state(engine, "bob@example.com", verified=True, status_name="rejected")
    rejected_login = client.post(
        "/auth/login",
        json={"email": "bob@example.com", "password": "correcthorsebatterystaple"},
    )
    assert rejected_login.status_code == 403
    rejected_detail = rejected_login.json()["detail"]

    # The whole point of option 3: both branches return the SAME body.
    assert pending_detail == rejected_detail
    assert "verif" not in pending_detail.lower()  # not the unverified message
    assert "pending" not in pending_detail.lower()
    assert "approval" not in pending_detail.lower()
    assert "reject" not in pending_detail.lower()


def test_unverified_login_message_remains_distinct(client) -> None:
    """The unverified-email message is intentionally NOT collapsed (#136
    option 3) because it gives the user an actionable recovery path."""
    _signup(client)
    r = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "correcthorsebatterystaple"},
    )
    assert r.status_code == 403
    detail = r.json()["detail"].lower()
    assert "verif" in detail
    # And it must NOT be the generic "not active" message used for
    # pending/rejected — collapsing them would erase the magic-link nudge.
    assert detail != "account not active"


def test_unknown_email_login_still_runs_bcrypt(client, monkeypatch) -> None:
    """Regression for #133: when the email is unregistered we still run a
    bcrypt verify against a fixed dummy hash so the response time matches the
    wrong-password branch. Asserting via mock is more reliable than
    wall-clock latency, which is CI-flaky.
    """
    from parbaked.auth import router as auth_router

    calls: list[tuple[str, str]] = []
    real_verify = auth_router.verify_password

    def spy(password: str, hashed: str) -> bool:
        calls.append((password, hashed))
        return real_verify(password, hashed)

    monkeypatch.setattr(auth_router, "verify_password", spy)

    r = client.post(
        "/auth/login",
        json={"email": "ghost@example.com", "password": "anylongpassword"},
    )
    assert r.status_code == 401
    # verify_password must have been called once, against the module-level
    # dummy hash — NOT skipped because the user lookup returned None.
    assert len(calls) == 1, f"expected exactly one verify_password call, got {calls}"
    password_arg, hash_arg = calls[0]
    assert password_arg == "anylongpassword"
    assert hash_arg == auth_router._DUMMY_PASSWORD_HASH
