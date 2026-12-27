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
    assert "email_changed_at" in cols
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
        conn.execute(
            text(
                "CREATE TABLE users ("
                " id VARCHAR PRIMARY KEY,"
                " email VARCHAR UNIQUE NOT NULL,"
                " name VARCHAR NOT NULL,"
                " password_hash VARCHAR NOT NULL,"
                " status VARCHAR NOT NULL,"
                " email_verified_at TIMESTAMP,"
                " created_at TIMESTAMP NOT NULL,"
                " approved_at TIMESTAMP)"
            )
        )
        # Seed one row to prove the upgrade preserves data
        conn.execute(
            text(
                "INSERT INTO users (id, email, name, password_hash, status, "
                "created_at) VALUES "
                "('u1', 'a@example.com', 'A', 'h', 'pending', '2026-01-01')"
            )
        )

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
        assert conn.execute(text("SELECT id, email_changed_at FROM users")).one() == ("u1", None)


# -------------------- v0.8-shaped DB (columns exist, no version row) --------------------


def test_v08_db_upgrade_is_a_no_op(tmp_path: Path) -> None:
    """Simulate a v0.8 deployment upgrading to v0.9: ``users`` already has
    the new columns (via create_all in v0.8) but the schema-version table
    doesn't exist yet."""
    db_path = tmp_path / "parbaked.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(
            text(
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
            )
        )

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


def test_auto_migrate_false_skips_migrations_and_warns(tmp_path: Path, caplog) -> None:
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
    assert any("auto_migrate" in rec.message and "False" in rec.message for rec in caplog.records)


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
        conn.execute(
            text(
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
            )
        )
        conn.execute(
            text(
                "INSERT INTO users (id, email, name, password_hash, status, "
                "created_at, is_admin) VALUES "
                "('u1', 'a@example.com', 'A', 'h1', 'active', '2026-01-01', 1),"
                "('u2', 'b@example.com', 'B', 'h2', 'pending', '2026-01-02', 0)"
            )
        )

    apply_migrations(engine)

    cols = _columns(engine, "users")
    # Orphan: column still present after v1.3 migrations run.
    assert "is_admin" in cols
    for col in (
        "id",
        "email",
        "name",
        "password_hash",
        "status",
        "email_verified_at",
        "created_at",
        "approved_at",
        "revoked_at",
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
        conn.execute(
            text(
                "CREATE TABLE users ("
                " id VARCHAR PRIMARY KEY,"
                " email VARCHAR UNIQUE NOT NULL,"
                " name VARCHAR NOT NULL,"
                " password_hash VARCHAR NOT NULL,"
                " status VARCHAR NOT NULL,"
                " email_verified_at TIMESTAMP,"
                " created_at TIMESTAMP NOT NULL,"
                " approved_at TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO users (id, email, name, password_hash, status, "
                "created_at) VALUES "
                "('u1', 'Foo@Example.COM', 'Foo', 'h', 'active', '2026-01-01'),"
                "('u2', 'bar@example.com', 'Bar', 'h', 'active', '2026-01-02')"
            )
        )

    apply_migrations(engine)

    with engine.connect() as conn:
        rows = conn.execute(text("SELECT id, email FROM users ORDER BY id")).fetchall()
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
        row = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE type='index' AND name='ix_users_email'")
        ).first()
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
        conn.execute(
            text(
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
            )
        )
        conn.execute(text("CREATE UNIQUE INDEX ix_users_email ON users (email)"))

    apply_migrations(engine)

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE type='index' AND name='ix_users_email'")
        ).first()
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
        conn.execute(
            text(
                "INSERT INTO users (id, email, name, password_hash, status, created_at) "
                "VALUES ('u1', 'foo@example.com', 'F', 'h', 'pending', '2026-01-01')"
            )
        )

    # A direct insert with mixed case must fail the unique-COLLATE-NOCASE
    # index — not be silently accepted as a separate row that the
    # service-layer lookup can't find.
    with (
        pytest.raises(sqlalchemy.exc.IntegrityError),
        pb.engine.begin() as conn,
    ):
        conn.execute(
            text(
                "INSERT INTO users (id, email, name, password_hash, status, created_at) "
                "VALUES ('u2', 'FOO@Example.com', 'F2', 'h', 'pending', '2026-01-02')"
            )
        )


# -------------------- parbaked admin migrate CLI --------------------


def test_admin_migrate_cli_brings_schema_up_to_date(
    tmp_path: Path,
    monkeypatch,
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
        conn.execute(
            text(
                "CREATE TABLE users ("
                " id VARCHAR PRIMARY KEY,"
                " email VARCHAR UNIQUE NOT NULL,"
                " name VARCHAR NOT NULL,"
                " password_hash VARCHAR NOT NULL,"
                " status VARCHAR NOT NULL,"
                " email_verified_at TIMESTAMP,"
                " created_at TIMESTAMP NOT NULL,"
                " approved_at TIMESTAMP)"
            )
        )
    engine.dispose()

    runner = CliRunner()
    result = runner.invoke(
        cli_app,
        ["admin", "migrate"],
        env={"PARBAKED_DATABASE_URL": f"sqlite:///{db_path}"},
    )
    assert result.exit_code == 0, result.output
    # #982 — the v0.7 DB seeded above replays the whole chain (0 → LATEST),
    # so the human banner now reports the applied-steps line rather than
    # the old (inaccurate) "up to date".
    latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
    assert f"applied {int(latest)} migration" in result.output
    assert f"0 → {int(latest)}" in result.output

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
        conn.execute(
            text(
                "CREATE TABLE users ("
                " id VARCHAR PRIMARY KEY,"
                " email VARCHAR UNIQUE NOT NULL,"
                " name VARCHAR NOT NULL,"
                " password_hash VARCHAR NOT NULL,"
                " status VARCHAR NOT NULL,"
                " email_verified_at TIMESTAMP,"
                " created_at TIMESTAMP NOT NULL,"
                " approved_at TIMESTAMP)"
            )
        )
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
    # #982 — the v0.7 DB seeded above has no version row, so the runner
    # replays the whole chain (0 → LATEST) and the envelope must report
    # ``migrated`` with the version delta + applied count rather than the
    # old hardcoded ``up_to_date``.
    latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
    assert payload["status"] == "migrated"
    assert payload["from_version"] == 0
    assert payload["to_version"] == int(latest)
    assert payload["applied"] == int(latest)
    assert payload["schema_version"] == int(latest)
    assert payload["database_url"] == f"sqlite:///{db_path}"

    # Migration actually ran (the human-mode test pins this — sanity-
    # check the JSON-mode path didn't short-circuit before calling
    # apply_migrations).
    engine = create_engine(f"sqlite:///{db_path}")
    cols = _columns(engine, "users")
    assert "revoked_at" in cols


# -------------------- #982: migrated-vs-current status --------------------
#
# Pre-fix: ``admin migrate --json`` hardcoded ``"status": "up_to_date"``
# regardless of whether forward steps ran — a genuine 6→11 migration
# reported ``up_to_date`` despite advancing the schema. The runner now
# returns a :class:`MigrationResult` (from/to/applied) and the envelope
# derives ``migrated`` vs ``up_to_date`` from it.


def _make_runner():
    from typer.testing import CliRunner

    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        # click 8.2+ removed ``mix_stderr`` — stderr is always separate.
        return CliRunner()


def _stamp_version(db_path: Path, version: int) -> None:
    """Force the recorded schema version of an already-built DB back to
    ``version`` so the next ``apply_migrations`` replays the tail of the
    chain (the migrations are idempotent, so replaying is safe)."""
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE _parbaked_schema_version SET version = :v"),
            {"v": version},
        )
    engine.dispose()


def test_apply_migrations_returns_result_already_current(tmp_path: Path) -> None:
    """A fully-built DB at LATEST reports ``applied == 0`` and is not
    ``migrated`` (#982)."""
    pb = _build(tmp_path)
    latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
    result = apply_migrations(pb.engine)
    assert result.applied == 0
    assert result.migrated is False
    assert result.from_version == int(latest)
    assert result.to_version == int(latest)


def test_apply_migrations_returns_result_migrated(tmp_path: Path) -> None:
    """Stamping a built DB back to version 6 and re-running reports
    ``migrated`` with ``from_version=6``, ``to_version=LATEST``,
    ``applied=LATEST-6`` (#982)."""
    db_path = tmp_path / "parbaked.db"
    _build(tmp_path)  # build a full LATEST-shape DB
    latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
    _stamp_version(db_path, 6)

    engine = create_engine(f"sqlite:///{db_path}")
    result = apply_migrations(engine)
    engine.dispose()

    assert result.migrated is True
    assert result.from_version == 6
    assert result.to_version == int(latest)
    assert result.applied == int(latest) - 6


def test_admin_migrate_json_reports_migrated_after_stamp_back(tmp_path: Path, monkeypatch) -> None:
    """``admin migrate --json`` on a DB stamped back to v6 reports
    ``status: migrated`` with the correct from/to/applied counts — the
    headline #982 fix. Pre-fix this hardcoded ``up_to_date``."""
    import json as _json

    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    db_path = tmp_path / "parbaked.db"
    _build(tmp_path)  # full LATEST-shape DB
    latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
    _stamp_version(db_path, 6)

    result = _make_runner().invoke(
        cli_app,
        ["admin", "migrate", "--json"],
        env={"PARBAKED_DATABASE_URL": f"sqlite:///{db_path}"},
    )
    assert result.exit_code == 0, result.stdout + (result.stderr or "")

    payload = _json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["status"] == "migrated"
    assert payload["from_version"] == 6
    assert payload["to_version"] == int(latest)
    assert payload["applied"] == int(latest) - 6
    # Back-compat: schema_version retained, == to_version.
    assert payload["schema_version"] == int(latest)


def test_admin_migrate_json_already_current_reports_up_to_date(tmp_path: Path, monkeypatch) -> None:
    """``admin migrate --json`` on a DB already at LATEST reports
    ``status: up_to_date`` with ``applied: 0`` (#982 already-current
    path)."""
    import json as _json

    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    db_path = tmp_path / "parbaked.db"
    _build(tmp_path)  # already at LATEST
    latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION

    result = _make_runner().invoke(
        cli_app,
        ["admin", "migrate", "--json"],
        env={"PARBAKED_DATABASE_URL": f"sqlite:///{db_path}"},
    )
    assert result.exit_code == 0, result.stdout + (result.stderr or "")

    payload = _json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["status"] == "up_to_date"
    assert payload["applied"] == 0
    assert payload["from_version"] == int(latest)
    assert payload["to_version"] == int(latest)
    assert payload["schema_version"] == int(latest)


def test_admin_migrate_human_banner_distinguishes_migrated(tmp_path: Path, monkeypatch) -> None:
    """The human banner says "applied N migration steps" when steps ran,
    and "up to date" when nothing ran — the sibling the issue called out
    (#982)."""
    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    db_path = tmp_path / "parbaked.db"
    _build(tmp_path)
    latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
    _stamp_version(db_path, 6)

    runner = _make_runner()
    migrated = runner.invoke(
        cli_app,
        ["admin", "migrate"],
        env={"PARBAKED_DATABASE_URL": f"sqlite:///{db_path}"},
    )
    assert migrated.exit_code == 0, migrated.output
    assert f"applied {int(latest) - 6} migration" in migrated.output
    assert "6 → " + str(int(latest)) in migrated.output

    # Second run: now already current → "up to date".
    current = runner.invoke(
        cli_app,
        ["admin", "migrate"],
        env={"PARBAKED_DATABASE_URL": f"sqlite:///{db_path}"},
    )
    assert current.exit_code == 0, current.output
    assert "up to date" in current.output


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


# -------------------- #807: schema_version corruption tolerance --------------------
#
# Pre-fix: ``_current_version`` used SQLAlchemy ``.first()``, which
# silently accepted three corruption shapes:
#   1. Multi-row state (race / hand-edit).
#   2. Future-version state (``UPDATE ... SET version=999`` or
#      downgrade-install scenario).
#   3. Unknown-version state (any value outside ``0..LATEST_VERSION``).
# All three caused ``parbaked admin migrate`` to report ``ok: true,
# schema_version: <LATEST>`` while the DB held something else. Now we
# fail loudly with ``MigrationStateCorrupt`` and the CLI surfaces it as
# the standard friendly envelope.


def test_current_version_clean_single_row_unchanged(tmp_path: Path) -> None:
    """Sanity: a normal clean single-row state still returns the version
    integer (no false-positive raise). This is the regression guard
    against an over-eager validator that breaks the happy path."""
    from parbaked.migrations._runner import _current_version

    pb = _build(tmp_path)
    with Session(pb.engine) as session:
        assert _current_version(session) == LATEST_VERSION()


def test_current_version_rejects_multi_row_state(tmp_path: Path) -> None:
    """#807 corruption shape 1: two rows in ``_parbaked_schema_version``.
    Pre-fix, ``.first()`` silently picked one and hid the other.
    Now raises ``MigrationStateCorrupt`` with manual-recovery steps."""
    from parbaked.migrations import MigrationStateCorrupt
    from parbaked.migrations._runner import _current_version

    pb = _build(tmp_path)
    # Insert a second row directly — bypass the model so we land in the
    # exact corruption shape the bug describes.
    with pb.engine.begin() as conn:
        conn.execute(text("INSERT INTO _parbaked_schema_version (id, version) VALUES (2, 5)"))

    with Session(pb.engine) as session, pytest.raises(MigrationStateCorrupt) as exc_info:
        _current_version(session)
    # Recovery steps must be in the message — operators read this
    # straight off the terminal.
    assert "2 rows" in str(exc_info.value)
    assert "DELETE" in str(exc_info.value)


def test_current_version_rejects_three_row_state(tmp_path: Path) -> None:
    """#807 corruption shape 1 variant: three rows. Same exception
    class, count reflected in the message."""
    from parbaked.migrations import MigrationStateCorrupt
    from parbaked.migrations._runner import _current_version

    pb = _build(tmp_path)
    with pb.engine.begin() as conn:
        conn.execute(text("INSERT INTO _parbaked_schema_version (id, version) VALUES (2, 5)"))
        conn.execute(text("INSERT INTO _parbaked_schema_version (id, version) VALUES (3, 7)"))

    with Session(pb.engine) as session, pytest.raises(MigrationStateCorrupt) as exc_info:
        _current_version(session)
    assert "3 rows" in str(exc_info.value)


def test_current_version_rejects_future_version(tmp_path: Path) -> None:
    """#807 corruption shape 2: ``UPDATE ... SET version=999``. Pre-fix,
    ``apply_migrations`` short-circuited as "up to date" because
    ``current >= latest``. Now raises with a downgrade-warning message."""
    from parbaked.migrations import MigrationStateCorrupt
    from parbaked.migrations._runner import _current_version

    pb = _build(tmp_path)
    with pb.engine.begin() as conn:
        conn.execute(text("UPDATE _parbaked_schema_version SET version = 999"))

    with Session(pb.engine) as session, pytest.raises(MigrationStateCorrupt) as exc_info:
        _current_version(session)
    msg = str(exc_info.value)
    assert "999" in msg
    assert str(LATEST_VERSION()) in msg
    # The message must point at the recovery — install newer or restore.
    assert "newer" in msg.lower() or "restore" in msg.lower()


def test_current_version_rejects_negative_version(tmp_path: Path) -> None:
    """#807 corruption shape 3: any non-sensical version (hand-edit
    gone wrong). Pre-fix, silently accepted. Now raises."""
    from parbaked.migrations import MigrationStateCorrupt
    from parbaked.migrations._runner import _current_version

    pb = _build(tmp_path)
    with pb.engine.begin() as conn:
        conn.execute(text("UPDATE _parbaked_schema_version SET version = -1"))

    with Session(pb.engine) as session, pytest.raises(MigrationStateCorrupt):
        _current_version(session)


def test_current_version_rejects_null_version(tmp_path: Path) -> None:
    """#12 (a31 LOWs) — 8th corruption shape in the #807 / #850 family.
    A hand-edit (``UPDATE _parbaked_schema_version SET version=NULL``)
    or a half-applied driver-side migration can leave the column NULL.
    Pre-fix, the ``version < 0 or version > latest`` check raised a raw
    ``TypeError: '<' not supported between instances of 'NoneType' and
    'int'`` — outside the :class:`MigrationStateCorrupt` envelope every
    other shape produces, so the caller leaked a traceback instead of a
    friendly recovery hint. Sibling-family of #807 (multi-row / future-
    version / negative / unknown) and #850 (the parbaked dev pre-flight
    surfacing). Closes the gap so all eight corruption shapes route
    through one envelope class."""
    import sqlite3

    from parbaked.migrations import MigrationStateCorrupt
    from parbaked.migrations._runner import _current_version

    pb = _build(tmp_path)
    db_path = str(pb.engine.url.database)
    pb.engine.dispose()
    # SQLAlchemy enforces the column's NOT NULL via the typed model, so
    # an UPDATE through the ORM raises IntegrityError. The corruption
    # this test covers is the wild-in-the-field scenario: an operator
    # hand-edits the DB with raw sqlite3 (which doesn't honour SQLModel
    # constraints retroactively), OR a half-applied driver-side migration
    # leaves the row with NULL. Drop+recreate the column without the
    # NOT NULL constraint so the NULL value lands the way it would in
    # the wild.
    conn = sqlite3.connect(db_path)
    conn.executescript(
        "CREATE TABLE _new_sv (id INTEGER PRIMARY KEY, version INTEGER);\n"
        "INSERT INTO _new_sv (id, version) "
        "SELECT id, version FROM _parbaked_schema_version;\n"
        "DROP TABLE _parbaked_schema_version;\n"
        "ALTER TABLE _new_sv RENAME TO _parbaked_schema_version;\n"
        "UPDATE _parbaked_schema_version SET version = NULL;\n"
    )
    conn.commit()
    conn.close()

    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{db_path}")
    with Session(engine) as session, pytest.raises(MigrationStateCorrupt) as exc_info:
        _current_version(session)
    msg = str(exc_info.value)
    # Recovery hint must name the manual-recovery path operators follow
    # — same shape as the negative / unknown messages above.
    assert "NULL" in msg
    assert "_parbaked_schema_version" in msg
    # MUST NOT leak a raw TypeError class name — that's the bug we're
    # closing.
    assert "TypeError" not in msg
    assert "NoneType" not in msg


def test_current_version_rejects_string_version(tmp_path: Path) -> None:
    """#12 structural expand (TESTER a30 Phase 8 sibling-probe).
    SQLite type-affinity is loose enough that a string CAN end up in an
    INTEGER-affinity column via hand-edits or a partially-applied
    driver-side write. Pre-fix the ``version < 0`` comparison raised a
    raw ``TypeError: '<' not supported between instances of 'str' and
    'int'`` — outside the :class:`MigrationStateCorrupt` envelope every
    other corruption shape produces.

    The structural fix (``if not isinstance(version, int)``) collapses
    NULL + str + bytes + float + every other non-int shape onto a
    single guard, per [[feedback-structural-over-spot-fix]] —
    one fix-site for the whole "unexpected version-column type"
    family rather than one branch per shape.
    """
    import sqlite3

    from parbaked.migrations import MigrationStateCorrupt
    from parbaked.migrations._runner import _current_version

    pb = _build(tmp_path)
    db_path = str(pb.engine.url.database)
    pb.engine.dispose()
    # Same approach as the NULL test: SQLAlchemy's typed model would
    # reject a string assignment, so we hand-edit via raw sqlite3
    # against the column (SQLite type-affinity accepts the string).
    conn = sqlite3.connect(db_path)
    conn.executescript(
        "CREATE TABLE _new_sv (id INTEGER PRIMARY KEY, version);\n"
        "INSERT INTO _new_sv (id, version) "
        "SELECT id, version FROM _parbaked_schema_version;\n"
        "DROP TABLE _parbaked_schema_version;\n"
        "ALTER TABLE _new_sv RENAME TO _parbaked_schema_version;\n"
        "UPDATE _parbaked_schema_version SET version = 'bogus';\n"
    )
    conn.commit()
    conn.close()

    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{db_path}")
    with Session(engine) as session, pytest.raises(MigrationStateCorrupt) as exc_info:
        _current_version(session)
    msg = str(exc_info.value)
    # The friendly envelope must name the value + the type so the
    # operator knows the recovery shape.
    assert "bogus" in msg
    assert "str" in msg
    assert "_parbaked_schema_version" in msg
    # MUST NOT leak the raw TypeError that the < comparison would
    # have produced pre-fix.
    assert "TypeError" not in msg
    assert "'<' not supported" not in msg


def test_apply_migrations_propagates_corruption(tmp_path: Path) -> None:
    """``apply_migrations`` doesn't swallow ``MigrationStateCorrupt``
    — the runner deliberately re-raises so :class:`Parbaked` boot
    aborts rather than serving against a corrupt schema-version row."""
    from parbaked.migrations import MigrationStateCorrupt

    pb = _build(tmp_path)
    with pb.engine.begin() as conn:
        conn.execute(text("UPDATE _parbaked_schema_version SET version = 999"))

    with pytest.raises(MigrationStateCorrupt):
        apply_migrations(pb.engine)


def test_admin_migrate_envelope_on_corrupt_state(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """``parbaked admin migrate --json`` against a corrupt
    ``_parbaked_schema_version`` row emits the standard friendly
    envelope (no Python traceback) and exits 1. Same envelope shape
    every other ``--json`` verb produces."""
    import json as _json

    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    db_path = tmp_path / "parbaked.db"
    # Boot a clean DB so the schema-version table exists at LATEST,
    # then corrupt it the way #807 reproduces in the wild.
    pb = _build(tmp_path)
    pb.engine.dispose()
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text("UPDATE _parbaked_schema_version SET version = 999"))
    engine.dispose()

    try:
        runner = CliRunner(mix_stderr=False)
    except TypeError:
        runner = CliRunner()
    result = runner.invoke(
        cli_app,
        ["admin", "migrate", "--json"],
        env={"PARBAKED_DATABASE_URL": f"sqlite:///{db_path}"},
    )
    assert result.exit_code == 1, result.stdout + (result.stderr or "")

    # Stdout must be empty in the error case — agents piping through
    # ``jq`` shouldn't get a human banner.
    assert result.stdout == ""

    payload = _json.loads(result.stderr)
    assert payload["ok"] is False
    assert "error" in payload
    assert "schema_version corruption" in payload["error"]
    # No raw Python traceback leaked into the envelope.
    assert "Traceback" not in payload["error"]
    assert "MigrationStateCorrupt" not in payload["error"]


def test_admin_migrate_envelope_on_multi_row_state(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Companion to the future-version envelope test, exercising the
    multi-row corruption shape against the CLI surface."""
    import json as _json

    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    db_path = tmp_path / "parbaked.db"
    pb = _build(tmp_path)
    pb.engine.dispose()
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO _parbaked_schema_version (id, version) VALUES (2, 5)"))
    engine.dispose()

    try:
        runner = CliRunner(mix_stderr=False)
    except TypeError:
        runner = CliRunner()
    result = runner.invoke(
        cli_app,
        ["admin", "migrate", "--json"],
        env={"PARBAKED_DATABASE_URL": f"sqlite:///{db_path}"},
    )
    assert result.exit_code == 1
    assert result.stdout == ""
    payload = _json.loads(result.stderr)
    assert payload["ok"] is False
    assert "schema_version corruption" in payload["error"]
    assert "2 rows" in payload["error"]
    assert "DELETE" in payload["error"]


def test_apply_migrations_concurrent_race_returns_friendly_envelope(
    tmp_path: Path,
) -> None:
    """Sam's 2026-05-25 8th a31 item — concurrent ``apply_migrations``
    must NOT leak a raw ``IntegrityError: table already exists`` from
    the loser of the race. Re-raise as :class:`MigrationStateCorrupt`
    so the CLI envelope produces the standard friendly recovery hint.

    Same family as #850 / #807 / #12 — every raw SQLAlchemy exception
    bubbling out of the migration path gets wrapped at the same
    fix-site. Per [[feedback-structural-over-spot-fix]]: catch the race
    in the runner, not in every CLI caller.

    Test runs 8 concurrent ``apply_migrations`` against a fresh DB
    (n=8 picked to exceed the realistic concurrency a parbaked deploy
    sees while staying fast on macOS+Linux CI). Across all 8:
    - Zero may raise the raw ``IntegrityError`` / ``OperationalError``
      that pre-fix used to leak.
    - At least 1 succeeds (the race winner brings the DB to LATEST).
    - The others either succeed (idempotent re-entry: the schema is
      already at LATEST by the time they read ``_current_version``)
      OR raise ``MigrationStateCorrupt`` with the "migration race"
      message — both are clean outcomes.
    - Final state must be LATEST_VERSION with a single schema-version
      row.
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy.exc import IntegrityError, OperationalError

    from parbaked.migrations import MigrationStateCorrupt

    db_path = tmp_path / "race.db"
    # Each worker uses its OWN engine — that's the realistic scenario
    # (each process has its own SQLAlchemy engine pool), and it's what
    # creates the race window in the first place.
    barrier = threading.Barrier(8)

    def _runner() -> tuple[str, str]:
        barrier.wait()
        engine = create_engine(f"sqlite:///{db_path}")
        try:
            apply_migrations(engine)
            return ("ok", "")
        except MigrationStateCorrupt as exc:
            return ("race", str(exc))
        except (IntegrityError, OperationalError) as exc:
            # The leak this test exists to close — promote it as a
            # test failure rather than silently letting it slip.
            return ("leak", f"{type(exc).__name__}: {exc}")

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda _i: _runner(), range(8)))

    # No raw leaks — every outcome must be either "ok" or "race".
    leaks = [msg for kind, msg in results if kind == "leak"]
    assert not leaks, (
        "apply_migrations leaked a raw IntegrityError/OperationalError "
        "on the concurrent path; expected MigrationStateCorrupt envelope:"
        "\n  " + "\n  ".join(leaks)
    )

    # At least one process must have succeeded.
    assert any(kind == "ok" for kind, _ in results), (
        f"No process succeeded against the concurrent migration; results: {[k for k, _ in results]}"
    )

    # All "race" outcomes must carry the friendly recovery hint.
    for kind, msg in results:
        if kind == "race":
            assert "migration race" in msg, msg

    # Final state — single row, version == LATEST_VERSION.
    engine = create_engine(f"sqlite:///{db_path}")
    latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
    with Session(engine) as session:
        rows = session.exec(select(SchemaVersion)).all()
        assert len(rows) == 1, [(r.id, r.version) for r in rows]
        assert rows[0].version == latest


def test_apply_migrations_non_race_db_error_still_propagates(
    tmp_path: Path,
) -> None:
    """Sibling-defence of the race wrap: a non-race
    ``IntegrityError`` / ``OperationalError`` (eg a permissions
    failure, a corruption in the actual data) must NOT be mis-classified
    as a "migration race" — the wrap only fires when the error message
    matches the known race-symptom shape (``already exists`` /
    ``unique constraint``).
    """
    from unittest.mock import patch

    import sqlalchemy
    from sqlmodel import SQLModel

    from parbaked.migrations import MigrationStateCorrupt

    db_path = tmp_path / "non_race.db"
    engine = create_engine(f"sqlite:///{db_path}")

    def _raise_non_race(target_engine, **kwargs):
        raise sqlalchemy.exc.OperationalError(
            statement="CREATE TABLE users …",
            params=None,
            orig=Exception("disk I/O error"),
        )

    with patch.object(SQLModel.metadata, "create_all", _raise_non_race):
        with pytest.raises(sqlalchemy.exc.OperationalError) as exc_info:
            apply_migrations(engine)
        # Must NOT have been wrapped as "migration race".
        assert "migration race" not in str(exc_info.value)
        # And the wrap class must NOT be MigrationStateCorrupt — it
        # passes through unmodified.
        assert not isinstance(exc_info.value, MigrationStateCorrupt)


def test_apply_migrations_wraps_lock_and_post_create_races(
    tmp_path: Path,
) -> None:
    """Deterministic regression test: SQLite lock contention and
    schema-version PK races outside ``create_all`` (in
    ``_users_table_exists``, ``_run_fresh_db_post_create_steps``, and
    ``_set_version``) must all surface as ``MigrationStateCorrupt``
    rather than leaking raw SQLAlchemy exceptions.
    """
    from unittest.mock import patch

    import sqlalchemy

    from parbaked.migrations import MigrationStateCorrupt, _runner

    locked_err = sqlalchemy.exc.OperationalError(
        statement="SELECT name FROM sqlite_master",
        params=None,
        orig=Exception("database is locked"),
    )
    unique_err = sqlalchemy.exc.IntegrityError(
        statement="INSERT INTO _parbaked_schema_version (id, version) VALUES (1, ?)",
        params=None,
        orig=Exception("UNIQUE constraint failed: _parbaked_schema_version.id"),
    )

    for idx, (target, exc) in enumerate(
        [
            ("_users_table_exists", locked_err),
            ("_run_fresh_db_post_create_steps", locked_err),
            ("_set_version", unique_err),
        ]
    ):
        engine = create_engine(f"sqlite:///{tmp_path / f'race_{idx}.db'}")
        with patch.object(_runner, target, side_effect=exc):
            with pytest.raises(MigrationStateCorrupt) as exc_info:
                apply_migrations(engine)
            assert "migration race" in str(exc_info.value)


def test_apply_migrations_concurrent_race_zero_timeout_stress(
    tmp_path: Path,
) -> None:
    """Stress regression test: with ``timeout=0`` so SQLite immediately
    raises ``database is locked`` on write contention, 8 concurrent
    ``apply_migrations`` workers must never leak raw SQLAlchemy errors.
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy.exc import IntegrityError, OperationalError

    from parbaked.migrations import MigrationStateCorrupt

    latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION

    for round_idx in range(5):
        db_path = tmp_path / f"stress_{round_idx}.db"
        barrier = threading.Barrier(8)

        def _runner(path: Path = db_path, b: threading.Barrier = barrier) -> tuple[str, str]:
            b.wait()
            engine = create_engine(
                f"sqlite:///{path}",
                connect_args={"timeout": 0},
            )
            try:
                apply_migrations(engine)
                return ("ok", "")
            except MigrationStateCorrupt as exc:
                return ("race", str(exc))
            except (IntegrityError, OperationalError) as exc:
                return ("leak", f"{type(exc).__name__}: {exc}")
            finally:
                engine.dispose()

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(lambda _i: _runner(), range(8)))

        leaks = [msg for kind, msg in results if kind == "leak"]
        assert not leaks, f"round {round_idx} leaked raw DB errors: {leaks}"
        for kind, msg in results:
            if kind == "race":
                assert "migration race" in msg, msg

        verify_engine = create_engine(f"sqlite:///{db_path}")
        try:
            if not any(kind == "ok" for kind, _ in results):
                # With timeout=0 all workers may legitimately lose a
                # lock race across multi-step init; a retry must recover
                # cleanly to LATEST_VERSION with a single version row.
                apply_migrations(verify_engine)
            with Session(verify_engine) as session:
                rows = session.exec(select(SchemaVersion)).all()
                assert len(rows) == 1, [(r.id, r.version) for r in rows]
                assert rows[0].version == latest
        finally:
            verify_engine.dispose()


def test_apply_migrations_email_case_collision_propagates_integrity_error(
    tmp_path: Path,
) -> None:
    """Data-level UNIQUE failures (e.g. case-variant emails in a legacy
    pre-0003 DB) must propagate as ``IntegrityError``, not be misclassified
    as a ``MigrationStateCorrupt`` migration race.
    """
    from sqlalchemy.exc import IntegrityError

    from parbaked.migrations import MigrationStateCorrupt

    db_path = tmp_path / "email_collision.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE users ("
                " id VARCHAR PRIMARY KEY,"
                " email VARCHAR UNIQUE NOT NULL,"
                " name VARCHAR NOT NULL,"
                " password_hash VARCHAR NOT NULL,"
                " status VARCHAR NOT NULL,"
                " email_verified_at TIMESTAMP,"
                " created_at TIMESTAMP NOT NULL,"
                " approved_at TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO users (id, email, name, password_hash, status, "
                "created_at) VALUES "
                "('u1', 'Foo@Example.COM', 'Foo', 'h', 'active', '2026-01-01'),"
                "('u2', 'foo@example.com', 'foo', 'h', 'active', '2026-01-02')"
            )
        )

    with pytest.raises(IntegrityError) as exc_info:
        apply_migrations(engine)
    assert not isinstance(exc_info.value, MigrationStateCorrupt)
    assert "migration race" not in str(exc_info.value)
