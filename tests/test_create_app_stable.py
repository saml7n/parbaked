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
