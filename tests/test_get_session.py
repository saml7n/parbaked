"""Public ``parbaked.get_session`` FastAPI dep + ``session_scope`` ctx manager.

Consumers writing DB-touching routes need a Session against parbaked's
engine (so foreign keys to ``users.id`` resolve correctly). Before this
shipped, consumers either deep-imported ``parbaked.runtime._get_active``
or built their own engine — both anti-patterns. This file pins the dep.

``session_scope`` is the ``@contextmanager`` sibling of ``get_session``
for hook / background-job / standalone-script use (#636) — code paths
that don't have a FastAPI ``Depends`` container. The bare-generator
``get_session`` form raises ``TypeError`` when used with ``with``, so
agents reaching for the natural context-manager form got a confusing
error before this landed.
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
    runtime.create_app(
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


def test_get_session_bare_generator_raises_typeerror_under_with(tmp_path: Path) -> None:
    """``with get_session() as s:`` must raise ``TypeError`` — that's the
    motivating bug from #636. ``get_session`` stays a bare generator so
    FastAPI's ``Depends`` injection machinery can drive the open/close
    lifecycle; the context-manager form lives on :func:`session_scope`.
    Pin the behaviour so a future change to ``get_session`` can't
    accidentally turn it into a ``@contextmanager`` (which would break
    every existing ``Depends(get_session)`` route).
    """
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    with pytest.raises(TypeError):
        with parbaked.get_session() as _s:  # type: ignore[attr-defined]
            pass


def test_session_scope_is_public_context_manager() -> None:
    assert hasattr(parbaked, "session_scope")
    assert callable(parbaked.session_scope)
    assert "session_scope" in parbaked.__all__


def test_session_scope_yields_session_against_parbaked_engine(tmp_path: Path) -> None:
    """``with session_scope() as s:`` works without raising and yields a
    Session bound to the same engine ``get_session`` uses (#636)."""
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    pb = runtime._get_active()
    with parbaked.session_scope() as session:
        assert isinstance(session, Session)
        assert session.bind is pb.engine


def test_session_scope_closes_session_on_exit(tmp_path: Path, monkeypatch) -> None:
    """The Session must be closed when the ``with`` block exits — both
    on the happy path and when the body raises (#636).

    SQLAlchemy ``Session.close()`` doesn't flip a public "closed" flag
    (it releases connections back to the pool but leaves the Session
    re-usable), so we spy on ``Session.close`` via the SQLModel module
    that ``session_scope`` opens against. The spy records the actual
    instance closed — pinning that the underlying ``Session(engine)``
    context manager really does run on both happy + exception exits.
    """
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    closed: list[Session] = []
    real_close = Session.close

    def spy_close(self):
        closed.append(self)
        return real_close(self)

    monkeypatch.setattr(Session, "close", spy_close)

    # Happy path.
    with parbaked.session_scope() as session_a:
        assert isinstance(session_a, Session)
    assert session_a in closed, "session_scope must close on normal exit"

    # Exception path.
    with pytest.raises(RuntimeError, match="boom"):
        with parbaked.session_scope() as session_b:
            raise RuntimeError("boom")
    assert session_b in closed, "session_scope must close even when the body raises"


def test_session_scope_before_create_app_raises_runtimeerror() -> None:
    """``session_scope`` late-binds to the active Parbaked instance the
    same way ``get_session`` / ``current_user`` do — calling it before
    ``create_app()`` raises the same diagnostic ``RuntimeError`` rather
    than a confusing ``AttributeError`` on ``None.engine`` (#636)."""
    # The ``_isolated`` fixture above clears ``_active`` at setup, so
    # we're guaranteed to enter this test with no active instance.
    with pytest.raises(RuntimeError, match="no active instance"):
        with parbaked.session_scope():
            pass
