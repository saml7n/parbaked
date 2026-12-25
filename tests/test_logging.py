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
from sqlmodel import Session, create_engine
from typer.testing import CliRunner

from parbaked import ParbakedConfig, User
from parbaked.app import Parbaked
from parbaked.cli.main import app as cli_app
from parbaked.email import ConsoleEmail
from parbaked.logging import log_event
from parbaked.migrations import apply_migrations


def _make_app(tmp_path: Path, **config_overrides: bool) -> tuple[TestClient, StringIO, Parbaked]:
    buf = StringIO()
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        **config_overrides,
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


@pytest.fixture
def setup(tmp_path: Path):
    return _make_app(tmp_path)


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


@pytest.mark.parametrize(
    ("env_value", "expected_email", "has_ip"),
    [
        (None, "nobody@example.com", True),
        ("false", "nobody@example.com", True),
        ("true", "sha256:e788ea2014693dcd", False),
    ],
)
def test_audit_redaction_from_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    env_value: str | None,
    expected_email: str,
    has_ip: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    if env_value is not None:
        monkeypatch.setenv("PARBAKED_LOG_REDACT_PII", env_value)
    client, _, _ = _make_app(tmp_path)

    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        response = client.post(
            "/auth/login",
            json={"email": "nobody@example.com", "password": "longenoughpassword"},
        )

    assert response.status_code == 401
    (event,) = _events(caplog)
    assert event["event"] == "login.fail"
    assert event["email"] == expected_email
    if has_ip:
        assert event["ip"] == "testclient"
    else:
        assert "ip" not in event
    assert event["reason"] == "invalid_credentials"


def test_audit_redaction_is_per_app(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    private_dir = tmp_path / "private"
    private_dir.mkdir()
    private, _, _ = _make_app(private_dir, log_redact_pii=True)
    plain, _, _ = _make_app(tmp_path, log_redact_pii=False)

    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        for client in (private, plain, private):
            response = client.post(
                "/auth/login",
                json={"email": "nobody@example.com", "password": "longenoughpassword"},
            )
            assert response.status_code == 401

    events = _events(caplog)
    assert [event["email"] for event in events] == [
        "sha256:e788ea2014693dcd",
        "nobody@example.com",
        "sha256:e788ea2014693dcd",
    ]
    assert ["ip" in event for event in events] == [False, True, False]


def test_audit_redaction_applies_after_merging_extras(caplog: pytest.LogCaptureFixture) -> None:
    extra = {
        "old_email": " Old@Example.com ",
        "new_email": " NEW@Example.com ",
        "email": " A@Example.com ",
        "ip": "192.0.2.20",
        "via": "test",
    }
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        log_event("user.email_changed", redact_pii=True, user_id="abc", extra=extra)
    (event,) = _events(caplog)
    assert event["email"] == "sha256:08168cd80dfd534a"
    assert event["old_email"] == "sha256:7eaa9a1d93cc8e36"
    assert event["new_email"] == "sha256:f003050102332743"
    assert "ip" not in event
    assert event["user_id"] == "abc"
    assert event["via"] == "test"
    assert extra["old_email"] == " Old@Example.com "


def test_audit_redaction_allows_absent_pii(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        log_event("admin.logout", redact_pii=True)
        log_event("user.email_changed", redact_pii=True, extra={"old_email": "", "new_email": None})
    logout, email_change = _events(caplog)
    assert not {"email", "old_email", "new_email", "ip"}.intersection(logout)
    assert email_change["old_email"] == ""
    assert email_change["new_email"] is None


def test_cli_audit_redaction_reads_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    db_url = f"sqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setenv("PARBAKED_DATABASE_URL", db_url)
    monkeypatch.setenv("PARBAKED_LOG_REDACT_PII", "true")
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')
    engine = create_engine(db_url)
    apply_migrations(engine)
    with Session(engine) as session:
        session.add(User(email="a@example.com", name="A", password_hash="unused"))
        session.commit()
    engine.dispose()

    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        result = CliRunner().invoke(cli_app, ["users", "approve", "a@example.com", "--no-email"])
    assert result.exit_code == 0, result.output
    (event,) = _events(caplog)
    assert event["event"] == "approve"
    assert event["via"] == "cli"
    assert event["email"] == "sha256:08168cd80dfd534a"
    assert "ip" not in event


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
