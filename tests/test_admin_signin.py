"""Mode-conditional admin auth (#130, v1.3).

Two sign-in paths, picked per-mode (no hybrids):

- **Path A — no-email mode**: shared-password login form. Tested in
  ``test_admin.py`` against the no-email fixture; this file covers
  the inverse (form text + behaviour switch on mode flip).
- **Path B — email mode**: ``admin_email`` is set, the login form
  accepts an email field, submitting the matching address mails a
  one-time magic link, clicking the link drops the admin session
  cookie and lands on the dashboard.

Break-glass: ``parbaked admin signin`` mints the same audience-scoped
token from the CLI for cases where the admin inbox is unreachable.
"""

from __future__ import annotations

import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail

# -------------------- fixtures --------------------


@pytest.fixture
def email_mode_app(tmp_path: Path):
    """Email mode (Path B): ``admin_email`` is set, login form sends a
    magic link. ``admin_password`` is set but should never be read at
    sign-in.
    """
    buf = StringIO()
    config = ParbakedConfig(
        admin_email="ops@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="should-never-be-read",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    return TestClient(app), pb, buf


@pytest.fixture
def no_email_mode_app(tmp_path: Path):
    """No-email mode (Path A): ``admin_email`` unset, login form is the
    shared-password form.
    """
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="legacypassword",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app), pb


def _csrf(client: TestClient) -> str:
    return client.cookies["parbaked_admin_csrf"]


def _signin_url_from_buf(buf: StringIO) -> str:
    """Pull the most recent /auth/admin/signin/<token> URL from the buffer."""
    matches = re.findall(
        r"http://[^/]+/(auth/admin/signin/[A-Za-z0-9._-]+)", buf.getvalue()
    )
    assert matches, f"no admin signin URL in buffer:\n{buf.getvalue()}"
    return "/" + matches[-1]


# -------------------- login form rendering per mode --------------------


def test_email_mode_login_form_asks_for_email(email_mode_app) -> None:
    """Path B: the form has a single ``email`` field, no password input."""
    client, _, _ = email_mode_app
    r = client.get("/auth/admin/login")
    assert r.status_code == 200
    assert 'name="email"' in r.text
    assert 'name="password"' not in r.text
    assert "sign-in link" in r.text.lower()


def test_no_email_mode_login_form_asks_for_password(no_email_mode_app) -> None:
    """Path A: the form has a single ``password`` field, no email input."""
    client, _ = no_email_mode_app
    r = client.get("/auth/admin/login")
    assert r.status_code == 200
    assert 'name="password"' in r.text
    # The shared <input name="email"> form is gone in this mode
    assert 'name="email"' not in r.text


# -------------------- email-mode submit → magic link --------------------


def test_email_mode_submit_matching_email_sends_magic_link(email_mode_app) -> None:
    client, _, buf = email_mode_app
    client.get("/auth/admin/login")  # plant the CSRF cookie
    r = client.post(
        "/auth/admin/login",
        data={"email": "ops@example.com", "_csrf": _csrf(client)},
        follow_redirects=False,
    )
    assert r.status_code == 200
    assert "sign-in link is on its way" in r.text.lower()
    # The magic link landed in the ConsoleEmail buffer for the admin's inbox.
    assert "ops@example.com" in buf.getvalue()
    assert "/auth/admin/signin/" in buf.getvalue()


def test_email_mode_submit_wrong_email_does_not_send(email_mode_app) -> None:
    """Anti-enumeration: typing the wrong address still shows the same
    confirmation page, but no magic link is mailed anywhere."""
    client, _, buf = email_mode_app
    client.get("/auth/admin/login")
    r = client.post(
        "/auth/admin/login",
        data={"email": "attacker@example.com", "_csrf": _csrf(client)},
        follow_redirects=False,
    )
    # Same UX response so the attacker can't enumerate the configured email
    assert r.status_code == 200
    assert "sign-in link is on its way" in r.text.lower()
    # ...but no actual email was sent.
    assert "/auth/admin/signin/" not in buf.getvalue()


def test_email_mode_submit_matches_case_insensitively(email_mode_app) -> None:
    client, _, buf = email_mode_app
    client.get("/auth/admin/login")
    client.post(
        "/auth/admin/login",
        data={"email": "OPS@EXAMPLE.COM", "_csrf": _csrf(client)},
        follow_redirects=False,
    )
    assert "/auth/admin/signin/" in buf.getvalue()


# -------------------- /signin/{token} → session cookie + redirect --------------------


def test_signin_url_sets_admin_cookie_and_redirects(email_mode_app) -> None:
    """Path B end-to-end: submit email → click link → land on dashboard."""
    client, _, buf = email_mode_app
    client.get("/auth/admin/login")
    client.post(
        "/auth/admin/login",
        data={"email": "ops@example.com", "_csrf": _csrf(client)},
        follow_redirects=False,
    )
    signin_url = _signin_url_from_buf(buf)

    # Use a fresh client so the magic-link click isn't conflated with the
    # CSRF cookie planted during the form submit. This is how real users
    # click the link: they open the email on a phone, or after closing the
    # tab — the signin route must work without any prior cookie state.
    fresh = TestClient(client.app)
    r = fresh.get(signin_url, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/admin"
    assert "parbaked_admin_session" in fresh.cookies

    # And the cookie is valid: the dashboard now renders.
    dashboard = fresh.get("/auth/admin")
    assert dashboard.status_code == 200
    assert "parbaked admin" in dashboard.text


def test_signin_url_is_single_audience(email_mode_app) -> None:
    """A session JWT must not be replayable as a signin link, and vice
    versa. The two audiences are isolated.
    """
    from parbaked.auth.tokens import (
        InvalidAdminSigninToken,
        create_admin_session_token,
        verify_admin_signin_token,
    )

    _, pb, _ = email_mode_app
    session_token = create_admin_session_token(pb.config, ttl_hours=12)
    with Session(pb.engine) as s, pytest.raises(InvalidAdminSigninToken):
        verify_admin_signin_token(session_token, pb.config, s)


def test_signin_garbled_token_is_rejected_with_400(email_mode_app) -> None:
    client, _, _ = email_mode_app
    r = client.get("/auth/admin/signin/not-a-real-token", follow_redirects=False)
    assert r.status_code == 400
    assert "parbaked_admin_session" not in client.cookies


def test_signin_expired_token_is_rejected(email_mode_app) -> None:
    """Mint a token then crash forward past its TTL to force expiry."""
    import time

    from parbaked.auth.tokens import create_admin_signin_token

    client, pb, _ = email_mode_app
    # 0-minute TTL → expired the instant it's signed (pyjwt's default
    # leeway is 0 so even a sub-second pause is enough).
    with Session(pb.engine) as s:
        token = create_admin_signin_token(pb.config, s, ttl_minutes=0)
    time.sleep(0.01)
    r = client.get(f"/auth/admin/signin/{token}", follow_redirects=False)
    assert r.status_code == 400


def test_signin_invalid_token_bounce_is_opaque_regardless_of_mode(
    tmp_path: Path,
) -> None:
    """#692 (supersedes #540): the ``/signin/{token}`` bad-token bounce
    no longer renders the login form — it returns the byte-identical
    opaque page used by ``/auth/verify``, ``/auth/approve``, and
    ``/auth/reject``. Same family as #653 / #665. Branch information
    lives in the audit log only.

    The pre-#692 #540 contract (bounce mirrors the /login form's mode
    gate) is intentionally dropped: the operator now reads the opaque
    bounce and clicks back to /login themselves, which is a one-form-
    render trade for closing the admin-tier enumeration surface that
    let an attacker probe the configured mode by hitting
    /auth/admin/signin/<anything> directly.
    """
    config = ParbakedConfig(
        resend_key="re_test_xxx",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="legacypassword",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)

    r = client.get("/auth/admin/signin/not-a-real-token", follow_redirects=False)
    assert r.status_code == 400
    # No form, no CSRF cookie, no mode-distinguishing field.
    assert 'name="password"' not in r.text
    assert 'name="email"' not in r.text
    assert "_csrf" not in r.text
    # The token itself must not be echoed back into the body — that
    # was one shape of the pre-#692 leak (the login-form re-render
    # didn't, but a future drift could).
    assert "not-a-real-token" not in r.text
    # Title matches the canonical opaque template, not "parbaked admin
    # · sign in" (the old form title).
    assert "<title>Link invalid or expired</title>" in r.text
    assert "parbaked admin" not in r.text


def test_signin_invalid_token_and_used_token_responses_are_byte_identical(
    email_mode_app,
) -> None:
    """#692: every InvalidAdminSigninToken branch must produce a
    byte-identical response body — the attacker can't tell apart
    "garbled token" from "valid token already burned" from any other
    sub-reason. Mirrors the byte-identity property #653 / #665
    asserted for /auth/verify and /auth/approve / /auth/reject.
    """
    from parbaked.auth.tokens import create_admin_signin_token

    client, pb, _ = email_mode_app

    # Branch A: structurally garbled token.
    r_garbled = client.get(
        "/auth/admin/signin/not-a-real-token", follow_redirects=False
    )

    # Branch B: valid token, used once successfully, then replayed.
    with Session(pb.engine) as s:
        token = create_admin_signin_token(pb.config, s)
    fresh = TestClient(client.app)
    first = fresh.get(f"/auth/admin/signin/{token}", follow_redirects=False)
    assert first.status_code == 303  # one-shot success
    replay = TestClient(client.app).get(
        f"/auth/admin/signin/{token}", follow_redirects=False
    )

    assert r_garbled.status_code == 400
    assert replay.status_code == 400
    # Byte-identical body — no branch-dependent copy, no echoed token
    # value, no per-request CSRF.
    assert r_garbled.content == replay.content


def test_signin_invalid_token_audit_log_still_differentiates(
    email_mode_app, caplog
) -> None:
    """#692: the public response is opaque, but the audit trail must
    still carry the underlying ``detail`` so an operator can tell
    apart "garbled" vs "replayed" vs "expired" branches. The fix
    flattens HTTP, not telemetry.
    """
    import logging

    client, _, _ = email_mode_app

    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        r = client.get(
            "/auth/admin/signin/not-a-real-token", follow_redirects=False
        )
    assert r.status_code == 400

    fails = [
        rec.__dict__ for rec in caplog.records
        if rec.name == "parbaked.audit"
        and getattr(rec, "event", None) == "admin.signin.fail"
    ]
    assert len(fails) == 1, fails
    assert fails[0]["success"] is False
    # ``extra`` payload still names the branch — opaque on the wire,
    # not in the logs.
    assert fails[0].get("reason") == "invalid_token"
    assert fails[0].get("detail")  # non-empty: pyjwt's failure string


# -------------------- mode switch mid-project --------------------


def test_switching_to_email_mode_flips_login_form_without_db_migration(
    tmp_path: Path,
) -> None:
    """Acceptance criterion (#130): adding ``PARBAKED_ADMIN_EMAIL`` after
    first boot must change the login form on the next restart, with no
    DB migration required — both modes read the same User schema.
    """
    db_path = tmp_path / "pb.db"
    secrets_file = tmp_path / ".parbaked.json"

    # First boot: no-email mode, password form.
    config_a = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app_a = FastAPI()
    Parbaked(
        app_a,
        config=config_a,
        secrets_file=secrets_file,
        database_url=f"sqlite:///{db_path}",
        admin_password="initialpassword",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client_a = TestClient(app_a)
    page_a = client_a.get("/auth/admin/login").text
    assert 'name="password"' in page_a

    # Second boot, same DB + secrets file, ADMIN_EMAIL added — flips
    # to email mode. The DB file is unchanged from the previous boot.
    config_b = ParbakedConfig(
        admin_email="ops@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app_b = FastAPI()
    Parbaked(
        app_b,
        config=config_b,
        secrets_file=secrets_file,
        database_url=f"sqlite:///{db_path}",
        admin_password="initialpassword",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client_b = TestClient(app_b)
    page_b = client_b.get("/auth/admin/login").text
    assert 'name="email"' in page_b
    assert 'name="password"' not in page_b


# -------------------- approval magic links still work --------------------


def test_approval_magic_links_are_unchanged_in_email_mode(email_mode_app) -> None:
    """The approve/reject links sent to the admin's inbox use a different
    audience (``parbaked-approval``) and must keep working as-is.
    """
    client, pb, buf = email_mode_app
    r = client.post(
        "/auth/signup",
        json={
            "email": "user@example.com",
            "name": "U",
            "password": "longenoughpassword",
        },
    )
    user_id = r.json()["user_id"]

    # Click the verify link to surface the user to the admin queue.
    verify_url = "/" + re.search(
        r"http://[^/]+/(auth/verify/\S+)", buf.getvalue()
    ).group(1)
    client.get(verify_url)

    # The admin now has an approve + reject link in the buffer.
    approve_match = re.search(
        r"http://[^/]+/(auth/approve/[A-Za-z0-9._-]+)", buf.getvalue()
    )
    assert approve_match is not None
    approve_url = "/" + approve_match.group(1)
    r = client.get(approve_url)
    assert r.status_code == 200
    assert "Approved" in r.text or "active" in r.text

    # And the user can now log in
    login = client.post(
        "/auth/login",
        json={"email": "user@example.com", "password": "longenoughpassword"},
    )
    assert login.status_code == 200, login.text
    _ = user_id  # silence


# -------------------- parbaked admin signin CLI --------------------


def test_admin_signin_cli_prints_a_working_url(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """``parbaked admin signin`` mints a token with the project's local
    secret and prints the URL. Visiting it logs the admin in.
    """
    import os

    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    # ``admin signin`` requires a ``parbaked.toml`` in cwd (#501) — the
    # guard now fires before any secret resolution to match every other
    # project-scoped CLI command.
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    # Boot a real app so the CLI's load_config() picks up the same secrets.
    config = ParbakedConfig(
        admin_email="ops@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "ops@example.com")

    runner = CliRunner()
    result = runner.invoke(cli_app, ["admin", "signin"])
    assert result.exit_code == 0, result.output
    url_match = re.search(
        r"http://[^/]+/auth/admin/signin/[A-Za-z0-9._-]+", result.output
    )
    assert url_match is not None, f"no URL printed:\n{result.output}"

    # The URL is signed with the same secret the running app verifies
    # against, so visiting it works.
    signin_path = "/" + url_match.group(0).split("://", 1)[1].split("/", 1)[1]
    client = TestClient(app)
    r = client.get(signin_path, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/admin"


def test_admin_signin_cli_errors_when_no_secret_configured(
    tmp_path: Path, monkeypatch
) -> None:
    """Without a secret the CLI can't sign anything — bail with a clear message."""
    import os

    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    # Stub ``parbaked.toml`` so the #501 project-context guard passes
    # and the secret-missing branch — which this test exercises — gets
    # a chance to fire.
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    runner = CliRunner()
    result = runner.invoke(cli_app, ["admin", "signin"])
    assert result.exit_code == 1
    assert "secret" in result.output.lower()


def test_admin_signin_cli_json_success_envelope_matches_mcp(
    tmp_path: Path, monkeypatch
) -> None:
    """``parbaked admin signin --json`` emits the same envelope shape
    the MCP ``tool_admin_signin`` returns on success:
    ``{"ok": true, "url": "...", "valid_minutes": 15}`` — same keys,
    same value types, byte-for-byte interchangeable with the MCP
    surface (#555).

    Locks the CLI/MCP parity goal so a future refactor that diverges
    the envelope shape fails this test before it ships."""
    import json
    import os
    import re

    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    # Boot a real app so the CLI's load_config() picks up the same
    # secrets the MCP tool would — identical to
    # ``test_admin_signin_cli_prints_a_working_url`` above.
    config = ParbakedConfig(
        admin_email="ops@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "ops@example.com")

    runner = CliRunner()
    result = runner.invoke(cli_app, ["admin", "signin", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert isinstance(payload["url"], str)
    assert re.match(
        r"http://[^/]+/auth/admin/signin/[A-Za-z0-9._-]+", payload["url"]
    )
    assert isinstance(payload["valid_minutes"], int)
    assert payload["valid_minutes"] > 0


# -------------------- audit-event accuracy (#206 item 4) --------------------


class _FailingTransport:
    """Stand-in for Resend 403 / bad API key / network blip — raises every send."""

    def send(self, message) -> None:  # noqa: ARG002
        raise RuntimeError("simulated transport failure")


def _audit_records(caplog) -> list[dict]:
    """Return one flat dict per ``parbaked.audit`` LogRecord."""
    return [rec.__dict__ for rec in caplog.records if rec.name == "parbaked.audit"]


def test_admin_signin_request_audit_records_success_when_email_actually_sends(
    email_mode_app, caplog
) -> None:
    """The audit event must mirror what ``safe_send`` returned.

    On a working transport (ConsoleEmail in this fixture) the send
    succeeds, so the audit record carries ``success=True`` and
    ``email_sent=True``. Mirrors the parity the forgot-password
    endpoint already had — #206 item 4.
    """
    import logging

    client, _, _ = email_mode_app
    client.get("/auth/admin/login")
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        r = client.post(
            "/auth/admin/login",
            data={"email": "ops@example.com", "_csrf": _csrf(client)},
            follow_redirects=False,
        )
    assert r.status_code == 200
    requests = [
        rec for rec in _audit_records(caplog) if rec.get("event") == "admin.signin.request"
    ]
    assert len(requests) == 1, _audit_records(caplog)
    assert requests[0]["success"] is True
    assert requests[0].get("matched") is True
    assert requests[0].get("email_sent") is True


def test_admin_signin_request_audit_records_failure_when_transport_breaks(
    tmp_path: Path, caplog
) -> None:
    """When ``safe_send`` returns False (Resend 403, bad key, etc.) the
    audit event must record ``success=False`` and ``email_sent=False``.

    Pre-fix, the call site hardcoded ``success=True`` — an operator
    reading audit logs would see "request succeeded" for a request
    where no email left the building. The user-facing response
    intentionally stays the same generic "If that's the admin
    address..." line to preserve no-enumeration (#206 item 4).
    """
    import logging

    config = ParbakedConfig(
        admin_email="ops@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=_FailingTransport(),
        banner=False,
    )
    client = TestClient(app)
    client.get("/auth/admin/login")
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        r = client.post(
            "/auth/admin/login",
            data={"email": "ops@example.com", "_csrf": _csrf(client)},
            follow_redirects=False,
        )
    # User-facing response is unchanged (no enumeration).
    assert r.status_code == 200
    assert "sign-in link is on its way" in r.text.lower()
    requests = [
        rec for rec in _audit_records(caplog) if rec.get("event") == "admin.signin.request"
    ]
    assert len(requests) == 1, _audit_records(caplog)
    assert requests[0]["success"] is False
    assert requests[0].get("matched") is True
    assert requests[0].get("email_sent") is False
