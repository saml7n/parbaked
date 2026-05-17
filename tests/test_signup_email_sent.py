"""Signup response carries ``email_sent`` (#88).

If the email transport raises (Resend 403, bad key, network error),
the user-facing 'Check your inbox' copy is a lie — the row exists but
nothing left the building. The signup response surfaces a boolean so
the front-end can branch onto an honest message.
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


def test_signup_response_email_sent_false_on_transport_failure(
    app_with_failing_transport,
) -> None:
    """The DB row still exists — only the email send raised. Caller sees
    ``email_sent=False`` and can show an honest "ask your admin" page
    instead of "Check your inbox" gaslighting."""
    client, pb = app_with_failing_transport
    r = client.post(
        "/auth/signup",
        json={"email": "bob@example.com", "name": "B", "password": "longenoughpassword"},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["email_sent"] is False
    # User row exists and is in pending state — admin can verify+approve manually
    from sqlmodel import Session, select

    from parbaked.auth.models import User
    with Session(pb.engine) as s:
        user = s.exec(select(User).where(User.email == "bob@example.com")).first()
        assert user is not None
        assert user.status.value == "pending"


# The pre-v1.0 starter shipped Jinja signup.html with two success
# panels gated on ``email_sent``. v1.0 #49 strips the starter to a
# kernel layout (no user-facing HTML templates) — the boolean is still
# in the response payload (asserted above) but the UI story is the
# consumer's, not parbaked's.
