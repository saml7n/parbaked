"""Regression tests for repeated in-process ``eject`` calls.

Verifies that calling MCP ``tool_eject`` (and sibling ``eject_database`` /
``_autoload_consumer_models`` paths) multiple times in the same server process
does not trigger a SQLAlchemy ``MetaData`` duplicate-table collision on
``models.py``, including when ``models.py`` is edited between calls.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlmodel import SQLModel, create_engine

from parbaked.auth.models import (  # noqa: F401 - register parbaked tables
    User,
)
from parbaked.eject import eject
from parbaked.mcp import server as mcp
from parbaked.runtime import _AUTOLOADED_MODEL_TABLES, _autoload_consumer_models


@pytest.fixture(autouse=True)
def _clean_autoloaded_models():
    yield
    for mod_name in [k for k in sys.modules if k == "models" or k.startswith("models.")]:
        sys.modules.pop(mod_name, None)
    for tbl_name in list(_AUTOLOADED_MODEL_TABLES):
        tbl = SQLModel.metadata.tables.get(tbl_name)
        if tbl is not None:
            SQLModel.metadata.remove(tbl)
    _AUTOLOADED_MODEL_TABLES.clear()


def _init_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    project_dir = tmp_path / "eject-repeat-app"
    project_dir.mkdir()
    db_path = project_dir / "parbaked.db"
    db_url = f"sqlite:///{db_path}"

    (project_dir / "parbaked.toml").write_text('app_name = "eject-repeat-app"\n', encoding="utf-8")
    (project_dir / "models.py").write_text(
        "from sqlmodel import Field, SQLModel\n"
        "\n"
        "class Note(SQLModel, table=True):\n"
        "    id: int | None = Field(default=None, primary_key=True)\n"
        "    body: str\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(project_dir)
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", db_url)
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    _autoload_consumer_models()
    engine = create_engine(db_url)
    SQLModel.metadata.create_all(engine)
    engine.dispose()
    return project_dir, db_url


def test_mcp_tool_eject_succeeds_repeatedly_in_same_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_dir, _db_url = _init_project(tmp_path, monkeypatch)

    out1 = project_dir / "eject_out_1"
    res1 = mcp.tool_eject(str(out1))
    assert res1["ok"] is True, res1
    assert "data/note.csv" in res1.get("files", [])
    assert not any("models.py" in w for w in res1.get("warnings", []))

    out2 = project_dir / "eject_out_2"
    res2 = mcp.tool_eject(str(out2))
    assert res2["ok"] is True, res2
    assert "data/note.csv" in res2.get("files", [])
    assert not any("models.py" in w for w in res2.get("warnings", []))

    # Editing models.py between eject calls in the same process also reloads cleanly
    (project_dir / "models.py").write_text(
        "from sqlmodel import Field, SQLModel\n"
        "\n"
        "class Note(SQLModel, table=True):\n"
        "    id: int | None = Field(default=None, primary_key=True)\n"
        "    body: str\n"
        "\n"
        "class Task(SQLModel, table=True):\n"
        "    id: int | None = Field(default=None, primary_key=True)\n"
        "    title: str\n",
        encoding="utf-8",
    )
    out3 = project_dir / "eject_out_3"
    res3 = mcp.tool_eject(str(out3))
    assert res3["ok"] is True, res3
    assert not any("models.py" in w for w in res3.get("warnings", []))


def test_eject_database_succeeds_repeatedly_in_same_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_dir, _db_url = _init_project(tmp_path, monkeypatch)
    r1 = eject(project_dir / "direct_1")
    r2 = eject(project_dir / "direct_2")
    assert (r1 / "data" / "note.csv").is_file()
    assert (r2 / "data" / "note.csv").is_file()


def test_autoload_preserves_unrelated_tables_and_restores_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import Column, Integer, Table

    project_dir, _db_url = _init_project(tmp_path, monkeypatch)

    # Register an unrelated user table directly on SQLModel.metadata
    unrelated_name = "unrelated_external_table"
    unrelated_tbl = Table(
        unrelated_name,
        SQLModel.metadata,
        Column("id", Integer, primary_key=True),
    )
    try:
        # Unchanged second load returns the exact same list as first load and
        # leaves unrelated_external_table untouched
        first = _autoload_consumer_models()
        second = _autoload_consumer_models()
        assert first == ["note"]
        assert second == ["note"]
        assert unrelated_name in SQLModel.metadata.tables

        # Broken models.py edit fails with RuntimeError but restores prior
        # autoloaded metadata AND preserves unrelated_external_table
        (project_dir / "models.py").write_text(
            "from sqlmodel import Field, SQLModel\n"
            "\n"
            "class Partial(SQLModel, table=True):\n"
            "    id: int | None = Field(default=None, primary_key=True)\n"
            "\n"
            "raise ValueError('boom during reload')\n",
            encoding="utf-8",
        )
        with pytest.raises(RuntimeError, match="Failed to import models file"):
            _autoload_consumer_models()

        assert "note" in SQLModel.metadata.tables
        assert "partial" not in SQLModel.metadata.tables
        assert unrelated_name in SQLModel.metadata.tables

        # Valid edit reloads cleanly and still preserves unrelated_external_table
        (project_dir / "models.py").write_text(
            "from sqlmodel import Field, SQLModel\n"
            "\n"
            "class Note(SQLModel, table=True):\n"
            "    id: int | None = Field(default=None, primary_key=True)\n"
            "    body: str\n"
            "\n"
            "class Task(SQLModel, table=True):\n"
            "    id: int | None = Field(default=None, primary_key=True)\n"
            "    title: str\n",
            encoding="utf-8",
        )
        reloaded = _autoload_consumer_models()
        assert reloaded == ["note", "task"]
        assert unrelated_name in SQLModel.metadata.tables
    finally:
        if unrelated_name in SQLModel.metadata.tables:
            SQLModel.metadata.remove(unrelated_tbl)
