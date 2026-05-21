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


# -------------------- SQLite FK enforcement (#503) --------------------


def test_sqlite_engine_enables_foreign_keys_pragma(
    secrets_file: Path, db_url: str
) -> None:
    """#503: ``Parbaked.__init__`` wires ``PRAGMA foreign_keys = ON``
    onto every SQLite connection. Without the pragma SQLite parses FK
    constraints but never enforces them — consumer SQLModels using
    ``ondelete='CASCADE'`` would silently no-op and orphan child rows
    on a parent delete. Probe the pragma directly to verify the
    listener fired on this engine's pool.
    """
    from sqlalchemy import text

    _, pb = _build(secrets_file, db_url)
    with pb.engine.connect() as conn:
        result = conn.execute(text("PRAGMA foreign_keys")).scalar()
        assert result == 1, "PRAGMA foreign_keys should be ON for SQLite engines"


def test_sqlite_fk_cascade_actually_fires(
    secrets_file: Path, db_url: str
) -> None:
    """#503: end-to-end — a child row with an ``ON DELETE CASCADE`` FK
    referencing ``users.id`` is deleted when its parent ``User`` row
    is deleted. Pre-fix the cascade was silently no-op'd (the
    constraint was in the schema but the pragma was off), so the
    child row survived parent deletion — exactly the data-leak shape
    the GDPR ``DELETE /auth/me`` contract is supposed to prevent.
    """
    from uuid import uuid4

    from sqlalchemy import text
    from sqlmodel import Session

    from parbaked.auth.models import User, UserStatus

    _, pb = _build(secrets_file, db_url)

    # Create a child table referencing ``users.id`` with cascade via
    # raw DDL — bypassing SQLAlchemy's metadata FK resolver, which
    # would otherwise need the ``users`` Table in the same metadata to
    # render the constraint. The DDL still records the constraint;
    # the runtime question this test answers is whether SQLite
    # enforces it (pragma on) or silently ignores it (pragma off).
    with pb.engine.connect() as conn:
        conn.execute(text(
            "CREATE TABLE pin ("
            " id INTEGER PRIMARY KEY,"
            " user_id TEXT NOT NULL,"
            " url TEXT NOT NULL,"
            " FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE"
            ")"
        ))
        conn.commit()

    user_id = uuid4()
    with Session(pb.engine) as session:
        user = User(
            id=user_id,
            email="cascade@example.com",
            name="cascade",
            password_hash="x",
            status=UserStatus.pending,
        )
        session.add(user)
        session.commit()

    with pb.engine.connect() as conn:
        # SQLAlchemy stores UUIDs on SQLite as 32-char hex (no dashes),
        # so the FK reference must use the same shape — ``str(user_id)``
        # would emit the dashed canonical form and the FK would
        # correctly reject it.
        conn.execute(text(
            "INSERT INTO pin (user_id, url) VALUES (:uid, :url)"
        ), {"uid": user_id.hex, "url": "https://e.com"})
        conn.commit()
        count = conn.execute(text("SELECT COUNT(*) FROM pin")).scalar()
        assert count == 1

    # Delete the user — the child pin row must follow.
    with Session(pb.engine) as session:
        u = session.get(User, user_id)
        session.delete(u)
        session.commit()

    with pb.engine.connect() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM pin")).scalar()
        assert count == 0, "child row should have been cascaded on user delete"
