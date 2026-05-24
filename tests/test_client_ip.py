"""Tests for IP capture in audit log records (#28).

The audit log is the forensic record for parbaked deployments. Without an IP
on each event, you can't correlate a brute-force login burst, spot one IP
creating 50 signups, or answer "where did this approval click come from?"
"""

from __future__ import annotations

import logging
import re
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig
from parbaked._clientip import client_ip
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail

# -------------------- _clientip helper --------------------


def _fake_request(headers: dict[str, str] | None = None, client_host: str | None = "1.2.3.4"):
    """Build a duck-typed Request that satisfies the helper's needs."""
    req = MagicMock()
    req.headers = headers or {}
    if client_host is None:
        req.client = None
    else:
        req.client = MagicMock()
        req.client.host = client_host
    return req


def _config(**kwargs) -> ParbakedConfig:
    return ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        **kwargs,
    )


def test_client_ip_prefers_xforwardedfor_when_trust_enabled() -> None:
    req = _fake_request(headers={"x-forwarded-for": "9.9.9.9, 1.1.1.1"}, client_host="10.0.0.1")
    assert client_ip(req, _config(trust_proxy_headers=True)) == "9.9.9.9"


def test_client_ip_strips_whitespace_from_first_hop() -> None:
    req = _fake_request(headers={"x-forwarded-for": "  8.8.8.8 , 1.1.1.1"})
    assert client_ip(req, _config(trust_proxy_headers=True)) == "8.8.8.8"


def test_client_ip_falls_back_to_client_host_without_proxy_header() -> None:
    req = _fake_request(headers={}, client_host="7.7.7.7")
    assert client_ip(req, _config()) == "7.7.7.7"


def test_client_ip_ignores_proxy_header_when_trust_disabled() -> None:
    req = _fake_request(headers={"x-forwarded-for": "9.9.9.9"}, client_host="2.2.2.2")
    assert client_ip(req, _config(trust_proxy_headers=False)) == "2.2.2.2"


def test_client_ip_returns_none_when_no_client_and_no_header() -> None:
    req = _fake_request(headers={}, client_host=None)
    assert client_ip(req, _config()) is None


def test_client_ip_skips_empty_first_hop() -> None:
    """Some proxies stamp a leading empty entry. Don't return ''."""
    req = _fake_request(
        headers={"x-forwarded-for": ", 1.1.1.1"}, client_host="5.5.5.5"
    )
    # Need trust_proxy_headers=True to even consider the header; the bug
    # being pinned is "don't return an empty leftmost", not "use XFF
    # regardless of trust".
    assert client_ip(req, _config(trust_proxy_headers=True)) == "5.5.5.5"


def test_trust_proxy_headers_defaults_to_false() -> None:
    """#134: defaults to safe-for-direct-internet-exposure. Apps deployed
    behind a known proxy (fly.io, Cloudflare, etc.) flip this on
    explicitly — ``parbaked deploy`` does it for the generated fly.toml,
    ``parbaked tunnel`` reminds the operator to do it for cloudflared.
    Default-True was unsafe: raw uvicorn / VPS / direct-port-expose
    deploys would have accepted attacker-supplied XFF in the audit log
    and (post-#131) let attackers spoof the rate-limiter bucket."""
    assert _config().trust_proxy_headers is False


# -------------------- end-to-end via the router --------------------


@pytest.fixture
def setup(tmp_path: Path):
    """No-email mode fixture (Path A in #130). Most tests in this module
    exercise the admin *password* login form because that's the path
    that emits ``admin.login.success`` / ``admin.login.fail`` audit
    events. Tests that need the verify step opt into the email-mode
    fixture below.
    """
    buf = StringIO()
    # End-to-end tests simulate the "behind a trusted proxy" scenario, where
    # X-Forwarded-For should be honoured. Since the default flipped to False
    # in #134, we have to opt in explicitly. (When the header is absent the
    # behaviour is identical either way — only one test below sends XFF.)
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        trust_proxy_headers=True,
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    return TestClient(app), buf


@pytest.fixture
def setup_email_mode(tmp_path: Path):
    """Email-mode variant — keeps the verify step so tests can chase a
    full signup → verify → approve cycle.
    """
    buf = StringIO()
    # Same XFF-trust opt-in as the no-email fixture above — needed for
    # ``test_login_records_xforwardedfor_when_present`` to see the
    # client-supplied X-Forwarded-For after #134 flipped the default.
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        trust_proxy_headers=True,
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


def _audit_events(caplog) -> list[dict]:
    return [
        {**rec.__dict__, "message": rec.getMessage()}
        for rec in caplog.records
        if rec.name == "parbaked.audit"
    ]


def test_signup_records_client_ip(setup, caplog) -> None:
    client, _ = setup
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        client.post(
            "/auth/signup",
            json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
        )
    events = _audit_events(caplog)
    signup = next(e for e in events if e["event"] == "signup")
    # TestClient sets client.host to "testclient" by default
    assert signup.get("ip") == "testclient"


def test_login_failure_records_client_ip(setup, caplog) -> None:
    client, _ = setup
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        client.post(
            "/auth/login",
            json={"email": "nobody@example.com", "password": "longenoughpassword"},
        )
    events = _audit_events(caplog)
    fail = next(e for e in events if e["event"] == "login.fail")
    assert fail.get("ip") == "testclient"


def test_login_records_xforwardedfor_when_present(setup_email_mode, caplog) -> None:
    client, buf, pb = setup_email_mode
    # Create + approve a user so we can hit the success path
    signup = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]
    body = buf.getvalue()
    verify_path = "/" + re.search(r"http://[^/]+/(auth/verify/\S+)", body).group(1)
    client.get(verify_path)
    from tests._admin_helpers import admin_force_session, admin_post
    # email-mode admin auth (#130) — drop the cookie in directly.
    admin_force_session(client, pb.config)
    admin_post(client, f"/auth/admin/{user_id}/approve")

    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        client.post(
            "/auth/login",
            json={"email": "u@example.com", "password": "longenoughpassword"},
            headers={"X-Forwarded-For": "203.0.113.7, 10.0.0.1"},
        )
    events = _audit_events(caplog)
    success = next(e for e in events if e["event"] == "login.success")
    assert success.get("ip") == "203.0.113.7"


def test_admin_login_records_client_ip(setup, caplog) -> None:
    client, _ = setup
    from tests._admin_helpers import admin_login
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        admin_login(client)
    events = _audit_events(caplog)
    ok = next(e for e in events if e["event"] == "admin.login.success")
    assert ok.get("ip") == "testclient"


def test_admin_login_failure_records_client_ip(setup, caplog) -> None:
    client, _ = setup
    from tests._admin_helpers import admin_login
    with caplog.at_level(logging.INFO, logger="parbaked.audit"):
        admin_login(client, "wrong")
    events = _audit_events(caplog)
    fail = next(e for e in events if e["event"] == "admin.login.fail")
    assert fail.get("ip") == "testclient"


# -------------------- #794: startup warning for trust_proxy_headers --------------------


def _build_for_warning_test(
    tmp_path: Path, trust_proxy_headers: bool
) -> Parbaked:
    """Minimal Parbaked build for exercising the startup-warning path.

    No-email mode, banner off, explicit secrets — the only knob under
    test is ``trust_proxy_headers``.
    """
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        trust_proxy_headers=trust_proxy_headers,
    )
    return Parbaked(
        FastAPI(),
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )


def test_trust_proxy_headers_true_emits_startup_warning(
    tmp_path: Path, capsys
) -> None:
    """#794: flipping ``trust_proxy_headers=True`` must trigger a one-shot
    stderr WARN at boot. Pre-fix, the knob could be flipped on with no
    warning, and any deploy whose upstream proxy APPENDS XFF (Fly's
    edge, plenty of off-the-shelf reverse-proxy configs) would silently
    allow IP-spoofing via ``X-Forwarded-For`` and bypass per-IP rate
    limits + audit trails.
    """
    _build_for_warning_test(tmp_path, trust_proxy_headers=True)
    err = capsys.readouterr().err
    assert "PARBAKED_TRUST_PROXY_HEADERS" in err
    assert "dangerous" in err.lower()


def test_trust_proxy_headers_false_no_warning(tmp_path: Path, capsys) -> None:
    """Safe default — no boot noise when ``trust_proxy_headers=False``."""
    _build_for_warning_test(tmp_path, trust_proxy_headers=False)
    err = capsys.readouterr().err
    assert "PARBAKED_TRUST_PROXY_HEADERS" not in err
    assert "X-Forwarded-For" not in err


def test_trust_proxy_headers_warning_includes_xff_explanation(
    tmp_path: Path, capsys
) -> None:
    """The warning text must name the append-vs-overwrite trap and call
    out Fly so operators can connect the knob to the actual failure
    mode (#726 reproducer: 30/30 brute-force attempts succeeded by
    rotating XFF). Pure prose / banner without the explanation would
    leave the operator no better off than the silent-default state.
    """
    _build_for_warning_test(tmp_path, trust_proxy_headers=True)
    err = capsys.readouterr().err
    # Names the header so a grep for XFF turns this up.
    assert "X-Forwarded-For" in err
    # Names the failure mode — append vs overwrite — so the operator
    # can check their own proxy's behaviour.
    assert "APPEND" in err.upper()
    assert "OVERWRITE" in err.upper()
    # References Fly / #726 so the reader can find the empirical
    # reproducer and history.
    assert "Fly" in err or "#726" in err
