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
from parbaked.auth.service import (
    ApproveOutcome,
    RejectOutcome,
    approve_user,
    reject_user,
    safe_send,
)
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
        outcome = approve_user(
            u, s, config=config, email=instance.email,
            templates=Templates(), hooks=hooks, via="test",
        )

    assert outcome is ApproveOutcome.approved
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
        outcome = approve_user(
            u, s, config=config, email=instance.email,
            templates=Templates(),
            hooks=Hooks(on_approve=lambda u: fired.append(u.email)),
            via="test",
        )

    assert outcome is ApproveOutcome.already_active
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
        outcome = reject_user(
            u, s, config=config, email=instance.email,
            templates=Templates(), hooks=Hooks(), via="test",
        )

    assert outcome is RejectOutcome.rejected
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
        outcome = reject_user(
            u, s, config=config, email=instance.email,
            templates=Templates(), hooks=Hooks(), via="test",
        )

    assert outcome is RejectOutcome.already_rejected


# -------------------- safe_send unifies #36 --------------------


def test_safe_send_logs_but_swallows_exceptions(caplog) -> None:
    failing = MagicMock()
    failing.send.side_effect = RuntimeError("Resend is having a bad day")

    msg = EmailMessage(to="u@example.com", subject="hi", body="hi")
    # #927: demoted from ``logger.exception`` (ERROR + traceback) to a
    # terse ``logger.warning`` — the happy-path ``--json`` envelope must
    # not dump a 35-line stack on stderr when Resend 401s. We capture at
    # WARNING (the new floor) and assert no exc_info/stack is attached.
    with caplog.at_level(logging.WARNING, logger="parbaked.auth"):
        safe_send(failing, msg)  # must not raise
    # The failure is logged (one line, includes the exception message)
    matching = [r for r in caplog.records if "Email send failed" in r.message]
    assert matching, [r.message for r in caplog.records]
    rec = matching[0]
    # WARNING, not ERROR — #927 demotion.
    assert rec.levelno == logging.WARNING
    # No traceback attached → handlers won't render a stack on stderr.
    assert rec.exc_info is None
    # The exception detail is still in the message so an operator can
    # tell *which* transport failure occurred without grepping a stack.
    assert "Resend is having a bad day" in rec.message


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


# -------------------- duplicate-state side-effect gating (#336) --------------------
#
# These pin the contract that drove #336: when ``approve_user`` /
# ``reject_user`` short-circuit because the row is already in the target
# state, NONE of the side-effects fire — no welcome/rejection email is
# re-sent, no second audit event is logged, no ``on_approve`` /
# ``on_reject`` hook is re-invoked. Without this, a duplicate
# ``parbaked users approve <already-active>`` would spam the user with a
# second "you're in!" mail (bad UX, hurts Resend sender reputation), and a
# duplicate ``parbaked users reject <already-rejected>`` would re-send
# "About your signup" to a user who was already notified. The early-return
# branch in ``service.py`` is load-bearing for this — the tests below
# would fail if anyone re-ordered the side-effects above the guard.


def test_approve_user_no_op_sends_no_email_and_no_audit_and_no_hook(
    pb, caplog
) -> None:
    """#336: re-approving an already-active user must not re-mail / re-log / re-hook.

    Caught in the wild as `parbaked users approve alice@example.com` run
    twice (typo'd, then re-run) — the user got two welcome mails. The
    service-layer early-return is the guard; this test pins it down so a
    future refactor that moves the email send above the status check
    fails CI loudly instead of silently doubling Resend traffic.
    """
    instance, config = pb
    user = _new_pending_user(instance)

    # First call: real transition. We don't care about its side-effects
    # here — we just need the row in the active state so the second call
    # is the no-op path under test.
    with Session(instance.engine) as s:
        u = s.get(User, user.id)
        approve_user(
            u, s, config=config, email=instance.email,
            templates=Templates(), hooks=Hooks(), via="test",
        )

    # Drain the ConsoleEmail's `sent` list and reset the caplog so the
    # second call's assertions are about NEW activity only — otherwise the
    # first-call welcome mail leaks into the no-op assertion.
    instance.email.sent.clear()  # type: ignore[union-attr]
    caplog.clear()

    fired: list[str] = []
    with caplog.at_level(logging.INFO, logger="parbaked.audit"), Session(
        instance.engine
    ) as s:
        u = s.get(User, user.id)
        outcome = approve_user(
            u, s, config=config, email=instance.email,
            templates=Templates(),
            hooks=Hooks(on_approve=lambda u: fired.append(u.email)),
            via="test",
        )

    assert outcome is ApproveOutcome.already_active
    # No second welcome email — the load-bearing assertion for #336.
    assert instance.email.sent == [], (  # type: ignore[union-attr]
        "no-op approve should not re-send the welcome email"
    )
    # No second audit event for "approve" on this user. Other unrelated
    # audit events from the bootstrap / first call were drained above.
    approve_events = [
        r for r in caplog.records
        if r.name == "parbaked.audit" and getattr(r, "event", None) == "approve"
    ]
    assert approve_events == [], (
        "no-op approve should not emit a second audit event"
    )
    # No hook re-fire on no-op.
    assert fired == []


def test_reject_user_no_op_sends_no_email_and_no_audit_and_no_hook(
    pb, caplog
) -> None:
    """#336: re-rejecting an already-rejected user must not re-mail / re-log / re-hook.

    Symmetric to the approve case above. The duplicate rejection email is
    the worse of the two from a user perspective ("About your signup" a
    second time, days later, when you'd already moved on).
    """
    instance, config = pb
    user = _new_pending_user(instance)

    # First call: real transition into rejected.
    with Session(instance.engine) as s:
        u = s.get(User, user.id)
        reject_user(
            u, s, config=config, email=instance.email,
            templates=Templates(), hooks=Hooks(), via="test",
        )

    instance.email.sent.clear()  # type: ignore[union-attr]
    caplog.clear()

    fired: list[str] = []
    with caplog.at_level(logging.INFO, logger="parbaked.audit"), Session(
        instance.engine
    ) as s:
        u = s.get(User, user.id)
        outcome = reject_user(
            u, s, config=config, email=instance.email,
            templates=Templates(),
            hooks=Hooks(on_reject=lambda u: fired.append(u.email)),
            via="test",
        )

    assert outcome is RejectOutcome.already_rejected
    assert instance.email.sent == [], (  # type: ignore[union-attr]
        "no-op reject should not re-send the rejection email"
    )
    reject_events = [
        r for r in caplog.records
        if r.name == "parbaked.audit" and getattr(r, "event", None) == "reject"
    ]
    assert reject_events == [], (
        "no-op reject should not emit a second audit event"
    )
    assert fired == []
