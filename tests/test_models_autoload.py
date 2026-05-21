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
_PARBAKED_TABLES = {
    "users",
    "_parbaked_schema_version",
    "_parbaked_admin_signin_nonce",
    "_parbaked_admin_revocations",
    "_parbaked_jobs",
}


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


def test_table_defined_inside_route_file_is_not_created(tmp_path: Path) -> None:
    """Pins the kernel-runtime convention codified in AGENTS.md (#233):
    SQLModel tables MUST live in ``models.py``, not inside a
    ``routes/*.py`` file. ``create_app()`` calls
    ``SQLModel.metadata.create_all`` exactly once, before route
    discovery — tables only registered by route-module imports stay
    un-created.

    Previously (before #233) ``create_app`` had a second post-discovery
    ``create_all`` as a safety net that papered over this; that net was
    removed and this test now pins the new convention. A consumer that
    puts a table inside a route file will see ``no such table`` on
    first query, which is the loud failure mode the convention is
    designed to make visible — see AGENTS.md "Wiring a per-user table".
    """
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
    assert "thing" not in tables, (
        "Route-defined table was created — the safety-net create_all "
        "is back. #233 collapsed the two create_all calls and codified "
        "'tables live in models.py'; this regression breaks that "
        f"contract. Got tables: {tables}"
    )


def test_models_py_table_created_when_route_also_defines_one(tmp_path: Path) -> None:
    """Companion to ``test_table_defined_inside_route_file_is_not_created``:
    the convention-honouring half. Defining a table in ``models.py``
    AND having a route file in the project must result in the
    ``models.py`` table existing after boot. The route file's presence
    (and any side-effect imports it performs) doesn't interfere with
    the single ``create_all`` that runs before route discovery (#233).
    """
    (tmp_path / "models.py").write_text(textwrap.dedent("""
        from sqlmodel import Field, SQLModel

        class Widget(SQLModel, table=True):
            id: int | None = Field(default=None, primary_key=True)
            label: str
    """).lstrip())

    routes = tmp_path / "routes"
    routes.mkdir()
    (routes / "hello.py").write_text(textwrap.dedent("""
        from fastapi import APIRouter
        router = APIRouter()

        @router.get("")
        def hello():
            return {"ok": True}
    """).lstrip())

    _build_app(tmp_path, routes_dir=routes)

    from sqlmodel import create_engine
    engine = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with engine.connect() as conn:
        tables = {row[0] for row in conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ))}
    assert "widget" in tables, (
        f"models.py table missing after boot; got tables: {tables}"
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
