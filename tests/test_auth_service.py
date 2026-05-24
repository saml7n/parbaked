"""Direct tests for the orchestration functions in :mod:`parbaked.auth.service` (#227).

These exercise the service functions WITHOUT FastAPI in the loop — proving
the orchestration can be reused from CLI / MCP / direct callers without
spinning up a TestClient. The existing route-level tests (test_auth_flow,
test_password_reset, etc.) still pin the HTTP contract; these pin that
the underlying service is independently callable.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from sqlmodel import Session, SQLModel

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.auth.service import (
    AuthenticateOutcome,
    ResetOutcome,
    SignupOutcome,
    VerifyOutcome,
    admin_signin_request,
    authenticate_user,
    complete_password_reset,
    request_password_reset,
    signup_user,
    verify_email,
)
from parbaked.auth.tokens import create_password_reset_token, create_verify_token
from parbaked.email import ConsoleEmail
from parbaked.email.templates import Templates
from parbaked.hooks import Hooks


@pytest.fixture
def pb(tmp_path: Path):
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    instance = Parbaked(
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    SQLModel.metadata.create_all(instance.engine)
    return instance, config


# -------------------- signup_user --------------------


def test_signup_user_creates_pending_user_and_fires_hook(pb) -> None:
    instance, config = pb
    fired = []
    hooks = Hooks(on_signup=lambda u: fired.append(u.email))

    with Session(instance.engine) as s:
        (
            outcome,
            user,
            reported_status,
            email_sent,
            send_verify_email,
            reported_user_id,
        ) = signup_user(
            "newbie@example.com", "Newbie", "correcthorsebatterystaple",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=hooks,
            verify_url_prefix="/auth",
        )

    assert outcome is SignupOutcome.success
    assert user.email == "newbie@example.com"
    assert user.status == UserStatus.pending
    assert reported_status == UserStatus.pending
    assert email_sent is True  # email mode is on in this fixture
    assert send_verify_email is not None  # fresh signup yields a dispatchable
    # Fresh signup: ``reported_user_id`` is the real row id (#636
    # randomises only the duplicate branches).
    assert reported_user_id == str(user.id)
    assert fired == ["newbie@example.com"]


def test_signup_user_lowercases_email(pb) -> None:
    instance, config = pb
    with Session(instance.engine) as s:
        _, user, _, _, _, _ = signup_user(
            "MixedCase@Example.COM", "X", "correcthorsebatterystaple",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )
    assert user.email == "mixedcase@example.com"


def test_signup_user_duplicate_returns_existing_user_with_pending_status(pb) -> None:
    """The duplicate-email branch must claim ``pending`` regardless of
    the existing user's real status — see #179, the no-enumeration rule.
    """
    instance, config = pb
    with Session(instance.engine) as s:
        _, first, _, _, _, first_reported_id = signup_user(
            "twice@example.com", "X", "correcthorsebatterystaple",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )
        first_id = first.id
        # Promote to active to prove the duplicate branch hides real state.
        u = s.get(User, first_id)
        u.status = UserStatus.active
        s.add(u)
        s.commit()

    with Session(instance.engine) as s:
        (
            outcome,
            user,
            reported_status,
            email_sent,
            send_verify_email,
            reported_user_id,
        ) = signup_user(
            "twice@example.com", "Y", "differentpassword",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )
        user_id = user.id

    assert outcome is SignupOutcome.success
    assert user_id == first_id
    assert reported_status == UserStatus.pending  # NOT active
    assert email_sent is True
    # Duplicate branch must NOT re-mail the existing user — that would
    # let an attacker spam any registered address by probing signup.
    assert send_verify_email is None
    # ``reported_user_id`` on duplicate signup is a fresh uuid4(), NOT
    # the existing row id — defense-in-depth atop the constant
    # ``status`` / ``email_sent`` (#636). Verify the value parses as a
    # UUID and doesn't echo the existing user's id.
    from uuid import UUID as _UUID
    parsed = _UUID(reported_user_id)
    assert str(parsed) != str(first_id)
    assert reported_user_id != first_reported_id


def test_signup_user_duplicate_user_id_randomized_each_call(pb) -> None:
    """Duplicate-signup ``user_id`` must be a fresh uuid4() on every call
    (#636) — not just "not the existing id". Two duplicate calls with the
    same email return two different reported ids, both 200/201 shape with
    the anti-enumeration-constant ``email_sent`` + ``status``.
    """
    from uuid import UUID as _UUID

    instance, config = pb
    with Session(instance.engine) as s:
        _, existing, _, _, _, _ = signup_user(
            "thrice@example.com", "X", "correcthorsebatterystaple",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )
        existing_id = str(existing.id)

    with Session(instance.engine) as s:
        _, _, status_a, sent_a, _, reported_a = signup_user(
            "thrice@example.com", "Y", "anothercorrectpassword",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )
    with Session(instance.engine) as s:
        _, _, status_b, sent_b, _, reported_b = signup_user(
            "thrice@example.com", "Z", "yetanothercorrectpassword",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )

    # Both calls parse as UUIDs and disagree with each other and the row id.
    _UUID(reported_a)
    _UUID(reported_b)
    assert reported_a != reported_b
    assert reported_a != existing_id
    assert reported_b != existing_id
    # Anti-enumeration constants still hold across both calls.
    assert status_a == status_b == UserStatus.pending
    assert sent_a == sent_b == config.email_enabled


def test_signup_user_oversize_password_returns_outcome(pb) -> None:
    """bcrypt truncates past 72 bytes — service must reject before hashing (#167).

    Pre-#425 the service raised :class:`fastapi.HTTPException` 422; now
    it returns :attr:`SignupOutcome.password_too_long` and the HTTP layer
    in :mod:`parbaked.auth.router` translates that to the same 422.
    """
    instance, config = pb
    with Session(instance.engine) as s:
        (
            outcome,
            user,
            reported_status,
            email_sent,
            send_verify_email,
            reported_user_id,
        ) = signup_user(
            "too-long@example.com", "X", "a" * 73,
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )
    assert outcome is SignupOutcome.password_too_long
    # Refusal branch: no payload was produced.
    assert user is None
    assert reported_status is None
    assert email_sent is False
    assert send_verify_email is None
    assert reported_user_id is None


def test_signup_user_does_not_dispatch_email_inline(pb, monkeypatch) -> None:
    """The service must construct the verify-email callable but NOT fire it
    inside ``signup_user`` — the caller (HTTP / CLI / MCP) decides whether to
    background the dispatch or run it synchronously (#261 item 2).
    """
    from parbaked.auth import service as service_module

    safe_send_calls: list[tuple[object, object]] = []
    real = service_module.safe_send

    def spy(transport, message):
        safe_send_calls.append((transport, message))
        return real(transport, message)

    monkeypatch.setattr(service_module, "safe_send", spy)

    instance, config = pb
    with Session(instance.engine) as s:
        _, _user, _status, _email_sent, send_verify_email, _reported_id = signup_user(
            "deferred@example.com", "D", "correcthorsebatterystaple",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )

    # No safe_send invocation during signup itself.
    assert safe_send_calls == []
    # The returned callable is what drives the send when the caller fires
    # it — CLI / MCP would call it synchronously, HTTP routes hand it to
    # BackgroundTasks.add_task.
    assert send_verify_email is not None
    send_verify_email()
    assert len(safe_send_calls) == 1


def test_signup_user_in_no_email_mode_marks_verified_and_reports_email_sent_false(
    tmp_path: Path,
) -> None:
    """In dashboard-only mode (#74) the user is auto-verified at signup
    (no email to verify possession with) and ``email_sent`` is False.
    """
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        # No admin_email and no resend_key — email_enabled is False.
    )
    instance = Parbaked(
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    SQLModel.metadata.create_all(instance.engine)
    assert config.email_enabled is False

    with Session(instance.engine) as s:
        _, user, _, email_sent, send_verify_email, _ = signup_user(
            "no-email@example.com", "X", "correcthorsebatterystaple",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )

    assert email_sent is False
    assert user.email_verified_at is not None  # auto-verified in no-email mode
    # No-email mode skips the verify-email dispatch entirely.
    assert send_verify_email is None


# -------------------- verify_email --------------------


def test_verify_email_marks_user_verified_and_fires_hook(pb) -> None:
    instance, config = pb
    fired = []
    hooks = Hooks(on_verify=lambda u: fired.append(u.email))

    with Session(instance.engine) as s:
        _, user, _, _, _, _ = signup_user(
            "v@example.com", "V", "correcthorsebatterystaple",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )
        user_id = user.id

    token = create_verify_token(user_id, config)
    with Session(instance.engine) as s:
        outcome, returned_user = verify_email(
            token,
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=hooks,
            approval_url_prefix="/auth",
        )

    assert outcome is VerifyOutcome.verified
    assert returned_user is not None
    assert fired == ["v@example.com"]

    with Session(instance.engine) as s:
        u = s.get(User, user_id)
        assert u.email_verified_at is not None


def test_verify_email_already_verified_is_idempotent(pb) -> None:
    instance, config = pb
    with Session(instance.engine) as s:
        _, user, _, _, _, _ = signup_user(
            "v2@example.com", "V", "correcthorsebatterystaple",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )
        user_id = user.id

    token = create_verify_token(user_id, config)
    with Session(instance.engine) as s:
        verify_email(
            token, session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(), approval_url_prefix="/auth",
        )
    with Session(instance.engine) as s:
        outcome, returned_user = verify_email(
            token, session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(), approval_url_prefix="/auth",
        )
    assert outcome is VerifyOutcome.already_verified
    assert returned_user is not None


def test_verify_email_invalid_token_returns_outcome(pb) -> None:
    instance, config = pb
    with Session(instance.engine) as s:
        outcome, returned_user = verify_email(
            "not-a-real-token",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(), approval_url_prefix="/auth",
        )
    assert outcome is VerifyOutcome.invalid_token
    assert returned_user is None


# -------------------- authenticate_user --------------------


def _signup_and_approve(pb, email: str) -> None:
    """Helper: create a user via service and mark them active."""
    instance, config = pb
    with Session(instance.engine) as s:
        _, user, _, _, _, _ = signup_user(
            email, "X", "correcthorsebatterystaple",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )
        u = s.get(User, user.id)
        from datetime import UTC, datetime
        u.email_verified_at = datetime.now(UTC)
        u.status = UserStatus.active
        s.add(u)
        s.commit()


def test_authenticate_user_returns_jwt_and_user_on_success(pb) -> None:
    instance, config = pb
    _signup_and_approve(pb, "good@example.com")
    with Session(instance.engine) as s:
        outcome, user, token = authenticate_user(
            "good@example.com", "correcthorsebatterystaple",
            session=s, config=config,
        )
    assert outcome is AuthenticateOutcome.success
    assert token  # non-empty JWT
    assert user.email == "good@example.com"


def test_authenticate_user_unknown_email_returns_invalid_credentials(pb) -> None:
    """#425: service returns :attr:`AuthenticateOutcome.invalid_credentials`
    rather than raising HTTPException. The HTTP layer translates this to
    the same 401 ``Invalid credentials`` body the pre-refactor route used.
    """
    instance, config = pb
    with Session(instance.engine) as s:
        outcome, user, token = authenticate_user(
            "nobody@example.com", "anylongpassword",
            session=s, config=config,
        )
    assert outcome is AuthenticateOutcome.invalid_credentials
    assert user is None
    assert token is None


def test_authenticate_user_wrong_password_returns_invalid_credentials(pb) -> None:
    """#425: wrong-password refusal returns
    :attr:`AuthenticateOutcome.invalid_credentials` — same outcome as
    unknown-email so the response shape can't be used to distinguish
    "this address is registered" from "this address isn't" (#133).
    """
    instance, config = pb
    _signup_and_approve(pb, "wrong@example.com")
    with Session(instance.engine) as s:
        outcome, user, token = authenticate_user(
            "wrong@example.com", "incorrectpassword",
            session=s, config=config,
        )
    assert outcome is AuthenticateOutcome.invalid_credentials
    # The refused-credentials branch must not leak whether the address
    # exists — ``user`` stays None for both the unknown-email and
    # wrong-password sub-branches.
    assert user is None
    assert token is None


def test_authenticate_user_unverified_returns_not_verified_outcome(pb) -> None:
    """#425: an unverified user gets
    :attr:`AuthenticateOutcome.not_verified`. The HTTP layer turns this
    into a 403 with the actionable ``Email not yet verified — …`` copy.
    """
    instance, config = pb
    # Signup but don't verify: in email-mode signup leaves email_verified_at=None.
    with Session(instance.engine) as s:
        signup_user(
            "pending@example.com", "X", "correcthorsebatterystaple",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )

    with Session(instance.engine) as s:
        outcome, user, token = authenticate_user(
            "pending@example.com", "correcthorsebatterystaple",
            session=s, config=config,
        )
    assert outcome is AuthenticateOutcome.not_verified
    # Post-credential branches carry the user row so callers can name
    # them in any follow-up surface.
    assert user is not None
    assert user.email == "pending@example.com"
    assert token is None


def test_authenticate_user_pending_and_rejected_share_not_active_outcome(pb) -> None:
    """#136 option 3 + #425: pending vs rejected collapse into one
    :attr:`AuthenticateOutcome.not_active` so the response shape doesn't
    leak the admin's decision. The HTTP layer surfaces ``Account not
    active`` for both branches.
    """
    from datetime import UTC, datetime

    instance, config = pb

    # Create a pending+verified user
    with Session(instance.engine) as s:
        _, user, _, _, _, _ = signup_user(
            "still-pending@example.com", "X", "correcthorsebatterystaple",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), hooks=Hooks(),
            verify_url_prefix="/auth",
        )
        user_id = user.id
        u = s.get(User, user_id)
        u.email_verified_at = datetime.now(UTC)
        s.add(u)
        s.commit()

    with Session(instance.engine) as s:
        outcome, returned_user, token = authenticate_user(
            "still-pending@example.com", "correcthorsebatterystaple",
            session=s, config=config,
        )
    assert outcome is AuthenticateOutcome.not_active
    assert returned_user is not None
    assert token is None

    # Now mark the user rejected and re-check: same outcome, same shape.
    with Session(instance.engine) as s:
        u = s.get(User, user_id)
        u.status = UserStatus.rejected
        s.add(u)
        s.commit()

    with Session(instance.engine) as s:
        outcome2, returned_user2, token2 = authenticate_user(
            "still-pending@example.com", "correcthorsebatterystaple",
            session=s, config=config,
        )
    assert outcome2 is AuthenticateOutcome.not_active
    assert returned_user2 is not None
    assert token2 is None


# -------------------- request_password_reset --------------------


def test_request_password_reset_returns_true_in_email_mode(pb) -> None:
    instance, config = pb
    _signup_and_approve(pb, "fp@example.com")
    with Session(instance.engine) as s:
        email_enabled = request_password_reset(
            "fp@example.com",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), reset_url_prefix="/auth",
        )
    assert email_enabled is True


def test_request_password_reset_unknown_email_silently_returns_true(pb) -> None:
    """No-enumeration invariant: unknown emails return the same shape as known ones."""
    instance, config = pb
    with Session(instance.engine) as s:
        email_enabled = request_password_reset(
            "ghost@example.com",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), reset_url_prefix="/auth",
        )
    assert email_enabled is True


def test_request_password_reset_returns_false_in_no_email_mode(tmp_path: Path) -> None:
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    instance = Parbaked(
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    SQLModel.metadata.create_all(instance.engine)
    assert config.email_enabled is False

    with Session(instance.engine) as s:
        email_enabled = request_password_reset(
            "any@example.com",
            session=s, config=config, email_transport=instance.email,
            templates=Templates(), reset_url_prefix="/auth",
        )
    assert email_enabled is False


# -------------------- complete_password_reset --------------------


def _mint_user_with_reset_token(pb, email: str) -> tuple[str, str]:
    """Create a user, return ``(token, original_password_hash)``."""
    instance, config = pb
    _signup_and_approve(pb, email)
    with Session(instance.engine) as s:
        from sqlmodel import select as _select
        u = s.exec(_select(User).where(User.email == email)).first()
        token = create_password_reset_token(u.id, u.password_hash, config)
        return token, u.password_hash


def test_complete_password_reset_rotates_hash_and_revokes(pb) -> None:
    instance, config = pb
    token, original_hash = _mint_user_with_reset_token(pb, "rotate@example.com")
    with Session(instance.engine) as s:
        outcome, user = complete_password_reset(
            token, "newgoodpassword", "newgoodpassword",
            session=s, config=config,
        )
    assert outcome is ResetOutcome.success
    assert user is not None
    with Session(instance.engine) as s:
        from sqlmodel import select as _select
        u = s.exec(_select(User).where(User.email == "rotate@example.com")).first()
        assert u.password_hash != original_hash
        assert u.revoked_at is not None  # #37 invariant


def test_complete_password_reset_password_mismatch_returns_outcome(pb) -> None:
    instance, config = pb
    token, _ = _mint_user_with_reset_token(pb, "mismatch@example.com")
    with Session(instance.engine) as s:
        outcome, user = complete_password_reset(
            token, "newgoodpassword", "totallydifferent",
            session=s, config=config,
        )
    assert outcome is ResetOutcome.password_mismatch
    assert user is not None


def test_complete_password_reset_oversize_password_returns_outcome(pb) -> None:
    instance, config = pb
    token, _ = _mint_user_with_reset_token(pb, "huge@example.com")
    over = "a" * 73
    with Session(instance.engine) as s:
        outcome, user = complete_password_reset(
            token, over, over, session=s, config=config,
        )
    assert outcome is ResetOutcome.password_too_long
    assert user is not None


def test_complete_password_reset_invalid_token_returns_outcome(pb) -> None:
    instance, config = pb
    with Session(instance.engine) as s:
        outcome, user = complete_password_reset(
            "not.a.real.token", "newpass", "newpass",
            session=s, config=config,
        )
    assert outcome is ResetOutcome.invalid_token
    assert user is None


# -------------------- admin_signin_request --------------------


def test_admin_signin_request_matches_configured_email(pb) -> None:
    instance, config = pb
    with Session(instance.engine) as s:
        matched = admin_signin_request(
            "admin@example.com", s,
            config=config, email_transport=instance.email,
            templates=Templates(), signin_url_prefix="/auth/admin",
        )
    assert matched is True


def test_admin_signin_request_does_not_match_other_email(pb) -> None:
    instance, config = pb
    with Session(instance.engine) as s:
        matched = admin_signin_request(
            "imposter@example.com", s,
            config=config, email_transport=instance.email,
            templates=Templates(), signin_url_prefix="/auth/admin",
        )
    assert matched is False


def test_admin_signin_request_handles_none_submission(pb) -> None:
    """An empty/None submission audits as no_match but doesn't raise."""
    instance, config = pb
    with Session(instance.engine) as s:
        matched = admin_signin_request(
            None, s,
            config=config, email_transport=instance.email,
            templates=Templates(), signin_url_prefix="/auth/admin",
        )
    assert matched is False


def test_admin_signin_request_is_case_insensitive(pb) -> None:
    """Mirrors signup's lower-cased lookup so the configured admin address
    can be matched regardless of how the operator types it.
    """
    instance, config = pb
    with Session(instance.engine) as s:
        matched = admin_signin_request(
            "ADMIN@Example.COM", s,
            config=config, email_transport=instance.email,
            templates=Templates(), signin_url_prefix="/auth/admin",
        )
    assert matched is True
