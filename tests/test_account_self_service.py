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
import uuid
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, text

from parbaked import ParbakedConfig, runtime, session_scope
from parbaked.app import Parbaked
from parbaked.auth import service as auth_service
from parbaked.auth.models import User
from parbaked.auth.passwords import verify_password
from parbaked.auth.service import revoke_user_sessions
from parbaked.auth.tokens import create_password_reset_token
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
    verify_match = re.search(r"http://[^/]+/(auth/verify/[A-Za-z0-9._-]+)", buf.getvalue())
    assert verify_match is not None, "Verify link not found in email log"
    client.get("/" + verify_match.group(1))

    # Drop the admin cookie directly (email-mode admin auth).
    from tests._admin_helpers import admin_force_session, admin_post

    admin_force_session(client, pb.config)
    admin_post(client, f"/auth/admin/{user_id}/approve")

    # Log in to get a JWT.
    r = client.post("/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    body = r.json()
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
    matches = re.findall(r"http://[^/]+/(auth/me/email/verify/[A-Za-z0-9._-]+)", buf.getvalue())
    assert matches, "No email-change verify link found in email log"
    return "/" + matches[-1]


def _password_reset_url(buf: StringIO) -> str:
    matches = re.findall(r"http://[^/]+(/auth/reset/[A-Za-z0-9._-]+)", buf.getvalue())
    assert matches
    return matches[-1]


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
    user_id, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

    r = client.delete("/auth/me", headers={"Authorization": f"Bearer {jwt}"})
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
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

    # JWT works before delete.
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {jwt}"})
    assert r.status_code == 200

    client.delete("/auth/me", headers={"Authorization": f"Bearer {jwt}"})

    # Same JWT now fails — revoked_at >= token's iat → 401.
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {jwt}"})
    assert r.status_code == 401


def test_delete_me_blocks_old_password_login(setup) -> None:
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")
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
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")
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
    user_id, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        client.delete("/auth/me", headers={"Authorization": f"Bearer {jwt}"})

    events = _audit_events(caplog)
    deletion = next(e for e in events if e["event"] == "user.deleted")
    assert deletion["user_id"] == user_id
    assert deletion.get("ip") == "testclient"


def test_delete_me_fires_on_delete_hook(setup) -> None:
    client, buf, pb, recorder = setup
    user_id, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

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


def test_delete_me_hook_can_compute_account_age(setup, monkeypatch) -> None:
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")
    ages = []

    def on_delete(user: User) -> None:
        ages.append(user.revoked_at - user.created_at)

    monkeypatch.setattr(pb.hooks, "on_delete", on_delete)
    response = client.delete("/auth/me", headers={"Authorization": f"Bearer {jwt}"})

    assert response.status_code == 204
    (age,) = ages
    assert age.total_seconds() >= 0


@pytest.mark.parametrize("child_first", [False, True], ids=["fk-violation", "child-first"])
def test_delete_me_respects_consumer_foreign_keys(setup, monkeypatch, caplog, child_first) -> None:
    client, buf, pb, _ = setup
    user_id, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")
    user_uuid = uuid.UUID(user_id)
    monkeypatch.setattr(runtime, "_active", pb)

    with Session(pb.engine) as session:
        original = session.get(User, user_uuid).model_dump()
        session.exec(
            text(
                "CREATE TABLE consumer_parent (id INTEGER PRIMARY KEY, "
                "user_id TEXT NOT NULL REFERENCES users(id))"
            )
        )
        session.exec(
            text(
                "CREATE TABLE consumer_child (id INTEGER PRIMARY KEY, "
                "parent_id INTEGER NOT NULL REFERENCES consumer_parent(id))"
            )
        )
        session.exec(
            text("INSERT INTO consumer_parent (id, user_id) VALUES (1, :user_id)"),
            params={"user_id": user_uuid.hex},
        )
        session.exec(text("INSERT INTO consumer_child (id, parent_id) VALUES (1, 1)"))
        session.commit()

    def on_delete(user: User) -> None:
        with session_scope() as session:
            assert session.exec(text("PRAGMA foreign_keys")).scalar_one() == 1
            assert session.get(User, user.id).email == original["email"]
            if child_first:
                session.exec(text("DELETE FROM consumer_child WHERE parent_id = 1"))
            session.exec(
                text("DELETE FROM consumer_parent WHERE user_id = :user_id"),
                params={"user_id": user.id.hex},
            )

    monkeypatch.setattr(pb.hooks, "on_delete", on_delete)
    client = TestClient(client.app, raise_server_exceptions=False)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        response = client.delete("/auth/me", headers={"Authorization": f"Bearer {jwt}"})

    with Session(pb.engine) as session:
        stored = session.get(User, user_uuid)
        parent_count = session.exec(text("SELECT count(*) FROM consumer_parent")).scalar_one()
        child_count = session.exec(text("SELECT count(*) FROM consumer_child")).scalar_one()
    deleted_events = [e for e in _audit_events(caplog) if e["event"] == "user.deleted"]

    if child_first:
        assert response.status_code == 204
        assert stored.email == f"deleted-{user_id}@parbaked.invalid"
        assert (parent_count, child_count) == (0, 0)
        assert [e["user_id"] for e in deleted_events] == [user_id]
    else:
        assert response.status_code == 500
        assert response.json() == {"detail": "Account deletion failed."}
        responses = client.get("/openapi.json").json()["paths"]["/auth/me"]["delete"]["responses"]
        assert responses["500"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ErrorResponse",
        }
        assert stored.model_dump() == original
        assert (parent_count, child_count) == (1, 1)
        assert not deleted_events
        failure = next(r for r in caplog.records if r.name == "parbaked.hooks" and r.exc_info)
        assert isinstance(failure.exc_info[1], IntegrityError)
        assert "FOREIGN KEY constraint failed" in str(failure.exc_info[1])


# ---------------------------------------------------------------------------
# POST /auth/me/email + GET /auth/me/email/verify/{token}
# ---------------------------------------------------------------------------


def test_change_email_requires_auth(setup) -> None:
    client, _, _, _ = setup
    r = client.post("/auth/me/email", json={"new_email": "new@example.com"})
    assert r.status_code in (401, 403)


def test_change_email_sends_verify_to_new_address(setup) -> None:
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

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
    # #573: honest delivery status. ConsoleEmail accepts the send, so True.
    assert body["email_delivered"] is True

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
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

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


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_verified_email_change_revokes_outstanding_password_reset(setup) -> None:
    client, buf, pb, _ = setup
    old_email = "alice@example.com"
    new_email = "alice.new@example.com"
    password = "originalpassword"
    user_id, _ = _sign_up_and_get_token(client, buf, pb, old_email, password)
    with Session(pb.engine) as session:
        user = session.get(User, uuid.UUID(user_id))
        assert user is not None
        legacy_token = create_password_reset_token(user.id, user.password_hash, pb.config)
    legacy_reset_url = f"/auth/reset/{legacy_token}"
    assert client.get(legacy_reset_url).status_code == 200

    def request_reset(email: str) -> str:
        response = client.post("/auth/forgot-password", json={"email": email})
        assert response.status_code == 202
        return _password_reset_url(buf)

    old_reset_url = request_reset(old_email)
    assert client.get(old_reset_url).status_code == 200
    login = client.post("/auth/login", json={"email": old_email, "password": password})
    assert login.status_code == 200
    change = client.post(
        "/auth/me/email",
        json={"new_email": new_email},
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
    )
    assert change.status_code == 202
    assert client.get(_verify_email_change_url(buf)).status_code == 200

    form = client.get(old_reset_url)
    assert form.status_code == 400
    assert new_email not in form.text
    reset = client.post(
        old_reset_url,
        data={"password": "replacementpassword", "confirm": "replacementpassword"},
    )
    assert reset.status_code == 400
    assert client.get(legacy_reset_url).status_code == 400
    assert (
        client.post(
            legacy_reset_url,
            data={"password": "replacementpassword", "confirm": "replacementpassword"},
        ).status_code
        == 400
    )
    assert (
        client.post("/auth/login", json={"email": new_email, "password": password}).status_code
        == 200
    )

    new_reset_url = request_reset(new_email)
    assert new_reset_url != old_reset_url
    assert client.get(new_reset_url).status_code == 200

    login = client.post("/auth/login", json={"email": new_email, "password": password})
    assert login.status_code == 200
    change = client.post(
        "/auth/me/email",
        json={"new_email": old_email},
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
    )
    assert change.status_code == 202
    assert client.get(_verify_email_change_url(buf)).status_code == 200
    assert client.get(old_reset_url).status_code == 400
    assert client.get(legacy_reset_url).status_code == 400
    assert (
        client.post(
            old_reset_url,
            data={"password": "replacementpassword", "confirm": "replacementpassword"},
        ).status_code
        == 400
    )


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_password_reset_rechecks_email_change_before_write(setup, monkeypatch) -> None:
    client, buf, pb, _ = setup
    old_email, new_email = "alice@example.com", "alice.new@example.com"
    password = "originalpassword"
    user_id, jwt = _sign_up_and_get_token(client, buf, pb, old_email, password)
    assert client.post("/auth/forgot-password", json={"email": old_email}).status_code == 202
    reset_url = _password_reset_url(buf)
    assert client.get(reset_url).status_code == 200
    assert (
        client.post(
            "/auth/me/email",
            json={"new_email": new_email},
            headers={"Authorization": f"Bearer {jwt}"},
        ).status_code
        == 202
    )
    verify_url = _verify_email_change_url(buf)
    hash_password = auth_service.hash_password

    def verify_email_change_then_hash(replacement: str) -> str:
        assert client.get(verify_url).status_code == 200
        return hash_password(replacement)

    monkeypatch.setattr(auth_service, "hash_password", verify_email_change_then_hash)
    assert (
        client.post(
            reset_url,
            data={"password": "replacementpassword", "confirm": "replacementpassword"},
        ).status_code
        == 400
    )
    with Session(pb.engine) as session:
        user = session.get(User, uuid.UUID(user_id))
        assert user is not None
        assert user.email == new_email
        assert verify_password(password, user.password_hash)


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.parametrize("legacy", [False, True], ids=["email-bound", "legacy"])
def test_session_revocation_does_not_invalidate_password_reset(setup, legacy: bool) -> None:
    client, buf, pb, _ = setup
    email = "alice@example.com"
    user_id, jwt = _sign_up_and_get_token(client, buf, pb, email, "originalpassword")
    assert client.post("/auth/forgot-password", json={"email": email}).status_code == 202
    reset_url = _password_reset_url(buf)

    with Session(pb.engine) as session:
        user = session.get(User, uuid.UUID(user_id))
        assert user is not None
        if legacy:
            reset_url = (
                f"/auth/reset/{create_password_reset_token(user.id, user.password_hash, pb.config)}"
            )
        revoke_user_sessions(user)
        session.commit()

    assert client.get("/auth/me", headers={"Authorization": f"Bearer {jwt}"}).status_code == 401
    assert client.get(reset_url).status_code == 200
    assert (
        client.post(
            reset_url,
            data={"password": "replacementpassword", "confirm": "replacementpassword"},
        ).status_code
        == 200
    )


def test_change_email_revokes_existing_sessions(setup) -> None:
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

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
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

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


def test_change_email_t1_then_t2_burns_t1_when_t1_clicked_first(setup) -> None:
    """#542: a second email-change request burns the first token even when
    nothing has been clicked yet.

    Pre-fix the only replay defence was "current email already matches
    the token's destination". Issuing T1 (typo destination) then T2
    (corrected destination) left T1 fully valid until something else
    rotated the password hash. A user clicking T1 (the typo) after
    issuing T2 would still see the change land — defeating the obvious
    correction flow.

    Post-fix: T2's mint rotates the per-user nonce, so T1's mint-time
    nonce snapshot no longer matches. Clicking T1 returns 400
    "superseded" — the click never reaches the email-mutation path.
    """
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

    # T1 — typo destination.
    buf.truncate(0)
    buf.seek(0)
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.typo@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    t1_url = _verify_email_change_url(buf)

    # T2 — corrected destination. Note: the original change-email flow
    # leaves the row's email untouched until verify, so request_email_change
    # is fine being called twice in a row.
    buf.truncate(0)
    buf.seek(0)
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.correct@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    t2_url = _verify_email_change_url(buf)

    # Sanity check: T1 and T2 are different URLs (different token payloads).
    assert t1_url != t2_url

    # Click T1 — must be rejected as superseded. The 400 + the explicit
    # copy line is the contract the issue + commit message pinned.
    r = client.get(t1_url)
    assert r.status_code == 400, r.text
    assert "superseded" in r.text.lower(), r.text

    # Account email still equals the original — T1 did NOT revert.
    with Session(pb.engine) as session:
        user = session.exec(
            __import__("sqlmodel").select(User).where(User.email == "alice@example.com")
        ).first()
        assert user is not None
        assert user.email == "alice@example.com"


def test_change_email_t1_then_t2_burns_t1_after_t2_completes(setup) -> None:
    """#542 scenario from the issue body verbatim: request T1 → request
    T2 → click T2 (account moves to T2's destination) → click T1.

    Pre-fix, T1 clicked here silently moved the account onto T1's
    destination (the typo address), reverting T2's successful change.
    The "current email == token's new_email" guard didn't catch it
    because T1's new_email ≠ T2's new_email, and after T2 lands the
    row's email equals T2's new_email — not T1's.

    Post-fix: T2's mint already burned T1's nonce, and T2's verify
    leaves ``user.email_change_nonce`` set to T2's nonce. Clicking T1
    fails the nonce match → 400 superseded, no email mutation.
    """
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

    # T1 — typo destination.
    buf.truncate(0)
    buf.seek(0)
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.typo@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    t1_url = _verify_email_change_url(buf)

    # T2 — corrected destination.
    buf.truncate(0)
    buf.seek(0)
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.correct@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    t2_url = _verify_email_change_url(buf)

    # Click T2 — the corrected change lands.
    r = client.get(t2_url)
    assert r.status_code == 200, r.text
    assert "alice.correct@example.com" in r.text

    # Now click T1 — the issue body's "revert" scenario. Must fail
    # 400 superseded; the account stays on T2's destination.
    r = client.get(t1_url)
    assert r.status_code == 400, r.text
    assert "superseded" in r.text.lower(), r.text

    # Account email is still T2's destination — T1 did NOT revert it.
    from sqlmodel import select as _select

    with Session(pb.engine) as session:
        user = session.exec(_select(User).where(User.email == "alice.correct@example.com")).first()
        assert user is not None, "T2's change should have landed and stuck"
        # And no row exists for the typo address — T1 was burned, not
        # just rejected at the swap point.
        typo_row = session.exec(_select(User).where(User.email == "alice.typo@example.com")).first()
        assert typo_row is None


def test_change_email_password_reset_invalidates_outstanding_link(setup) -> None:
    """Resetting the password between request + verify must kill the link.

    Same defence the password-reset flow uses: the token's ``fp`` claim
    pins to ``_hash_fingerprint(password_hash)`` at mint time, so rotating
    the hash via the forgot-password flow makes every outstanding
    email-change link unusable.
    """
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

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
    client.post("/auth/forgot-password", json={"email": "alice@example.com"})
    reset_match = re.search(r"http://[^/]+/(auth/reset/[A-Za-z0-9._-]+)", buf.getvalue())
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


def test_change_email_conflict_returns_opaque_202(setup) -> None:
    """#654: the duplicate-email branch returns the same 202 +
    ``verify_sent`` shape as a fresh request so an authenticated user
    can't probe whether an arbitrary address is registered. The
    unique-email DB constraint + the ``conflict_race`` branch inside
    ``complete_email_change`` remain the actual gate — a verify click
    against a taken address can never swap the row.

    Also asserts that NO verify-email is dispatched to the conflict
    target (we don't want to spam the other user about a stranger's
    change request).
    """
    client, buf, pb, _ = setup
    _, alice_jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")
    # Stand up a second active user.
    _sign_up_and_get_token(client, buf, pb, "bob@example.com", "originalpassword")

    # Snapshot the email buffer so we can assert no verify-email was
    # dispatched to bob@ on the conflict path.
    buf.truncate(0)
    buf.seek(0)

    r = client.post(
        "/auth/me/email",
        json={"new_email": "bob@example.com"},
        headers={"Authorization": f"Bearer {alice_jwt}"},
    )
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "verify_sent"
    assert body["new_email"] == "bob@example.com"

    # No verify-email mints to bob@: the conflict path is silent.
    assert "auth/me/email/verify/" not in buf.getvalue(), buf.getvalue()


def test_change_email_same_address_returns_400(setup) -> None:
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")
    r = client.post(
        "/auth/me/email",
        json={"new_email": "alice@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    assert r.status_code == 400


def test_change_email_reports_delivered_false_on_send_failure(setup) -> None:
    """#573: when the underlying transport raises, the authenticated
    ``POST /auth/me/email`` endpoint returns ``email_delivered: false``
    so the user (and their support agent) can see the failure honestly.
    The user is already logged in, so there's no enumeration channel to
    protect — the prior "lie about success" behaviour just made the
    flow look broken when it merely failed.

    Implementation: monkey-patch ``safe_send`` to return False (the
    return value the production code uses to signal transport failure)
    so we exercise the exact downstream branch in the route handler
    without rebuilding the transport on a live app.
    """
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

    import parbaked.auth.service as auth_service

    real = auth_service.safe_send

    def fake_safe_send(_email, _message) -> bool:
        return False

    auth_service.safe_send = fake_safe_send
    try:
        r = client.post(
            "/auth/me/email",
            json={"new_email": "alice.new@example.com"},
            headers={"Authorization": f"Bearer {jwt}"},
        )
    finally:
        auth_service.safe_send = real

    assert r.status_code == 202, r.text
    body = r.json()
    # Honest: the transport refused, so email_delivered reflects it.
    assert body["email_delivered"] is False
    # The status string is still verify_sent — same shape, just the
    # delivery boolean carries the truth.
    assert body["status"] == "verify_sent"
    assert body["new_email"] == "alice.new@example.com"


def test_change_email_audit_event_records_old_and_new(setup, caplog) -> None:
    client, buf, pb, _ = setup
    user_id, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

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


def _sign_up_and_get_token_no_email_mode(client: TestClient, pb, email: str, password: str) -> str:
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

    r = client.post("/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    body = r.json()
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
    jwt = _sign_up_and_get_token_no_email_mode(client, pb, "alice@example.com", "originalpassword")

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


def test_change_email_no_email_mode_audit_records_refusal(setup_no_email_mode, caplog) -> None:
    """The refusal still emits a ``user.email_change.request`` audit
    event with ``reason: no_email_configured`` so the operator can see
    what happened (parallel to the forgot-password audit shape)."""
    client, _, pb = setup_no_email_mode
    jwt = _sign_up_and_get_token_no_email_mode(client, pb, "alice@example.com", "originalpassword")

    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        client.post(
            "/auth/me/email",
            json={"new_email": "alice.new@example.com"},
            headers={"Authorization": f"Bearer {jwt}"},
        )

    events = _audit_events(caplog)
    refusal = next(e for e in events if e["event"] == "user.email_change.request")
    assert refusal.get("success") is False
    # ``extra`` keys land at the top level on the LogRecord (see
    # parbaked.logging.log_event flattening ``extra`` into payload).
    assert refusal.get("reason") == "no_email_configured"


def _mint_forged_email_change_token(
    pb,
    user_id: str,
    new_email: object,
) -> str:
    """Mint an email-change token bypassing the request-model validator (#651).

    Mirrors the real ``create_email_change_token`` mint path — same secret,
    algorithm, audience, fingerprint, and live nonce — but writes
    ``new_email`` straight through so we can plant a malformed claim that
    the verify side must hard-reject.
    """
    import hashlib
    import hmac as _hmac
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    import jwt as _jwt

    with Session(pb.engine) as session:
        user = session.get(User, UUID(user_id))
        assert user is not None
        password_hash = user.password_hash
        live_nonce = user.email_change_nonce

    config = pb.config
    # #819: fp is now HMAC(secret, password_hash[:16]) rather than the
    # raw substring — mirror production exactly so the forged token
    # passes the fp check, leaving the new_email-shape check (#651) as
    # the only thing under test.
    fp = _hmac.new(
        config.effective_approval_secret().encode("utf-8"),
        password_hash[:16].encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    payload = {
        "sub": str(user_id),
        "aud": "parbaked-email-change",
        "new_email": new_email,
        "fp": fp,
        "nonce": live_nonce,
        "iss": f"parbaked:{config.app_name}",
        "iat": datetime.now(UTC),
        "exp": datetime.now(UTC) + timedelta(hours=1),
    }
    return _jwt.encode(payload, config.effective_approval_secret(), algorithm="HS256")


def test_change_email_forged_token_with_malformed_new_email_rejected(setup) -> None:
    """#651: a forged token whose ``new_email`` claim doesn't parse as
    an email must be hard-rejected — the user row stays on the original
    address.

    The mint side (``ChangeEmailRequest``) type-checks the address via
    ``pydantic.EmailStr`` at the HTTP boundary, so the only way a
    malformed claim reaches the verify path is via a forged or hand-
    rolled token (leaked secret, operator REPL, etc.). Defense in depth:
    the verify side re-runs the same validator and refuses to mutate
    ``user.email`` to a malformed string.
    """
    from uuid import UUID

    client, buf, pb, _ = setup
    user_id, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")

    # Drive a real request so the per-user nonce is rotated to a fresh
    # value; we'll mint the forgery against that live nonce.
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.new@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )

    forged = _mint_forged_email_change_token(pb, user_id, "not-an-email")

    r = client.get(f"/auth/me/email/verify/{forged}")
    assert r.status_code == 400, r.text
    assert "Link invalid or expired" in r.text

    # The user row was NOT mutated to the malformed claim.
    with Session(pb.engine) as session:
        row = session.get(User, UUID(user_id))
        assert row is not None
        assert row.email == "alice@example.com"


def test_change_email_forged_token_with_empty_new_email_rejected(setup) -> None:
    """#651: empty-string ``new_email`` claim is rejected — both the
    pre-existing ``not isinstance(new_email, str) or not new_email``
    guard AND the new shape-validation guard catch this. Keep the test
    so we lock the contract.
    """
    from uuid import UUID

    client, buf, pb, _ = setup
    user_id, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.new@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )

    forged = _mint_forged_email_change_token(pb, user_id, "")

    r = client.get(f"/auth/me/email/verify/{forged}")
    assert r.status_code == 400, r.text
    assert "Link invalid or expired" in r.text

    with Session(pb.engine) as session:
        row = session.get(User, UUID(user_id))
        assert row is not None
        assert row.email == "alice@example.com"


def test_change_email_forged_token_with_valid_new_email_accepted(setup) -> None:
    """#651 control: forging a token via the same helper but with a
    valid-shape ``new_email`` must still verify cleanly — the shape
    check is the only thing the verify side adds, so the happy path
    has to keep working.
    """
    from uuid import UUID

    client, buf, pb, _ = setup
    user_id, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.new@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )

    forged = _mint_forged_email_change_token(pb, user_id, "a@b.co")

    r = client.get(f"/auth/me/email/verify/{forged}")
    assert r.status_code == 200, r.text

    with Session(pb.engine) as session:
        row = session.get(User, UUID(user_id))
        assert row is not None
        assert row.email == "a@b.co"


def test_change_email_sends_courtesy_notice_to_old_address(setup) -> None:
    """After the swap completes the OLD inbox gets a "your email was
    changed" notice so the previous-address owner notices an
    unauthorised change."""
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")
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


def test_email_change_courtesy_notice_sent_to_both_addresses(setup) -> None:
    """After the swap completes, the courtesy notice fires to BOTH the
    OLD and the NEW inbox (#906). The OLD-only design caught only the
    typical attack scenario (attacker changes a legitimate user's email,
    rightful owner sees the signal at OLD). The symmetric case (legit
    user moved to a NEW address recently, attacker then compromises and
    changes again) is only caught if NEW also gets the notice. Both
    sends share byte-identical copy."""
    client, buf, pb, _ = setup
    _, jwt = _sign_up_and_get_token(client, buf, pb, "alice@example.com", "originalpassword")
    client.post(
        "/auth/me/email",
        json={"new_email": "alice.new@example.com"},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    verify_url = _verify_email_change_url(buf)

    # Clear the recorded sends from signup/verify/approve/request so we
    # only see the courtesy-notice fan-out below.
    pb.email.sent.clear()
    client.get(verify_url)

    # Exactly two sends — one to OLD, one to NEW — and both carry the
    # same subject/body/html (only the recipient differs).
    assert len(pb.email.sent) == 2, [m.to for m in pb.email.sent]
    recipients = {m.to for m in pb.email.sent}
    assert recipients == {"alice@example.com", "alice.new@example.com"}

    # Both messages are byte-identical apart from ``to``: the subject /
    # body / html copy is invariant across recipients, so a future
    # template tweak that drifts the two apart is caught here.
    old_msg = next(m for m in pb.email.sent if m.to == "alice@example.com")
    new_msg = next(m for m in pb.email.sent if m.to == "alice.new@example.com")
    assert old_msg.subject == new_msg.subject
    assert old_msg.body == new_msg.body
    assert old_msg.html == new_msg.html
    assert "changed" in old_msg.body.lower()
