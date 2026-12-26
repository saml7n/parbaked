"""Regressions for the ``parbaked eject`` export and deploy artifacts."""

from __future__ import annotations

import csv
import enum
import json
import runpy
import sqlite3
import uuid
from importlib import resources

import pytest
from fastapi import FastAPI
from sqlalchemy import JSON, Column, LargeBinary, TypeDecorator
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects import postgresql
from sqlmodel import Field, Session, SQLModel, create_engine

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.models import ApiKey, User, UserStatus
from parbaked.cli.deploy_gen import _read_template
from parbaked.eject import _PARBAKED_OWNED_TABLES, eject
from parbaked.email import ConsoleEmail
from parbaked.exceptions import EjectError


class Colour(enum.StrEnum):
    DARK_RED = "dark-red"
    BLUE = "blue"


class _Wrapped(TypeDecorator):
    impl = SAEnum("small", "large", name="size_kind")
    cache_ok = True


def _clear_consumer_tables() -> None:
    for name, table in list(SQLModel.metadata.tables.items()):
        if name not in _PARBAKED_OWNED_TABLES:
            SQLModel.metadata.remove(table)


@pytest.fixture(autouse=True)
def _isolated(hermetic_parbaked_env, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _clear_consumer_tables()
    yield
    _clear_consumer_tables()


def _boot(tmp_path) -> ParbakedConfig:
    return Parbaked(
        FastAPI(),
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'parbaked.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(),
        banner=False,
    ).config


def _project(tmp_path, *, lock: bool = True) -> None:
    (tmp_path / "parbaked.toml").write_text('app_name = "Recipe Box"\n')
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "recipes"\nversion = "0.1.0"\ndependencies = ["parbaked"]\n'
    )
    if lock:
        (tmp_path / "uv.lock").write_text("version = 1\n")


def _consumer_model():
    class Sample(SQLModel, table=True):
        __tablename__ = "sample"
        id: int | None = Field(default=None, primary_key=True)
        note: str | None = None
        text: str = ""
        colour: Colour = Field(default=Colour.DARK_RED)
        size: str = Field(default="small", sa_column=Column(_Wrapped()))
        status: UserStatus = UserStatus.pending
        payload: dict | list | str | int | None = Field(default=None, sa_column=Column(JSON))
        blob: bytes | None = Field(default=None, sa_column=Column(LargeBinary))

    return Sample


_PAYLOAD = {"a": [1, None, True], "b": 'quote " and \\N', "c": "é"}
_BLOB = bytes(range(256)) * 600


def _seed(tmp_path):
    model = _consumer_model()
    config = _boot(tmp_path)
    user_id, key_id = uuid.uuid4(), uuid.uuid4()
    with Session(create_engine(config.database_url)) as session:
        session.add(User(id=user_id, email="a@example.com", name="A", password_hash="x"))
        session.commit()
        session.add(ApiKey(id=key_id, user_id=user_id, name="\\N", key_hash="h", key_prefix="p"))
        session.add(model(id=1, note=None, text="\\N", payload=_PAYLOAD, blob=_BLOB))
        session.add(model(id=2, note='line\r\n\\N,"x"', text="", payload=-1, blob=b""))
        session.commit()
    return config, user_id, key_id


def _restore(out, tmp_path) -> sqlite3.Connection:
    """Run the exported script into a new database, forcing the CSV path."""
    (out / "data" / "restore.sqlite3").unlink()
    target = tmp_path / "restored.db"
    runpy.run_path(str(out / "restore_sqlite.py"))["restore"](out, target)
    return sqlite3.connect(target)


def test_templates_ignore_export_directory():
    gitignore = resources.files("parbaked.cli.templates.starter") / "gitignore.tpl"
    assert "parbaked-export/" in gitignore.read_text().splitlines()
    assert "parbaked-export/" in _read_template("dockerignore.tpl").splitlines()


def test_export_ships_config_lock_and_dockerignore(tmp_path):
    _project(tmp_path)
    out = eject(tmp_path / "out", config=_boot(tmp_path))

    assert (out / "parbaked.toml").read_text() == 'app_name = "Recipe Box"\n'
    assert (out / "uv.lock").read_text() == "version = 1\n"
    assert "RUN uv sync --frozen" in (out / "Dockerfile").read_text()
    ignored = (out / ".dockerignore").read_text().splitlines()
    assert {"data/", ".env", "parbaked-export/"} <= set(ignored)


def test_export_without_lock_does_not_require_one(tmp_path):
    _project(tmp_path, lock=False)
    warnings: list[str] = []
    out = eject(tmp_path / "out", config=_boot(tmp_path), warnings_out=warnings)

    dockerfile = (out / "Dockerfile").read_text()
    assert "RUN uv sync --no-cache" in dockerfile
    assert "RUN uv sync --frozen" not in dockerfile
    assert any("uv.lock" in warning for warning in warnings)


def test_standalone_export_ships_config_but_no_kernel_lock(tmp_path):
    _project(tmp_path)
    out = eject(tmp_path / "out", config=_boot(tmp_path), standalone=True)

    assert (out / "parbaked.toml").is_file()
    assert not (out / "uv.lock").exists()


def test_postgres_schema_declares_consumer_enums_before_tables(tmp_path):
    config, _, _ = _seed(tmp_path)
    schema = (eject(tmp_path / "out", config=config) / "schema.postgres.sql").read_text()

    first_table = schema.index("CREATE TABLE")
    for declaration in (
        "CREATE TYPE colour AS ENUM ('DARK_RED', 'BLUE')",
        "CREATE TYPE size_kind AS ENUM ('small', 'large')",
    ):
        assert schema.index(declaration) < first_table
    assert schema.count("CREATE TYPE userstatus") == 1


def test_csv_null_enum_json_and_blob_encoding(tmp_path):
    config, _, _ = _seed(tmp_path)
    out = eject(tmp_path / "out", config=config)
    raw = (out / "data" / "sample.csv").read_bytes().decode()

    assert '1,\\N,"\\N","DARK_RED","small","pending",' in raw
    assert '"\\N",\\N' not in (out / "data" / "users.csv").read_text()
    assert '"\\x"' in raw
    csv.field_size_limit(2**31 - 1)
    with (out / "data" / "sample.csv").open(newline="") as source:
        first, second = csv.DictReader(source)
    assert json.loads(first["payload"]) == _PAYLOAD
    assert second["payload"] == "-1"
    assert first["blob"] == "\\x" + _BLOB.hex()


def test_csv_restore_keeps_literal_marker_blobs_and_key_ids(tmp_path):
    config, user_id, key_id = _seed(tmp_path)
    out = eject(tmp_path / "out", config=config)
    connection = _restore(out, tmp_path)
    try:
        rows = connection.execute(
            "SELECT note, text, colour, payload, blob FROM sample ORDER BY id"
        ).fetchall()
        key = connection.execute("SELECT id, user_id, name FROM _parbaked_api_keys").fetchone()
        revoked = connection.execute("SELECT revoked_at FROM users").fetchone()
    finally:
        connection.close()

    assert rows[0][:3] == (None, "\\N", "DARK_RED")
    assert json.loads(rows[0][3]) == _PAYLOAD
    assert rows[0][4] == _BLOB
    assert rows[1][:3] == ('line\r\n\\N,"x"', "", "DARK_RED")
    assert rows[1][3:] == (-1, b"")
    assert key == (key_id.hex, user_id.hex, "\\N")
    assert revoked == (None,)


def test_postgres_schema_unions_labels_of_a_shared_enum_name(tmp_path):
    class Shirt(SQLModel, table=True):
        id: int | None = Field(default=None, primary_key=True)
        size: str = Field(sa_column=Column(SAEnum("small", "large", name="garment")))

    class Hat(SQLModel, table=True):
        id: int | None = Field(default=None, primary_key=True)
        size: str = Field(sa_column=Column(SAEnum("large", "huge", name="garment")))

    config = _boot(tmp_path)
    schema = (eject(tmp_path / "out", config=config) / "schema.postgres.sql").read_text()

    assert schema.count("CREATE TYPE garment") == 1
    assert "CREATE TYPE garment AS ENUM ('small', 'large', 'huge')" in schema


def test_postgres_schema_skips_enum_types_with_create_type_disabled(tmp_path):
    class Parcel(SQLModel, table=True):
        id: int | None = Field(default=None, primary_key=True)
        carrier: str = Field(
            sa_column=Column(postgresql.ENUM("air", "sea", name="carrier", create_type=False))
        )

    config = _boot(tmp_path)
    schema = (eject(tmp_path / "out", config=config) / "schema.postgres.sql").read_text()

    assert "CREATE TABLE parcel" in schema
    assert "CREATE TYPE carrier" not in schema
    assert "CREATE TYPE userstatus" in schema


@pytest.mark.parametrize("standalone", [False, True])
def test_re_eject_removes_a_stale_lock(tmp_path, standalone):
    _project(tmp_path)
    config = _boot(tmp_path)
    out = eject(tmp_path / "out", config=config)
    assert (out / "uv.lock").is_file()

    if not standalone:
        (tmp_path / "uv.lock").unlink()
    eject(out, config=config, force=True, standalone=standalone)

    assert not (out / "uv.lock").exists()


@pytest.mark.parametrize(
    ("name", "lock", "standalone"),
    [
        (".dockerignore", True, False),
        ("uv.lock", True, False),
        ("uv.lock", False, False),
        ("uv.lock", True, True),
    ],
)
def test_directory_in_place_of_a_deploy_file_raises_eject_error(tmp_path, name, lock, standalone):
    _project(tmp_path, lock=lock)
    config = _boot(tmp_path)
    (tmp_path / "out" / name).mkdir(parents=True)

    with pytest.raises(EjectError, match=name):
        eject(tmp_path / "out", config=config, force=True, standalone=standalone)
