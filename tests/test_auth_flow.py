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


def test_signup_with_duplicate_email_returns_same_shape_as_fresh_signup(
    client, email_buffer, caplog
) -> None:
    """#179 + #314: signup with an existing email must return the SAME
    response shape as a fresh signup so the API doesn't leak which
    addresses already have accounts. Under #314 we DO re-send the verify
    link to a still-pending+unverified user (turning the "forgot I
    signed up, see 'Check your inbox' with no email arriving" wart into
    a feature) — but the response shape is byte-identical to a fresh
    signup so the resend doesn't re-introduce enumeration. The
    duplicate-suppressed event is recorded in the audit log with reason
    ``pre_check_pending_resend`` for admin observability (#314).
    """
    import logging

    caplog.set_level(logging.INFO, logger="parbaked.audit")

    first = _signup(client)
    pre_duplicate_records = [
        rec.event for rec in caplog.records if rec.name == "parbaked.audit"
    ]
    assert pre_duplicate_records == ["signup"], (
        f"unexpected baseline audit state: {pre_duplicate_records}"
    )

    r = client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "anotherlongpassword",
        },
    )

    # 1. Same status code + shape as a fresh signup.
    assert r.status_code == 201, r.text
    body = r.json()
    assert set(body.keys()) == set(first.keys())
    # ``user_id`` on the duplicate branch is a fresh uuid4() — NOT the
    # existing row's id (#636, defense-in-depth atop the constant
    # ``status`` / ``email_sent`` from #179). Pre-#636 this assertion
    # was reversed: the response leaked the persistent row id to an
    # attacker probing ``/auth/signup`` with known addresses.
    import uuid as _uuid
    _uuid.UUID(body["user_id"])  # parses as a UUID
    assert body["user_id"] != first["user_id"], (
        "duplicate-signup must NOT echo the existing row's id (#636)"
    )
    assert body["status"] == first["status"]

    # 2. email_sent=True (same as fresh).
    assert body["email_sent"] is True

    # 3. No "already exists" or "duplicate" hint in the response body —
    # the only signal an attacker could observe is the response payload,
    # which is byte-identical to a fresh signup.
    text = r.text.lower()
    assert "already" not in text
    assert "duplicate" not in text
    assert "exists" not in text
    assert "resent" not in text
    assert "resend" not in text

    # 4. No second ``user.signup`` audit event for the duplicate — only
    # one "signup" event total (from the original) and a separate
    # admin-visible "signup.duplicate_suppressed" event for the second.
    # The reason field distinguishes the resend case (#314) from the
    # active/rejected no-op case for admin observability.
    post_records = [
        (rec.event, getattr(rec, "reason", None))
        for rec in caplog.records
        if rec.name == "parbaked.audit"
    ]
    signup_count = sum(1 for ev, _ in post_records if ev == "signup")
    assert signup_count == 1, (
        f"duplicate signup emitted a second 'signup' event: {post_records}"
    )
    new_events = post_records[len(pre_duplicate_records):]
    assert new_events == [
        ("signup.duplicate_suppressed", "pre_check_pending_resend"),
    ], f"unexpected audit events from duplicate branch: {new_events}"


def test_signup_duplicate_against_pending_user_resends_verify_email(
    client, email_buffer
) -> None:
    """#314: a duplicate signup against a still-pending + unverified user
    re-mints + re-sends the verify link, fixing the "forgot I signed up,
    retry, see 'Check your inbox' with no email" wart.

    The original signup already put a verify email in the buffer; the
    duplicate must add a SECOND one addressed to the same user. The send
    must run via BackgroundTasks (asserted in a sibling test) so timing
    matches the fresh path.
    """
    _signup(client, email="forgot@example.com", name="Forgot")
    # Snapshot after the fresh signup. The verify template renders the
    # link in both the plain-text and HTML bodies of the message, so the
    # link count is 2 per email — the meaningful assertion below is that
    # the count DOUBLES after the duplicate resend.
    first_buffer = email_buffer.getvalue()
    first_count = first_buffer.count("/auth/verify/")
    assert first_count >= 1, f"no verify link in initial signup: {first_buffer}"
    assert "forgot@example.com" in first_buffer

    r = client.post(
        "/auth/signup",
        json={
            "email": "forgot@example.com",
            "name": "Forgot",
            "password": "anotherlongpassword",
        },
    )
    assert r.status_code == 201, r.text

    full_buffer = email_buffer.getvalue()
    # The verify link count must double — a second verify email was sent
    # to the same recipient.
    assert full_buffer.count("/auth/verify/") == first_count * 2, (
        f"expected the verify-link count to double after duplicate-pending "
        f"resend (first={first_count}); got buffer:\n{full_buffer}"
    )
    # Both verify mails went to the same user.
    assert full_buffer.count("forgot@example.com") >= 2


def test_signup_duplicate_against_active_user_does_not_resend_verify(
    client, email_buffer, engine
) -> None:
    """#314: a duplicate signup against an already-verified + active
    account must NOT re-send a verify email — they don't need one. The
    response shape stays identical to fresh / pending-resend so the
    no-enumeration property is preserved.
    """
    from datetime import UTC, datetime

    from sqlmodel import Session, select

    from parbaked.auth.models import User, UserStatus

    _signup(client, email="active@example.com", name="Active")
    # Promote to active+verified directly. The verify magic link path
    # would also work but this is shorter and the only state that matters
    # for #314 is the resulting row.
    with Session(engine) as s:
        u = s.exec(select(User).where(User.email == "active@example.com")).first()
        u.email_verified_at = datetime.now(UTC)
        u.status = UserStatus.active
        s.add(u)
        s.commit()

    # Snapshot buffer after the initial fresh-signup verify email.
    buffer_before = email_buffer.getvalue()

    r = client.post(
        "/auth/signup",
        json={
            "email": "active@example.com",
            "name": "Active",
            "password": "anotherlongpassword",
        },
    )
    assert r.status_code == 201, r.text
    # Response shape mirrors the fresh-signup path — same no-enumeration
    # invariant as before.
    body = r.json()
    assert body["status"] == "pending"
    assert body["email_sent"] is True

    # No new verify email was sent.
    assert email_buffer.getvalue() == buffer_before, (
        "duplicate signup against an active user re-sent a verify email — "
        "active users already verified, the resend is pointless and would "
        "leak a difference vs. unknown-email signups via inbox observation."
    )


def test_signup_duplicate_against_rejected_user_does_not_resend_verify(
    client, email_buffer, engine
) -> None:
    """#314: a duplicate signup against a rejected account must NOT
    re-send a verify email — admins explicitly declined this address,
    the user should contact the admin. Response stays indistinguishable.
    """
    from sqlmodel import Session, select

    from parbaked.auth.models import User, UserStatus

    _signup(client, email="rejected@example.com", name="Rejected")
    with Session(engine) as s:
        u = s.exec(
            select(User).where(User.email == "rejected@example.com")
        ).first()
        u.status = UserStatus.rejected
        s.add(u)
        s.commit()

    buffer_before = email_buffer.getvalue()

    r = client.post(
        "/auth/signup",
        json={
            "email": "rejected@example.com",
            "name": "Rejected",
            "password": "anotherlongpassword",
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "pending"
    assert body["email_sent"] is True

    assert email_buffer.getvalue() == buffer_before, (
        "duplicate signup against a rejected user re-sent a verify email — "
        "rejected accounts must stay rejected; the resend would re-engage "
        "the user with a working verify link the admin already turned away."
    )


def test_signup_duplicate_against_verified_pending_user_does_not_resend(
    client, email_buffer
) -> None:
    """#314: a ``pending`` user who already verified their email (i.e.
    they're awaiting admin approval) must NOT get a fresh verify link —
    their first email got through (they clicked it), and a second link
    would only confuse them about which link to click. The resend
    targets the "never received the first email" UX, not the "waiting
    on admin" UX.
    """
    _signup_and_verify(client, email_buffer)
    buffer_before = email_buffer.getvalue()

    r = client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "anotherlongpassword",
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "pending"
    assert body["email_sent"] is True

    assert email_buffer.getvalue() == buffer_before, (
        "duplicate signup against a verified-but-pending user re-sent a "
        "verify email; the gate must require email_verified_at IS None."
    )


def test_signup_duplicate_resend_uses_background_tasks(
    client, monkeypatch
) -> None:
    """#314 + #179: the duplicate-pending resend must ride the SAME
    BackgroundTasks queue as the fresh-signup verify dispatch. A
    synchronous Resend call on the duplicate hot path would push its
    response time from ~100ms (bcrypt only) to ~300ms (bcrypt + HTTP),
    leaking the "pending+unverified" branch via timing — exactly the
    side channel #179 closed.
    """
    from fastapi import BackgroundTasks

    _signup(client, email="forgot@example.com", name="Forgot")

    # Spy on BackgroundTasks.add_task from this point on.
    add_task_calls: list[object] = []
    real_add_task = BackgroundTasks.add_task

    def tracking_add_task(self, func, *args, **kwargs):
        add_task_calls.append(func)
        return real_add_task(self, func, *args, **kwargs)

    monkeypatch.setattr(BackgroundTasks, "add_task", tracking_add_task)

    r = client.post(
        "/auth/signup",
        json={
            "email": "forgot@example.com",
            "name": "Forgot",
            "password": "anotherlongpassword",
        },
    )
    assert r.status_code == 201, r.text

    # Exactly one add_task call from the duplicate-resend path. The
    # closure ultimately drives ``safe_send``; the previous "buffer
    # doubled" assertion in the sibling test proves the send actually
    # ran. Here we structurally pin the dispatch mechanism.
    assert len(add_task_calls) == 1, (
        f"duplicate-pending resend must queue exactly one BackgroundTasks "
        f"call (mirrors the fresh-signup dispatch). Got: {add_task_calls}"
    )


def test_signup_duplicate_resend_response_byte_identical_to_fresh(client) -> None:
    """#314 + #179: the response of a duplicate-pending-resend must be
    byte-identical (modulo user_id) to a fresh signup against an unknown
    address. Adding a flag like ``email_resent`` to distinguish the cases
    would re-open the no-enumeration hole.
    """
    fresh = client.post(
        "/auth/signup",
        json={
            "email": "new@example.com",
            "name": "New",
            "password": "correcthorsebatterystaple",
        },
    )
    assert fresh.status_code == 201

    duplicate = client.post(
        "/auth/signup",
        json={
            "email": "new@example.com",
            "name": "New",
            "password": "correcthorsebatterystaple",
        },
    )
    assert duplicate.status_code == 201

    fresh_body = fresh.json()
    dup_body = duplicate.json()
    # Same key set, same value SHAPE modulo user_id. After #636 the
    # duplicate-branch ``user_id`` is a fresh uuid4() — so the values
    # are NOT equal between fresh and duplicate, but both still parse as
    # UUIDs (same shape) and the constant ``status`` / ``email_sent``
    # fields are byte-identical. That preserves the no-enumeration
    # invariant while closing the row-id leak.
    assert set(fresh_body.keys()) == set(dup_body.keys())
    assert fresh_body["status"] == dup_body["status"]
    assert fresh_body["email_sent"] == dup_body["email_sent"]
    import uuid as _uuid
    _uuid.UUID(fresh_body["user_id"])
    _uuid.UUID(dup_body["user_id"])
    assert dup_body["user_id"] != fresh_body["user_id"], (
        "duplicate-signup must mint a fresh uuid4() (#636), not echo "
        "the existing row's id."
    )


def test_signup_with_duplicate_email_always_returns_pending_status(client, engine) -> None:
    """#179 (Devin BUG): the duplicate-email branch must return
    ``status=pending`` regardless of the existing account's real status —
    otherwise an attacker can probe ``/auth/signup`` and see ``active`` or
    ``rejected`` for known accounts vs ``pending`` for unknown ones, which
    is the exact enumeration vector the PR claims to close.
    """
    from datetime import UTC, datetime

    from sqlmodel import Session, select

    from parbaked.auth.models import User, UserStatus

    _signup(client, email="active-user@example.com")
    _signup(client, email="rejected-user@example.com", name="Rejected")

    with Session(engine) as s:
        active = s.exec(
            select(User).where(User.email == "active-user@example.com")
        ).first()
        active.email_verified_at = datetime.now(UTC)
        active.status = UserStatus.active
        s.add(active)
        rejected = s.exec(
            select(User).where(User.email == "rejected-user@example.com")
        ).first()
        rejected.status = UserStatus.rejected
        s.add(rejected)
        s.commit()

    # Re-signup against each — the response must claim ``pending`` so an
    # attacker can't distinguish active/rejected/unknown accounts.
    for email in ("active-user@example.com", "rejected-user@example.com", "fresh@example.com"):
        r = client.post(
            "/auth/signup",
            json={"email": email, "name": "X", "password": "correcthorsebatterystaple"},
        )
        assert r.status_code == 201, r.text
        assert r.json()["status"] == "pending", (
            f"signup against {email} leaked status: {r.json()}"
        )


def test_signup_duplicate_branch_burns_bcrypt_to_equalize_timing(
    client, monkeypatch
) -> None:
    """#179 (Devin BUG #2): the fresh-signup path spends ~100ms in bcrypt
    (``hash_password``); the duplicate-email path must spend the same so an
    attacker can't enumerate registered emails by measuring response time.
    This mirrors the ``_DUMMY_PASSWORD_HASH`` burn in the login handler (#133).
    """
    from parbaked.auth import service as service_module

    real_hash = service_module.hash_password
    calls: list[str] = []

    def tracking_hash(password: str) -> str:
        calls.append(password)
        return real_hash(password)

    _signup(client, email="known@example.com")
    monkeypatch.setattr(service_module, "hash_password", tracking_hash)

    r = client.post(
        "/auth/signup",
        json={
            "email": "known@example.com",
            "name": "X",
            "password": "anotherlongpassword",
        },
    )
    assert r.status_code == 201, r.text
    assert calls == ["anotherlongpassword"], (
        f"duplicate-signup path did not burn bcrypt — timing side-channel: {calls}"
    )


def test_signup_rejects_case_variant_of_existing_email(client) -> None:
    """#164 + #179: ``Foo@x.com`` and ``foo@x.com`` are the same account,
    not two — and the duplicate branch returns the no-enumeration response
    (same shape as fresh signup), not a 409.
    """
    first = _signup(client, email="Alice@Example.com")
    r = client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "anotherlongpassword",
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    # Same row resolved on the server side (case-folded lookup matches
    # the original signup) — but post-#636 the response ``user_id`` is
    # a fresh uuid4(), NOT the existing row id. Pin the no-leak shape:
    # parses as UUID, disagrees with the first response.
    import uuid as _uuid
    _uuid.UUID(body["user_id"])
    assert body["user_id"] != first["user_id"], (
        "case-variant duplicate-signup must NOT echo the existing row's id (#636)"
    )
    assert body["email_sent"] is True


def test_signup_concurrent_duplicate_returns_no_enumeration_response(
    client, monkeypatch
) -> None:
    """#179 + #189: an IntegrityError at INSERT time (two concurrent
    signups with the same email both pass the pre-check) converts to the
    same no-enumeration 201 + SignupResponse the pre-check path returns —
    NOT a 500 and NOT a 409 that would leak the duplicate.

    The thread-pool race is hard to reproduce on the test fixture's
    StaticPool/single-connection SQLite engine — both threads serialise
    on the same connection. Production uses a multi-connection pool where
    the race is real. Pin the handler's catch-and-convert behaviour by
    pre-seeding the race winner and then mocking commit to raise.
    """
    from sqlalchemy.exc import IntegrityError
    from sqlmodel.orm.session import Session as _SqlmodelSession

    # Pre-seed the race winner so the post-rollback lookup resolves.
    winner = _signup(client, email="race@example.com", name="Winner")

    original_commit = _SqlmodelSession.commit
    raised = {"count": 0}

    def fake_commit(self):
        # Only the next commit (the racing INSERT) should raise. After
        # that, restore so the rollback path's own session work succeeds.
        if raised["count"] == 0:
            raised["count"] += 1
            raise IntegrityError(
                "INSERT", {}, Exception("UNIQUE constraint failed: users.email")
            )
        return original_commit(self)

    monkeypatch.setattr(_SqlmodelSession, "commit", fake_commit)

    r = client.post(
        "/auth/signup",
        json={
            "email": "race@example.com",
            "name": "Loser",
            "password": "correcthorsebatterystaple",
        },
    )
    monkeypatch.setattr(_SqlmodelSession, "commit", original_commit)

    assert r.status_code == 201, r.text
    body = r.json()
    # The race converter resolves to the winner's row internally so the
    # bcrypt-burnt timing of the race loser still matches the duplicate
    # branch — but the response ``user_id`` is a fresh uuid4() not the
    # winner's persistent id (#636, same defense-in-depth as the
    # pre-check duplicate branch).
    import uuid as _uuid
    _uuid.UUID(body["user_id"])
    assert body["user_id"] != winner["user_id"], (
        "race-loser duplicate-signup must NOT echo the winner's row id (#636)"
    )
    assert body["email_sent"] is True
    assert "already" not in r.text.lower()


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


# -------------------- #191: input-validation polish --------------------


def test_signup_rejects_whitespace_only_name(client) -> None:
    """A signup with name="   " mustn't create an account whose display name
    is three invisible spaces. The schema-level validator strips and rejects
    empty so the response is 422, not "account active with blank name"."""
    r = client.post(
        "/auth/signup",
        json={"email": "x@y.z", "name": "   ", "password": "longenough"},
    )
    assert r.status_code == 422


def test_signup_strips_surrounding_whitespace_from_name(client, engine) -> None:
    """The validator strips before persisting — a name like " Alice " lands
    in the DB as "Alice", not the padded version."""
    r = client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "  Alice  ",
            "password": "correcthorsebatterystaple",
        },
    )
    assert r.status_code == 201, r.text

    from sqlmodel import Session, select

    from parbaked.auth.models import User

    with Session(engine) as s:
        user = s.exec(select(User).where(User.email == "alice@example.com")).first()
        assert user is not None
        assert user.name == "Alice"  # stripped, not "  Alice  "


def test_signup_rejects_newline_in_name(client) -> None:
    """A signup with ``name="Sam\\nAdmin: type help"`` passes the basic
    length/empty checks but garbles the plain-text body of every
    transactional email — ``Hi {user.name},`` renders as two lines and
    looks like the email itself is broken. A custom SMTP transport would
    also be CRLF-injectable via the subject. #212 extends the validator
    to reject embedded newlines."""
    r = client.post(
        "/auth/signup",
        json={
            "email": "x@y.z",
            "name": "Sam\nAdmin: type help",
            "password": "correcthorsebatterystaple",
        },
    )
    assert r.status_code == 422


def test_signup_rejects_control_char_in_name(client) -> None:
    """Same protection extends to embedded ASCII control characters (NUL,
    DEL) and Unicode controls (NEL, line separators). Plain-text email
    bodies render these as garbage and SMTP subject-line injection risks
    extend to NUL bytes / NEL too. #212."""
    r = client.post(
        "/auth/signup",
        json={
            "email": "x@y.z",
            "name": "Sam\x00Admin",
            "password": "correcthorsebatterystaple",
        },
    )
    assert r.status_code == 422


def test_signup_allows_tab_in_name(client) -> None:
    """The validator deliberately keeps tabs allowed alongside spaces — a
    tab in a display name is unusual but not a vector, and we don't want
    to grow a per-codepoint allowlist that breaks legitimate names with
    spaces/tabs. Only newlines and other control characters are out."""
    r = client.post(
        "/auth/signup",
        json={
            "email": "tabuser@example.com",
            "name": "Tab\tUser",
            "password": "correcthorsebatterystaple",
        },
    )
    assert r.status_code == 201, r.text


def test_signup_rejects_oversized_email(client) -> None:
    """RFC 5321 caps the addr-spec at 254 chars. Without the explicit
    max_length we'd accept multi-KB emails that later choke the DB or
    downstream send. 255 chars must come back 422."""
    # 255-char local part keeps the email shape valid for pydantic's EmailStr
    # while overshooting the cap.
    local = "a" * (254 - len("@example.com") + 1)
    oversized = f"{local}@example.com"
    assert len(oversized) == 255
    r = client.post(
        "/auth/signup",
        json={
            "email": oversized,
            "name": "Alice",
            "password": "correcthorsebatterystaple",
        },
    )
    assert r.status_code == 422


def test_forgot_password_rejects_oversized_email(client) -> None:
    """Same cap on the forgot-password side — otherwise an attacker can sail
    past the symmetric signup limit and we lose the validation guarantee."""
    local = "a" * (254 - len("@example.com") + 1)
    oversized = f"{local}@example.com"
    assert len(oversized) == 255
    r = client.post("/auth/forgot-password", json={"email": oversized})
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


def test_verify_replay_returns_opaque_message(client, email_buffer) -> None:
    """#653: a leaked or shared verify URL must not disclose the bound
    email on stale-replay. Pre-fix, the second-click branch rendered
    ``{user.email} is already verified — awaiting approval.`` so anyone
    holding the URL after the legit click could learn the email +
    registration status. Now the replay returns the same opaque
    400-page as an invalid token — no email, no enumeration.
    """
    _signup(client)
    verify_url = _extract_link(email_buffer, "verify")
    # First click succeeds.
    assert client.get(verify_url).status_code == 200
    # Second click: opaque error page, no email disclosed, status 400.
    second = client.get(verify_url)
    assert second.status_code == 400
    body = second.text
    assert "already verified" not in body.lower(), body
    assert "alice@example.com" not in body, body
    assert "Verification link has already been used or is invalid." in body


def test_verify_invalid_and_replay_return_identical_body(client, email_buffer) -> None:
    """#653 follow-on: invalid-token AND already-verified must return
    byte-identical bodies (modulo HTTP response headers) so a probe
    can't distinguish "this token was real once" from "this token was
    never real". Closes the enumeration side channel.
    """
    _signup(client)
    verify_url = _extract_link(email_buffer, "verify")
    # Burn the token by clicking it once.
    assert client.get(verify_url).status_code == 200

    replay = client.get(verify_url)
    invalid = client.get("/auth/verify/totally-made-up-token")
    assert replay.status_code == invalid.status_code == 400
    # Bodies are byte-identical — same page shell, same heading, same
    # message. Any divergence would re-open the side channel.
    assert replay.text == invalid.text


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
    body = login.json()
    # OAuth2 shape (#358): access_token / token_type / expires_in.
    assert "access_token" in body
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] > 0
    assert body["user"]["status"] == "active"
    # #369: the deprecated ``token`` alias re-exposed by #366 for the 1.3.x
    # line is removed in 1.4.0. The response is now strictly the OAuth2
    # shape — consumers must read ``access_token``.
    assert "token" not in body
    assert "You're in" in email_buffer.getvalue()


def test_welcome_email_links_to_get_able_login_page(client, email_buffer) -> None:
    """Regression: welcome email used to link to /auth/login (POST-only) so
    clicking the link in any mail client returned 405 Method Not Allowed.

    Updated for #166: the default ``login_path`` is now ``/`` (the
    starter's HTML page), so the welcome email links to
    ``http://testserver/``. The hard guarantee is just that we DON'T
    link to ``/auth/login`` (the POST-only API endpoint).
    """
    _signup_and_verify(client, email_buffer)
    client.get(_extract_link(email_buffer, "approve"))
    body = email_buffer.getvalue()
    welcome = body.split("You're in", 1)[1]
    # Welcome email body should reference the configurable login page —
    # /, /login, whatever — but NEVER the parbaked POST endpoint /auth/login.
    assert "/auth/login" not in welcome
    # Default fixture has app_url=http://testserver and login_path=/, so
    # the link is bare http://testserver/.
    assert "http://testserver/\n" in welcome or "http://testserver/ " in welcome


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


def test_approve_link_is_one_shot_after_first_click(client, email_buffer) -> None:
    """Pre-#629, re-clicking the same approve link returned 200 "Already
    approved". Post-#629 the approve+reject pair shares a one-shot nonce
    that is rotated on the first successful decision — so the SAME link
    clicked a second time returns 400. Post-#665 the second-click body
    is the same opaque "Decision link has already been used or is
    invalid." as every other error branch (user-not-found, peer-
    burned, wrong action, invalid token), so the response can't be
    used to enumerate user-existence or decision state.

    The "already approved" idempotency was only ever a confirmation
    affordance, not a security contract — the user's status is still
    correctly ``active`` and re-clicking has no behavioural side-effect
    either way.
    """
    _signup_and_verify(client, email_buffer)
    approve_url = _extract_link(email_buffer, "approve")
    assert client.get(approve_url).status_code == 200
    second = client.get(approve_url)
    assert second.status_code == 400
    assert "Decision link has already been used or is invalid." in second.text
    # The email must NOT appear on the opaque page — that would re-open
    # the enumeration channel (#665).
    assert "alice@example.com" not in second.text


def test_approve_reject_error_branches_return_byte_identical_body(
    client, email_buffer
) -> None:
    """#665 (same family as #653): collapse every error branch of
    ``/auth/approve`` and ``/auth/reject`` to the SAME response body so
    an attacker can't enumerate user-existence ("User not found") or
    decision state ("Already approved" vs "Already rejected"). The
    legit first-click success page is the ONLY response that reveals
    identity, and only because it's the admin's own browser viewing
    their own decision-success page.
    """
    # Branch A: invalid token (no row, no nonce — never even decoded).
    invalid_approve = client.get("/auth/approve/totally-made-up-token")
    invalid_reject = client.get("/auth/reject/totally-made-up-token")

    # Branches B + C: legit token, but the nonce was burned by the
    # first decision. The peer link AND a same-link replay both hit
    # the same opaque page.
    _signup_and_verify(client, email_buffer)
    approve_url = _extract_link(email_buffer, "approve")
    reject_url = _extract_link(email_buffer, "reject")
    # Burn the nonce by approving.
    assert client.get(approve_url).status_code == 200
    burned_peer_reject = client.get(reject_url)        # peer link
    burned_same_approve = client.get(approve_url)      # same-link replay

    bodies = [
        invalid_approve,
        invalid_reject,
        burned_peer_reject,
        burned_same_approve,
    ]
    for r in bodies:
        assert r.status_code == 400, r.text
    # Byte-identical across every error branch. Any divergence would
    # re-open the enumeration channel #665 closes.
    first = bodies[0].text
    for r in bodies[1:]:
        assert r.text == first, (
            f"approve/reject error body diverged — enumeration channel #665"
        )
    # Sanity: the user's email must NOT appear in ANY error body.
    for r in bodies:
        assert "alice@example.com" not in r.text


def test_approve_reject_error_body_matches_spec(client) -> None:
    """Pin the exact opaque copy. If the wording shifts under a refactor
    the test catches the regression before it ships."""
    r = client.get("/auth/approve/INVALID")
    assert r.status_code == 400
    assert "Decision link has already been used or is invalid." in r.text
    assert "Link invalid or expired" in r.text  # the page heading
    r = client.get("/auth/reject/INVALID")
    assert r.status_code == 400
    assert "Decision link has already been used or is invalid." in r.text


def test_approve_first_click_success_page_still_reveals_identity(
    client, email_buffer
) -> None:
    """The legit first-click success page MUST remain differentiated —
    it's the admin's own browser viewing their own success. Pin the
    contract so a future opacity-tightening pass doesn't also flatten
    the success page (which would break the admin UX without any
    security gain — the admin already knows whose signup they're
    clicking on).
    """
    _signup_and_verify(client, email_buffer)
    approve_url = _extract_link(email_buffer, "approve")
    r = client.get(approve_url)
    assert r.status_code == 200
    assert "Approved" in r.text
    assert "alice@example.com" in r.text


def test_reject_first_click_success_page_still_reveals_identity(
    client, email_buffer
) -> None:
    """Mirror of the approve-success contract."""
    _signup_and_verify(client, email_buffer)
    reject_url = _extract_link(email_buffer, "reject")
    r = client.get(reject_url)
    assert r.status_code == 200
    assert "Rejected" in r.text
    assert "alice@example.com" in r.text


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

    r = client.get("/auth/me", headers={"Authorization": f"Bearer {login['access_token']}"})
    assert r.status_code == 200
    assert r.json()["email"] == "alice@example.com"


def test_login_jwt_omits_email_and_name_yet_me_still_resolves_them(
    client, email_buffer
) -> None:
    """End-to-end pin for #198/#537: the login JWT carries ONLY the documented
    claim set (``sub``, ``iat``, ``exp``, ``iss``) — no ``email`` or ``name`` —
    yet ``GET /auth/me`` still returns the user's email and name, proving
    the user-lookup path works without the JWT smuggling PII."""
    import jwt as jwt_lib

    _signup_and_verify(client, email_buffer)
    client.get(_extract_link(email_buffer, "approve"))
    login = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "correcthorsebatterystaple"},
    ).json()
    token = login["access_token"]

    # Decode without verification — we just want to inspect what a third
    # party would see if they peeked at the bearer token.
    payload = jwt_lib.decode(token, options={"verify_signature": False})
    assert set(payload.keys()) == {"sub", "iat", "exp", "iss"}, (
        f"login JWT claim set drifted: {sorted(payload.keys())}"
    )
    assert "email" not in payload
    assert "name" not in payload

    # /auth/me still resolves the profile fields via DB lookup on ``sub``.
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).json()
    assert me["email"] == "alice@example.com"
    assert me["name"] == "Alice"


def test_me_rejects_missing_token(client) -> None:
    r = client.get("/auth/me")
    assert r.status_code == 401


def test_me_rejects_bad_token(client) -> None:
    r = client.get("/auth/me", headers={"Authorization": "Bearer not-a-jwt"})
    assert r.status_code == 401


def test_me_rejects_jwt_minted_for_another_deployment(client, config) -> None:
    """Cross-app token confusion (#537): a JWT minted by another deployment
    that happens to share ``jwt_secret`` must be refused with a clean 401
    (not a 500). This deployment runs as ``app_name="Test"``; mint a token
    that claims ``parbaked:Other`` and confirm it's rejected.
    """
    from uuid import uuid4

    from parbaked import ParbakedConfig
    from parbaked.auth.jwt import create_jwt

    other = ParbakedConfig(
        app_name="Other",
        admin_email="admin@example.com",
        jwt_secret=config.jwt_secret,
        approval_token_secret=config.approval_token_secret,
    )
    token = create_jwt(uuid4(), other)
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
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
    from parbaked.auth import service as auth_service

    calls: list[tuple[str, str]] = []
    real_verify = auth_service.verify_password

    def spy(password: str, hashed: str) -> bool:
        calls.append((password, hashed))
        return real_verify(password, hashed)

    monkeypatch.setattr(auth_service, "verify_password", spy)

    r = client.post(
        "/auth/login",
        json={"email": "ghost@example.com", "password": "anylongpassword"},
    )
    assert r.status_code == 401
    # verify_password must have been called once, against the lazy-init dummy
    # hash — NOT skipped because the user lookup returned None. The hash is
    # produced on demand by ``_dummy_password_hash()`` (#261) rather than at
    # module import, so CLI invocations don't pay the bcrypt cost.
    assert len(calls) == 1, f"expected exactly one verify_password call, got {calls}"
    password_arg, hash_arg = calls[0]
    assert password_arg == "anylongpassword"
    assert hash_arg == auth_service._dummy_password_hash()
