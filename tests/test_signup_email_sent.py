"""Signup response carries ``email_sent`` — reflects email-mode, NOT
transport result (#88 → #179).

Original #88 intent: surface the transport failure in the response so
the front-end can branch onto an honest "ask your admin" message.

#179 enumeration: that semantic created a side channel — when the
transport was broken, fresh signups returned ``email_sent=False``
while duplicate signups returned ``email_sent=True``. An attacker
probing one new email to confirm transport breakage could then
enumerate every registered address. Security wins; the response now
reflects ``config.email_enabled`` alone. Transport failures are still
visible to the admin via the audit event + warning logs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked.app import Parbaked
from parbaked.email.base import EmailMessage, EmailTransport


class _FailingTransport(EmailTransport):
    """Raises on every send. Stand-in for Resend 403, bad key, network error."""

    def send(self, message: EmailMessage) -> None:
        raise RuntimeError("simulated transport failure")


@pytest.fixture
def app_with_console(tmp_path: Path):
    from io import StringIO as _S

    from parbaked import ParbakedConfig
    # admin_email present → email-enabled mode (#74). Without it parbaked
    # auto-verifies on signup and ``email_sent`` is always False — see
    # tests/test_no_email_mode.py for that branch.
    config = ParbakedConfig(admin_email="ops@example.com")
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'happy.db'}",
        admin_password="testadmin",
        email=__import__("parbaked.email", fromlist=["ConsoleEmail"]).ConsoleEmail(buffer=_S()),
        banner=False,
    )
    return TestClient(app), pb


@pytest.fixture
def app_with_failing_transport(tmp_path: Path):
    from parbaked import ParbakedConfig
    config = ParbakedConfig(admin_email="ops@example.com")
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'fail.db'}",
        admin_password="testadmin",
        email=_FailingTransport(),
        banner=False,
    )
    return TestClient(app), pb


def test_signup_response_includes_email_sent_true_on_success(app_with_console) -> None:
    client, _ = app_with_console
    r = client.post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "A", "password": "longenoughpassword"},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["email_sent"] is True


def test_signup_response_email_sent_reflects_email_mode_not_transport(
    app_with_failing_transport,
) -> None:
    """#179 Devin: the response field reflects ``config.email_enabled``,
    NOT the actual transport return. Otherwise an attacker could probe
    one fresh address to detect transport breakage, then enumerate
    target addresses (fresh → False, duplicate → True). The DB row
    still exists; the transport failure is in the audit event + warning
    log so admins see it.
    """
    client, pb = app_with_failing_transport
    r = client.post(
        "/auth/signup",
        json={"email": "bob@example.com", "name": "B", "password": "longenoughpassword"},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    # Response reflects email-mode (True), not the failed transport.
    assert body["email_sent"] is True
    # User row exists and is in pending state — admin can verify+approve manually
    from sqlmodel import Session, select

    from parbaked.auth.models import User
    with Session(pb.engine) as s:
        user = s.exec(select(User).where(User.email == "bob@example.com")).first()
        assert user is not None
        assert user.status.value == "pending"


def test_signup_queues_verify_email_via_background_tasks(
    app_with_console, monkeypatch
) -> None:
    """#179 Devin: a synchronous Resend HTTP call (~200-500ms in prod)
    on the signup hot path would extend the fresh-path response time
    enough to enumerate accounts (fresh ≈ 300ms, duplicate ≈ 100ms).
    Verify the send is queued via ``BackgroundTasks.add_task`` rather
    than awaited inline.

    TestClient awaits BackgroundTasks before returning so the wall-clock
    timing comparison doesn't differentiate — instead structurally assert
    ``add_task`` is invoked with the send fn.

    Under #261 item 2 the service no longer takes a ``BackgroundTasks``
    parameter; it returns a ``send_verify_email`` callable that the route
    hands to ``add_task``. The closure ultimately invokes
    ``service.safe_send``, so we spy on both — ``add_task`` must be
    called exactly once for signup and ``safe_send`` must run via that
    background task.
    """
    from fastapi import BackgroundTasks

    from parbaked.auth import service as service_module

    add_task_calls: list[tuple[object, tuple, dict]] = []
    real_add_task = BackgroundTasks.add_task

    def tracking_add_task(self, func, *args, **kwargs):
        add_task_calls.append((func, args, kwargs))
        return real_add_task(self, func, *args, **kwargs)

    monkeypatch.setattr(BackgroundTasks, "add_task", tracking_add_task)

    safe_send_calls: list[tuple[object, object]] = []
    real_safe_send = service_module.safe_send

    def tracking_safe_send(transport, message):
        safe_send_calls.append((transport, message))
        return real_safe_send(transport, message)

    monkeypatch.setattr(service_module, "safe_send", tracking_safe_send)

    client, _ = app_with_console
    r = client.post(
        "/auth/signup",
        json={"email": "dave@example.com", "name": "D", "password": "longenoughpassword"},
    )
    assert r.status_code == 201, r.text

    assert len(add_task_calls) == 1, (
        f"verify-email send must be queued via BackgroundTasks exactly once. "
        f"add_task calls: {add_task_calls}"
    )
    # The closure passed to add_task must, when invoked by TestClient's
    # post-response background-task loop, drive into safe_send.
    assert len(safe_send_calls) == 1, (
        f"backgrounded callable must invoke safe_send. "
        f"safe_send calls: {safe_send_calls}"
    )


def test_signup_no_enumeration_under_broken_transport(
    app_with_failing_transport,
) -> None:
    """#179 Devin: fresh-vs-duplicate signup must return identical
    ``email_sent`` when the transport is broken. Pre-fix, fresh
    returned False and duplicate returned True — a textbook
    enumeration vector once an attacker found one fresh address to
    confirm the breakage.
    """
    client, _ = app_with_failing_transport
    payload = {"email": "carol@example.com", "name": "C", "password": "longenoughpassword"}
    first = client.post("/auth/signup", json=payload)
    second = client.post("/auth/signup", json=payload)
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["email_sent"] == second.json()["email_sent"], (
        f"fresh vs duplicate diverged: {first.json()} vs {second.json()}"
    )


def test_signup_response_email_sent_field_carries_anti_enumeration_docstring() -> None:
    """#574: the ``email_sent`` field name reads like a delivery
    confirmation, but it's held constant for anti-enumeration. Pin the
    docstring so the next consumer reading the OpenAPI schema or the
    Pydantic model docstring lands on the explanation instead of
    misreading the boolean.
    """
    from parbaked.auth.router import SignupResponse

    description = SignupResponse.model_fields["email_sent"].description or ""
    assert "enumeration" in description.lower(), description
    # Pointer at the honest-delivery alternative for authed flows (#573).
    assert "/auth/me/email" in description, description
    assert "#179" in description, description


# The pre-v1.0 starter shipped Jinja signup.html with two success
# panels gated on ``email_sent``. v1.0 #49 strips the starter to a
# kernel layout (no user-facing HTML templates) — the boolean is still
# in the response payload (asserted above) but the UI story is the
# consumer's, not parbaked's.
