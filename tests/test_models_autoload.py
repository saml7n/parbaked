"""Consumer ``models.py`` tables auto-create on boot (#122).

Without this fix, the consumer's SQLModel tables only register with
``SQLModel.metadata`` AFTER ``create_all`` has already run (because
route-file imports happen during ``_discover_routes``, which runs
after ``Parbaked.install()``). Tables silently never exist; first
query crashes with ``no such table``. This file pins the contract.
"""

from __future__ import annotations

import os
import textwrap
from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import SQLModel

from parbaked import runtime
from parbaked.email import ConsoleEmail

# Parbaked-owned tables — anything else in ``SQLModel.metadata`` came
# from a prior test (consumer ``models.py`` registrations leak through
# the SQLAlchemy global registry). Strip leaked tables on entry AND
# exit so each test sees a clean slate; #181's loud-error path makes
# stale registrations crash a re-import of the same class name.
_PARBAKED_TABLES = {"users", "_parbaked_schema_version"}


def _clear_consumer_tables() -> None:
    for name in list(SQLModel.metadata.tables):
        if name not in _PARBAKED_TABLES:
            SQLModel.metadata.remove(SQLModel.metadata.tables[name])


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)
    runtime._reset_for_tests()
    _clear_consumer_tables()
    yield
    _clear_consumer_tables()
    runtime._reset_for_tests()


def _build_app(tmp_path: Path, **kwargs):
    return runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
        **kwargs,
    )


def test_consumer_models_py_table_is_created(tmp_path: Path) -> None:
    """Drop a SQLModel table in ``models.py`` at the project root,
    expect the table to exist after ``create_app()`` returns."""
    (tmp_path / "models.py").write_text(textwrap.dedent("""
        from sqlmodel import Field, SQLModel
        from uuid import UUID

        class Note(SQLModel, table=True):
            id: int | None = Field(default=None, primary_key=True)
            user_id: UUID = Field(foreign_key="users.id")
            body: str
    """).lstrip())

    _build_app(tmp_path)

    # Inspect the DB — the note table must exist
    from sqlmodel import create_engine
    engine = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with engine.connect() as conn:
        tables = {row[0] for row in conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ))}
    assert "note" in tables, f"consumer table missing; got tables: {tables}"


def test_consumer_table_created_by_route_import_via_safety_net(tmp_path: Path) -> None:
    """If a model is registered ONLY by a routes/*.py file (e.g. the
    consumer doesn't have a top-level models.py, just imports the
    class inside the route), the post-discovery ``create_all`` safety
    net still picks it up."""
    routes = tmp_path / "routes"
    routes.mkdir()
    (routes / "things.py").write_text(textwrap.dedent("""
        from sqlmodel import Field, SQLModel
        from fastapi import APIRouter

        class Thing(SQLModel, table=True):
            id: int | None = Field(default=None, primary_key=True)
            body: str

        router = APIRouter()

        @router.get("")
        def list_things():
            return []
    """).lstrip())

    _build_app(tmp_path, routes_dir=routes)

    from sqlmodel import create_engine
    engine = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with engine.connect() as conn:
        tables = {row[0] for row in conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ))}
    assert "thing" in tables, (
        f"safety-net create_all didn't catch route-defined model; tables: {tables}"
    )


def test_no_models_py_is_fine(tmp_path: Path) -> None:
    """Projects without a models.py boot cleanly — autoload is best-effort."""
    app = _build_app(tmp_path)
    client = TestClient(app)
    assert client.get("/health").status_code == 200


def test_models_py_with_syntax_error_aborts_with_clear_message(tmp_path: Path) -> None:
    """A broken models.py MUST loudly abort boot (#181) — silently
    swallowing the ImportError lets the user hit a confusing
    ``no such table`` SQL error later. Pin the new loud contract."""
    (tmp_path / "models.py").write_text("def oops(:\n  pass\n")
    with pytest.raises(RuntimeError) as exc_info:
        _build_app(tmp_path)
    msg = str(exc_info.value)
    # The message names the offending file so the dev can find it
    assert "models.py" in msg
    # The message surfaces the underlying exception so the dev can
    # see WHY it failed without having to dig
    assert "SyntaxError" in msg


def test_models_py_with_name_error_aborts_with_clear_message(tmp_path: Path) -> None:
    """A models.py that runs but references an undefined name at
    import time must also fail loudly — same class of bug, same
    user-confusing 'no such table' downstream symptom (#181)."""
    (tmp_path / "models.py").write_text("oops_undefined_name\n")
    with pytest.raises(RuntimeError) as exc_info:
        _build_app(tmp_path)
    msg = str(exc_info.value)
    assert "models.py" in msg
    assert "NameError" in msg


def test_round_trip_consumer_table_via_api(tmp_path: Path) -> None:
    """End-to-end: models.py + a routes/*.py that queries it, POST a
    row, GET it back. Pins the full pattern works."""
    (tmp_path / "models.py").write_text(textwrap.dedent("""
        from sqlmodel import Field, SQLModel

        class Item(SQLModel, table=True):
            id: int | None = Field(default=None, primary_key=True)
            label: str
    """).lstrip())

    routes = tmp_path / "routes"
    routes.mkdir()
    (routes / "items.py").write_text(textwrap.dedent("""
        from fastapi import APIRouter, Depends
        from sqlmodel import Session, select
        from parbaked import get_session
        from models import Item

        router = APIRouter()

        @router.post("")
        def add(label: str, session: Session = Depends(get_session)):
            i = Item(label=label)
            session.add(i)
            session.commit()
            session.refresh(i)
            return {"id": i.id, "label": i.label}

        @router.get("")
        def list(session: Session = Depends(get_session)):
            return [{"id": i.id, "label": i.label} for i in session.exec(select(Item)).all()]
    """).lstrip())

    app = _build_app(tmp_path, routes_dir=routes)
    client = TestClient(app)
    r = client.post("/items?label=hello")
    assert r.status_code == 200, r.text
    assert r.json() == {"id": 1, "label": "hello"}
    r2 = client.get("/items")
    assert r2.status_code == 200
    assert r2.json() == [{"id": 1, "label": "hello"}]
