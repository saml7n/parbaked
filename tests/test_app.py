"""Tests for the ``Parbaked`` one-call setup class."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail


@pytest.fixture
def secrets_file(tmp_path: Path) -> Path:
    return tmp_path / ".parbaked.json"


@pytest.fixture
def db_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'test.db'}"


def _build(secrets_file: Path, db_url: str, **kwargs) -> tuple[FastAPI, Parbaked]:
    app = FastAPI()
    pb = Parbaked(
        app,
        secrets_file=secrets_file,
        database_url=db_url,
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
        **kwargs,
    )
    return app, pb


# -------------------- docstring guards --------------------


def test_parbaked_class_docstring_doesnt_advertise_library_mode() -> None:
    """AGENTS.md says ``parbaked new`` / ``create_app`` is the only entry.

    The class docstring must not contradict that by selling ``Parbaked(app)``
    as the canonical user-facing pattern (issue #137).
    """
    doc = Parbaked.__doc__ or ""
    assert "the only line" not in doc.lower()
    assert "typical usage" not in doc.lower()
    assert "internal" in doc.lower()


# -------------------- smart defaults --------------------


def test_parbaked_with_no_config_generates_and_persists_secrets(
    secrets_file: Path, db_url: str
) -> None:
    _, pb = _build(secrets_file, db_url)
    assert secrets_file.exists()
    stored = json.loads(secrets_file.read_text())
    assert "jwt_secret" in stored
    assert "approval_token_secret" in stored
    assert "admin_password" in stored
    # Reasonable entropy
    assert len(stored["jwt_secret"]) >= 32
    # The instance's config was filled from generated secrets
    assert pb.config.jwt_secret == stored["jwt_secret"]
    assert pb.admin_password == stored["admin_password"]


def test_second_init_reuses_persisted_secrets(secrets_file: Path, db_url: str) -> None:
    _, first = _build(secrets_file, db_url)
    _, second = _build(secrets_file, db_url)
    assert first.config.jwt_secret == second.config.jwt_secret
    assert first.admin_password == second.admin_password


def test_explicit_admin_password_wins(secrets_file: Path, db_url: str) -> None:
    _, pb = _build(secrets_file, db_url, admin_password="hunter2-but-much-longer")
    assert pb.admin_password == "hunter2-but-much-longer"


# -------------------- install behaviour --------------------


def test_signup_works_end_to_end_with_zero_config(
    secrets_file: Path, db_url: str
) -> None:
    app, _ = _build(secrets_file, db_url)
    client = TestClient(app)
    r = client.post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "Alice", "password": "longenoughpassword"},
    )
    assert r.status_code == 201
    assert r.json()["status"] == "pending"


def test_banner_with_console_email_does_not_crash(
    secrets_file: Path, db_url: str, capsys
) -> None:
    """Regression: _print_banner used to AttributeError when not ConsoleEmail."""
    from parbaked import ParbakedConfig

    # admin_email set → email-enabled mode (#74). Without it the banner
    # reports ``disabled (dashboard-only)`` — verified separately in
    # test_no_email_mode.
    config = ParbakedConfig(admin_email="ops@example.com")
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=secrets_file,
        database_url=db_url,
        email=ConsoleEmail(),
        banner=True,
    )
    out = capsys.readouterr().out
    assert "parbaked" in out
    assert "Email out:" in out
    assert "Console" in out


def test_banner_with_resend_email_does_not_crash(
    secrets_file: Path, db_url: str, capsys
) -> None:
    """Regression for v0.5.0: banner crashed when ResendEmail was active because
    the code still referenced the removed smtp_host field."""
    from parbaked import ParbakedConfig
    from parbaked.email import ResendEmail

    config = ParbakedConfig(
        admin_email="a@example.com",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        resend_key="re_test_key",
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=secrets_file,
        database_url=db_url,
        email=ResendEmail(config),
        banner=True,
    )
    out = capsys.readouterr().out
    assert "parbaked" in out
    assert "Resend" in out


def test_health_endpoint(secrets_file: Path, db_url: str) -> None:
    """Smoke test that the kernel mounts /health and returns the documented
    success shape. End-to-end behaviour (DB-fail branch, rate-limit
    exemption) lives in ``tests/test_health.py``.
    """
    app, _ = _build(secrets_file, db_url)
    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "db": "ok"}


def test_install_is_idempotent(secrets_file: Path, db_url: str) -> None:
    app = FastAPI()
    pb = Parbaked(
        secrets_file=secrets_file,
        database_url=db_url,
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    pb.install(app, banner=False)
    pb.install(app, banner=False)  # second call should be a no-op
    client = TestClient(app)
    assert client.get("/auth/admin").status_code in (401, 200)
