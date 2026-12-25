"""``parbaked eject`` produces a portable export (#60, v1.0).

The off-boarding contract. Pin that the export contains every promised
file, the schema DDL is Postgres-compatible, CSVs roundtrip through the
standard csv module, and MANIFEST.md documents the formats the export
relies on.
"""

from __future__ import annotations

import csv
import os
import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from sqlmodel import SQLModel
from typer.testing import CliRunner

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.cli.main import app as cli_app
from parbaked.eject import _PARBAKED_OWNED_TABLES, eject
from parbaked.email import ConsoleEmail

runner = CliRunner()


def _clear_consumer_tables() -> None:
    """Drop any consumer SQLModel registrations leaked in by a prior test.

    SQLModel's metadata is a global registry — tables declared in one
    test would otherwise persist into the next and affect eject's
    metadata-walk (#287).
    """
    for name in list(SQLModel.metadata.tables):
        if name not in _PARBAKED_OWNED_TABLES:
            SQLModel.metadata.remove(SQLModel.metadata.tables[name])


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)
    _clear_consumer_tables()
    yield
    _clear_consumer_tables()


def _seed_db(tmp_path: Path) -> ParbakedConfig:
    """Bring up parbaked once to create the DB + sign up one user, then
    hand back the config so eject can read from the same database."""
    app = FastAPI()
    db_path = tmp_path / "parbaked.db"
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{db_path}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    from fastapi.testclient import TestClient

    client = TestClient(app)
    client.post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "Alice", "password": "longenoughpassword"},
    )
    return pb.config


# -------------------- export contents --------------------


def test_eject_writes_every_expected_file(tmp_path: Path) -> None:
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    expected = [
        "schema.sql",
        "Dockerfile",
        "fly.toml",
        ".env.example",
        "MANIFEST.md",
        "data/users.csv",
        "data/_parbaked_schema_version.csv",
        # #504: ``_parbaked_jobs`` joined ``_EXPORTED_TABLES`` so the
        # off-boarding archive covers the durable queue table — the
        # v1.4.0a3 CHANGELOG promised this but the iterator-driving
        # constant was missing the entry, so jobs.csv silently fell off
        # the export.
        "data/_parbaked_jobs.csv",
        # #535: ``_parbaked_admin_revocations`` and
        # ``_parbaked_admin_signin_nonce`` joined ``_EXPORTED_TABLES``
        # for the same reason — both were in the owned-tables set but
        # never made it into the CSV dump.
        "data/_parbaked_admin_revocations.csv",
        "data/_parbaked_admin_signin_nonce.csv",
    ]
    for path in expected:
        assert (out / path).exists(), f"missing {path}"


def test_eject_includes_parbaked_jobs_in_schema_and_data(tmp_path: Path) -> None:
    """#504: ``_parbaked_jobs`` must be in ``schema.sql`` AND
    ``data/_parbaked_jobs.csv`` — both surfaces — so an operator
    walking away from parbaked carries every queued job row with them.
    Pre-fix the table was in ``_PARBAKED_OWNED_TABLES`` (so eject
    skipped it as if it were a consumer table) but absent from
    ``_EXPORTED_TABLES`` (so it was never written), silently
    dropping the audit trail."""
    from sqlmodel import Session, create_engine

    from parbaked.queue import JobRecord

    config = _seed_db(tmp_path)
    # Enqueue a couple of representative rows so the CSV body isn't empty
    # — including a terminal-state row, per the issue's acceptance
    # criterion that done/failed/cancelled audit-trail rows are
    # preserved.
    eng = create_engine(config.database_url)
    with Session(eng) as session:
        session.add(JobRecord(
            function_ref="m.fn", args_json='{"k":"v"}', status="pending",
        ))
        session.add(JobRecord(
            function_ref="m.fn", args_json="{}", status="done", attempts=1,
        ))
        session.commit()

    out = eject(tmp_path / "export", config=config)

    schema = (out / "schema.sql").read_text()
    assert "_parbaked_jobs" in schema, (
        "schema.sql must contain the _parbaked_jobs DDL (#504)"
    )

    jobs_csv = out / "data" / "_parbaked_jobs.csv"
    assert jobs_csv.exists(), "data/_parbaked_jobs.csv must be written (#504)"
    rows = list(csv.reader(jobs_csv.open()))
    # Header + 2 data rows.
    assert len(rows) == 3
    # Header references the JobRecord columns.
    assert "function_ref" in rows[0]
    assert "status" in rows[0]


def test_eject_includes_admin_tables_in_schema_and_data(tmp_path: Path) -> None:
    """#535: ``_parbaked_admin_revocations`` and
    ``_parbaked_admin_signin_nonce`` must both land in ``schema.sql``
    AND under ``data/`` so an operator walking away from parbaked
    carries the admin-session revocation history and signin-nonce
    table with them. Same root-cause family as the #504 JobRecord
    under-export fix.

    Pre-fix, both tables were in ``_PARBAKED_OWNED_TABLES`` (so
    eject's "framework table" detection skipped them as consumer
    tables) but absent from ``_EXPORTED_TABLES`` (so neither the
    DDL nor the CSV body ever made it into the archive). Importing
    the archive would silently un-revoke every logged-out admin
    session.
    """
    from sqlmodel import Session, create_engine

    from parbaked.auth.models import AdminRevocation, AdminSigninNonce

    config = _seed_db(tmp_path)

    # Seed one row in each admin table so the CSVs aren't header-only.
    # ``AdminRevocation``: a representative logged-out admin JTI; pick
    # an ``exp`` far in the future so the GC pass in
    # ``_is_revoked`` doesn't sweep it before we read the CSV back.
    eng = create_engine(config.database_url)
    with Session(eng) as session:
        session.add(AdminRevocation(jti="test-jti", exp=4102444800.0))  # year 2100
        session.add(AdminSigninNonce(id=1, nonce="test-nonce-32-bytes-long-padding"))
        session.commit()

    out = eject(tmp_path / "export", config=config)

    schema = (out / "schema.sql").read_text()
    assert "_parbaked_admin_revocations" in schema, (
        "schema.sql must contain the _parbaked_admin_revocations DDL (#535)"
    )
    assert "_parbaked_admin_signin_nonce" in schema, (
        "schema.sql must contain the _parbaked_admin_signin_nonce DDL (#535)"
    )

    revocations_csv = out / "data" / "_parbaked_admin_revocations.csv"
    assert revocations_csv.exists(), (
        "data/_parbaked_admin_revocations.csv must be written (#535)"
    )
    rev_rows = list(csv.reader(revocations_csv.open()))
    # Header + 1 data row.
    assert len(rev_rows) == 2, rev_rows
    assert "jti" in rev_rows[0]
    assert "exp" in rev_rows[0]
    assert "test-jti" in rev_rows[1]

    nonce_csv = out / "data" / "_parbaked_admin_signin_nonce.csv"
    assert nonce_csv.exists(), (
        "data/_parbaked_admin_signin_nonce.csv must be written (#535)"
    )
    nonce_rows = list(csv.reader(nonce_csv.open()))
    # Header + 1 data row.
    assert len(nonce_rows) == 2, nonce_rows
    assert "nonce" in nonce_rows[0]


def test_eject_exported_tables_cover_every_owned_table() -> None:
    """Invariant guard added in #535: every entry in
    ``_PARBAKED_OWNED_TABLES`` must have a corresponding model class
    in ``_EXPORTED_TABLES``. Pre-fix the two lists drifted silently
    (JobRecord in #504, AdminRevocation / AdminSigninNonce in #535)
    and the off-boarding archive dropped rows the operator didn't
    know to look for.

    Pin the invariant as a runtime test so a future migration adding
    another internal table can't silently re-introduce the bug —
    forgetting to add the model to ``_EXPORTED_TABLES`` fails this
    assertion immediately rather than waiting for a tester to repro
    an under-export weeks later.
    """
    from parbaked.eject import _EXPORTED_TABLES, _PARBAKED_OWNED_TABLES

    exported_names = {model.__tablename__ for model in _EXPORTED_TABLES}
    missing = _PARBAKED_OWNED_TABLES - exported_names
    assert not missing, (
        f"_EXPORTED_TABLES is missing a model class for: {sorted(missing)!r}. "
        "When adding a parbaked-internal table, append the SQLModel to "
        "_EXPORTED_TABLES so eject covers it."
    )


def test_eject_default_output_is_parbaked_export(tmp_path: Path) -> None:
    """The default output dir is ``./parbaked-export/``. Issue #60
    spec — pin it."""
    _seed_db(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    result = runner.invoke(cli_app, ["eject"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "parbaked-export" / "MANIFEST.md").exists()


def test_eject_custom_output_path(tmp_path: Path) -> None:
    _seed_db(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    result = runner.invoke(cli_app, ["eject", "--output", "elsewhere"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "elsewhere" / "MANIFEST.md").exists()


def test_eject_requires_parbaked_toml(tmp_path: Path) -> None:
    """Running eject without parbaked.toml is a clean error pointing at
    the project root."""
    result = runner.invoke(cli_app, ["eject"])
    assert result.exit_code == 1
    assert "parbaked.toml" in result.output


def test_eject_overwrites_prior_export(tmp_path: Path) -> None:
    """Re-running eject over a prior export overwrites in place. Stale
    CSVs from removed tables get cleaned (bounded to data/ + the prior
    MANIFEST's table list), but unrelated files dropped into the export
    directory survive — eject doesn't rmtree (#290)."""
    config = _seed_db(tmp_path)
    out = tmp_path / "export"
    eject(out, config=config)
    # A non-parbaked file the user kept alongside the export.
    (out / "stale.txt").write_text("old")
    eject(out, config=config)
    # The sentinel-detected re-eject overwrites the parbaked-owned files
    # in place; unrelated artifacts are preserved (no rmtree).
    assert (out / "stale.txt").exists(), (
        "eject must not rmtree the output dir — unrelated files have to survive"
    )
    assert (out / "MANIFEST.md").exists()


# -------------------- schema.sql --------------------


def test_schema_sql_is_postgres_compatible(tmp_path: Path) -> None:
    """Schema DDL must work in Postgres — pin that the output uses
    Postgres-native types, not SQLite-only quirks."""
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    ddl = (out / "schema.sql").read_text()
    # The exported tables appear
    assert "CREATE TABLE users" in ddl
    assert "CREATE TABLE _parbaked_schema_version" in ddl
    # Postgres-native types — VARCHAR / TIMESTAMP, not the SQLite generic
    # 'DATETIME' string.
    assert "TIMESTAMP" in ddl or "VARCHAR" in ddl
    # Header points at the public contract.
    assert "data-format-guarantees.md" in ddl


def test_schema_sql_emits_create_type_before_referencing_table(
    tmp_path: Path,
) -> None:
    """Regression for #165 — the ``users.status`` column type is the
    ``userstatus`` enum, but historically eject compiled the table DDL
    without first emitting ``CREATE TYPE userstatus AS ENUM (...)``. The
    resulting schema.sql failed to load into Postgres with
    ``ERROR: type "userstatus" does not exist``.

    Post-#577 the assertion targets ``schema.postgres.sql`` — the
    PostgreSQL-dialect schema file. ``schema.sql`` mirrors the live
    engine's dialect (SQLite in this test), so CREATE TYPE is
    legitimately absent from that file (and replaced by a CHECK
    constraint in ``schema.sqlite.sql``).

    Pin that:
      1. a ``CREATE TYPE userstatus AS ENUM`` statement is emitted,
      2. it lists every value of the live ``UserStatus`` enum, and
      3. it appears *before* the ``CREATE TABLE users`` that uses it.
    """
    from parbaked.auth.models import UserStatus

    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    ddl = (out / "schema.postgres.sql").read_text()

    # The CREATE TYPE line itself.
    create_type_match = re.search(
        r"CREATE TYPE userstatus AS ENUM \(([^)]*)\);", ddl
    )
    assert create_type_match, f"missing CREATE TYPE userstatus in:\n{ddl}"

    # Every UserStatus value is present in the enum literal list.
    enum_body = create_type_match.group(1)
    for member in UserStatus:
        assert f"'{member.value}'" in enum_body, (
            f"missing enum value {member.value!r} in {enum_body!r}"
        )

    # CREATE TYPE precedes CREATE TABLE users — the whole bug.
    create_type_idx = ddl.index("CREATE TYPE userstatus")
    create_table_idx = ddl.index("CREATE TABLE users")
    assert create_type_idx < create_table_idx, (
        "CREATE TYPE userstatus must precede CREATE TABLE users; "
        f"got CREATE TYPE at {create_type_idx} and CREATE TABLE at "
        f"{create_table_idx}"
    )


def test_schema_sql_is_clean_for_human_consumption(tmp_path: Path) -> None:
    """The DDL is the user-facing artifact of leaving parbaked. Strip
    the SQLAlchemy-isms: no tab indentation, no trailing whitespace
    after column declarations (#165 bonus)."""
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    ddl = (out / "schema.sql").read_text()

    # No tabs anywhere in the DDL (SQLAlchemy emits tab-indented columns).
    assert "\t" not in ddl, "schema.sql should not contain tabs"

    # No trailing whitespace on any column line.
    for line in ddl.splitlines():
        assert line == line.rstrip(), f"trailing whitespace on: {line!r}"


# -------------------- per-dialect schema files (#577) --------------------


def test_eject_writes_both_dialect_schema_files(tmp_path: Path) -> None:
    """Regression for #577 — eject writes ``schema.postgres.sql`` AND
    ``schema.sqlite.sql`` side-by-side, so the operator can pick the
    file matching their target engine. Pre-fix, the single mixed
    ``schema.sql`` parsed on neither pure-Postgres nor pure-SQLite —
    line 5 (``CREATE TYPE userstatus AS ENUM``) is Postgres-only syntax
    but the consumer-table block immediately below used the SQLite
    dialect, so the file was broken for either target.
    """
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)

    pg = out / "schema.postgres.sql"
    sl = out / "schema.sqlite.sql"
    assert pg.exists(), "schema.postgres.sql must be written (#577)"
    assert sl.exists(), "schema.sqlite.sql must be written (#577)"

    # The Postgres file keeps the CREATE TYPE preamble for the enum.
    pg_body = pg.read_text()
    assert "CREATE TYPE userstatus AS ENUM" in pg_body, pg_body

    # The SQLite file does NOT contain CREATE TYPE (unsupported syntax),
    # and the enum's value-set is enforced via a CHECK constraint
    # instead — same semantics, SQLite-parseable.
    sl_body = sl.read_text()
    assert "CREATE TYPE" not in sl_body, (
        f"schema.sqlite.sql must not contain CREATE TYPE: {sl_body}"
    )
    assert "CHECK" in sl_body and "userstatus" in sl_body, (
        f"schema.sqlite.sql must enforce userstatus via CHECK: {sl_body}"
    )


def test_schema_sqlite_sql_loads_into_sqlite_without_parse_error(
    tmp_path: Path,
) -> None:
    """Headline acceptance for #577. Load ``schema.sqlite.sql`` into an
    in-memory SQLite via the stdlib ``sqlite3`` module — the documented
    operator workflow (``sqlite3 < schema.sqlite.sql``) must succeed
    cleanly. Pre-fix the equivalent load of the single mixed
    ``schema.sql`` raised
    ``sqlite3.OperationalError: near "TYPE": syntax error`` on line 5.
    """
    import sqlite3

    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    ddl = (out / "schema.sqlite.sql").read_text()

    conn = sqlite3.connect(":memory:")
    try:
        # ``executescript`` runs the entire file as one batch — mirrors
        # the ``sqlite3 < schema.sqlite.sql`` invocation parbaked points
        # operators at in MANIFEST.md.
        conn.executescript(ddl)
    finally:
        conn.close()


def test_schema_sqlite_sql_check_constraint_enforces_userstatus_values(
    tmp_path: Path,
) -> None:
    """The SQLite CHECK constraint on ``users.status`` must actually
    refuse out-of-range values at insert time — otherwise an operator
    swapping Postgres for SQLite loses the enum guarantee.

    Mirrors the value-set Postgres's native ``CREATE TYPE userstatus
    AS ENUM`` provides; the #577 fix preserves the contract across the
    engine swap rather than dropping it.
    """
    import sqlite3

    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    ddl = (out / "schema.sqlite.sql").read_text()

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(ddl)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO users (id, email, name, password_hash, status, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "deadbeef" * 4,
                    "test@example.com",
                    "Test",
                    "hash",
                    "BOGUS",
                    "2026-01-01",
                ),
            )
        # The three legal values all insert successfully.
        for i, status in enumerate(("pending", "active", "rejected")):
            conn.execute(
                "INSERT INTO users (id, email, name, password_hash, status, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    f"id{i}" + "0" * 28,
                    f"u{i}@example.com",
                    "Test",
                    "hash",
                    status,
                    "2026-01-01",
                ),
            )
    finally:
        conn.close()


def test_schema_sql_back_compat_copy_matches_live_engine(tmp_path: Path) -> None:
    """``schema.sql`` (the unsuffixed file) is kept as a copy of whichever
    per-dialect file matches the live engine — back-compat with consumers
    that read the historical filename. The test DB is SQLite, so
    ``schema.sql`` must equal ``schema.sqlite.sql``."""
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    assert (out / "schema.sql").read_text() == (
        out / "schema.sqlite.sql"
    ).read_text()


def test_manifest_documents_both_dialect_schema_files(tmp_path: Path) -> None:
    """MANIFEST.md must mention both ``schema.postgres.sql`` and
    ``schema.sqlite.sql`` so an operator skimming the export knows which
    file to load against their target engine (#577)."""
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    manifest = (out / "MANIFEST.md").read_text()
    assert "schema.postgres.sql" in manifest
    assert "schema.sqlite.sql" in manifest


# -------------------- CSV data --------------------


def test_users_csv_roundtrips_through_standard_csv_module(tmp_path: Path) -> None:
    """The CSV must be readable by ``csv.DictReader`` with default
    settings — no parbaked-specific decoder needed."""
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    csv_path = out / "data" / "users.csv"
    with csv_path.open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    user = rows[0]
    assert user["email"] == "alice@example.com"
    assert user["name"] == "Alice"
    # Password hash is bcrypt — verifiable externally per the docs.
    assert re.match(r"^\$2b\$12\$", user["password_hash"]), user["password_hash"]


# -------------------- .env.example --------------------


def test_env_example_lists_secrets_by_name_only(tmp_path: Path) -> None:
    """Don't leak secret values into the export — list them by name
    only and let the operator copy from their secret store."""
    config = _seed_db(tmp_path)
    # Force a non-default JWT secret to make sure it doesn't end up in the file
    config.jwt_secret = "this-must-not-leak"
    out = eject(tmp_path / "export", config=config)
    env_body = (out / ".env.example").read_text()
    assert "this-must-not-leak" not in env_body
    assert "PARBAKED_JWT_SECRET=" in env_body
    # Non-secret current value should be preserved as a comment so the
    # operator sees what the live config looked like.
    assert "PARBAKED_APP_NAME" in env_body


# -------------------- #925 / #926: per-field metadata renderer --------------------


def _env_example_lines(tmp_path: Path, config=None):
    """Return the rendered .env.example as a list of lines for assertions."""
    if config is None:
        config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    return (out / ".env.example").read_text().splitlines()


def test_env_example_non_secret_fields_with_password_in_name_not_flagged(
    tmp_path: Path,
) -> None:
    """#925: ``password_reset_expiry_hours`` and ``ratelimit_password_reset``
    are NOT secrets — they're a numeric duration and a slowapi rate-limit
    string respectively. The previous substring-match heuristic
    (``"password" in field_name``) misflagged both as
    ``# secret — set explicitly``, misleading operators into either
    suppressing the real defaults or leaving the knobs unset.

    Pin: neither line carries the ``secret`` marker, and both expose
    their actual default value so the operator can copy it.
    """
    lines = _env_example_lines(tmp_path)

    pwd_expiry = [
        line for line in lines if "PARBAKED_PASSWORD_RESET_EXPIRY_HOURS=" in line
    ]
    assert pwd_expiry, "password_reset_expiry_hours line missing"
    assert "secret" not in pwd_expiry[0].lower(), pwd_expiry[0]
    # The numeric default (1 hour) must be visible.
    assert "=1" in pwd_expiry[0], pwd_expiry[0]

    ratelimit = [
        line for line in lines if "PARBAKED_RATELIMIT_PASSWORD_RESET=" in line
    ]
    assert ratelimit, "ratelimit_password_reset line missing"
    assert "secret" not in ratelimit[0].lower(), ratelimit[0]
    # The slowapi rate-limit default must be visible.
    assert "5/minute" in ratelimit[0], ratelimit[0]


def test_env_example_real_secrets_still_flagged(tmp_path: Path) -> None:
    """#925 inverse: explicit-allow-list secret detection must still
    flag the actual secret fields (jwt_secret, approval_token_secret,
    resend_key). The fix swaps substring-match for an allow-list — pin
    the allow-list catches everything the old heuristic did, for the
    right reasons.
    """
    lines = _env_example_lines(tmp_path)
    for name in (
        "PARBAKED_JWT_SECRET",
        "PARBAKED_APPROVAL_TOKEN_SECRET",
        "PARBAKED_RESEND_KEY",
    ):
        line = next((line for line in lines if line.startswith(f"# {name}=")), None)
        assert line is not None, f"{name} line missing"
        assert "secret" in line.lower(), f"{name} not flagged as secret: {line}"
        # Comment-only form: no value after the `=`.
        assert line.startswith(f"# {name}=  #"), line


def test_env_example_nested_email_emits_dunder_leaves_not_repr(
    tmp_path: Path,
) -> None:
    """#926: ``email: _EmailConfig`` is a nested BaseModel. The previous
    renderer emitted ``str(current)`` which produced
    ``# PARBAKED_EMAIL=subjects=EmailSubjects(user_verify=None, ...)`` —
    NOT valid env-var syntax. pydantic-settings parses nested via the
    configured ``env_nested_delimiter="_"``, so the .env.example must
    enumerate the leaf fields as ``PARBAKED_EMAIL_SUBJECTS_<FIELD>``.

    Pin: no repr-shaped line, and every leaf field of
    :class:`EmailSubjects` is present as a single-underscore-delimited
    env var.
    """
    lines = _env_example_lines(tmp_path)

    # Negative: no repr line of the form ``PARBAKED_EMAIL=subjects=...``.
    repr_lines = [
        line
        for line in lines
        if line.startswith("# PARBAKED_EMAIL=")
        and ("subjects=" in line or "EmailSubjects(" in line)
    ]
    assert not repr_lines, f"repr-shaped EMAIL line leaked: {repr_lines}"

    # Positive: every EmailSubjects leaf is represented.
    from parbaked.config import EmailSubjects

    for leaf in EmailSubjects.model_fields:
        marker = f"PARBAKED_EMAIL_SUBJECTS_{leaf.upper()}="
        assert any(marker in line for line in lines), f"missing leaf: {marker}"


def test_env_example_nested_frontend_uses_json_shape(tmp_path: Path) -> None:
    """#926: ``frontend: FrontendConfig | None`` — nested-dunder is
    unreliable for ``Optional[BaseModel]`` in pydantic-settings (setting
    one leaf var instantiates the model but doesn't apply the value).
    The renderer falls back to JSON, which pydantic-settings parses
    cleanly.

    Pin: when frontend is None (default) the line is comment-only with
    a JSON-shape hint; when frontend is set, the value is emitted as
    valid JSON (no repr).
    """
    cfg = _seed_db(tmp_path)
    assert cfg.frontend is None
    lines = _env_example_lines(tmp_path, cfg)
    frontend_line = next(
        (line for line in lines if line.startswith("# PARBAKED_FRONTEND=")), None
    )
    assert frontend_line is not None
    assert "source_dir=" not in frontend_line, (
        "repr leaked into FRONTEND line: " + frontend_line
    )
    assert "FrontendConfig(" not in frontend_line, frontend_line
    assert "JSON" in frontend_line or "json" in frontend_line, frontend_line

    # Configured case
    from parbaked.config import FrontendConfig

    cfg.frontend = FrontendConfig(
        source_dir="my-web",
        build_command="npm run build",
        dist_subpath="out",
        build_image="node:18",
    )
    lines = _env_example_lines(tmp_path, cfg)
    frontend_line = next(
        (line for line in lines if line.startswith("# PARBAKED_FRONTEND=")), None
    )
    assert frontend_line is not None
    # The value after `=` must be a JSON object, not a repr.
    import json as _json

    # Strip the comment suffix to isolate the JSON payload.
    value_part = frontend_line[len("# PARBAKED_FRONTEND="):].split("  #", 1)[0]
    parsed = _json.loads(value_part)
    assert parsed["source_dir"] == "my-web"
    assert parsed["build_command"] == "npm run build"


def test_env_example_every_line_is_well_formed(tmp_path: Path) -> None:
    """Invariant for #925 + #926: every non-blank, non-header line in
    .env.example must be either a comment header (``# something``) or
    a comment-disabled env-var assignment of the shape
    ``# PARBAKED_<NAME>=<value>[  # note]``. No repr-shaped lines, no
    bare ``# something_that_looks_like(...)`` debris.
    """
    lines = _env_example_lines(tmp_path)

    env_line = re.compile(r"^# PARBAKED_[A-Z][A-Z0-9_]*=([^#]*)(  # .*)?$")
    header = re.compile(r"^# [^P].*$")  # comments that don't start with PARBAKED
    section_hint = re.compile(r"^# PARBAKED_[A-Z][A-Z0-9_]* — .*$")

    for line in lines:
        if not line.strip():
            continue
        if header.match(line) or section_hint.match(line):
            continue
        assert env_line.match(line), f"malformed line: {line!r}"
        # Negative: no repr-shaped payloads.
        assert "EmailSubjects(" not in line, line
        assert "FrontendConfig(" not in line, line


def test_env_example_round_trips_via_pydantic_settings(
    tmp_path: Path, monkeypatch
) -> None:
    """End-to-end: uncomment a representative subset of emitted lines,
    feed them back as env vars, and pin that pydantic-settings parses
    them into the expected shapes. This is the closest we get to the
    operator workflow (copy line, drop `#`, deploy).
    """
    monkeypatch.setenv("PARBAKED_EMAIL_SUBJECTS_USER_VERIFY", "Welcome to {app_name}")
    monkeypatch.setenv("PARBAKED_RATELIMIT_PASSWORD_RESET", "5/minute")
    monkeypatch.setenv("PARBAKED_PASSWORD_RESET_EXPIRY_HOURS", "1")
    monkeypatch.setenv(
        "PARBAKED_FRONTEND",
        '{"source_dir":"web","build_command":"","dist_subpath":"dist",'
        '"build_image":"node:20-alpine"}',
    )

    cfg = ParbakedConfig()
    assert cfg.email.subjects.user_verify == "Welcome to {app_name}"
    assert cfg.ratelimit_password_reset == "5/minute"
    assert cfg.password_reset_expiry_hours == 1
    assert cfg.frontend is not None
    assert cfg.frontend.source_dir == "web"


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_env_example_preserves_queue_pending_limit(tmp_path: Path) -> None:
    lines = _env_example_lines(tmp_path, config=ParbakedConfig(queue_max_pending=0))
    assert "# PARBAKED_QUEUE_MAX_PENDING=0  # was in use" in lines


def test_env_example_metadata_covers_every_config_field(tmp_path: Path) -> None:
    """Sibling-sweep guard (#925, #926): a new field added to
    :class:`ParbakedConfig` without a matching entry in
    ``_ENV_FIELD_METADATA`` must fail loudly at render time — not
    silently fall through to the old substring-match / repr default.
    This pin breaks if the structural fix's coverage drifts.
    """
    from parbaked.eject import _ENV_FIELD_METADATA

    actual = set(ParbakedConfig.model_fields) - {"model_config"}
    declared = set(_ENV_FIELD_METADATA)
    missing = actual - declared
    extra = declared - actual
    assert not missing, f"_ENV_FIELD_METADATA missing entries for: {sorted(missing)}"
    assert not extra, f"_ENV_FIELD_METADATA has stale entries: {sorted(extra)}"


# -------------------- MANIFEST.md --------------------


def test_manifest_documents_format_details(tmp_path: Path) -> None:
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    manifest = (out / "MANIFEST.md").read_text()
    # Bcrypt cost factor
    assert "bcrypt" in manifest.lower()
    assert "12" in manifest  # the cost factor
    # JWT algo + claims. ``iss`` is mandatory post-#537/#747 — an app
    # re-implementing verification from MANIFEST alone would skip the
    # cross-app-token-confusion defense without it (#969).
    assert "HS256" in manifest
    assert "sub" in manifest
    assert "iat" in manifest
    assert "exp" in manifest
    assert "iss" in manifest
    # parbaked version stamped
    from parbaked import __version__
    assert __version__ in manifest
    # Points at the public Data Format Guarantees doc
    assert "data-format-guarantees.md" in manifest


def test_eject_is_public_api() -> None:
    """``eject`` is the off-boarding domain operation; it must be
    importable from the top-level ``parbaked`` package so callers
    (Python scripts, MCP tools, scheduled backups) don't have to
    reach into ``parbaked.eject`` (#229)."""
    from parbaked import eject as public_eject

    assert public_eject is eject


def test_manifest_explains_no_audit_table(tmp_path: Path) -> None:
    """The original issue spec called for an audit_events CSV, but
    parbaked logs audit events to stdout (no SQL table). The MANIFEST
    must say so explicitly so an operator going looking for the file
    isn't confused."""
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    manifest = (out / "MANIFEST.md").read_text()
    assert "stdout" in manifest.lower() or "log" in manifest.lower()
    assert (out / "data" / "audit_events.csv").exists() is False


def test_manifest_documents_v15_runtime_lift_scope_split(tmp_path: Path) -> None:
    """MANIFEST.md must spell out the v1.4.x-vs-v1.5.0 scope split for
    the escape-hatch promise: data + consumer code + deploy files are
    portable today, the standalone-runtime lift (generated main.py +
    de-parbaked pyproject.toml) is tracked in #972 for v1.5.0 (#812
    PM ruling 2026-06-02).

    Pre-clarification the manifest implied "no lobster trap" without
    distinguishing data portability (real today) from runtime
    portability (not yet — the export still boots via
    ``uvicorn parbaked.runtime:create_app``). Without this pin a future
    docs refactor could regress to the over-broad framing and
    re-introduce the surprise an operator hits mid-migration.
    """
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    manifest = (out / "MANIFEST.md").read_text()
    # The scope-and-roadmap section header must exist.
    assert "Scope and roadmap" in manifest
    # The v1.5 standalone-runtime lift is tracked in #972 — pin both
    # the issue number and the version target so future drift fails.
    assert "#972" in manifest
    assert "v1.5" in manifest
    # The pre-eject Dockerfile CMD that still imports parbaked must be
    # named explicitly so the operator knows the runtime IS still
    # parbaked-coupled today.
    assert "parbaked.runtime:create_app" in manifest
    # The "portable today" vs "not yet" framing must be explicit, not
    # hand-wavy.
    assert "Portable today" in manifest
    assert "Not yet generated" in manifest or "Not yet" in manifest


# -------------------- consumer tables (#287) --------------------


def _seed_db_with_highlight_table(tmp_path: Path) -> ParbakedConfig:
    """Bring up parbaked with a consumer ``Highlight`` table declared,
    sign up a user, insert 2 highlights, and return the live config so
    eject can read from the same DB.

    Mirrors the marginalia repro in #287: a per-user side-table keyed
    on ``users.id`` that the framework knows nothing about.
    """
    from sqlmodel import Field, Session, create_engine

    class Highlight(SQLModel, table=True):
        __tablename__ = "highlights"

        id: int | None = Field(default=None, primary_key=True)
        user_id: str
        body: str

    app = FastAPI()
    db_path = tmp_path / "parbaked.db"
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{db_path}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    from fastapi.testclient import TestClient

    client = TestClient(app)
    client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "longenoughpassword",
        },
    )

    # Insert 2 highlights directly — consumers normally do this via their
    # own routes; the test just needs rows in the table.
    engine = create_engine(f"sqlite:///{db_path}")
    with Session(engine) as session:
        session.add(Highlight(user_id="alice", body="first highlight"))
        session.add(Highlight(user_id="alice", body="second highlight"))
        session.commit()
    return pb.config


def test_parbaked_owned_tables_is_frozenset_with_known_members() -> None:
    """The owned-tables set is the single source of truth for the
    parbaked-vs-consumer split (#287). Pin its identity so a future
    refactor can't silently demote a parbaked-owned table to a
    consumer table (and dump its rows as if they were user data) or
    promote a consumer table to parbaked-owned (and silently strip
    it from the export)."""
    assert isinstance(_PARBAKED_OWNED_TABLES, frozenset)
    assert "users" in _PARBAKED_OWNED_TABLES
    assert "_parbaked_schema_version" in _PARBAKED_OWNED_TABLES
    assert "_parbaked_admin_signin_nonce" in _PARBAKED_OWNED_TABLES
    assert "_parbaked_admin_revocations" in _PARBAKED_OWNED_TABLES
    assert "_parbaked_jobs" in _PARBAKED_OWNED_TABLES


def test_eject_exports_consumer_table_rows_and_schema(tmp_path: Path) -> None:
    """The fix for #287 — consumer tables defined in ``models.py``
    (or otherwise registered against ``SQLModel.metadata``) must land
    in the export alongside parbaked-owned tables:

      - ``data/<tablename>.csv`` with the rows, same UTF-8 + quoted
        encoding as ``users.csv``.
      - ``schema.sql`` includes a ``CREATE TABLE`` for the consumer
        table.

    Without this, the "walk away with your data" promise excludes the
    user's actual data (highlights, expenses, bookmarks — whatever the
    consumer's app is about).
    """
    config = _seed_db_with_highlight_table(tmp_path)
    out = eject(tmp_path / "export", config=config)

    # CSV exists with the right rows.
    csv_path = out / "data" / "highlights.csv"
    assert csv_path.exists(), "highlights.csv missing from export"
    with csv_path.open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2
    bodies = {row["body"] for row in rows}
    assert bodies == {"first highlight", "second highlight"}

    # schema.sql contains a CREATE TABLE highlights statement.
    ddl = (out / "schema.sql").read_text()
    assert "CREATE TABLE highlights" in ddl, ddl

    # Parbaked-owned export is still intact.
    assert (out / "data" / "users.csv").exists()
    assert (out / "data" / "_parbaked_schema_version.csv").exists()


def test_manifest_lists_consumer_table_by_name(tmp_path: Path) -> None:
    """The MANIFEST.md must mention the consumer table by name so an
    operator skimming the export sees their data is in fact in there
    (#287). The misleading 'one CSV per parbaked table' phrasing is
    gone — replaced with explicit parbaked-vs-consumer sections."""
    config = _seed_db_with_highlight_table(tmp_path)
    out = eject(tmp_path / "export", config=config)
    manifest = (out / "MANIFEST.md").read_text()
    assert "highlights" in manifest
    # The misleading phrase that hid the gap is gone.
    assert "one CSV per parbaked table" not in manifest


# -------------------- CLI eject autoloads consumer models (#302) --------------------


def _seed_db_and_materialise_consumer_table(tmp_path: Path) -> None:
    """Boot parbaked once to create the DB + sign up one user, with a
    consumer ``Note`` table on metadata so ``create_all`` materialises
    it in the live SQLite file. Then DROP the table class from
    ``SQLModel.metadata`` to simulate the CLI entry-point: the table
    rows are on disk, but no Python process has imported ``models.py``
    yet — exactly the #302 reproduction.
    """
    from sqlmodel import Field, Session, create_engine

    class Note(SQLModel, table=True):
        __tablename__ = "notes"

        id: int | None = Field(default=None, primary_key=True)
        user_id: str
        body: str

    app = FastAPI()
    db_path = tmp_path / "parbaked.db"
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{db_path}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    engine = create_engine(f"sqlite:///{db_path}")
    with Session(engine) as session:
        session.add(Note(user_id="alice", body="first note"))
        session.add(Note(user_id="alice", body="second note"))
        session.commit()

    # Drop the table class from metadata so the next eject call has to
    # rediscover it via ``models.py`` autoload — the CLI's real entry
    # condition. Without #302's fix, the rediscovery doesn't happen
    # and the rows are silently dropped from the export.
    _clear_consumer_tables()


def _write_consumer_models_py(tmp_path: Path) -> None:
    """Drop a ``models.py`` at the project root declaring the same
    ``Note`` table the seeded DB contains. Mirrors the reproduction
    in #302: a consumer's ``models.py`` that the CLI must autoload."""
    (tmp_path / "models.py").write_text(
        "from sqlmodel import Field, SQLModel\n"
        "\n"
        "class Note(SQLModel, table=True):\n"
        "    __tablename__ = 'notes'\n"
        "    id: int | None = Field(default=None, primary_key=True)\n"
        "    user_id: str\n"
        "    body: str\n"
    )


def test_cli_eject_autoloads_consumer_models(tmp_path: Path) -> None:
    """Regression for #302. The CLI invokes :func:`eject` without going
    through ``create_app()``, so historically ``SQLModel.metadata.tables``
    only contained parbaked-owned tables when the metadata-walk ran —
    consumer tables were silently dropped from the export despite #287's
    internal logic being correct.

    The fix: :func:`eject` itself autoloads ``models.py`` so any caller
    (CLI, MCP, ad-hoc scripts) gets consumer tables included.
    """
    _seed_db_and_materialise_consumer_table(tmp_path)
    _write_consumer_models_py(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')

    # Belt-and-braces: nothing on metadata yet for the consumer table.
    assert "notes" not in SQLModel.metadata.tables

    result = runner.invoke(cli_app, ["eject"])
    assert result.exit_code == 0, result.output

    export = tmp_path / "parbaked-export"

    # Consumer CSV exists and contains the rows.
    notes_csv = export / "data" / "notes.csv"
    assert notes_csv.exists(), (
        f"notes.csv missing from CLI eject — files: "
        f"{sorted(p.name for p in (export / 'data').iterdir())}"
    )
    with notes_csv.open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2
    assert {row["body"] for row in rows} == {"first note", "second note"}

    # schema.sql contains the CREATE TABLE for the consumer table.
    ddl = (export / "schema.sql").read_text()
    assert "CREATE TABLE notes" in ddl, ddl


def test_cli_eject_warns_on_broken_models_py(tmp_path: Path, caplog) -> None:
    """If ``models.py`` has an import error, eject must still succeed
    for parbaked-owned tables and warn the operator that consumer
    tables aren't discoverable — don't silently fall back, don't let
    the bad file gate the framework-tables export (#302)."""
    import logging

    _seed_db(tmp_path)
    # A models.py that explodes on import.
    (tmp_path / "models.py").write_text(
        "raise ImportError('intentional test breakage')\n"
    )
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')

    with caplog.at_level(logging.WARNING, logger="parbaked.eject"):
        result = runner.invoke(cli_app, ["eject"])

    # Parbaked-owned export still works.
    assert result.exit_code == 0, result.output
    export = tmp_path / "parbaked-export"
    assert (export / "data" / "users.csv").exists()
    assert (export / "MANIFEST.md").exists()

    # Operator gets a warning naming the problem.
    warning_text = " ".join(
        record.getMessage() for record in caplog.records
        if record.levelno >= logging.WARNING
    )
    assert "Consumer tables not exported" in warning_text, warning_text
    assert "models.py" in warning_text


def test_eject_skips_consumer_tables_not_in_live_db(tmp_path: Path) -> None:
    """If a consumer table is declared in metadata but not yet
    materialised in the live DB (e.g. the consumer added a model and
    hasn't booted ``parbaked dev`` since), eject must skip it with a
    warning rather than crash. The export always succeeds (#287)."""
    from sqlmodel import Field

    # Seed the DB before declaring the phantom table — so the table is
    # in metadata but never made it into the SQLite file.
    config = _seed_db(tmp_path)

    class PhantomTable(SQLModel, table=True):
        __tablename__ = "phantom"

        id: int | None = Field(default=None, primary_key=True)
        body: str

    # Should not raise.
    out = eject(tmp_path / "export", config=config)
    assert (out / "MANIFEST.md").exists()
    assert not (out / "data" / "phantom.csv").exists()


# -------------------- never-booted project (#349) --------------------


def test_eject_on_freshly_scaffolded_never_booted_project(tmp_path: Path) -> None:
    """Regression for #349. ``parbaked new x && cd x && parbaked eject``
    used to crash with ``sqlite3.OperationalError: no such table: users``
    because the migration runner only ran on first ``create_app()`` —
    a fresh project's SQLite file didn't exist and the CSV dump tripped
    over the missing ``users`` table.

    The fix: eject runs ``apply_migrations`` against the live engine
    before dumping, so the parbaked-owned schema is materialised
    on-demand. Idempotent on already-migrated DBs (the post-dev path
    stays a no-op).

    Pin the never-booted shape: no DB file, no parbaked.toml shenanigans,
    just a config pointing at a not-yet-existent SQLite path. Eject must
    succeed end-to-end and produce an empty (header-only) users.csv.
    """
    db_path = tmp_path / "parbaked.db"
    # Pre-condition: the DB file genuinely does not exist yet — this is
    # the "never booted" repro from the issue, not a "DB exists but is
    # empty" variant.
    assert not db_path.exists()

    config = ParbakedConfig(
        database_url=f"sqlite:///{db_path}",
        app_name="freshtest",
    )

    # Must not raise.
    out = eject(tmp_path / "export", config=config)

    # Headline acceptance: users.csv exists and is empty (header only).
    users_csv = out / "data" / "users.csv"
    assert users_csv.exists(), "users.csv must be created on a fresh project"

    with users_csv.open(newline="") as fh:
        rows = list(csv.reader(fh))
    # One row: the column header. No data rows on a never-booted project.
    assert len(rows) == 1, f"expected header-only users.csv, got {rows!r}"
    assert "email" in rows[0]
    assert "password_hash" in rows[0]

    # The rest of the export landed too — the "scaffold → eject" smoke
    # test in #349's acceptance criteria.
    assert (out / "schema.sql").exists()
    assert (out / "MANIFEST.md").exists()
    assert (out / "Dockerfile").exists()
    assert (out / ".env.example").exists()
    # schema.sql contains the full parbaked-owned schema.
    ddl = (out / "schema.sql").read_text()
    assert "CREATE TABLE users" in ddl
    assert "CREATE TABLE _parbaked_schema_version" in ddl


def test_eject_apply_migrations_is_idempotent_after_dev(tmp_path: Path) -> None:
    """The migration-on-eject fix (#349) must not break the post-dev
    path: a project that's been booted, has users in it, and is ejected
    should produce exactly the same export it always did. The migration
    runner is forward-only + idempotent, so a second pass should be a
    no-op against an up-to-date DB.
    """
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)

    # The seeded user is still in the export.
    with (out / "data" / "users.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["email"] == "alice@example.com"


# -------------------- CSV injection mitigation (#403) --------------------


def _signup(client, name: str, email: str) -> None:
    """Helper: hit the public /auth/signup endpoint with a chosen name.

    Used by the CSV-injection tests to land formula-prefix names in
    the live users table the exact same way an attacker would (the
    issue #403 repro). Mirrors :func:`_seed_db`'s signup call.
    """
    resp = client.post(
        "/auth/signup",
        json={"email": email, "name": name, "password": "longenoughpassword"},
    )
    # The public endpoint accepts these names — there's no character-set
    # restriction on ``name`` beyond non-whitespace + length. The fact
    # that signup succeeds is what makes #403 a real vulnerability.
    assert resp.status_code in (200, 201, 202), (
        f"signup with name={name!r} failed: {resp.status_code} {resp.text}"
    )


def test_safe_csv_cell_prefixes_formula_triggers() -> None:
    """Unit-test the helper directly: every OWASP formula-trigger
    character gets an apostrophe prefix; everything else is verbatim.

    The helper is the single point of truth for the CSV-injection
    mitigation (#403) — pin its behaviour independently of the eject
    integration so a future refactor (e.g. moving the writer to
    pandas, or a different csv module) can't silently regress the
    contract.
    """
    from parbaked.eject import _CSV_FORMULA_PREFIXES, _safe_csv_cell

    # Every OWASP-listed prefix is rewritten.
    for prefix in _CSV_FORMULA_PREFIXES:
        cell = f"{prefix}HYPERLINK(\"http://evil\")"
        assert _safe_csv_cell(cell) == "'" + cell, (
            f"formula-trigger {prefix!r} not prefixed: {_safe_csv_cell(cell)!r}"
        )

    # Empty string passes through untouched (no IndexError on value[0]).
    assert _safe_csv_cell("") == ""

    # Non-formula leading characters are untouched.
    for safe in ("Alice", "O'Brien", "José", "von der Leyen", "123abc", " leading-space"):
        assert _safe_csv_cell(safe) == safe, (
            f"non-formula value mutated: {safe!r} -> {_safe_csv_cell(safe)!r}"
        )

    # The mitigation only triggers on the FIRST character — a formula
    # character in the middle is harmless (Excel doesn't interpret
    # mid-cell ``=`` as a formula).
    assert _safe_csv_cell("foo=bar") == "foo=bar"
    assert _safe_csv_cell("foo+bar") == "foo+bar"


def test_serialize_cell_preserves_numeric_values_without_apostrophe() -> None:
    """Numeric cells must NOT get the formula-trigger apostrophe
    prefix — ``str(-5)`` starts with ``-`` (a formula char), so a
    naive pass through :func:`_safe_csv_cell` would mangle every
    negative number written by a consumer table (account balances,
    offsets, temperature readings) into ``"'-5"``. Numeric values
    can't carry a formula payload to a spreadsheet app anyway:
    Excel / LibreOffice / Sheets recognise the cell as a number
    via its type, not via leading-character inspection.

    Regression for Devin's catch on #405 (the #403 fix's review).
    """
    from parbaked.eject import _serialize_cell

    # Negative integers / floats round-trip as themselves.
    assert _serialize_cell(-5) == -5
    assert _serialize_cell(-3.14) == -3.14
    assert _serialize_cell(0) == 0
    assert _serialize_cell(42) == 42

    # Decimal (SQLAlchemy's default for ``Numeric(p, s)`` columns —
    # the standard type for financial data) is NOT a subclass of
    # int/float, so it needs its own bypass branch.
    from decimal import Decimal

    assert _serialize_cell(Decimal("-3.14")) == Decimal("-3.14")
    assert _serialize_cell(Decimal("100.50")) == Decimal("100.50")
    assert _serialize_cell(Decimal("0")) == Decimal("0")

    # Booleans still go to 0/1 (subclass of int — order matters).
    assert _serialize_cell(True) == 1
    assert _serialize_cell(False) == 0

    # String-shaped cells still get the OWASP prefix on formula chars.
    assert _serialize_cell("=HYPERLINK(\"x\")") == "'=HYPERLINK(\"x\")"
    assert _serialize_cell("Alice") == "Alice"


def test_eject_csv_neutralises_formula_prefix_names(tmp_path: Path) -> None:
    """Regression for #403 (CSV injection via /auth/signup name).

    Sign up users whose names begin with each OWASP formula-trigger
    character that the signup validator accepts (``=``, ``+``, ``-``,
    ``@``). Tab + carriage-return are rejected upstream by the
    name validator (#212) — those branches are covered by the
    :func:`_safe_csv_cell` / :func:`_serialize_cell` unit tests
    where they're the real risk for direct-DB-write paths
    (consumer admin tools, migrations, future consumer-defined
    string columns).

    Eject the project; open the produced ``users.csv``. Every name
    cell must start with a single-quote apostrophe — the
    spreadsheet-app-safe rendering. Without the mitigation the raw
    formula lands in the cell and Excel / LibreOffice Calc /
    Google Sheets execute it on file open.
    """
    from fastapi.testclient import TestClient

    app = FastAPI()
    db_path = tmp_path / "parbaked.db"
    # Loosen rate limits — we sign up five formula-prefix names
    # back-to-back. The 5/min default would trip on signup #6 and
    # mask the real assertion.
    test_config = ParbakedConfig(
        database_url=f"sqlite:///{db_path}",
        ratelimit_signup="1000/minute",
        ratelimit_login="1000/minute",
        ratelimit_global="10000/minute",
    )
    pb = Parbaked(
        app,
        config=test_config,
        secrets_file=tmp_path / ".parbaked.json",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)

    # The four formula-trigger characters that pass the #212 name
    # validator. Names mirror the issue #403 reproducer payloads.
    payloads = [
        ('=HYPERLINK("http://evil.example.com")', "csv1@example.com"),
        ("=cmd|x", "csv2@example.com"),
        ("@SUM(1+1)*cmd|x", "csv3@example.com"),
        ("+x", "csv4@example.com"),
        ("-y", "csv5@example.com"),
    ]
    for name, email in payloads:
        _signup(client, name, email)

    out = eject(tmp_path / "export", config=pb.config)

    with (out / "data" / "users.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))

    by_email = {r["email"]: r for r in rows}
    for name, email in payloads:
        row = by_email.get(email)
        assert row is not None, f"signup for {email!r} missing from users.csv"
        cell = row["name"]
        assert cell.startswith("'"), (
            f"name cell for {email!r} starts with {cell[:3]!r}, must start with "
            "apostrophe to neutralise the formula-injection vector (#403). "
            f"Full cell: {cell!r}"
        )
        # The apostrophe is the ONLY mutation — the rest of the name is
        # preserved as text. (Pandas / csv-module readers see the
        # apostrophe; a future ``parbaked restore`` strips it on read.)
        expected = "'" + name
        assert cell == expected, (
            f"name cell for {email!r} mangled beyond the OWASP apostrophe: "
            f"got {cell!r}, expected {expected!r}"
        )


def test_eject_csv_passes_non_formula_names_verbatim(tmp_path: Path) -> None:
    """The mitigation only triggers on formula-prefix leading characters.

    Ordinary names — including ones with apostrophes inside, unicode
    accents, and leading spaces — must round-trip without an extra
    apostrophe prefix. Pin this so a future over-eager helper change
    can't start mangling every cell.
    """
    from fastapi.testclient import TestClient

    app = FastAPI()
    db_path = tmp_path / "parbaked.db"
    test_config = ParbakedConfig(
        database_url=f"sqlite:///{db_path}",
        ratelimit_signup="1000/minute",
        ratelimit_login="1000/minute",
        ratelimit_global="10000/minute",
    )
    pb = Parbaked(
        app,
        config=test_config,
        secrets_file=tmp_path / ".parbaked.json",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)

    payloads = [
        ("Alice", "safe1@example.com"),
        ("O'Brien", "safe2@example.com"),
        ("José", "safe3@example.com"),
        ("von der Leyen", "safe4@example.com"),
    ]
    for name, email in payloads:
        _signup(client, name, email)

    out = eject(tmp_path / "export", config=pb.config)

    with (out / "data" / "users.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    by_email = {r["email"]: r for r in rows}
    for name, email in payloads:
        row = by_email.get(email)
        assert row is not None, f"signup for {email!r} missing from users.csv"
        assert row["name"] == name, (
            f"non-formula name {name!r} should round-trip verbatim "
            f"(no apostrophe prefix); got {row['name']!r}"
        )


def test_eject_csv_mitigation_applies_to_all_cells_defence_in_depth() -> None:
    """The helper is applied per-cell, not just to ``name``.

    Even though the live signup endpoint validates ``email`` against
    an RFC validator (so a ``=admin@...`` email can't land in the DB
    via the public path), the eject writer must still neutralise
    formula prefixes on every text-shaped cell — defence in depth
    against future code paths that bypass signup validation
    (consumer admin tools, direct DB writes from migrations,
    consumer-defined tables with arbitrary string columns).

    Exercise :func:`_serialize_cell` directly with a formula-prefix
    string — this is the integration point every CSV writer goes
    through, parbaked-owned and consumer-defined alike. Tab + CR
    branches (rejected by the live signup validator) are covered
    here too so the helper's full surface is locked in.
    """
    from parbaked.eject import _serialize_cell

    # String-shaped cell with a formula prefix: apostrophe-prefixed.
    assert _serialize_cell("=admin@x.com") == "'=admin@x.com"
    assert _serialize_cell("+phone") == "'+phone"
    assert _serialize_cell("-balance") == "'-balance"
    assert _serialize_cell("@mention") == "'@mention"
    assert _serialize_cell("\ttab") == "'\ttab"
    assert _serialize_cell("\rcarriage") == "'\rcarriage"

    # Non-string cell types are unaffected (no formula-injection risk
    # in booleans, ints, datetimes, UUIDs — their serialisation never
    # produces a formula-trigger prefix).
    #
    # ``None`` post-#811 emits the canonical NULL marker (``\N``, the
    # PostgreSQL COPY convention) — not ``""`` — so the round-trip can
    # distinguish "SQL NULL" from "empty string." The marker is
    # apostrophe-free, so the #403 contract is preserved.
    assert _serialize_cell(None) == "\\N"
    assert _serialize_cell(True) == 1
    assert _serialize_cell(False) == 0


def test_eject_csv_formula_prefix_roundtrips_through_csv_reader(tmp_path: Path) -> None:
    """The csv module reads back exactly what the writer emitted.

    The apostrophe-prefix is part of the serialised value as far as
    Python is concerned — only the spreadsheet app consumes the
    apostrophe on render. Pin that the csv module sees the
    apostrophe verbatim on read so a future ``parbaked restore``
    pipeline (or any consumer reader) has a deterministic shape to
    strip the apostrophe from.
    """
    from fastapi.testclient import TestClient

    app = FastAPI()
    db_path = tmp_path / "parbaked.db"
    test_config = ParbakedConfig(
        database_url=f"sqlite:///{db_path}",
        ratelimit_signup="1000/minute",
        ratelimit_login="1000/minute",
        ratelimit_global="10000/minute",
    )
    pb = Parbaked(
        app,
        config=test_config,
        secrets_file=tmp_path / ".parbaked.json",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)
    _signup(client, "=HYPERLINK(\"http://evil.example.com\")", "csv@example.com")

    out = eject(tmp_path / "export", config=pb.config)
    with (out / "data" / "users.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    # The csv reader receives the apostrophe-prefixed string — that's
    # the contract a future restore-pipeline relies on.
    assert rows[0]["name"] == "'=HYPERLINK(\"http://evil.example.com\")"


# ---------------------------------------------------------------------------
# #744 — sibling-family completion of #736: ``parbaked eject --output``
# path-arg guards + friendly mkdir errors.
#
# Pre-fix:
#   • ``parbaked eject --output /usr/parbaked-export-test`` → exit 1 with
#     a raw Rich ``PermissionError`` traceback (non-JSON path skipped the
#     pre-flight the ``--json`` path delegated to via ``tool_eject``).
#   • ``parbaked eject --output $'bad\xe2\x80\xaepath'`` → exit 0 created
#     a ``bad‮path`` directory with a reversed-display name (U+202E RLO
#     spoof — arbitrary-write primitive in a context the operator scans
#     manually before off-boarding).
#   • ``parbaked eject --output $'bad\x07path'`` → exit 0 created
#     ``badpath`` (filesystem silently strips BEL).
#
# Same family as #693 / #714 / #715 (MCP ``tool_eject``) and #736 (CLI
# ``parbaked new --parent``). The CLI ``eject --output`` was the missed
# sibling.
# ---------------------------------------------------------------------------


def _seed_eject_project(tmp_path: Path) -> None:
    """Fixture helper: stand up a minimal parbaked project (DB + toml)
    so ``require_in_project('eject')`` lets the command body run.
    """
    _seed_db(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')


def test_eject_rejects_nul_in_output(tmp_path: Path) -> None:
    """NUL byte in ``--output`` is rejected with the friendly ``✗``
    line + exit 2; no export directory materialises (#744).

    Note: real-argv invocation can't repro the NUL case (POSIX execve
    truncates argv strings at NUL before Python sees them), but the
    in-body ``_validate_path_arg`` check catches it via the CliRunner
    / programmatic path that DOES preserve the NUL byte in the str.
    """
    _seed_eject_project(tmp_path)
    result = runner.invoke(
        cli_app,
        ["eject", "--output", "bad\x00inj"],
    )
    assert result.exit_code != 0, result.output
    assert "NUL" in result.output or "control" in result.output
    assert not (tmp_path / "bad").exists()
    assert not (tmp_path / "bad\x00inj").exists()


def test_eject_rejects_rlo_in_output(tmp_path: Path) -> None:
    """U+202E RIGHT-TO-LEFT OVERRIDE in ``--output`` is rejected
    up front — pre-fix, ``parbaked eject --output $'bad\\u202epath'``
    silently created a ``bad‮path`` directory with a reversed-display
    name (arbitrary-write primitive in a context the operator scans
    manually before off-boarding) (#744).
    """
    _seed_eject_project(tmp_path)
    result = runner.invoke(
        cli_app,
        ["eject", "--output", "bad‮path"],
    )
    assert result.exit_code != 0, result.output
    # The friendly Cf/Cc rejection message names the U+202E codepoint
    # specifically (per ``_validate_path_arg``).
    assert "format" in result.output or "U+202E" in result.output
    # No directory landed under the spoofed name.
    assert not any(
        p.name != "parbaked.toml" and "‮" in p.name
        for p in tmp_path.iterdir()
    )


def test_eject_rejects_bel_in_output(tmp_path: Path) -> None:
    """BEL ``\\x07`` in ``--output`` rejected — pre-fix the filesystem
    silently stripped the BEL and exit was 0 with a ``badpath``
    directory (#744)."""
    _seed_eject_project(tmp_path)
    result = runner.invoke(
        cli_app,
        ["eject", "--output", "bad\x07path"],
    )
    assert result.exit_code != 0, result.output
    assert "control" in result.output or "NUL" in result.output
    # The post-strip ``badpath`` directory must not exist either.
    assert not (tmp_path / "badpath").exists()


def test_eject_rejects_other_cfcc_chars(tmp_path: Path) -> None:
    """Other Cf/Cc category chars in ``--output`` (ZWSP U+200B, BOM
    U+FEFF) are also rejected — these produce invisible-but-present
    codepoints in directory names (#744)."""
    _seed_eject_project(tmp_path)
    for bad in ("bad​path", "bad﻿path"):
        result = runner.invoke(
            cli_app,
            ["eject", "--output", bad],
        )
        assert result.exit_code != 0, f"{bad!r}: {result.output}"
        assert "format" in result.output or "control" in result.output, (
            f"{bad!r}: {result.output}"
        )


def test_eject_friendly_error_on_readonly_parent(
    tmp_path: Path, monkeypatch
) -> None:
    """``--output`` pointing at a path the OS refuses to write to
    (read-only fs, permission-denied) surfaces as the friendly
    ``✗ cannot create '<target>': <reason>`` line + exit 1, not a
    raw Rich/``OSError`` traceback (#744 — the headline finding).
    """
    _seed_eject_project(tmp_path)
    real_mkdir = Path.mkdir

    def fake_mkdir(self, *args, **kwargs):
        # Intercept the export-target mkdir; let the seed-DB setup
        # mkdirs proceed normally so the fixture isn't broken.
        if self.name == "parbaked-export-test":
            raise PermissionError(13, "Permission denied")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fake_mkdir)
    result = runner.invoke(
        cli_app,
        ["eject", "--output", "parbaked-export-test"],
    )
    assert result.exit_code == 1, result.output
    assert "cannot create" in result.output
    assert "Permission denied" in result.output
    # Friendly envelope only — no Rich traceback panel.
    assert "Traceback" not in result.output
    assert "PermissionError" not in result.output


def test_eject_friendly_error_on_nonexistent_parent(
    tmp_path: Path, monkeypatch
) -> None:
    """``--output`` pointing at a path the OS can't create (parent
    chain unwritable, vanishing parent) surfaces as the friendly
    ``✗ cannot create ...`` line + exit 1 (#744)."""
    _seed_eject_project(tmp_path)
    real_mkdir = Path.mkdir

    def fake_mkdir(self, *args, **kwargs):
        if self.name == "parbaked-export-test":
            raise OSError(30, "Read-only file system")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fake_mkdir)
    result = runner.invoke(
        cli_app,
        ["eject", "--output", "parbaked-export-test"],
    )
    assert result.exit_code == 1, result.output
    assert "cannot create" in result.output
    assert "Read-only file system" in result.output
    assert "Traceback" not in result.output


def test_eject_friendly_error_json_mode(tmp_path: Path) -> None:
    """In ``--json`` mode, a path-arg violation produces the standard
    ``{"ok": false, "error": "..."}`` envelope (no Rich traceback,
    no human banner), so ``parbaked eject --output ... --json | jq``
    can parse it. Same envelope shape ``tool_eject`` returns for the
    MCP surface (#744 — CLI/MCP parity)."""
    import json as _json

    _seed_eject_project(tmp_path)
    result = runner.invoke(
        cli_app,
        ["eject", "--output", "bad‮path", "--json"],
    )
    assert result.exit_code == 1, result.output
    # The envelope lands on stderr (precedent: ``users show --json``
    # / ``status --json``: error payload to stderr, stdout empty,
    # exit 1). Locate it on either stream so a future refactor that
    # moves stdout doesn't silently regress the contract.
    combined = (result.stdout or "") + (result.stderr or "") + result.output
    # Find the JSON envelope in the combined output.
    payload = None
    for line in combined.splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                payload = _json.loads(line)
                break
            except _json.JSONDecodeError:
                continue
    assert payload is not None, f"no JSON envelope in output: {combined!r}"
    assert payload.get("ok") is False
    assert "error" in payload
    assert (
        "format" in payload["error"]
        or "U+202E" in payload["error"]
        or "control" in payload["error"]
    )


def test_eject_with_valid_output_works(tmp_path: Path) -> None:
    """Sanity: the path-arg guards + mkdir-wrap don't break the
    common-case — a normal ``--output`` value still materialises the
    full export (#744)."""
    _seed_eject_project(tmp_path)
    result = runner.invoke(
        cli_app,
        ["eject", "--output", "normal-export"],
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "normal-export" / "MANIFEST.md").exists()


# -------------------- schema.sql index round-trip (#840) --------------------


def test_eject_schema_sql_includes_users_email_unique_index(
    tmp_path: Path,
) -> None:
    """#840: ``schema.sql`` (and both per-dialect siblings) must contain
    the ``ix_users_email`` UNIQUE index DDL.

    Pre-fix the eject schema described table columns but omitted every
    ``CREATE INDEX``. A consumer restoring from the ejected
    ``schema.sql`` + CSVs got a database WITHOUT email uniqueness —
    duplicate-email user inserts silently succeeded, breaking the auth
    model invariant (``Field(email, unique=True, index=True)``).
    """
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)

    for schema_file in ("schema.sql", "schema.sqlite.sql", "schema.postgres.sql"):
        body = (out / schema_file).read_text()
        # Looking for the index by name + UNIQUE so a future rename
        # (or accidental downgrade to a non-unique index) fails this
        # test loudly.
        assert "ix_users_email" in body, (
            f"{schema_file} must contain ix_users_email DDL (#840). "
            f"Got:\n{body}"
        )
        # Case-insensitive check for "UNIQUE" — Postgres / SQLite emit
        # ``CREATE UNIQUE INDEX`` (uppercase) but pin the contract not
        # the capitalisation.
        index_line = next(
            (line for line in body.splitlines() if "ix_users_email" in line),
            None,
        )
        assert index_line is not None and "UNIQUE" in index_line.upper(), (
            f"{schema_file}'s ix_users_email index must be UNIQUE (#840). "
            f"Got line: {index_line!r}"
        )


def test_eject_schema_round_trip_preserves_uniqueness_constraint(
    tmp_path: Path,
) -> None:
    """#840 headline acceptance: restore the ejected ``schema.sqlite.sql``
    into a fresh SQLite DB and verify the auth-model email-uniqueness
    invariant survives the round-trip.

    Pre-fix the second insert succeeded — the schema rebuilt the table
    columns but not the ``ix_users_email`` UNIQUE index, so duplicate
    emails landed silently. Post-fix the second insert raises
    ``sqlite3.IntegrityError``, which is exactly the same shape the
    live parbaked DB would have produced.
    """
    import sqlite3

    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    ddl = (out / "schema.sqlite.sql").read_text()

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(ddl)
        # First insert — baseline.
        conn.execute(
            "INSERT INTO users (id, email, name, password_hash, status, "
            "created_at, email_change_nonce, approval_decision_nonce) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "a" * 32,
                "alice@example.com",
                "Alice",
                "hash",
                "active",
                "2026-01-01T00:00:00",
                "",
                "",
            ),
        )
        # Second insert with the same email — the UNIQUE index must
        # reject it.
        with pytest.raises(sqlite3.IntegrityError) as excinfo:
            conn.execute(
                "INSERT INTO users (id, email, name, password_hash, status, "
                "created_at, email_change_nonce, approval_decision_nonce) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "b" * 32,
                    "alice@example.com",
                    "Alice 2",
                    "hash",
                    "active",
                    "2026-01-01T00:00:00",
                    "",
                    "",
                ),
            )
        assert "UNIQUE" in str(excinfo.value).upper(), (
            f"expected a UNIQUE constraint failure on the duplicate "
            f"email insert; got: {excinfo.value!r}"
        )
    finally:
        conn.close()


def test_eject_schema_includes_all_table_indexes(tmp_path: Path) -> None:
    """#840 invariant: every ``CREATE INDEX`` in the live SQLite DB
    whose columns survive in the eject CREATE TABLE must appear in
    ``schema.sqlite.sql``. Bound to the live DB itself so a future
    migration that adds another index (e.g. another partial index on
    ``_parbaked_jobs``) can't silently slip past the round-trip.

    Orphan-column indexes (the legacy ``ix_users_google_sub`` on a
    column removed in v1.2) are deliberately excluded — see
    ``_live_sqlite_indexes`` docstring for why. The test mirrors the
    same filter so the assertion targets indexes that should make it
    through.
    """
    import sqlite3

    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    schema = (out / "schema.sqlite.sql").read_text()

    # The live DB the seed produced.
    db_url = config.database_url
    assert db_url.startswith("sqlite:///"), db_url
    db_path = db_url[len("sqlite:///"):]

    con = sqlite3.connect(db_path)
    try:
        # Build {table_name: {column names emitted in the schema}} —
        # the schema body is the source of truth for what columns
        # the restore will have.
        import re as _re

        emitted_tables: dict[str, set[str]] = {}
        for table_match in _re.finditer(
            r"CREATE TABLE (\w+) \(([^;]+)\);",
            schema,
            flags=_re.DOTALL,
        ):
            tname = table_match.group(1)
            body = table_match.group(2)
            cols = set()
            for line in body.splitlines():
                line = line.strip().rstrip(",")
                if not line or line.upper().startswith(
                    ("PRIMARY KEY", "CONSTRAINT", "CHECK", "UNIQUE", "FOREIGN")
                ):
                    continue
                first_token = line.split()[0] if line.split() else ""
                if first_token and first_token.isidentifier():
                    cols.add(first_token)
            emitted_tables[tname] = cols

        live_indexes_to_check: list[tuple[str, str, str]] = []
        for tbl_name, idx_name, sql in con.execute(
            "SELECT tbl_name, name, sql FROM sqlite_master "
            "WHERE type = 'index' AND sql IS NOT NULL"
        ):
            if tbl_name not in emitted_tables:
                continue
            # Mirror the orphan-column filter in ``_live_sqlite_indexes``:
            # only check indexes whose columns are all present in the
            # emitted CREATE TABLE.
            ix_cols = {
                row[2] for row in con.execute(f"PRAGMA index_info({idx_name!r})")
            }
            if not ix_cols.issubset(emitted_tables[tbl_name]):
                continue
            live_indexes_to_check.append((tbl_name, idx_name, sql))

        # The seed DB at minimum has ``ix_users_email`` — guard
        # against a silent regression where the filter eats everything.
        assert any(
            idx == "ix_users_email" for _t, idx, _s in live_indexes_to_check
        ), "test fixture must include ix_users_email in the live DB"

        for tbl_name, idx_name, _sql in live_indexes_to_check:
            assert idx_name in schema, (
                f"schema.sqlite.sql is missing index {idx_name!r} on "
                f"table {tbl_name!r} that exists in the live DB (#840). "
                f"Schema:\n{schema}"
            )
    finally:
        con.close()


def test_eject_schema_postgres_includes_metadata_indexes(tmp_path: Path) -> None:
    """#840: the Postgres-dialect schema emits a ``CREATE [UNIQUE]
    INDEX`` for every SQLModel-metadata declared index. The headline
    case is ``ix_users_email`` — declared via ``Field(unique=True,
    index=True)`` on the ``User`` model. SQLite-specific clauses
    (``COLLATE NOCASE``, partial-index ``WHERE``) deliberately do not
    leak into the Postgres file; the SQLite renderer captures those
    verbatim from ``sqlite_master``.
    """
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    pg = (out / "schema.postgres.sql").read_text()

    assert "CREATE UNIQUE INDEX ix_users_email" in pg, (
        f"schema.postgres.sql must declare ix_users_email as UNIQUE "
        f"(#840). Got:\n{pg}"
    )
    # The Postgres rendering of a metadata-only index doesn't carry
    # the SQLite ``COLLATE NOCASE`` clause — that's a per-dialect
    # decision baked into _live_sqlite_indexes vs _metadata_indexes_for.
    pg_email_line = next(
        line for line in pg.splitlines() if "ix_users_email" in line
    )
    assert "COLLATE NOCASE" not in pg_email_line, (
        f"Postgres dialect must not carry SQLite-specific COLLATE NOCASE: "
        f"{pg_email_line!r}"
    )


# -------------- #921: row-deserialise corruption → friendly envelope -------
#
# Pre-fix, an off-band corrupt ``_parbaked_jobs`` row (raw-sqlite tampering
# of a timestamp column) leaked a full SQLAlchemy traceback to stdout
# during the CSV dump and (non-JSON) exited with RC=0 — so
# ``parbaked eject && tar czf export.tgz parbaked-export`` silently tarred
# an incomplete export. Now ``_dump_table_csv`` raises :class:`EjectError`
# on the same ``_CORRUPT_ROW_EXC`` family the CLI / MCP / admin /
# worker surfaces already collapse, so the existing CLI + MCP catches
# turn it into the standard friendly envelope with RC=1.


def _seed_corrupt_eject_job(tmp_path: Path, sql: str, params: tuple = ()) -> None:
    """Helper: INSERT a corrupt row directly via raw sqlite3, bypassing
    SQLModel validation. Mirrors the #921 / TESTER reproducer shape —
    the same trick a hand-edited DB would represent."""
    import sqlite3

    con = sqlite3.connect(str(tmp_path / "parbaked.db"))
    con.execute(sql, params)
    con.commit()
    con.close()


def test_eject_python_api_raises_eject_error_on_corrupt_jobs_row(
    tmp_path: Path,
) -> None:
    """#921: ``parbaked.eject()`` (the Python API) must raise
    :class:`EjectError` rather than leak a raw ``ValueError`` from
    SQLAlchemy's ``str_to_datetime`` row decoder. The wording mirrors
    the friendly envelope shape every other ``_parbaked_jobs``
    materialisation site already produces (#913).
    """
    from parbaked.exceptions import EjectError

    config = _seed_db(tmp_path)
    _seed_corrupt_eject_job(
        tmp_path,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'NOT-A-TIMESTAMP', 0, 'pending')",
    )
    with pytest.raises(EjectError) as ei:
        eject(tmp_path / "export", config=config)
    # The recovery hint names the offending table + sqlite3 inspection path
    # so the operator can act.
    assert "_parbaked_jobs" in str(ei.value)
    assert "failed to deserialise" in str(ei.value)
    assert "sqlite3" in str(ei.value)


def test_cli_eject_corrupt_row_friendly_envelope_rc1(tmp_path: Path) -> None:
    """#921 BLOCKER (non-JSON): ``parbaked eject`` against a corrupt
    row used to dump a wall of traceback to stdout AND return RC=0
    (so a chained ``&& tar czf …`` silently tarred a half-written
    export). Now: ``EjectError`` envelope, no traceback, RC=1.
    """
    _seed_db(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    _seed_corrupt_eject_job(
        tmp_path,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'NOT-A-TIMESTAMP', 0, 'pending')",
    )
    result = runner.invoke(
        cli_app,
        ["eject", "--output", str(tmp_path / "out"), "--force"],
    )
    assert result.exit_code == 1, result.output
    assert "Traceback" not in result.output, result.output
    assert "failed to deserialise" in result.output
    assert "_parbaked_jobs" in result.output


def test_cli_eject_json_corrupt_row_envelope_on_stderr(tmp_path: Path) -> None:
    """#921 BLOCKER (--json): ``parbaked eject --json`` against a
    corrupt row used to break the envelope contract — full traceback
    on stdout, no ``{"ok": false, "error": ...}`` payload. Now:
    envelope on stderr, stdout empty, RC=1 — matching every other
    ``--json`` failure path (#643 stream discipline).
    """
    import json as _json

    _seed_db(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    _seed_corrupt_eject_job(
        tmp_path,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'NOT-A-TIMESTAMP', 0, 'pending')",
    )
    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()
    result = split_runner.invoke(
        cli_app,
        ["eject", "--output", str(tmp_path / "out"), "--json", "--force"],
    )
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout.strip() == "", result.stdout
    assert "Traceback" not in result.stderr, result.stderr
    payload = _json.loads(result.stderr.strip())
    assert payload["ok"] is False
    assert "failed to deserialise" in payload["error"]
    assert "_parbaked_jobs" in payload["error"]


# -------------------- #952: RC=1 bridge --------------------
#
# Pins the structural RC=1-on-``ok: false`` invariant added in #952
# (PR-#952 TESTER REQUEST CHANGES on the original #921 fix). Both the
# ``--json`` and human paths must converge on RC=1 for ANY envelope
# carrying ``ok: false`` — corrupt-row (already covered above),
# refused-overwrite, type-guard, containment, path-validation. Mirrors
# the contract :func:`parbaked.cli.jobs._emit_envelope` already
# enforces for ``jobs list/retry/cancel/purge`` (#11 RC parity).


def test_cli_eject_refused_overwrite_rc1_non_json(tmp_path: Path) -> None:
    """#952 RC=1 bridge: refused-overwrite (non-empty target dir without
    ``--force``) must return RC=1 with a friendly envelope on the human
    path. Pre-#952 this lived on an implicit ``except EjectError``
    ladder; lifting through ``_emit_eject_envelope`` makes the RC=1
    invariant structural rather than per-branch.
    """
    _seed_db(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "unrelated.txt").write_text("don't clobber me")
    result = runner.invoke(
        cli_app,
        ["eject", "--output", str(out_dir)],
    )
    assert result.exit_code == 1, result.output
    assert "Traceback" not in result.output, result.output
    assert "not empty" in result.output


def test_cli_eject_refused_overwrite_rc1_json(tmp_path: Path) -> None:
    """#952 RC=1 bridge (--json twin): refused-overwrite must RC=1 with
    envelope on stderr, stdout empty. Same #643 stream discipline as
    every other ``--json`` failure path.
    """
    import json as _json

    _seed_db(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "unrelated.txt").write_text("don't clobber me")
    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()
    result = split_runner.invoke(
        cli_app,
        ["eject", "--output", str(out_dir), "--json"],
    )
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout.strip() == "", result.stdout
    assert "Traceback" not in result.stderr, result.stderr
    payload = _json.loads(result.stderr.strip())
    assert payload["ok"] is False
    assert "not empty" in payload["error"]


def test_cli_eject_json_outside_project_rc1(tmp_path: Path) -> None:
    """#952 RC=1 bridge (--json twin, ``tool_eject`` early-return):
    invoking ``eject --json`` outside a parbaked project returns the
    standard ``outside-project`` envelope. Must RC=1.
    """
    import json as _json

    # No parbaked.toml + no DB seeded — definitionally outside-project.
    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()
    result = split_runner.invoke(
        cli_app,
        ["eject", "--output", str(tmp_path / "out"), "--json", "--force"],
    )
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout.strip() == "", result.stdout
    payload = _json.loads(result.stderr.strip())
    assert payload["ok"] is False


# ==================== path containment, all surfaces (#999) ====================
#
# Pre-#999 the strict-subdirectory guard lived ONLY in ``tool_eject``
# (the MCP layer), which the CLI reaches solely via ``--json``
# delegation — so ``parbaked eject -o /tmp/outside`` in HUMAN mode
# wrote the full export (including .env.example and the data dumps)
# outside the project with RC=0. A mode-asymmetric guard, same family
# as #765. The check now lives in the eject OPERATION
# (``parbaked.eject.eject``) so every surface — CLI human, CLI
# ``--json``, MCP, direct Python callers — gates through one
# containment rule; these tests pin the operation layer AND both CLI
# output modes explicitly.


def test_eject_op_layer_rejects_target_outside_cwd(tmp_path: Path) -> None:
    from parbaked.exceptions import EjectError

    config = _seed_db(tmp_path)
    outside = tmp_path.parent / "outside-export-999"
    with pytest.raises(EjectError, match="outside the current working directory"):
        eject(outside, config=config)
    # The guard fires before mkdir — nothing may be created outside.
    assert not outside.exists()


def test_eject_op_layer_rejects_cwd_itself(tmp_path: Path) -> None:
    from parbaked.exceptions import EjectError

    config = _seed_db(tmp_path)
    with pytest.raises(EjectError, match="pointing at cwd itself"):
        eject(tmp_path, config=config)


def test_eject_cli_human_mode_rejects_outside_cwd(tmp_path: Path) -> None:
    """The #999 headline repro: human-mode ``eject -o <outside-cwd>``
    must refuse with RC=1 and write NOTHING — pre-fix it exported 12
    entries to the outside path and exited 0.
    """
    _seed_db(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    outside = tmp_path.parent / "outside-export-999-human"
    result = runner.invoke(cli_app, ["eject", "--output", str(outside)])
    assert result.exit_code == 1, result.output
    combined = result.output + (result.stderr or "")
    assert "STRICT subdirectory" in combined, combined
    assert not outside.exists()


def test_eject_cli_json_mode_rejects_outside_cwd(tmp_path: Path) -> None:
    """The ``--json`` twin, pinned side-by-side so the two modes can't
    drift apart again: same refusal, envelope on stderr, RC=1, stdout
    parse-clean, nothing written.
    """
    import json as _json

    _seed_db(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    outside = tmp_path.parent / "outside-export-999-json"
    result = runner.invoke(cli_app, ["eject", "--output", str(outside), "--json"])
    assert result.exit_code == 1, result.output
    envelope = _json.loads(result.stderr.strip().split("\n")[-1])
    assert envelope["ok"] is False
    assert "STRICT subdirectory" in envelope["error"], envelope
    assert result.stdout.strip() == "", result.stdout
    assert not outside.exists()
