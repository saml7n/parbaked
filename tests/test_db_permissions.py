"""Tests for #805 — ``parbaked.db`` SQLite file chmod 0600.

Pre-fix, SQLite's default umask left the DB file world-readable
(0644). Bcrypt password hashes + user emails + session-revocation
rows were visible to any local user on a shared host (CI runners,
dev boxes with multiple operators, fly.io VMs running additional
sidecar processes). Mirrors the ``.parbaked.json`` 0600 contract
the secrets file already honours.

The fix lives in :func:`parbaked.migrations._runner._harden_sqlite_db_perms`
and runs on every migration pass — both at runtime boot (via
``Parbaked.install``) and on ``parbaked admin migrate``.
"""

from __future__ import annotations

import os
import stat
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')
    yield tmp_path


def test_db_file_chmod_600(project_dir: Path) -> None:
    """``parbaked.db`` lands at 0600 after ``Parbaked.install`` runs.

    Without the fix, the file would inherit the process umask (0644
    on most distros) — readable by any local user. The fix re-chmods
    the file owner-only so secrets at rest match the
    ``.parbaked.json`` 0600 contract.
    """
    db_path = project_dir / "parbaked.db"
    assert not db_path.exists(), "fixture sanity: no DB before Parbaked()"

    app = FastAPI()
    Parbaked(
        app,
        secrets_file=project_dir / ".parbaked.json",
        database_url=f"sqlite:///{db_path}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    # Touch the TestClient so the DB schema is materialised end-to-end
    # the same way a real boot would.
    TestClient(app)

    assert db_path.exists(), "Parbaked.install() should have created the DB"
    mode = stat.S_IMODE(db_path.stat().st_mode)
    assert mode == 0o600, (
        f"parbaked.db chmod regressed (#805): expected 0o600, got {oct(mode)}. "
        "SQLite's default umask leaves the file world-readable; "
        "_harden_sqlite_db_perms should have re-chmod'd it."
    )


def test_db_file_chmod_repaired_on_remigrate(project_dir: Path) -> None:
    """An out-of-band ``chmod 644 parbaked.db`` gets corrected the
    next time migrations run (#805).

    The fix is best-effort and idempotent: it re-applies on every
    ``apply_migrations`` call, so an operator who accidentally widens
    the file's perms (e.g. ``chmod -R 644 /data``) gets the 0600
    correction back on the next boot or ``parbaked admin migrate``.
    """
    from sqlmodel import create_engine

    from parbaked.migrations import apply_migrations

    db_path = project_dir / "parbaked.db"
    app = FastAPI()
    Parbaked(
        app,
        secrets_file=project_dir / ".parbaked.json",
        database_url=f"sqlite:///{db_path}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    TestClient(app)
    assert db_path.exists()

    # Operator widens the perms out-of-band.
    os.chmod(db_path, 0o644)
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o644

    # Next migration pass should re-tighten.
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
    )
    apply_migrations(engine)

    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600, (
        "apply_migrations should re-chmod the SQLite file to 0600 on "
        "every pass so an out-of-band perms widening is self-healing."
    )


def test_db_chmod_skips_memory_url() -> None:
    """``sqlite:///:memory:`` has no on-disk file — the chmod helper
    must be a no-op rather than throwing (#805).
    """
    from sqlmodel import create_engine

    from parbaked.migrations._runner import _harden_sqlite_db_perms

    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}
    )
    # Must not raise.
    _harden_sqlite_db_perms(engine)


def test_db_chmod_skips_non_sqlite() -> None:
    """Non-SQLite dialects own their own at-rest permissions; the
    chmod helper must early-return without touching anything (#805).
    """
    from parbaked.migrations._runner import _harden_sqlite_db_perms

    # Mock the minimum engine surface the helper inspects.
    class _FakeDialect:
        name = "postgresql"

    class _FakeURL:
        database = "parbaked"

    class _FakeEngine:
        dialect = _FakeDialect()
        url = _FakeURL()

    # Must not raise — non-sqlite dialect should early-return.
    _harden_sqlite_db_perms(_FakeEngine())  # type: ignore[arg-type]
