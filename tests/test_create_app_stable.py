"""``parbaked.runtime.create_app`` is the v1.0-stable kernel entry point (#50).

Pin the contract: returns a FastAPI app, accepts the documented kwargs,
works from a non-cwd ``config_path`` (monorepo layouts), idempotent
across repeated calls.

Not a path back to library mode — there's no way to ask ``create_app``
to skip parbaked's installer or selectively replace parts of the kernel.
"""

from __future__ import annotations

import os
import textwrap
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig, runtime
from parbaked.email import ConsoleEmail


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    """Clean cwd + env + module-level active instance per test."""
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)
    runtime._reset_for_tests()
    yield
    runtime._reset_for_tests()


def _build(tmp_path: Path, **kwargs) -> FastAPI:
    return runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
        **kwargs,
    )


# -------------------- gunicorn-style import shape --------------------


def test_create_app_returns_fastapi_instance(tmp_path: Path) -> None:
    """``app = create_app()`` from a ``wsgi.py``-style module returns a
    FastAPI instance that any ASGI server can mount."""
    app = _build(tmp_path)
    assert isinstance(app, FastAPI)


def test_create_app_app_serves_parbaked_routes(tmp_path: Path) -> None:
    """The returned app has parbaked's auth + admin + health wired."""
    app = _build(tmp_path)
    client = TestClient(app)
    # /health is parbaked's
    assert client.get("/health").status_code == 200
    # /auth/admin is parbaked's (login form)
    assert client.get("/auth/admin/login").status_code == 200


# -------------------- routes_dir override --------------------


def _write_route(routes: Path, name: str, body: str = "ok") -> None:
    routes.mkdir(parents=True, exist_ok=True)
    (routes / name).write_text(
        textwrap.dedent(
            f"""
            from fastapi import APIRouter
            router = APIRouter()
            @router.get("")
            def view():
                return "{body}"
            """
        ).lstrip()
    )


def test_create_app_honours_explicit_routes_dir(tmp_path: Path) -> None:
    custom = tmp_path / "weird_routes"
    _write_route(custom, "ping.py", "pong")
    app = _build(tmp_path, routes_dir=custom)
    assert TestClient(app).get("/ping").json() == "pong"


def test_create_app_uses_config_routes_dir_when_no_override(tmp_path: Path) -> None:
    routes = tmp_path / "myroutes"
    _write_route(routes, "ping.py", "from-config")
    cfg = ParbakedConfig(routes_dir=str(routes))
    app = runtime.create_app(
        config=cfg,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    assert TestClient(app).get("/ping").json() == "from-config"


# -------------------- config_path (monorepo layouts) --------------------


def test_create_app_loads_config_from_config_path(tmp_path: Path) -> None:
    """In a monorepo, ``parbaked.toml`` may live in a subfolder. Passing
    ``config_path`` lets gunicorn-style consumers point at it without
    requiring an ``os.chdir`` in their wsgi.py."""
    project = tmp_path / "services" / "api"
    project.mkdir(parents=True)
    (project / "parbaked.toml").write_text('app_name = "from-subdir"\n')
    # Stay in tmp_path as cwd; let config_path find parbaked.toml
    app = runtime.create_app(
        config_path=project,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    pb = runtime._get_active()
    assert pb.config.app_name == "from-subdir"
    assert isinstance(app, FastAPI)


def test_create_app_config_path_routes_and_models_resolve_from_project_root(
    tmp_path: Path, monkeypatch,
) -> None:
    """#519: pre-fix, ``create_app(config_path=...)`` chdir'd for the
    ``ParbakedConfig()`` call only — every downstream discovery
    (routes/, models.py, hooks.py, frontend source_dir) then read from
    the OUTER cwd, missing the project's actual files. Now the chdir
    spans the whole ``create_app`` body. Monorepo layouts work.

    Build a project at ``tmp_path/proj`` with a routes/ file and a
    models.py declaring a custom table, then call ``create_app`` from
    ``tmp_path`` (NOT ``tmp_path/proj``) with ``config_path='proj'``.
    Assert the custom route mounted AND the custom table registered."""
    from sqlmodel import SQLModel

    project = tmp_path / "proj"
    project.mkdir()
    (project / "parbaked.toml").write_text('app_name = "monorepo-proj"\n')
    (project / "routes").mkdir()
    (project / "routes" / "ping.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('/ping')\n"
        "def ping():\n"
        "    return {'pong': True}\n"
    )
    (project / "models.py").write_text(
        "from sqlmodel import Field, SQLModel\n"
        "class MonorepoThing(SQLModel, table=True):\n"
        "    id: int | None = Field(default=None, primary_key=True)\n"
        "    name: str\n"
    )

    monkeypatch.chdir(tmp_path)  # NOT tmp_path/proj
    app = runtime.create_app(
        config_path=project,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    # 1. Custom route mounted from project's routes/ — not from cwd.
    # Routes are auto-mounted under a prefix derived from the filename
    # (``ping.py`` → ``/ping``), so the inner ``@router.get('/ping')``
    # resolves to ``/ping/ping``. Any path containing ``ping`` is a
    # signal the file was discovered.
    paths = [r.path for r in app.routes if hasattr(r, "path")]
    assert any("ping" in p for p in paths), (
        f"expected a route mounted from {project}/routes/ping.py — none "
        f"found in: {paths}"
    )

    # 2. Custom model imported from project's models.py — not from cwd.
    assert "monorepothing" in SQLModel.metadata.tables, (
        "MonorepoThing table should have registered with SQLModel.metadata "
        f"after autoload of {project}/models.py; got: "
        f"{list(SQLModel.metadata.tables.keys())}"
    )

    # 3. cwd was restored on exit (no permanent side-effect).
    assert Path.cwd() == tmp_path


def test_create_app_accepts_config_path_as_file_too(tmp_path: Path) -> None:
    """``config_path`` should accept either the directory or the file
    path — the issue spec is loose, both are natural."""
    project = tmp_path / "elsewhere"
    project.mkdir()
    toml = project / "parbaked.toml"
    toml.write_text('app_name = "via-file-path"\n')
    runtime.create_app(
        config_path=toml,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    assert runtime._get_active().config.app_name == "via-file-path"


# -------------------- explicit config kwarg wins --------------------


def test_create_app_explicit_config_wins_over_config_path(tmp_path: Path) -> None:
    project = tmp_path / "elsewhere"
    project.mkdir()
    (project / "parbaked.toml").write_text('app_name = "from-file"\n')
    cfg = ParbakedConfig(app_name="explicit-wins")
    runtime.create_app(
        config=cfg,
        config_path=project,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    assert runtime._get_active().config.app_name == "explicit-wins"


def test_create_app_config_path_ignored_when_config_is_passed(
    tmp_path: Path, monkeypatch,
) -> None:
    """The ``create_app`` docstring documents ``config_path`` as
    "Ignored when config= is passed explicitly." Pre-#546 review, the
    #519 fix that chdir'd for the project-root discovery violated
    that contract — it chdir'd unconditionally when ``config_path``
    was set, silently shifting cwd for downstream discovery even when
    the caller had ALSO passed a fully-constructed ``config=``.
    Devin caught the regression on PR #546.

    The fix: gate the chdir on ``config is None``. When both
    ``config=`` and ``config_path=`` are passed, behave as if
    ``config_path`` weren't there at all (per the docstring) —
    discovery resolves from cwd, not from ``config_path``.
    """
    project = tmp_path / "elsewhere"
    project.mkdir()
    (project / "parbaked.toml").write_text('app_name = "from-file"\n')
    # Plant a routes/ inside config_path that, if discovery WERE
    # honouring config_path, would mount. With the contract honoured,
    # cwd is tmp_path and we never discover this file.
    (project / "routes").mkdir()
    (project / "routes" / "secret.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('/secret')\n"
        "def secret():\n"
        "    return {'leak': True}\n"
    )

    monkeypatch.chdir(tmp_path)  # cwd is OUTSIDE the config_path project
    cfg = ParbakedConfig(app_name="explicit-wins")
    app = runtime.create_app(
        config=cfg,
        config_path=project,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    # config_path is ignored → secret.py is NOT discovered.
    paths = [r.path for r in app.routes if hasattr(r, "path")]
    assert "/secret/secret" not in paths, (
        "config_path-based discovery fired even though config= was "
        "passed explicitly — violates the documented contract that "
        "config_path is ignored when config= is provided. Paths: "
        f"{paths}"
    )

    # cwd was untouched (no permanent side effect, no transient one
    # either — the chdir gate should have skipped entirely).
    assert Path.cwd() == tmp_path


# -------------------- idempotency --------------------


def test_create_app_called_twice_returns_independent_apps(tmp_path: Path) -> None:
    """Calling create_app() twice doesn't corrupt state — each call
    returns a fresh, independent FastAPI app with its own DB and
    routes. The module-level current_user proxy tracks the most-recent
    instance (fine for the production one-process shape)."""
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    app1 = _build(a)
    app2 = _build(b)
    assert app1 is not app2
    # Both apps serve parbaked routes correctly
    assert TestClient(app1).get("/health").status_code == 200
    assert TestClient(app2).get("/health").status_code == 200


# -------------------- #745: child-side belt-and-braces ----------------
#
# When somebody runs ``uvicorn parbaked.runtime:create_app --factory``
# directly (bypassing the parbaked CLI), the parent's #745 pre-flight
# in ``parbaked.cli.ops.dev`` never runs. ``_create_app_inner`` itself
# must surface a bad ``PARBAKED_*`` env var as friendly stderr text +
# ``sys.exit(1)`` — not a 60-line ``Process SpawnProcess-1`` + pydantic
# traceback on every uvicorn reload cycle. Sibling-family completion
# of #734.


def test_create_app_child_handles_bad_config_with_friendly_stderr(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """``create_app()`` with ``PARBAKED_ENV=prod`` (typo for
    ``production``) exits 1 with the friendly
    ``✗ PARBAKED_ENV='prod': ...`` line on stderr — no Rich traceback,
    no ``ValidationError`` panel.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_ENV", "prod")
    with pytest.raises(SystemExit) as excinfo:
        runtime.create_app()
    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    # Friendly text on stderr — env var named + ✗ glyph.
    assert "PARBAKED_ENV" in captured.err
    assert "✗" in captured.err
    # No raw pydantic traceback in either stream.
    assert "Traceback" not in captured.err
    assert "Traceback" not in captured.out
    assert "ValidationError" not in captured.err
    assert "ValidationError" not in captured.out


def test_create_app_child_handles_bad_database_url(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """``PARBAKED_DATABASE_URL`` with an unknown scheme surfaces a clean
    friendly stderr line, NOT a raw ``NoSuchModuleError`` traceback.
    Exercises the sqlalchemy-side translation path inside
    ``_create_app_inner``.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", "not://valid")
    with pytest.raises(SystemExit) as excinfo:
        runtime.create_app()
    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "PARBAKED_DATABASE_URL" in captured.err
    assert "✗" in captured.err
    assert "Traceback" not in captured.err
    assert "NoSuchModuleError" not in captured.err
