"""GDPR account self-service tests (#275).

Covers:

- ``DELETE /auth/me`` — soft-delete the current user (GDPR Article 17).
  Row is scrubbed (email, name, password_hash), status flips to rejected,
  revoked_at is set. Audit + on_delete hook fire. Old-password login
  fails, and the freed email can be re-used.

- ``POST /auth/me/email`` — request email change (GDPR Article 16).
  Verify link is sent to the NEW address. Clicking the link swaps the
  email + revokes existing sessions + sends a courtesy notice to the
  OLD inbox. Same token clicked twice is rejected (one-shot via the
  stored-state burn). Audit event captures both addresses.
"""

from __future__ import annotations

import logging
import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.models import User
from parbaked.auth.passwords import verify_password
from parbaked.email import ConsoleEmail

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class _Recorder:
    """Captures lifecycle hook firings."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, User]] = []

    def make(self, name: str):
        def hook(user: User) -> None:
            self.calls.append((name, user))

        return hook


@pytest.fixture
def setup(tmp_path: Path):
    """A live Parbaked instance against a per-test SQLite DB.

    Returns a tuple of ``(client, buf, pb, recorder)``:

    - ``client`` — FastAPI ``TestClient`` against the wired-up auth router.
    - ``buf`` — ``StringIO`` collecting ``ConsoleEmail`` output (verify
      links land here).
    - ``pb`` — the ``Parbaked`` instance (used to plant admin sessions
      for the signup-approve dance).
    - ``recorder`` — captures all lifecycle hook firings so tests can
      assert ``on_delete`` fired once with the scrubbed user.
    """
    recorder = _Recorder()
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
        on_signup=recorder.make("signup"),
        on_verify=recorder.make("verify"),
        on_approve=recorder.make("approve"),
        on_reject=recorder.make("reject"),
        on_delete=recorder.make("delete"),
    )
    return TestClient(app), buf, pb, recorder


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sign_up_and_get_token(
    client: TestClient, buf: StringIO, pb, email: str, password: str
) -> tuple[str, str]:
    """Run a fresh signup through verify + approve. Returns ``(user_id, jwt)``."""
    r = client.post(
        "/auth/signup",
        json={"email": email, "name": "U", "password": password},
    )
    assert r.status_code == 201, r.text
    user_id = r.json()["user_id"]

    # Click the verify link from the console-email log.
    verify_match = re.search(
        r"http://[^/]+/(auth/verify/[A-Za-z0-9._-]+)", buf.getvalue()
    )
    assert verify_match is not None, "Verify link not found in email log"
    client.get("/" + verify_match.group(1))

    # Drop the admin cookie directly (email-mode admin auth).
    from tests._admin_helpers import admin_force_session, admin_post

    admin_force_session(client, pb.config)
    admin_post(client, f"/auth/admin/{user_id}/approve")

    # Log in to get a JWT.
    r = client.post(
        "/auth/login", json={"email": email, "password": password}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # #366: ``token`` alias parity — same value as ``access_token``.
    assert body["token"] == body["access_token"]
    token = body["access_token"]
    return user_id, token


def _audit_events(caplog) -> list[dict]:
    return [
        {**rec.__dict__, "message": rec.getMessage()}
        for rec in caplog.records
        if rec.name == "parbaked.audit"
    ]


def _verify_email_change_url(buf: StringIO) -> str:
    """Extract the email-change verify URL from the console-email log."""
    matches = re.findall(
        r"http://[^/]+/(auth/me/email/verify/[A-Za-z0-9._-]+)", buf.getvalue()
    )
    assert matches, "No email-change verify link found in email log"
    return "/" + matches[-1]


# ---------------------------------------------------------------------------
# DELETE /auth/me
# ---------------------------------------------------------------------------


def test_delete_me_requires_auth(setup) -> None:
    client, _, _, _ = setup
    r = client.delete("/auth/me")
    # The HTTPBearer dependency returns 401 + ``WWW-Authenticate`` on
    # missing credentials; deps.make_current_user surfaces 401 too.
    assert r.status_code in (401, 403), r.text


def test_delete_me_scrubs_row_and_returns_204(setup) -> None:
    client, buf, pb, _ = setup
    user_id, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )

    r = client.delete(
        "/auth/me", headers={"Authorization": f"Bearer {jwt}"}
    )
    assert r.status_code == 204, r.text
    assert r.content == b""  # No body on 204

    # Inspect the row directly.
    from uuid import UUID

    with Session(pb.engine) as session:
        scrubbed = session.get(User, UUID(user_id))
        assert scrubbed is not None  # soft-delete keeps the row
        assert scrubbed.status.value == "rejected"
        assert scrubbed.revoked_at is not None
        assert scrubbed.email == f"deleted-{user_id}@parbaked.invalid"
        assert scrubbed.name == ""
        # Poisoned hash can't verify against any password — bcrypt
        # rejects non-2b-formatted hashes via ValueError, which the
        # passwords module converts to False.
        assert scrubbed.password_hash == "!deleted!"
        assert verify_password("originalpassword", scrubbed.password_hash) is False
        assert verify_password("", scrubbed.password_hash) is False


def test_delete_me_revokes_outstanding_jwts(setup) -> None:
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )

    # JWT works before delete.
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {jwt}"})
    assert r.status_code == 200

    client.delete("/auth/me", headers={"Authorization": f"Bearer {jwt}"})

    # Same JWT now fails — revoked_at >= token's iat → 401.
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {jwt}"})
    assert r.status_code == 401


def test_delete_me_blocks_old_password_login(setup) -> None:
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )
    client.delete("/auth/me", headers={"Authorization": f"Bearer {jwt}"})

    # Login with the old email + password fails — the scrubbed email
    # means lookup returns None ("Invalid credentials" 401).
    r = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "originalpassword"},
    )
    assert r.status_code == 401


def test_delete_me_frees_email_for_resignup(setup) -> None:
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )
    client.delete("/auth/me", headers={"Authorization": f"Bearer {jwt}"})

    # A NEW user can now sign up with the same email — the deleted user's
    # row was rewritten to a UUID-keyed sentinel domain, so the UNIQUE
    # constraint on users.email no longer blocks.
    r = client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "New Alice",
            "password": "differentpassword",
        },
    )
    assert r.status_code == 201, r.text
    # And it really IS a fresh row, not the scrubbed one.
    body = r.json()
    new_user_id = body["user_id"]
    with Session(pb.engine) as session:
        from uuid import UUID

        fresh = session.get(User, UUID(new_user_id))
        assert fresh is not None
        assert fresh.email == "alice@example.com"
        assert fresh.name == "New Alice"


def test_delete_me_emits_audit_event(setup, caplog) -> None:
    client, buf, pb, _ = setup
    user_id, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )

    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        client.delete(
            "/auth/me", headers={"Authorization": f"Bearer {jwt}"}
        )

    events = _audit_events(caplog)
    deletion = next(e for e in events if e["event"] == "user.deleted")
    assert deletion["user_id"] == user_id
    assert deletion.get("ip") == "testclient"


def test_delete_me_fires_on_delete_hook(setup) -> None:
    client, buf, pb, recorder = setup
    user_id, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )

    # Reset the recorder so the hook assertion ignores the signup/verify/approve
    # noise from setup.
    recorder.calls.clear()

    client.delete("/auth/me", headers={"Authorization": f"Bearer {jwt}"})

    delete_calls = [(name, user) for name, user in recorder.calls if name == "delete"]
    assert len(delete_calls) == 1
    _, scrubbed_user = delete_calls[0]
    # The hook receives the scrubbed row (email + name + password_hash
    # all already mutated). UUID is preserved so consumer code can
    # cascade-delete its own tables.
    assert str(scrubbed_user.id) == user_id
    assert scrubbed_user.email == f"deleted-{user_id}@parbaked.invalid"
    assert scrubbed_user.name == ""
    assert scrubbed_user.password_hash == "!deleted!"


# ---------------------------------------------------------------------------
# POST /auth/me/email + GET /auth/me/email/verify/{token}
# ---------------------------------------------------------------------------


def test_change_email_requires_auth(setup) -> None:
    client, _, _, _ = setup
    r = client.post(
        "/auth/me/email", json={"new_email": "new@example.com"}
    )
    assert r.status_code in (401, 403)


def test_change_email_sends_verify_to_new_address(setup) -> None:
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )

    buf.truncate(0)
    buf.seek(0)
    r = client.post(
        "/auth/me/email",
        json={"new_email": "alice.new@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "verify_sent"
    assert body["new_email"] == "alice.new@example.com"

    # Email landed in the buffer addressed to the NEW address.
    log = buf.getvalue()
    assert "auth/me/email/verify/" in log
    # ConsoleEmail prints "To:" headers (padded to column width).
    assert "alice.new@example.com" in log
    # Match the recipient line explicitly so we don't get a false positive
    # from the body's "<strong>alice.new@example.com</strong>".
    assert re.search(r"To:\s+alice\.new@example\.com", log)
    # And NOT to the old address — the spec is clear: GDPR-correct flow
    # requires reading the destination inbox before we move the account.
    # (The OLD-address courtesy notice fires only AFTER the swap completes.)
    assert not re.search(r"To:\s+alice@example\.com", log)


def test_change_email_full_happy_path(setup) -> None:
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )

    buf.truncate(0)
    buf.seek(0)
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.new@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    verify_url = _verify_email_change_url(buf)

    # Click the link.
    r = client.get(verify_url)
    assert r.status_code == 200
    assert "Email updated" in r.text
    assert "alice.new@example.com" in r.text

    # Old-email login no longer works.
    r = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "originalpassword"},
    )
    assert r.status_code == 401

    # New-email login works.
    r = client.post(
        "/auth/login",
        json={
            "email": "alice.new@example.com",
            "password": "originalpassword",
        },
    )
    assert r.status_code == 200


def test_change_email_revokes_existing_sessions(setup) -> None:
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )

    # Pre-change: the JWT works.
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {jwt}"})
    assert r.status_code == 200

    buf.truncate(0)
    buf.seek(0)
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.new@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    verify_url = _verify_email_change_url(buf)
    client.get(verify_url)

    # Existing JWT is revoked.
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {jwt}"})
    assert r.status_code == 401


def test_change_email_replay_rejected(setup) -> None:
    """Clicking the same verify link twice fails — the email mutation IS
    the burn (the service sees ``user.email == new_email`` on the second
    click and bails out 400)."""
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )

    buf.truncate(0)
    buf.seek(0)
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.new@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    verify_url = _verify_email_change_url(buf)

    r1 = client.get(verify_url)
    assert r1.status_code == 200

    r2 = client.get(verify_url)
    # 400 — "Already done" page.
    assert r2.status_code == 400
    assert "Already done" in r2.text


def test_change_email_password_reset_invalidates_outstanding_link(setup) -> None:
    """Resetting the password between request + verify must kill the link.

    Same defence the password-reset flow uses: the token's ``fp`` claim
    pins to ``_hash_fingerprint(password_hash)`` at mint time, so rotating
    the hash via the forgot-password flow makes every outstanding
    email-change link unusable.
    """
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )

    buf.truncate(0)
    buf.seek(0)
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.new@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    verify_url = _verify_email_change_url(buf)

    # Rotate the password via forgot-password.
    buf.truncate(0)
    buf.seek(0)
    client.post(
        "/auth/forgot-password", json={"email": "alice@example.com"}
    )
    reset_match = re.search(
        r"http://[^/]+/(auth/reset/[A-Za-z0-9._-]+)", buf.getvalue()
    )
    assert reset_match is not None
    reset_url = "/" + reset_match.group(1)
    r = client.post(
        reset_url,
        data={"password": "rotatedpassword", "confirm": "rotatedpassword"},
    )
    assert r.status_code == 200

    # Now the outstanding email-change link is invalid (fingerprint mismatch).
    r = client.get(verify_url)
    assert r.status_code == 400
    assert "Link invalid or expired" in r.text


def test_change_email_conflict_returns_409(setup) -> None:
    client, buf, pb, _ = setup
    _, alice_jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )
    # Stand up a second active user.
    _sign_up_and_get_token(
        client, buf, pb, "bob@example.com", "originalpassword"
    )

    r = client.post(
        "/auth/me/email",
        json={"new_email": "bob@example.com"},
        headers={"Authorization": f"Bearer {alice_jwt}"},
    )
    assert r.status_code == 409, r.text


def test_change_email_same_address_returns_400(setup) -> None:
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )
    r = client.post(
        "/auth/me/email",
        json={"new_email": "alice@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    assert r.status_code == 400


def test_change_email_audit_event_records_old_and_new(setup, caplog) -> None:
    client, buf, pb, _ = setup
    user_id, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )

    buf.truncate(0)
    buf.seek(0)
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        client.post(
            "/auth/me/email",
            json={"new_email": "alice.new@example.com"},
            headers={"Authorization": f"Bearer {jwt}"},
        )
        verify_url = _verify_email_change_url(buf)
        client.get(verify_url)

    events = _audit_events(caplog)
    by_name = {e["event"]: e for e in events}
    assert "user.email_change.request" in by_name
    assert by_name["user.email_change.request"]["user_id"] == user_id

    assert "user.email_changed" in by_name
    changed = by_name["user.email_changed"]
    assert changed["user_id"] == user_id
    assert changed.get("old_email") == "alice@example.com"
    assert changed.get("new_email") == "alice.new@example.com"


@pytest.fixture
def setup_no_email_mode(tmp_path: Path):
    """A Parbaked instance with no email transport configured (#74).

    Neither ``resend_key`` nor ``admin_email`` is set, so
    ``config.email_enabled`` is False. Used to assert that
    ``POST /auth/me/email`` refuses the request instead of pretending
    the verify email was sent (#305).
    """
    buf = StringIO()
    config = ParbakedConfig(
        # NOTE: deliberately NO admin_email and NO resend_key —
        # this is the dashboard-only branch the bug lives on.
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
        admin_password="testadmin",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    assert pb.config.email_enabled is False, "fixture precondition: no-email mode"
    return TestClient(app), buf, pb


def _sign_up_and_get_token_no_email_mode(
    client: TestClient, pb, email: str, password: str
) -> str:
    """Stand up a logged-in user in no-email mode.

    Signup auto-verifies (no email round-trip to do) and lands the
    user in ``pending``. The admin then logs in via password (only
    available in no-email mode, #130) and approves. Returns the JWT.
    """
    r = client.post(
        "/auth/signup",
        json={"email": email, "name": "U", "password": password},
    )
    assert r.status_code == 201, r.text
    user_id = r.json()["user_id"]

    from tests._admin_helpers import admin_login, admin_post

    r = admin_login(client, password="testadmin")
    assert r.status_code in (302, 303), r.text
    admin_post(client, f"/auth/admin/{user_id}/approve")

    r = client.post(
        "/auth/login", json={"email": email, "password": password}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # #366: ``token`` alias parity — same value as ``access_token``.
    assert body["token"] == body["access_token"]
    return body["access_token"]


def test_change_email_refused_in_no_email_mode(setup_no_email_mode) -> None:
    """#305: POST /auth/me/email used to return ``status: verify_sent``
    in dashboard-only mode even though no email transport exists to
    send the verify-the-new-inbox link. There's no honest fallback
    here (unlike forgot-password, where the admin can hand over a
    reset URL out-of-band — the email-change flow requires the user
    to prove they can read the destination inbox, and no out-of-band
    channel substitutes for that). Refuse with 409 + a clear pointer
    to the admin path."""
    client, buf, pb = setup_no_email_mode
    jwt = _sign_up_and_get_token_no_email_mode(
        client, pb, "alice@example.com", "originalpassword"
    )

    buf.truncate(0)
    buf.seek(0)
    r = client.post(
        "/auth/me/email",
        json={"new_email": "alice.new@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    assert r.status_code == 409, r.text
    body = r.json()
    # Friendly error mentioning email mode + the admin path.
    detail = body.get("detail", "")
    assert "email mode" in detail.lower(), detail
    assert "parbaked users" in detail, detail
    # And critically: NO success-shape fields leak through.
    assert "status" not in body
    assert "new_email" not in body

    # No verify link landed in the email buffer — we never minted one.
    assert "/auth/me/email/verify/" not in buf.getvalue(), buf.getvalue()


def test_change_email_no_email_mode_audit_records_refusal(
    setup_no_email_mode, caplog
) -> None:
    """The refusal still emits a ``user.email_change.request`` audit
    event with ``reason: no_email_configured`` so the operator can see
    what happened (parallel to the forgot-password audit shape)."""
    client, _, pb = setup_no_email_mode
    jwt = _sign_up_and_get_token_no_email_mode(
        client, pb, "alice@example.com", "originalpassword"
    )

    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        client.post(
            "/auth/me/email",
            json={"new_email": "alice.new@example.com"},
            headers={"Authorization": f"Bearer {jwt}"},
        )

    events = _audit_events(caplog)
    refusal = next(
        e for e in events if e["event"] == "user.email_change.request"
    )
    assert refusal.get("success") is False
    # ``extra`` keys land at the top level on the LogRecord (see
    # parbaked.logging.log_event flattening ``extra`` into payload).
    assert refusal.get("reason") == "no_email_configured"


def test_change_email_sends_courtesy_notice_to_old_address(setup) -> None:
    """After the swap completes the OLD inbox gets a "your email was
    changed" notice so the previous-address owner notices an
    unauthorised change."""
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(
        client, buf, pb, "alice@example.com", "originalpassword"
    )
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.new@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    verify_url = _verify_email_change_url(buf)

    buf.truncate(0)
    buf.seek(0)
    client.get(verify_url)

    log = buf.getvalue()
    # Notice goes to the OLD address.
    assert re.search(r"To:\s+alice@example\.com", log)
    assert "changed" in log.lower()
