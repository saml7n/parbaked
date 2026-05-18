"""Public ``parbaked.get_session`` FastAPI dep.

Consumers writing DB-touching routes need a Session against parbaked's
engine (so foreign keys to ``users.id`` resolve correctly). Before this
shipped, consumers either deep-imported ``parbaked.runtime._get_active``
or built their own engine — both anti-patterns. This file pins the dep.
"""

from __future__ import annotations

import os
import textwrap
from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

import parbaked
from parbaked import runtime
from parbaked.email import ConsoleEmail


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)
    runtime._reset_for_tests()
    yield
    runtime._reset_for_tests()


def test_get_session_is_public() -> None:
    assert hasattr(parbaked, "get_session")
    assert callable(parbaked.get_session)


def test_get_session_yields_session_against_parbaked_engine(tmp_path: Path) -> None:
    """The dep must yield a Session whose engine is the SAME one parbaked
    uses for ``users`` — otherwise foreign keys fail."""
    app = runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    pb = runtime._get_active()
    gen = parbaked.get_session()
    session = next(gen)
    try:
        assert isinstance(session, Session)
        assert session.bind is pb.engine
    finally:
        gen.close()


def test_get_session_usable_in_consumer_route(tmp_path: Path) -> None:
    """End-to-end: consumer route uses ``Depends(get_session)`` to query
    its own table that FKs to ``users.id``."""
    (tmp_path / "models.py").write_text(textwrap.dedent("""
        from sqlmodel import Field, SQLModel
        from uuid import UUID

        class Note(SQLModel, table=True):
            id: int | None = Field(default=None, primary_key=True)
            user_id: UUID = Field(foreign_key="users.id")
            body: str
    """).lstrip())

    routes = tmp_path / "routes"
    routes.mkdir()
    (routes / "notes.py").write_text(textwrap.dedent("""
        from fastapi import APIRouter, Depends
        from sqlmodel import Session, select
        from parbaked import get_session
        from models import Note

        router = APIRouter()

        @router.get("")
        def count(session: Session = Depends(get_session)):
            return {"count": len(session.exec(select(Note)).all())}
    """).lstrip())

    app = runtime.create_app(
        routes_dir=routes,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)
    r = client.get("/notes")
    assert r.status_code == 200
    assert r.json() == {"count": 0}
