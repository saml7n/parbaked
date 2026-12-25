"""Regression tests for repeated unchanged ejects in the same process."""

from __future__ import annotations

import csv
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Column, Integer, Table, text
from sqlmodel import SQLModel, create_engine

from parbaked.eject import eject
from parbaked.mcp import server as mcp
from parbaked.runtime import _autoload_consumer_models, _is_static_sqlmodel_source


@pytest.fixture(autouse=True)
def _clean_autoloaded_models() -> Iterator[None]:
    previous_module = sys.modules.pop("models", None)
    previous_tables = set(SQLModel.metadata.tables)
    yield
    sys.modules.pop("models", None)
    if previous_module is not None:
        sys.modules["models"] = previous_module
    for name in set(SQLModel.metadata.tables) - previous_tables:
        SQLModel.metadata.remove(SQLModel.metadata.tables[name])


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_url = f"sqlite:///{tmp_path / 'parbaked.db'}"
    (tmp_path / "parbaked.toml").write_text('app_name = "eject-repeat-app"\n', encoding="utf-8")
    (tmp_path / "models.py").write_text(
        "from sqlmodel import Field, SQLModel\n"
        "\n"
        "class EjectRepeatNote(SQLModel, table=True):\n"
        "    id: int | None = Field(default=None, primary_key=True)\n"
        "    body: str\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", db_url)
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    engine = create_engine(db_url)
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE ejectrepeatnote (id INTEGER PRIMARY KEY, body TEXT)"))
            conn.execute(text("INSERT INTO ejectrepeatnote VALUES (1, 'retained note')"))
    finally:
        engine.dispose()
    return tmp_path


def _assert_exported_note(out: Path) -> None:
    with (out / "data" / "ejectrepeatnote.csv").open(encoding="utf-8", newline="") as handle:
        assert list(csv.DictReader(handle)) == [{"id": "1", "body": "retained note"}]


def test_mcp_tool_eject_succeeds_repeatedly_in_same_process(project: Path) -> None:
    for index in range(2):
        out = project / f"mcp_{index}"
        result = mcp.tool_eject(str(out))
        assert result["ok"] is True, result
        assert result["warnings"] == []
        assert result["skipped_tables"] == []
        assert "data/ejectrepeatnote.csv" in result["files"]
        _assert_exported_note(out)


def test_eject_succeeds_repeatedly_after_startup_autoload(project: Path) -> None:
    assert _autoload_consumer_models() == ["ejectrepeatnote"]
    for index in range(2):
        warnings: list[str] = []
        out = eject(project / f"direct_{index}", warnings_out=warnings)
        assert warnings == []
        _assert_exported_note(out)


def test_autoload_preserves_unrelated_tables_and_tries_edited_source(project: Path) -> None:
    unrelated = Table(
        "unrelated_external_table",
        SQLModel.metadata,
        Column("id", Integer, primary_key=True),
    )
    assert _autoload_consumer_models(reuse_unchanged=True) == ["ejectrepeatnote"]
    note = SQLModel.metadata.tables["ejectrepeatnote"]
    assert SQLModel.metadata.tables[unrelated.key] is unrelated

    assert _autoload_consumer_models(reuse_unchanged=True) == ["ejectrepeatnote"]
    assert SQLModel.metadata.tables[note.key] is note
    assert SQLModel.metadata.tables[unrelated.key] is unrelated

    (project / "models.py").write_text(
        "raise ValueError('edited source imported')\n", encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="edited source imported"):
        _autoload_consumer_models(reuse_unchanged=True)
    assert SQLModel.metadata.tables[note.key] is note
    assert SQLModel.metadata.tables[unrelated.key] is unrelated


def test_autoload_does_not_reuse_a_replaced_table(project: Path) -> None:
    assert _autoload_consumer_models(reuse_unchanged=True) == ["ejectrepeatnote"]
    note = SQLModel.metadata.tables["ejectrepeatnote"]
    SQLModel.metadata.remove(note)
    replacement = Table(note.key, SQLModel.metadata, Column("id", Integer, primary_key=True))

    with pytest.raises(RuntimeError, match="already defined for this MetaData instance"):
        _autoload_consumer_models(reuse_unchanged=True)
    assert SQLModel.metadata.tables[note.key] is replacement


def test_second_eject_reflects_and_exports_new_populated_table(project: Path) -> None:
    (project / "models.py").write_text(
        "from os import environ\n"
        "from sqlmodel import SQLModel, create_engine\n"
        "engine = create_engine(environ['PARBAKED_DATABASE_URL'])\n"
        "try:\n"
        "    SQLModel.metadata.reflect(bind=engine)\n"
        "finally:\n"
        "    engine.dispose()\n",
        encoding="utf-8",
    )
    warnings: list[str] = []
    first = eject(project / "reflected_first", warnings_out=warnings)
    _assert_exported_note(first)
    assert not (first / "data" / "reflected_later.csv").exists()

    engine = create_engine(f"sqlite:///{project / 'parbaked.db'}")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE reflected_later (id INTEGER PRIMARY KEY, body TEXT)"))
            conn.execute(
                text("INSERT INTO reflected_later VALUES (2, 'reflected after first export')")
            )
    finally:
        engine.dispose()

    second = eject(project / "reflected_second", warnings_out=warnings)
    _assert_exported_note(second)
    with (second / "data" / "reflected_later.csv").open(encoding="utf-8", newline="") as handle:
        assert list(csv.DictReader(handle)) == [{"id": "2", "body": "reflected after first export"}]
    assert warnings == []


def test_eject_executes_same_size_edit_with_preserved_mtime(project: Path) -> None:
    warnings: list[str] = []
    first = eject(project / "before_edit", warnings_out=warnings)
    _assert_exported_note(first)
    models = project / "models.py"
    original = models.read_bytes()
    initial_stat = models.stat()
    edited = original.replace(b"EjectRepeatNote", b"EjectEditedNote")
    assert edited != original and len(edited) == len(original)
    models.write_bytes(edited)
    os.utime(models, ns=(initial_stat.st_atime_ns, initial_stat.st_mtime_ns))
    assert models.stat().st_mtime_ns == initial_stat.st_mtime_ns

    engine = create_engine(f"sqlite:///{project / 'parbaked.db'}")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE ejecteditednote (id INTEGER PRIMARY KEY, body TEXT)"))
            conn.execute(text("INSERT INTO ejecteditednote VALUES (3, 'edited model row')"))
    finally:
        engine.dispose()

    second = eject(project / "after_edit", warnings_out=warnings)
    with (second / "data" / "ejecteditednote.csv").open(encoding="utf-8", newline="") as handle:
        assert list(csv.DictReader(handle)) == [{"id": "3", "body": "edited model row"}]
    assert warnings == []


@pytest.mark.parametrize(
    "source",
    [
        "from helper import value",
        "value = build_model()",
        "@decorate\nclass Note(SQLModel, table=True):\n    id: int",
        "class Note(SQLModel, table=True):\n    id: reflect()",
        "class Note(SQLModel, table=True):\n    id: 'reflect()'",
        "class Note(SQLModel, table=True):\n    id: int = Field(sa_column=reflect())",
    ],
)
def test_static_gate_does_not_accept_dynamic_constructs(source: str) -> None:
    valid_model = b"from sqlmodel import Field, SQLModel\nclass Valid(SQLModel):\n    id: int\n"
    assert not _is_static_sqlmodel_source(valid_model + source.encode())
