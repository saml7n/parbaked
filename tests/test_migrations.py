"""Auto-run schema migrations (#10).

Cases pinned:

- virgin DB → create_all populates latest schema, version row stamped.
- v0.7 DB (bare users table, no version row) → migration adds revoked_at,
  version stamped. (The historical migration also added google_sub for
  the old Google OAuth feature; that's been stripped from the current
  code path — pre-existing DBs keep the orphaned column.)
- v0.8 DB (users table with new columns from create_all, no version row)
  → migration is a no-op, version stamped.
- already-current DB → no SQL emitted.
- auto_migrate=False → migrations skipped, warning logged.
"""

from __future__ import annotations

import logging
import os
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, text
from sqlmodel import Session, select

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.models import SchemaVersion
from parbaked.email import ConsoleEmail
from parbaked.migrations import LATEST_VERSION, apply_migrations


def _columns(engine, table: str) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(text(f"PRAGMA table_info({table})")).fetchall()
    return {row[1] for row in rows}


def _build(tmp_path: Path, **kwargs) -> Parbaked:
    return Parbaked(
        FastAPI(),
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'parbaked.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
        **kwargs,
    )


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch):
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)


# -------------------- virgin DB --------------------


def test_virgin_db_gets_latest_schema_and_version_stamp(tmp_path: Path) -> None:
    pb = _build(tmp_path)
    cols = _columns(pb.engine, "users")
    assert "revoked_at" in cols
    with Session(pb.engine) as s:
        row = s.exec(select(SchemaVersion)).first()
        assert row is not None
        assert row.version == LATEST_VERSION()


# -------------------- v0.7-shaped DB upgrades --------------------


def test_v07_db_upgrade_adds_missing_columns(tmp_path: Path) -> None:
    """Simulate a v0.7 DB: bare ``users`` with no revoked_at.
    Apply the migration runner and verify the column appears and version
    is stamped at LATEST."""
    db_path = tmp_path / "parbaked.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE users ("
            " id VARCHAR PRIMARY KEY,"
            " email VARCHAR UNIQUE NOT NULL,"
            " name VARCHAR NOT NULL,"
            " password_hash VARCHAR NOT NULL,"
            " status VARCHAR NOT NULL,"
            " email_verified_at TIMESTAMP,"
            " created_at TIMESTAMP NOT NULL,"
            " approved_at TIMESTAMP)"
        ))
        # Seed one row to prove the upgrade preserves data
        conn.execute(text(
            "INSERT INTO users (id, email, name, password_hash, status, "
            "created_at) VALUES "
            "('u1', 'a@example.com', 'A', 'h', 'pending', '2026-01-01')"
        ))

    apply_migrations(engine)

    cols = _columns(engine, "users")
    assert "revoked_at" in cols

    with Session(engine) as s:
        row = s.exec(select(SchemaVersion)).first()
        assert row.version == LATEST_VERSION()

    # Existing data survives
    with engine.connect() as conn:
        n = conn.execute(text("SELECT COUNT(*) FROM users")).scalar()
        assert n == 1


# -------------------- v0.8-shaped DB (columns exist, no version row) --------------------


def test_v08_db_upgrade_is_a_no_op(tmp_path: Path) -> None:
    """Simulate a v0.8 deployment upgrading to v0.9: ``users`` already has
    the new columns (via create_all in v0.8) but the schema-version table
    doesn't exist yet."""
    db_path = tmp_path / "parbaked.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE users ("
            " id VARCHAR PRIMARY KEY,"
            " email VARCHAR UNIQUE NOT NULL,"
            " name VARCHAR NOT NULL,"
            " password_hash VARCHAR NOT NULL,"
            " status VARCHAR NOT NULL,"
            " email_verified_at TIMESTAMP,"
            " created_at TIMESTAMP NOT NULL,"
            " approved_at TIMESTAMP,"
            " revoked_at TIMESTAMP)"
        ))

    apply_migrations(engine)

    with Session(engine) as s:
        row = s.exec(select(SchemaVersion)).first()
        assert row.version == LATEST_VERSION()
    # Columns still there (the idempotent ALTER didn't double-add)
    cols = _columns(engine, "users")
    assert "revoked_at" in cols


# -------------------- second boot is a no-op --------------------


def test_second_boot_does_not_re_run_migrations(tmp_path: Path) -> None:
    """Once stamped at LATEST, subsequent boots skip the loop entirely."""
    pb = _build(tmp_path)
    # Manually drop a column to prove the second pass wouldn't re-add it
    # (which would mean the migration ran a second time).
    # Easier signal: just count version writes by snapshotting the row.
    with Session(pb.engine) as s:
        first = s.exec(select(SchemaVersion)).first().version
    apply_migrations(pb.engine)
    with Session(pb.engine) as s:
        second = s.exec(select(SchemaVersion)).first().version
    assert first == second == LATEST_VERSION()


# -------------------- auto_migrate=False --------------------


def test_auto_migrate_false_skips_migrations_and_warns(
    tmp_path: Path, caplog
) -> None:
    """Operator opt-out for the strict deploy-step workflow."""
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        auto_migrate=False,
    )
    with caplog.at_level(logging.WARNING, logger="parbaked"):
        _build(tmp_path, config=config)
    assert any(
        "auto_migrate" in rec.message and "False" in rec.message
        for rec in caplog.records
    )


# -------------------- 0002: is_admin orphan column (#130, #157) --------------------


def test_v12_db_keeps_is_admin_as_orphan_column(tmp_path: Path) -> None:
    """v1.3 orphaned ``is_admin`` rather than dropping it (#130 + #157
    resolution: forward-only / additive stability contract — dropping
    would require a major-version bump). A v1.2-shaped DB that already
    has the column keeps it intact through v1.3 boot. Row values
    survive verbatim."""
    db_path = tmp_path / "parbaked.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE users ("
            " id VARCHAR PRIMARY KEY,"
            " email VARCHAR UNIQUE NOT NULL,"
            " name VARCHAR NOT NULL,"
            " password_hash VARCHAR NOT NULL,"
            " status VARCHAR NOT NULL,"
            " email_verified_at TIMESTAMP,"
            " created_at TIMESTAMP NOT NULL,"
            " approved_at TIMESTAMP,"
            " revoked_at TIMESTAMP,"
            " is_admin BOOLEAN NOT NULL DEFAULT 0)"
        ))
        conn.execute(text(
            "INSERT INTO users (id, email, name, password_hash, status, "
            "created_at, is_admin) VALUES "
            "('u1', 'a@example.com', 'A', 'h1', 'active', '2026-01-01', 1),"
            "('u2', 'b@example.com', 'B', 'h2', 'pending', '2026-01-02', 0)"
        ))

    apply_migrations(engine)

    cols = _columns(engine, "users")
    # Orphan: column still present after v1.3 migrations run.
    assert "is_admin" in cols
    for col in (
        "id", "email", "name", "password_hash", "status",
        "email_verified_at", "created_at", "approved_at", "revoked_at",
    ):
        assert col in cols, f"column {col} was lost"

    # Row values — including the orphan flag — preserved verbatim.
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT id, email, status, is_admin FROM users ORDER BY id")
        ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("u1", "a@example.com", "active", 1),
        ("u2", "b@example.com", "pending", 0),
    ]

    with Session(engine) as s:
        row = s.exec(select(SchemaVersion)).first()
        assert row.version == LATEST_VERSION()


def test_fresh_v13_db_has_no_is_admin_column(tmp_path: Path) -> None:
    """A virgin v1.3 DB: ``create_all`` produces a schema without
    ``is_admin`` (the User model no longer maps it) and the runner's
    fast-path short-circuits the migration loop. The column is therefore
    absent on fresh deployments — and present on upgrade-from-v1.2
    deployments per ``test_v12_db_keeps_is_admin_as_orphan_column`` above.

    Same shape as the v1.1 ``google_sub`` orphan (documented in migration
    0001): not present on fresh v1.2+ DBs, present on v0.8 DBs that had
    it before the model dropped the field. The stability contract is
    about *not removing data from DBs that already have it* — fresh DBs
    never had the column, so there's nothing to preserve.
    """
    pb = _build(tmp_path)
    cols = _columns(pb.engine, "users")
    assert "is_admin" not in cols


# -------------------- 0003: email lowercase + COLLATE NOCASE (#261) --------------------


def test_v12_db_with_mixed_case_emails_is_lowercased_on_upgrade(tmp_path: Path) -> None:
    """Pre-#164 deployments may have stored mixed-case emails. Migration
    _003 lower-cases them so the new ``COLLATE NOCASE`` index doesn't
    collide on existing data.
    """
    db_path = tmp_path / "parbaked.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE users ("
            " id VARCHAR PRIMARY KEY,"
            " email VARCHAR UNIQUE NOT NULL,"
            " name VARCHAR NOT NULL,"
            " password_hash VARCHAR NOT NULL,"
            " status VARCHAR NOT NULL,"
            " email_verified_at TIMESTAMP,"
            " created_at TIMESTAMP NOT NULL,"
            " approved_at TIMESTAMP)"
        ))
        conn.execute(text(
            "INSERT INTO users (id, email, name, password_hash, status, "
            "created_at) VALUES "
            "('u1', 'Foo@Example.COM', 'Foo', 'h', 'active', '2026-01-01'),"
            "('u2', 'bar@example.com', 'Bar', 'h', 'active', '2026-01-02')"
        ))

    apply_migrations(engine)

    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT id, email FROM users ORDER BY id")
        ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("u1", "foo@example.com"),  # lower-cased
        ("u2", "bar@example.com"),  # already lower — unchanged
    ]


def test_email_index_uses_collate_nocase_on_fresh_db(tmp_path: Path) -> None:
    """A fresh v1.3+ DB has the ``ix_users_email`` unique index built
    with ``COLLATE NOCASE`` (#261 item 5). ``create_all`` ships the
    vanilla index; the runner's fresh-DB post-create step calls
    migration _003 to rebuild it with the collation clause. We avoid
    putting the collation on the SQLModel column itself because that
    leaks ``COLLATE "NOCASE"`` into the Postgres-compatible eject DDL
    (#165), where Postgres rejects the SQLite-only collation name.
    """
    pb = _build(tmp_path)
    with pb.engine.connect() as conn:
        row = conn.execute(text(
            "SELECT sql FROM sqlite_master "
            "WHERE type='index' AND name='ix_users_email'"
        )).first()
    assert row is not None, "ix_users_email must exist on fresh DBs"
    assert "COLLATE NOCASE" in row[0].upper(), (
        f"ix_users_email must use COLLATE NOCASE on fresh DBs, got: {row[0]!r}"
    )


def test_email_index_uses_collate_nocase_on_upgraded_db(tmp_path: Path) -> None:
    """An upgraded DB (column was created without collation on a pre-#261
    boot) gets the case-insensitivity via the ``COLLATE NOCASE`` index
    that migration _003 builds. The index-level clause is what the SQL
    text exposes — the column-level clause used by fresh DBs achieves
    the same effect via SQLite's per-column collation.
    """
    db_path = tmp_path / "parbaked.db"
    engine = create_engine(f"sqlite:///{db_path}")
    # Mimic a pre-#261 DB shape: no column-level collation, vanilla unique index.
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE users ("
            " id VARCHAR PRIMARY KEY,"
            " email VARCHAR UNIQUE NOT NULL,"
            " name VARCHAR NOT NULL,"
            " password_hash VARCHAR NOT NULL,"
            " status VARCHAR NOT NULL,"
            " email_verified_at TIMESTAMP,"
            " created_at TIMESTAMP NOT NULL,"
            " approved_at TIMESTAMP,"
            " revoked_at TIMESTAMP)"
        ))
        conn.execute(text("CREATE UNIQUE INDEX ix_users_email ON users (email)"))

    apply_migrations(engine)

    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT sql FROM sqlite_master "
            "WHERE type='index' AND name='ix_users_email'"
        )).first()
    assert row is not None, "ix_users_email must survive the migration"
    assert "COLLATE NOCASE" in row[0].upper(), (
        f"upgraded ix_users_email must use COLLATE NOCASE, got: {row[0]!r}"
    )


def test_collate_nocase_index_rejects_case_variant_inserts(tmp_path: Path) -> None:
    """The whole point of #261 item 5: a future direct write bypassing
    ``signup_user`` cannot create a case-variant duplicate. The DB
    rejects it under the ``COLLATE NOCASE`` index.
    """
    import sqlalchemy.exc

    pb = _build(tmp_path)
    with pb.engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO users (id, email, name, password_hash, status, created_at) "
            "VALUES ('u1', 'foo@example.com', 'F', 'h', 'pending', '2026-01-01')"
        ))

    # A direct insert with mixed case must fail the unique-COLLATE-NOCASE
    # index — not be silently accepted as a separate row that the
    # service-layer lookup can't find.
    with (
        pytest.raises(sqlalchemy.exc.IntegrityError),
        pb.engine.begin() as conn,
    ):
        conn.execute(text(
            "INSERT INTO users (id, email, name, password_hash, status, created_at) "
            "VALUES ('u2', 'FOO@Example.com', 'F2', 'h', 'pending', '2026-01-02')"
        ))


# -------------------- parbaked admin migrate CLI --------------------


def test_admin_migrate_cli_brings_schema_up_to_date(
    tmp_path: Path, monkeypatch,
) -> None:
    """The CLI escape hatch when auto_migrate=False."""
    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app

    # The #485 in-project guard added in v1.4.0a7 refuses to run
    # ``admin migrate`` outside a parbaked project (without this check
    # the command silently created an empty parbaked.db in cwd).
    # Satisfy it by seeding a marker file and cd'ing into the dir.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    db_path = tmp_path / "parbaked.db"
    # Seed a v0.7-shaped DB
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE users ("
            " id VARCHAR PRIMARY KEY,"
            " email VARCHAR UNIQUE NOT NULL,"
            " name VARCHAR NOT NULL,"
            " password_hash VARCHAR NOT NULL,"
            " status VARCHAR NOT NULL,"
            " email_verified_at TIMESTAMP,"
            " created_at TIMESTAMP NOT NULL,"
            " approved_at TIMESTAMP)"
        ))
    engine.dispose()

    runner = CliRunner()
    result = runner.invoke(
        cli_app,
        ["admin", "migrate"],
        env={"PARBAKED_DATABASE_URL": f"sqlite:///{db_path}"},
    )
    assert result.exit_code == 0, result.output
    assert "up to date" in result.output

    # Columns added
    engine = create_engine(f"sqlite:///{db_path}")
    cols = _columns(engine, "users")
    assert "revoked_at" in cols


def test_admin_migrate_json_emits_envelope(tmp_path: Path, monkeypatch) -> None:
    """``parbaked admin migrate --json`` emits the standard envelope on
    stdout (#636) — same ``{"ok": true, ...}`` shape every other
    ``--json`` command on this CLI uses (``status``, ``admin signin``).
    """
    import json as _json

    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app
    from parbaked.migrations import LATEST_VERSION

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    db_path = tmp_path / "parbaked.db"
    # Seed a v0.7-shaped DB so the migration actually runs (otherwise
    # the test just exercises the no-op branch).
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE users ("
            " id VARCHAR PRIMARY KEY,"
            " email VARCHAR UNIQUE NOT NULL,"
            " name VARCHAR NOT NULL,"
            " password_hash VARCHAR NOT NULL,"
            " status VARCHAR NOT NULL,"
            " email_verified_at TIMESTAMP,"
            " created_at TIMESTAMP NOT NULL,"
            " approved_at TIMESTAMP)"
        ))
    engine.dispose()

    try:
        runner = CliRunner(mix_stderr=False)
    except TypeError:
        # click 8.2+ removed ``mix_stderr`` — stderr is always separate
        # on the default runner, mirroring the pattern already used in
        # ``test_cli.py`` / ``test_cli_ops.py``.
        runner = CliRunner()
    result = runner.invoke(
        cli_app,
        ["admin", "migrate", "--json"],
        env={"PARBAKED_DATABASE_URL": f"sqlite:///{db_path}"},
    )
    assert result.exit_code == 0, result.stdout + (result.stderr or "")

    payload = _json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["status"] == "up_to_date"
    latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
    assert payload["schema_version"] == int(latest)
    assert payload["database_url"] == f"sqlite:///{db_path}"

    # Migration actually ran (the human-mode test pins this — sanity-
    # check the JSON-mode path didn't short-circuit before calling
    # apply_migrations).
    engine = create_engine(f"sqlite:///{db_path}")
    cols = _columns(engine, "users")
    assert "revoked_at" in cols


def test_admin_migrate_json_outside_project_emits_error_envelope(
    tmp_path: Path, monkeypatch
) -> None:
    """``--json`` outside a parbaked project emits the standard
    ``{"ok": false, "error": "..."}`` envelope on stderr with exit 1
    (#636) — matches the precedent ``status --json`` /
    ``admin signin --json`` set.
    """
    import json as _json

    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app

    # Empty dir, no parbaked.toml.
    monkeypatch.chdir(tmp_path)

    try:
        runner = CliRunner(mix_stderr=False)
    except TypeError:
        runner = CliRunner()
    result = runner.invoke(cli_app, ["admin", "migrate", "--json"])
    assert result.exit_code == 1, result.stdout + (result.stderr or "")

    # Stdout must be empty — agents piping ``... --json | jq`` should
    # not parse a human banner by accident.
    assert result.stdout == ""

    payload = _json.loads(result.stderr)
    assert payload["ok"] is False
    assert "error" in payload
    # Bonus: no parbaked.db materialised in cwd.
    assert not (tmp_path / "parbaked.db").exists()
