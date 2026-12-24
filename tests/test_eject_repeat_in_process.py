"""Regression tests for repeated unchanged ejects in the same process."""

from __future__ import annotations

import csv
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Column, Integer, Table, text
from sqlmodel import SQLModel, create_engine

from parbaked.eject import eject
from parbaked.mcp import server as mcp
from parbaked.runtime import _autoload_consumer_models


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
