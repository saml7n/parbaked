"""Tests for the consolidated approve_user / reject_user service (#35).

The point of the refactor is that the three entry points (admin dashboard,
magic-link, CLI) now share one code path. These tests pin that contract:
the audit event shape is identical across paths (only ``via`` differs),
idempotency works, and the unified ``safe_send`` swallows email failures
without breaking the rest of the flow (#36).
"""

from __future__ import annotations

import logging
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlmodel import Session, SQLModel

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.auth.service import approve_user, reject_user, safe_send
from parbaked.email import ConsoleEmail
from parbaked.email.base import EmailMessage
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
    # Parbaked() without `app=` skips install() — we still need the schema.
    SQLModel.metadata.create_all(instance.engine)
    return instance, config


def _new_pending_user(pb: Parbaked, email: str = "u@example.com") -> User:
    """Create a pending+verified user directly via the DB."""
    from datetime import UTC, datetime

    with Session(pb.engine) as s:
        u = User(
            email=email,
            name="U",
            password_hash="hashed",
            status=UserStatus.pending,
            email_verified_at=datetime.now(UTC),
        )
        s.add(u)
        s.commit()
        s.refresh(u)
        return u


# -------------------- approve_user --------------------


def test_approve_user_flips_to_active_and_fires_hook(pb) -> None:
    instance, config = pb
    user = _new_pending_user(instance)
    fired = []
    hooks = Hooks(on_approve=lambda u: fired.append(u.email))

    with Session(instance.engine) as s:
        u = s.get(User, user.id)
        changed = approve_user(
            u, s, config=config, email=instance.email,
            templates=Templates(), hooks=hooks, via="test",
        )

    assert changed is True
    assert fired == ["u@example.com"]

    with Session(instance.engine) as s:
        u = s.get(User, user.id)
        assert u.status == UserStatus.active
        assert u.approved_at is not None


def test_approve_user_is_idempotent_for_already_active(pb) -> None:
    instance, config = pb
    user = _new_pending_user(instance)

    with Session(instance.engine) as s:
        u = s.get(User, user.id)
        approve_user(u, s, config=config, email=instance.email,
                     templates=Templates(), hooks=Hooks(), via="test")

    fired = []
    with Session(instance.engine) as s:
        u = s.get(User, user.id)
        changed = approve_user(
            u, s, config=config, email=instance.email,
            templates=Templates(),
            hooks=Hooks(on_approve=lambda u: fired.append(u.email)),
            via="test",
        )

    assert changed is False
    assert fired == []  # hook not fired on no-op


def test_approve_emits_audit_event_with_via(pb, caplog) -> None:
    instance, config = pb
    user = _new_pending_user(instance)
    with caplog.at_level(logging.INFO, logger="parbaked.audit"), Session(instance.engine) as s:
        u = s.get(User, user.id)
        approve_user(
            u, s, config=config, email=instance.email,
            templates=Templates(), hooks=Hooks(), via="cli",
            ip="1.2.3.4",
        )
    audit = [r for r in caplog.records if r.name == "parbaked.audit"]
    approve = next(r for r in audit if getattr(r, "event", None) == "approve")
    assert approve.user_id == str(user.id)
    assert approve.ip == "1.2.3.4"
    assert approve.via == "cli"


# -------------------- reject_user --------------------


def test_reject_user_flips_to_rejected_and_sets_revoked_at(pb) -> None:
    instance, config = pb
    user = _new_pending_user(instance)

    with Session(instance.engine) as s:
        u = s.get(User, user.id)
        changed = reject_user(
            u, s, config=config, email=instance.email,
            templates=Templates(), hooks=Hooks(), via="test",
        )

    assert changed is True
    with Session(instance.engine) as s:
        u = s.get(User, user.id)
        assert u.status == UserStatus.rejected
        assert u.revoked_at is not None  # #37 invariant


def test_reject_user_is_idempotent(pb) -> None:
    instance, config = pb
    user = _new_pending_user(instance)

    with Session(instance.engine) as s:
        u = s.get(User, user.id)
        reject_user(u, s, config=config, email=instance.email,
                    templates=Templates(), hooks=Hooks(), via="test")

    with Session(instance.engine) as s:
        u = s.get(User, user.id)
        changed = reject_user(
            u, s, config=config, email=instance.email,
            templates=Templates(), hooks=Hooks(), via="test",
        )

    assert changed is False


# -------------------- safe_send unifies #36 --------------------


def test_safe_send_logs_but_swallows_exceptions(caplog) -> None:
    failing = MagicMock()
    failing.send.side_effect = RuntimeError("Resend is having a bad day")

    msg = EmailMessage(to="u@example.com", subject="hi", body="hi")
    with caplog.at_level(logging.ERROR, logger="parbaked.auth"):
        safe_send(failing, msg)  # must not raise
    # The failure is logged
    assert any("Email send failed" in r.message for r in caplog.records)


def test_safe_send_succeeds_silently_when_transport_works() -> None:
    sent: list[EmailMessage] = []
    transport = MagicMock()
    transport.send.side_effect = lambda m: sent.append(m)

    msg = EmailMessage(to="u@example.com", subject="hi", body="hi")
    safe_send(transport, msg)
    assert sent == [msg]


# -------------------- audit-shape consistency across entry points --------------------


def test_audit_via_field_distinguishes_entry_points(pb, caplog) -> None:
    """All three entry points emit the same event name + carry ``via``.

    Regression guard for the refactor — make sure the dashboard, magic-link,
    and CLI paths still log under one event name with a discriminator.
    """
    instance, config = pb
    via_values = []
    for via in ("dashboard", "magic_link", "cli"):
        user = _new_pending_user(instance, email=f"{via}@example.com")
        with (
            caplog.at_level(logging.INFO, logger="parbaked.audit"),
            Session(instance.engine) as s,
        ):
            u = s.get(User, user.id)
            approve_user(
                u, s, config=config, email=instance.email,
                templates=Templates(), hooks=Hooks(), via=via,
            )

    via_values = [
        getattr(r, "via", None)
        for r in caplog.records
        if r.name == "parbaked.audit" and getattr(r, "event", None) == "approve"
    ]
    assert set(via_values) == {"dashboard", "magic_link", "cli"}
