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
from typer.testing import CliRunner

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.cli.main import app as cli_app
from parbaked.eject import eject
from parbaked.email import ConsoleEmail

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)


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
    ]
    for path in expected:
        assert (out / path).exists(), f"missing {path}"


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
    """Re-running eject replaces the prior output dir — no leftovers."""
    config = _seed_db(tmp_path)
    out = tmp_path / "export"
    eject(out, config=config)
    (out / "stale.txt").write_text("old")
    eject(out, config=config)
    assert not (out / "stale.txt").exists()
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

    Pin that:
      1. a ``CREATE TYPE userstatus AS ENUM`` statement is emitted,
      2. it lists every value of the live ``UserStatus`` enum, and
      3. it appears *before* the ``CREATE TABLE users`` that uses it.
    """
    from parbaked.auth.models import UserStatus

    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    ddl = (out / "schema.sql").read_text()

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


# -------------------- MANIFEST.md --------------------


def test_manifest_documents_format_details(tmp_path: Path) -> None:
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    manifest = (out / "MANIFEST.md").read_text()
    # Bcrypt cost factor
    assert "bcrypt" in manifest.lower()
    assert "12" in manifest  # the cost factor
    # JWT algo + claims
    assert "HS256" in manifest
    assert "sub" in manifest
    assert "iat" in manifest
    assert "exp" in manifest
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
