"""Tests for parbaked's structured logging."""

from __future__ import annotations

import json
import logging
import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail


@pytest.fixture
def setup(tmp_path: Path):
    from parbaked import ParbakedConfig

    buf = StringIO()
    config = ParbakedConfig(
        admin_email="admin@example.com",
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
    return TestClient(app), buf, pb


def _verify_path(buf: StringIO) -> str:
    body = buf.getvalue()
    m = re.search(r"http://[^/]+/auth/verify/\S+", body)
    assert m is not None
    return "/" + m.group(0).split("//", 1)[1].split("/", 1)[1]


# -------------------- audit events for each lifecycle step --------------------


def _events(caplog) -> list[dict]:
    """Return each record from the audit logger as a flat dict for assertion."""
    return [
        {**rec.__dict__, "message": rec.getMessage()}
        for rec in caplog.records
        if rec.name == "parbaked.audit"
    ]


def test_signup_emits_audit_event(setup, caplog) -> None:
    client, _, _ = setup
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        client.post(
            "/auth/signup",
            json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
        )
    events = _events(caplog)
    assert len(events) == 1
    assert events[0]["event"] == "signup"
    assert events[0]["email"] == "a@example.com"
    assert events[0]["success"] is True
    assert "user_id" in events[0]


def test_verify_emits_audit_event(setup, caplog) -> None:
    client, buf, _ = setup
    client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
    )
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        client.get(_verify_path(buf))
    events = _events(caplog)
    names = [e["event"] for e in events]
    assert "verify" in names


def test_verify_failure_emits_audit_event(setup, caplog) -> None:
    """A bad/expired verify token must emit a `verify.fail` audit event.

    The docs/data-format-guarantees.md page promises consumers can subscribe
    to `verify.fail` — this regression test ensures we don't break that
    contract again (#157).
    """
    client, _, _ = setup
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        r = client.get("/auth/verify/not-a-real-token")
    assert r.status_code == 400
    events = _events(caplog)
    fails = [e for e in events if e["event"] == "verify.fail"]
    assert len(fails) == 1
    assert fails[0]["success"] is False
    # Documented schema: event, success, plus per-event extras (reason).
    assert fails[0]["reason"] == "invalid_token"


def test_login_success_emits_audit_event(setup, caplog) -> None:
    client, buf, pb = setup
    client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
    )
    # Get the user_id and approve directly so they can log in
    show = client.get(_verify_path(buf))
    assert show.status_code == 200

    # Approve via dashboard — drop a session cookie directly since
    # admin_email is set, the login form is the email-mode magic-link form
    # (#130) and password-login won't work.
    from tests._admin_helpers import admin_force_session, admin_post
    admin_force_session(client, pb.config)
    body = buf.getvalue()
    user_id_match = re.search(r"/auth/admin/([0-9a-f-]{36})/approve", body)
    if user_id_match is None:
        page = client.get("/auth/admin").text
        user_id_match = re.search(r"/auth/admin/([0-9a-f-]{36})/approve", page)
    user_id = user_id_match.group(1)
    admin_post(client, f"/auth/admin/{user_id}/approve")

    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        r = client.post(
            "/auth/login",
            json={"email": "a@example.com", "password": "longenoughpassword"},
        )
    assert r.status_code == 200
    events = _events(caplog)
    assert any(e["event"] == "login.success" and e["success"] is True for e in events)


def test_login_failure_emits_audit_event(setup, caplog) -> None:
    client, _, _ = setup
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        r = client.post(
            "/auth/login",
            json={"email": "nobody@example.com", "password": "longenoughpassword"},
        )
    assert r.status_code == 401
    events = _events(caplog)
    fails = [e for e in events if e["event"] == "login.fail"]
    assert len(fails) == 1
    assert fails[0]["success"] is False
    assert fails[0]["reason"] == "invalid_credentials"


def test_login_unverified_emits_typed_failure(setup, caplog) -> None:
    client, _, _ = setup
    client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
    )
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        r = client.post(
            "/auth/login",
            json={"email": "a@example.com", "password": "longenoughpassword"},
        )
    assert r.status_code == 403
    events = _events(caplog)
    assert events[-1]["event"] == "login.fail"
    assert events[-1]["reason"] == "unverified"


# -------------------- JSON formatter --------------------


def test_json_formatter_emits_one_line_per_event() -> None:
    """Verify the JSON formatter shape directly without involving the app."""
    from parbaked.logging import _JsonFormatter

    rec = logging.LogRecord(
        name="parbaked.audit",
        level=logging.INFO,
        pathname=__file__,
        lineno=0,
        msg="signup",
        args=(),
        exc_info=None,
    )
    rec.event = "signup"
    rec.user_id = "abc"
    rec.email = "u@example.com"
    rec.success = True

    out = _JsonFormatter().format(rec)
    parsed = json.loads(out)  # one JSON object, no junk
    assert parsed["event"] == "signup"
    assert parsed["user_id"] == "abc"
    assert parsed["email"] == "u@example.com"
    assert parsed["success"] is True
    assert parsed["level"] == "INFO"
    assert parsed["logger"] == "parbaked.audit"
    # ts is ISO format
    assert "T" in parsed["ts"]


def test_configure_logging_is_idempotent(tmp_path: Path) -> None:
    """Calling configure_logging twice shouldn't double-install handlers."""
    from parbaked.logging import configure_logging

    # Already configured by the Parbaked fixture call(s); call again
    before = len(logging.getLogger("parbaked").handlers)
    configure_logging()
    after = len(logging.getLogger("parbaked").handlers)
    assert before == after
