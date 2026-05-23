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
    with pytest.raises(TypeError), parbaked.get_session() as _s:  # type: ignore[attr-defined]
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
    with pytest.raises(RuntimeError, match="boom"), parbaked.session_scope() as session_b:
        raise RuntimeError("boom")
    assert session_b in closed, "session_scope must close even when the body raises"


def test_session_scope_before_create_app_raises_runtimeerror() -> None:
    """``session_scope`` late-binds to the active Parbaked instance the
    same way ``get_session`` / ``current_user`` do — calling it before
    ``create_app()`` raises the same diagnostic ``RuntimeError`` rather
    than a confusing ``AttributeError`` on ``None.engine`` (#636)."""
    # The ``_isolated`` fixture above clears ``_active`` at setup, so
    # we're guaranteed to enter this test with no active instance.
    with pytest.raises(RuntimeError, match="no active instance"), parbaked.session_scope():
        pass


def test_session_scope_works_inside_cli_active_scope(tmp_path: Path) -> None:
    """#663 — under ``_cli_active_scope(engine)``, ``session_scope`` must
    yield a usable Session bound to that engine, even when no real
    ``Parbaked`` is installed via ``create_app()``. This is the
    contract gap a16/#636 left for the CLI / MCP surfaces: hooks fire
    in those surfaces but ``runtime._active`` is None, so a consumer
    ``on_approve`` body reaching for ``session_scope()`` previously
    raised ``RuntimeError("no active instance")``.
    """
    from sqlmodel import create_engine

    db_path = tmp_path / "cli.db"
    engine = create_engine(f"sqlite:///{db_path}")
    # Sanity: no active instance going in.
    assert runtime._active is None

    with runtime._cli_active_scope(engine), parbaked.session_scope() as session:
        assert isinstance(session, Session)
        assert session.bind is engine

    # Restored on exit so other code paths see no surprise.
    assert runtime._active is None


def test_cli_active_scope_does_not_overwrite_real_parbaked(tmp_path: Path) -> None:
    """If a real ``Parbaked`` is already installed (HTTP test sharing
    the process), ``_cli_active_scope`` must NOT shadow it — the real
    engine stays authoritative inside and after the ``with`` block."""
    from sqlmodel import create_engine

    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    real_pb = runtime._get_active()
    other_engine = create_engine(f"sqlite:///{tmp_path / 'other.db'}")

    with runtime._cli_active_scope(other_engine), parbaked.session_scope() as session:
        # The real Parbaked's engine wins, not the CLI proxy's.
        assert session.bind is real_pb.engine

    assert runtime._get_active() is real_pb


def test_cli_active_scope_restores_on_exception(tmp_path: Path) -> None:
    """``_active`` must be restored even when the body raises (#663)."""
    from sqlmodel import create_engine

    engine = create_engine(f"sqlite:///{tmp_path / 'x.db'}")
    assert runtime._active is None
    with pytest.raises(RuntimeError, match="boom"), runtime._cli_active_scope(engine):
        raise RuntimeError("boom")
    assert runtime._active is None


def test_cli_users_approve_fires_hook_that_uses_session_scope(
    tmp_path: Path, monkeypatch,
) -> None:
    """End-to-end #663: ``parbaked users approve`` invokes the consumer's
    ``on_approve`` hook, and a hook body that reaches for
    ``session_scope()`` must get a usable session — not RuntimeError.

    Without the #663 fix the hook fires, ``session_scope()`` raises
    ``RuntimeError("no active instance")``, ``Hooks.fire`` swallows it
    (per the lifecycle hooks contract), and the CLI claims success
    while the side-effect silently never happened. This regression
    test pins the contract: the hook's session write actually lands.
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from parbaked.app import Parbaked
    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'parbaked.db'}")
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    # ``hooks.py``: the hook body opens a session via the public
    # ``session_scope`` and writes the user's email into a sentinel
    # row keyed off ``users.id`` so we can prove the session is bound
    # to the right engine (foreign-key resolves).
    sentinel = tmp_path / "hook_fired.txt"
    (tmp_path / "hooks.py").write_text(textwrap.dedent(f"""
        from pathlib import Path
        from parbaked import session_scope

        def on_approve(user):
            with session_scope() as session:
                # Round-trip: prove the session is live.
                assert session is not None
                Path({str(sentinel)!r}).write_text(user.email)
    """).lstrip())

    # Boot a real Parbaked once to create the schema + seed alice.
    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'parbaked.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)
    r = client.post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "Alice", "password": "longenoughpassword"},
    )
    assert r.status_code == 201, r.text

    # Tear down the HTTP _active so the CLI command genuinely runs
    # without a pre-installed Parbaked — mirrors the real CLI path
    # (a separate process with no create_app() call).
    runtime._reset_for_tests()
    assert runtime._active is None

    # Now run the CLI ``users approve``. The fix wraps the hook-
    # firing service call in ``_cli_active_scope`` so
    # ``session_scope()`` inside ``on_approve`` resolves.
    cli_runner = CliRunner()
    result = cli_runner.invoke(
        cli_app, ["users", "approve", "alice@example.com", "--no-email"]
    )
    assert result.exit_code == 0, result.output
    assert sentinel.exists(), (
        "on_approve did not complete — session_scope() inside the hook "
        "likely raised RuntimeError, which Hooks.fire swallowed. "
        "The CLI claimed success while the side-effect silently never landed."
    )
    assert sentinel.read_text() == "alice@example.com"

    # Cleanup: drop the autoloaded hooks module so subsequent tests
    # get a fresh exec_module (matches the test_cli teardown pattern).
    import sys as _sys
    _sys.modules.pop("parbaked_consumer_hooks", None)
    # Restore _active = None (CliRunner finished a CLI invocation,
    # which under our fix transiently installs the proxy and restores
    # on exit; double-check the restore actually happened).
    assert runtime._active is None


def _write_models_with_unique_table(tmp_path: Path, table_name: str) -> None:
    """Write a ``models.py`` declaring a single table whose ``__tablename__``
    is ``table_name``. Each #681 regression test gets its own table
    name so cross-test SQLModel metadata pollution (the suite shares
    the global ``SQLModel.metadata`` registry across tmp_paths) doesn't
    fire ``InvalidRequestError: Table 'X' is already defined``.
    """
    (tmp_path / "models.py").write_text(textwrap.dedent(f"""
        from sqlmodel import Field, SQLModel
        from uuid import UUID

        class Note(SQLModel, table=True, extend_existing=True):
            __tablename__ = {table_name!r}
            id: int | None = Field(default=None, primary_key=True)
            user_id: UUID | None = Field(default=None, foreign_key="users.id")
            body: str
    """).lstrip())


def test_session_scope_auto_commits_on_clean_exit(tmp_path: Path) -> None:
    """#681: ``with session_scope() as s: s.add(...)`` (no explicit
    commit) must persist the row when the body exits cleanly. Pre-fix
    the underlying ``Session(engine)`` context manager closed without
    committing, so the write was silently dropped — a footgun for
    agents writing the natural-looking shape."""
    _write_models_with_unique_table(tmp_path, "note_681_auto")
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    from models import Note  # noqa: PLC0415 — models.py is the consumer's table

    # No explicit commit inside the block.
    with parbaked.session_scope() as session:
        session.add(Note(body="auto-commit"))

    # Fresh session must observe the row that the previous block wrote.
    with parbaked.session_scope() as session:
        from sqlmodel import select  # noqa: PLC0415
        rows = session.exec(select(Note)).all()
        assert len(rows) == 1
        assert rows[0].body == "auto-commit"


def test_session_scope_explicit_commit_then_auto_commit_is_noop(
    tmp_path: Path,
) -> None:
    """#681: explicit ``session.commit()`` inside the body remains valid
    — the trailing auto-commit becomes a no-op so existing hook bodies
    that committed explicitly keep working without double-write or
    error."""
    _write_models_with_unique_table(tmp_path, "note_681_explicit")
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    from models import Note  # noqa: PLC0415
    from sqlmodel import select  # noqa: PLC0415

    with parbaked.session_scope() as session:
        session.add(Note(body="explicit-commit"))
        session.commit()
        # Body continues — the auto-commit at scope exit must not raise
        # and must not duplicate the row.

    with parbaked.session_scope() as session:
        rows = session.exec(select(Note)).all()
        assert len(rows) == 1
        assert rows[0].body == "explicit-commit"


def test_session_scope_rollback_on_exception(tmp_path: Path) -> None:
    """#681: if the body raises, pending writes are rolled back and the
    exception propagates. Without the rollback an in-progress transaction
    could leak into a sibling session via the connection pool."""
    _write_models_with_unique_table(tmp_path, "note_681_rollback")
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    from models import Note  # noqa: PLC0415
    from sqlmodel import select  # noqa: PLC0415

    with pytest.raises(ValueError, match="boom"):
        with parbaked.session_scope() as session:
            session.add(Note(body="rolled-back"))
            raise ValueError("boom")

    with parbaked.session_scope() as session:
        rows = session.exec(select(Note)).all()
        assert rows == []
