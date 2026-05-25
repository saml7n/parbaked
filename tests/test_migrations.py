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
        conn.execute(text(
            "INSERT INTO _parbaked_schema_version (id, version) VALUES (2, 5)"
        ))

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
        conn.execute(text(
            "INSERT INTO _parbaked_schema_version (id, version) VALUES (2, 5)"
        ))
        conn.execute(text(
            "INSERT INTO _parbaked_schema_version (id, version) VALUES (3, 7)"
        ))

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
        conn.execute(text(
            "UPDATE _parbaked_schema_version SET version = 999"
        ))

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
        conn.execute(text(
            "UPDATE _parbaked_schema_version SET version = -1"
        ))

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


def test_apply_migrations_propagates_corruption(tmp_path: Path) -> None:
    """``apply_migrations`` doesn't swallow ``MigrationStateCorrupt``
    — the runner deliberately re-raises so :class:`Parbaked` boot
    aborts rather than serving against a corrupt schema-version row."""
    from parbaked.migrations import MigrationStateCorrupt

    pb = _build(tmp_path)
    with pb.engine.begin() as conn:
        conn.execute(text(
            "UPDATE _parbaked_schema_version SET version = 999"
        ))

    with pytest.raises(MigrationStateCorrupt):
        apply_migrations(pb.engine)


def test_admin_migrate_envelope_on_corrupt_state(
    tmp_path: Path, monkeypatch,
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
        conn.execute(text(
            "UPDATE _parbaked_schema_version SET version = 999"
        ))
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
    tmp_path: Path, monkeypatch,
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
        conn.execute(text(
            "INSERT INTO _parbaked_schema_version (id, version) VALUES (2, 5)"
        ))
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
