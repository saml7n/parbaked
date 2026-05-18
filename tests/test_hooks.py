"""Tests for lifecycle hooks (on_signup / on_verify / on_approve / on_reject)."""

from __future__ import annotations

import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked.app import Parbaked
from parbaked.auth.models import User
from parbaked.email import ConsoleEmail
from tests._admin_helpers import admin_force_session, admin_post


class _Recorder:
    """Captures hook firings + the User passed in."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, User]] = []

    def make(self, name: str):
        def hook(user: User) -> None:
            self.calls.append((name, user))
        return hook


@pytest.fixture
def setup(tmp_path: Path):
    from parbaked import ParbakedConfig

    recorder = _Recorder()
    buf = StringIO()
    config = ParbakedConfig(
        admin_email="admin@example.com",  # required so the approve magic link is generated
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
        on_signup=recorder.make("signup"),
        on_verify=recorder.make("verify"),
        on_approve=recorder.make("approve"),
        on_reject=recorder.make("reject"),
    )
    return TestClient(app), pb, recorder, buf


def _verify_path(buf: StringIO) -> str:
    body = buf.getvalue()
    m = re.search(r"http://[^/]+/auth/verify/\S+", body)
    assert m is not None
    return m.group(0).split("//", 1)[1].split("/", 1)[1]  # strip host, keep /auth/...


def _approve_path(buf: StringIO) -> str:
    body = buf.getvalue()
    m = re.search(r"http://[^/]+/auth/approve/\S+", body)
    assert m is not None
    return "/" + m.group(0).split("//", 1)[1].split("/", 1)[1]


# -------------------- each hook fires at the right time --------------------


def test_on_signup_fires_after_signup(setup) -> None:
    client, _, rec, _ = setup
    client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
    )
    assert [name for name, _ in rec.calls] == ["signup"]
    name, user = rec.calls[0]
    assert user.email == "a@example.com"


def test_on_verify_fires_after_verify_link(setup) -> None:
    client, _, rec, buf = setup
    client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
    )
    verify = _verify_path(buf)
    client.get("/" + verify)
    events = [name for name, _ in rec.calls]
    assert events == ["signup", "verify"]


def test_on_approve_fires_via_magic_link(setup) -> None:
    client, _, rec, buf = setup
    client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
    )
    client.get("/" + _verify_path(buf))
    client.get(_approve_path(buf))
    events = [name for name, _ in rec.calls]
    assert events == ["signup", "verify", "approve"]


def test_on_approve_fires_via_dashboard(setup) -> None:
    client, pb, rec, _ = setup
    s = client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
    )
    user_id = s.json()["user_id"]
    # Fixture has admin_email set → email-mode admin auth (#130). The
    # password login form is gone in that mode, so plant the session
    # cookie directly to test dashboard side-effects in isolation.
    admin_force_session(client, pb.config)
    admin_post(client, f"/auth/admin/{user_id}/approve")
    events = [name for name, _ in rec.calls]
    assert events == ["signup", "approve"]


def test_on_reject_fires_via_dashboard(setup) -> None:
    client, pb, rec, _ = setup
    s = client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
    )
    user_id = s.json()["user_id"]
    admin_force_session(client, pb.config)
    admin_post(client, f"/auth/admin/{user_id}/reject")
    events = [name for name, _ in rec.calls]
    assert events == ["signup", "reject"]


# -------------------- exception isolation --------------------


def test_hook_exception_is_swallowed(tmp_path: Path, caplog) -> None:
    """User code in a hook must not break the auth flow."""
    import logging

    def explode(user: User) -> None:
        raise RuntimeError("user code bug")

    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
        on_signup=explode,
    )
    client = TestClient(app)
    with caplog.at_level(logging.ERROR, logger="parbaked.hooks"):
        r = client.post(
            "/auth/signup",
            json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
        )
    # Signup still succeeded — the hook crash didn't propagate
    assert r.status_code == 201
    # And we logged the exception so it's not silent
    assert any("on_signup" in rec.message for rec in caplog.records)


def test_no_hooks_means_no_calls(tmp_path: Path) -> None:
    """Parbaked() without any hooks is the common case — no errors."""
    app = FastAPI()
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)
    r = client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "A", "password": "longenoughpassword"},
    )
    assert r.status_code == 201
    # Hooks bundle was created internally but all callbacks are None
    assert pb.hooks.on_signup is None


# -------------------- email-failure isolation (Devin Review regression) --------------------
#
# Hooks must fire after DB mutation regardless of whether email.send() raised.
# Caught by Devin Review on #23 — the magic-link path used to skip hooks when
# email failed; the dashboard path didn't. Now both swallow + log + fire hook.


class _ExplodingEmail:
    """EmailTransport that always raises."""

    def send(self, message):
        raise RuntimeError("simulated Resend outage")


def test_on_signup_fires_even_when_email_send_fails(tmp_path: Path) -> None:
    from parbaked import ParbakedConfig

    calls: list[User] = []
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadmin",
        email=_ExplodingEmail(),
        banner=False,
        on_signup=lambda u: calls.append(u),
    )
    client = TestClient(app)
    r = client.post(
        "/auth/signup",
        json={"email": "x@example.com", "name": "X", "password": "longenoughpassword"},
    )
    # Signup still succeeds — the email error is logged, not propagated
    assert r.status_code == 201
    # And the hook fired despite the email failure
    assert len(calls) == 1
    assert calls[0].email == "x@example.com"
