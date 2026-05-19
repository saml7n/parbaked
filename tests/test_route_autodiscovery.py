"""Convention-based route auto-discovery from ``./routes/`` (#45).

Pins the contract: drop a ``.py`` file in ``routes/``, it shows up on
the app at the path-derived prefix, with no main.py plumbing required.
"""

from __future__ import annotations

import os
import textwrap
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from parbaked import runtime
from parbaked.auth.models import User, UserStatus
from parbaked.email import ConsoleEmail
from tests._admin_helpers import admin_login


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch, tmp_path):
    """Each test gets its own routes dir, secrets file, DB — no env leaks."""
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)
    runtime._reset_for_tests()
    yield
    runtime._reset_for_tests()


def _build_app(tmp_path: Path, routes_dir: Path | None = None, **kwargs):
    return runtime.create_app(
        routes_dir=routes_dir,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=kwargs.pop("buf", StringIO())),
        banner=False,
        **kwargs,
    )


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content).lstrip())


# -------------------- empty / missing dir --------------------


def test_missing_routes_dir_is_a_quiet_no_op(tmp_path: Path) -> None:
    """No routes/ folder means parbaked still boots — just no user routes."""
    app = _build_app(tmp_path, routes_dir=tmp_path / "does-not-exist")
    client = TestClient(app)
    # parbaked's own routes still work
    assert client.get("/health").status_code == 200


def test_empty_routes_dir_is_a_quiet_no_op(tmp_path: Path) -> None:
    routes = tmp_path / "routes"
    routes.mkdir()
    app = _build_app(tmp_path, routes_dir=routes)
    assert TestClient(app).get("/health").status_code == 200


# -------------------- single + nested --------------------


def test_single_route_file_mounted_at_filename(tmp_path: Path) -> None:
    routes = tmp_path / "routes"
    _write(
        routes / "dashboard.py",
        """
        from fastapi import APIRouter
        router = APIRouter()

        @router.get("")
        def view():
            return {"ok": True}
        """,
    )
    app = _build_app(tmp_path, routes_dir=routes)
    r = TestClient(app).get("/dashboard")
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_nested_route_file_uses_path_prefix(tmp_path: Path) -> None:
    routes = tmp_path / "routes"
    _write(
        routes / "api" / "users.py",
        """
        from fastapi import APIRouter
        router = APIRouter()

        @router.get("")
        def list_users():
            return [{"id": 1}]
        """,
    )
    app = _build_app(tmp_path, routes_dir=routes)
    r = TestClient(app).get("/api/users")
    assert r.status_code == 200
    assert r.json() == [{"id": 1}]


def test_webhooks_subdir_mounts_under_webhooks_prefix(tmp_path: Path) -> None:
    """#273: ``routes/webhooks/github.py`` auto-discovers at
    ``/webhooks/github``. This is the same generic ``_path_to_prefix``
    behaviour that already serves ``routes/api/foo.py`` → ``/api/foo``;
    the test pins the contract so the conventional ``routes/webhooks/``
    location stays a documented mount point.
    """
    routes = tmp_path / "routes"
    _write(
        routes / "webhooks" / "github.py",
        """
        from fastapi import APIRouter
        router = APIRouter()

        @router.post("")
        def receive():
            return {"received": True}
        """,
    )
    app = _build_app(tmp_path, routes_dir=routes)
    r = TestClient(app).post("/webhooks/github")
    assert r.status_code == 200
    assert r.json() == {"received": True}


def test_index_py_mounts_at_root(tmp_path: Path) -> None:
    routes = tmp_path / "routes"
    _write(
        routes / "index.py",
        """
        from fastapi import APIRouter
        router = APIRouter()

        @router.get("/")
        def home():
            return {"home": True}
        """,
    )
    app = _build_app(tmp_path, routes_dir=routes)
    r = TestClient(app).get("/")
    assert r.status_code == 200
    assert r.json() == {"home": True}


# -------------------- no router / skip --------------------


def test_file_without_router_is_skipped(tmp_path: Path) -> None:
    routes = tmp_path / "routes"
    _write(routes / "helpers.py", "FOO = 1\n")
    _write(
        routes / "real.py",
        """
        from fastapi import APIRouter
        router = APIRouter()
        @router.get("")
        def view():
            return {"ok": True}
        """,
    )
    app = _build_app(tmp_path, routes_dir=routes)
    # Real route works
    assert TestClient(app).get("/real").status_code == 200
    # Helpers file was imported (no crash) but contributes no routes
    assert TestClient(app).get("/helpers").status_code == 404


def test_underscore_prefixed_files_ignored(tmp_path: Path) -> None:
    """Dotfiles convention: ``_internal.py`` won't be imported."""
    routes = tmp_path / "routes"
    _write(
        routes / "_internal.py",
        """
        raise RuntimeError("should not be imported")
        """,
    )
    _write(
        routes / "public.py",
        """
        from fastapi import APIRouter
        router = APIRouter()
        @router.get("")
        def view():
            return {"ok": True}
        """,
    )
    # If _internal.py had been loaded the create_app() call would raise
    app = _build_app(tmp_path, routes_dir=routes)
    assert TestClient(app).get("/public").status_code == 200


# -------------------- import errors --------------------


def test_syntax_error_in_route_file_aborts_with_clear_message(tmp_path: Path) -> None:
    routes = tmp_path / "routes"
    _write(routes / "broken.py", "def oops(:\n    pass\n")
    with pytest.raises(RuntimeError) as exc_info:
        _build_app(tmp_path, routes_dir=routes)
    # The message names the offending file so the dev can find it
    assert "broken.py" in str(exc_info.value)


def test_missing_import_in_route_file_aborts_with_clear_message(tmp_path: Path) -> None:
    routes = tmp_path / "routes"
    _write(routes / "needs_thing.py", "import nonexistent_module_xyz\n")
    with pytest.raises(RuntimeError) as exc_info:
        _build_app(tmp_path, routes_dir=routes)
    assert "needs_thing.py" in str(exc_info.value)


# -------------------- shadow detection (#190) --------------------


def test_route_shadowing_health_raises_runtime_error(tmp_path: Path) -> None:
    """#190: a user route at /health would silently shadow (or be shadowed
    by) parbaked's own /health probe. parbaked must abort at create_app
    time with a message that names the offending file.
    """
    routes = tmp_path / "routes"
    _write(
        routes / "health.py",
        """
        from fastapi import APIRouter
        router = APIRouter()
        @router.get("")
        def custom_health():
            return {"src": "user"}
        """,
    )
    with pytest.raises(RuntimeError) as exc_info:
        _build_app(tmp_path, routes_dir=routes)
    msg = str(exc_info.value)
    assert "health.py" in msg
    assert "/health" in msg


def test_route_shadowing_auth_login_raises_runtime_error(tmp_path: Path) -> None:
    """#190: dropping ``routes/auth/login.py`` either silently overwrites
    parbaked's /auth/login or gets shadowed by it. Either outcome is
    confusing — fail loudly instead.
    """
    routes = tmp_path / "routes"
    _write(
        routes / "auth" / "login.py",
        """
        from fastapi import APIRouter
        router = APIRouter()
        @router.post("")
        def custom_login():
            return {"src": "user"}
        """,
    )
    with pytest.raises(RuntimeError) as exc_info:
        _build_app(tmp_path, routes_dir=routes)
    msg = str(exc_info.value)
    assert "login.py" in msg
    # The /auth/* namespace is reserved — the message should mention it.
    assert "/auth" in msg


def test_route_inside_auth_namespace_raises_even_if_no_direct_collision(
    tmp_path: Path,
) -> None:
    """#190: the entire /auth/* subtree is parbaked's, so ``routes/auth/foo.py``
    is rejected even if /auth/foo isn't an existing parbaked endpoint —
    parbaked may add it in a future minor release.
    """
    routes = tmp_path / "routes"
    _write(
        routes / "auth" / "magic.py",
        """
        from fastapi import APIRouter
        router = APIRouter()
        @router.get("")
        def view():
            return {"src": "user"}
        """,
    )
    with pytest.raises(RuntimeError) as exc_info:
        _build_app(tmp_path, routes_dir=routes)
    msg = str(exc_info.value)
    assert "magic.py" in msg


def test_routes_outside_reserved_namespace_still_mount(tmp_path: Path) -> None:
    """Sanity: the collision check must not over-fire on innocent paths."""
    routes = tmp_path / "routes"
    _write(
        routes / "healthcheck.py",  # NOT /health — different word, allowed
        """
        from fastapi import APIRouter
        router = APIRouter()
        @router.get("")
        def view():
            return {"src": "user"}
        """,
    )
    _write(
        routes / "authors.py",  # NOT under /auth/ subtree
        """
        from fastapi import APIRouter
        router = APIRouter()
        @router.get("")
        def view():
            return {"src": "authors"}
        """,
    )
    app = _build_app(tmp_path, routes_dir=routes)
    client = TestClient(app)
    assert client.get("/healthcheck").json() == {"src": "user"}
    assert client.get("/authors").json() == {"src": "authors"}
    # parbaked's own /health is still reachable.
    assert client.get("/health").status_code == 200


# -------------------- coexistence with parbaked routes --------------------


def test_user_route_coexists_with_parbaked_routes(tmp_path: Path) -> None:
    """Both ``/auth/admin`` and ``/dashboard`` work — no prefix collision."""
    routes = tmp_path / "routes"
    _write(
        routes / "dashboard.py",
        """
        from fastapi import APIRouter
        router = APIRouter()
        @router.get("")
        def view():
            return {"src": "user"}
        """,
    )
    app = _build_app(tmp_path, routes_dir=routes)
    client = TestClient(app)
    assert client.get("/dashboard").json() == {"src": "user"}
    # parbaked's admin login form renders
    r = client.get("/auth/admin")
    assert r.status_code == 200
    assert "parbaked admin" in r.text.lower()


# -------------------- current_user injection --------------------


def test_current_user_works_in_user_route(tmp_path: Path) -> None:
    """``Depends(parbaked.current_user)`` in a user route gates with 401 / 200."""
    routes = tmp_path / "routes"
    _write(
        routes / "me.py",
        """
        from fastapi import APIRouter, Depends
        from parbaked.runtime import current_user

        router = APIRouter()

        @router.get("")
        def me(user = Depends(current_user)):
            return {"email": user.email}
        """,
    )
    app = _build_app(tmp_path, routes_dir=routes)
    client = TestClient(app)

    # Without auth: 401
    assert client.get("/me").status_code == 401

    # Signup → admin approve → login → /me works
    client.post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "A", "password": "longpassword1"},
    )
    admin_login(client, "testadminpass")
    # Skip the email-verify + admin-approve flow by flipping the row
    # directly — the routes-discovery test isn't a re-test of approval.
    pb = runtime._get_active()
    with Session(pb.engine) as s:
        user = s.exec(select(User).where(User.email == "alice@example.com")).first()
        user.email_verified_at = datetime.now(UTC)
        user.status = UserStatus.active
        s.add(user)
        s.commit()

    login = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "longpassword1"},
    )
    assert login.status_code == 200, login.text
    body = login.json()
    # #366: ``token`` alias parity — same value as ``access_token``.
    assert body["token"] == body["access_token"]
    token = body["access_token"]

    r = client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    assert r.json() == {"email": "alice@example.com"}


# -------------------- config-driven routes_dir --------------------


def test_routes_dir_defaults_from_config(tmp_path: Path) -> None:
    """When called without an explicit routes_dir, config.routes_dir wins."""
    from parbaked import ParbakedConfig

    custom = tmp_path / "my_routes"
    _write(
        custom / "ping.py",
        """
        from fastapi import APIRouter
        router = APIRouter()
        @router.get("")
        def ping():
            return {"pong": True}
        """,
    )
    cfg = ParbakedConfig(routes_dir=str(custom))
    app = runtime.create_app(
        config=cfg,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    assert TestClient(app).get("/ping").json() == {"pong": True}
