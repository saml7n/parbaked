"""Per-app isolation of the request-scoped helpers (#793 Lift 6).

Pre-fix, ``parbaked.runtime`` kept the active :class:`Parbaked` instance
on a module-level global (``_active``) that ``create_app()`` overwrote
on every call. Multiple ``create_app()`` calls in the same Python
process — pytest fixtures, mounted multi-tenant ASGI, hot-reload
harnesses — silently late-bound every request handler that consulted
``current_user`` / ``get_session`` / ``session_scope`` to whichever app
was created LAST. That's a cross-tenant data-routing primitive in any
multi-app process: a request landing on app A could read app B's
``users`` table.

The fix stamps each :class:`Parbaked` onto its host ``FastAPI.state``
(``app.state.parbaked``) during install and lifts the lookup off the
module global onto :attr:`Request.app`. ``request.app`` is the app that
owns the request — including when apps are mounted under a parent ASGI
— so the engine resolves correctly without any module mutation.

These tests pin the per-app isolation contract: two parbaked apps in
the same process route their requests to their own engines, and the
helpers read off the request rather than the global.
"""

from __future__ import annotations

import os
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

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


def _build_app(tmp_path: Path, name: str) -> FastAPI:
    """Build a fresh parbaked app rooted at ``tmp_path/name`` with its
    own ``.parbaked.json`` + sqlite DB. Each app gets a unique
    ``app_name`` so a test can read it back off
    ``request.app.state.parbaked.config.app_name`` to identify which
    instance served the request.
    """
    project = tmp_path / name
    project.mkdir()
    (project / "parbaked.toml").write_text(f'app_name = "{name}"\n')
    return runtime.create_app(
        config_path=project,
        secrets_file=project / ".parbaked.json",
        database_url=f"sqlite:///{project / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )


def test_two_apps_in_same_process_have_isolated_users(tmp_path: Path) -> None:
    """**Security pin.** Two ``create_app()`` calls in the same Python
    process must serve each app's own ``users`` table — NOT collapse
    onto whichever app was created last.

    Pre-#793 the second ``create_app()`` overwrote ``runtime._active``,
    so ``current_user`` / ``get_session`` / ``session_scope`` inside
    app A late-bound to app B's engine. ``GET /auth/me`` on app A
    after app B booted would resolve the JWT against app B's user
    table (right ID, wrong tenant) — or, more commonly,
    ``user-not-found 401`` because B's table didn't contain A's user.
    Same family: a write in a consumer route on app A landed in app
    B's database. Cross-tenant data routing primitive.

    Mount both apps under a parent ASGI at different prefixes (the
    multi-tenant shape) so requests reach each by URL, and sign up a
    distinct user on each. Then hit each app's ``/auth/me`` with that
    app's JWT and assert the response carries the right email — proof
    that ``current_user`` resolves against the app owning the request,
    not the last-created module global.
    """
    app_a = _build_app(tmp_path, "tenant_a")
    app_b = _build_app(tmp_path, "tenant_b")

    parent = FastAPI()
    parent.mount("/a", app_a)
    parent.mount("/b", app_b)

    client = TestClient(parent)

    # Sign up a distinct user on each tenant.
    r_a = client.post(
        "/a/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "longenoughpassword",
        },
    )
    assert r_a.status_code == 201, r_a.text

    r_b = client.post(
        "/b/auth/signup",
        json={
            "email": "bob@example.com",
            "name": "Bob",
            "password": "longenoughpassword",
        },
    )
    assert r_b.status_code == 201, r_b.text

    # Each app's user MUST live in its own DB. Read both apps' user
    # tables off their respective engines and assert no cross-bleed.
    from sqlmodel import select

    from parbaked.auth.models import User

    pb_a = app_a.state.parbaked
    pb_b = app_b.state.parbaked
    assert pb_a is not pb_b, "each app must own its own Parbaked instance"
    assert pb_a.engine is not pb_b.engine

    with Session(pb_a.engine) as s:
        emails_a = {u.email for u in s.exec(select(User)).all()}
    with Session(pb_b.engine) as s:
        emails_b = {u.email for u in s.exec(select(User)).all()}

    # Pre-fix both sets would have shown the same email — whichever
    # signup landed last in the global ``_active`` — because both
    # ``/auth/signup`` handlers resolved their DB session against the
    # same engine. Now the two engines are independent.
    assert "alice@example.com" in emails_a
    assert "alice@example.com" not in emails_b, (
        "alice should be in tenant_a's DB only — cross-tenant routing bug"
    )
    assert "bob@example.com" in emails_b
    assert "bob@example.com" not in emails_a, (
        "bob should be in tenant_b's DB only — cross-tenant routing bug"
    )


def test_current_user_reads_request_app_state(tmp_path: Path) -> None:
    """A consumer route on app A using ``Depends(current_user)`` must
    resolve against app A's :class:`Parbaked`, even when app B was
    created LATER in the same process (which would, pre-fix, overwrite
    the module global ``_active`` to point at B).

    Plant a consumer route on app A that returns the user's email,
    then build app B (clobbering the old global), then hit app A
    through a TestClient. If the helper read off the global the route
    would 401 (B's user table doesn't contain A's user). With the fix
    the lookup reads ``request.app.state.parbaked`` and resolves to
    A's user.
    """
    # Build app A first, plant a route that exercises ``current_user``.
    project_a = tmp_path / "app_a"
    project_a.mkdir()
    (project_a / "parbaked.toml").write_text('app_name = "app_a"\n')

    routes_a = project_a / "routes"
    routes_a.mkdir()
    (routes_a / "me.py").write_text(
        "from fastapi import APIRouter, Depends\n"
        "from parbaked import current_user\n"
        "router = APIRouter()\n"
        "@router.get('')\n"
        "def me(user = Depends(current_user)):\n"
        "    return {'email': user.email}\n"
    )

    app_a = runtime.create_app(
        config_path=project_a,
        secrets_file=project_a / ".parbaked.json",
        database_url=f"sqlite:///{project_a / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    # Sign up + log in a user on app A. We use the admin-API approve
    # path through the model layer to get an active user with a
    # signed token in one go.
    client_a = TestClient(app_a)
    r = client_a.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "longenoughpassword",
        },
    )
    assert r.status_code == 201, r.text

    # Flip alice to active so login succeeds (otherwise verify-email
    # blocks). Direct DB poke is the cheapest path for this assertion.
    from sqlmodel import select

    from parbaked.auth.models import User, UserStatus

    pb_a = app_a.state.parbaked
    with Session(pb_a.engine) as s:
        alice = s.exec(select(User).where(User.email == "alice@example.com")).one()
        alice.status = UserStatus.active
        alice.email_verified_at = alice.created_at
        s.add(alice)
        s.commit()

    r = client_a.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "longenoughpassword"},
    )
    assert r.status_code == 200, r.text
    token_a = r.json()["access_token"]

    # NOW boot app B in the same process. Pre-fix this overwrites
    # ``runtime._active`` to point at B, and a subsequent
    # ``current_user`` call on app A would resolve against B's engine.
    project_b = tmp_path / "app_b"
    project_b.mkdir()
    (project_b / "parbaked.toml").write_text('app_name = "app_b"\n')
    app_b = runtime.create_app(
        config_path=project_b,
        secrets_file=project_b / ".parbaked.json",
        database_url=f"sqlite:///{project_b / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    # Sanity: the global now points at B.
    assert runtime._active is app_b.state.parbaked
    assert runtime._active is not pb_a

    # Hit app A's consumer route. The fix means ``current_user`` reads
    # off ``request.app.state.parbaked`` — which is ``pb_a`` — and
    # resolves alice from A's DB. Pre-fix it'd read ``_active`` (=B)
    # and 401.
    r = client_a.get("/me", headers={"Authorization": f"Bearer {token_a}"})
    assert r.status_code == 200, r.text
    assert r.json() == {"email": "alice@example.com"}


def test_get_session_uses_request_app_engine(tmp_path: Path) -> None:
    """A consumer route on app A using ``Depends(get_session)`` must
    yield a Session bound to app A's engine, even after app B has
    been created in the same process (overwriting the module global).
    """
    project_a = tmp_path / "app_a"
    project_a.mkdir()
    (project_a / "parbaked.toml").write_text('app_name = "app_a"\n')

    routes_a = project_a / "routes"
    routes_a.mkdir()
    # Return the engine URL so the test can assert which DB the
    # session was bound to.
    (routes_a / "where.py").write_text(
        "from fastapi import APIRouter, Depends\n"
        "from sqlmodel import Session\n"
        "from parbaked import get_session\n"
        "router = APIRouter()\n"
        "@router.get('')\n"
        "def where(session: Session = Depends(get_session)):\n"
        "    return {'url': str(session.bind.url)}\n"
    )

    app_a = runtime.create_app(
        config_path=project_a,
        secrets_file=project_a / ".parbaked.json",
        database_url=f"sqlite:///{project_a / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    pb_a_url = str(app_a.state.parbaked.engine.url)

    # Build app B AFTER app A — overwrites ``_active`` pre-fix.
    project_b = tmp_path / "app_b"
    project_b.mkdir()
    (project_b / "parbaked.toml").write_text('app_name = "app_b"\n')
    app_b = runtime.create_app(
        config_path=project_b,
        secrets_file=project_b / ".parbaked.json",
        database_url=f"sqlite:///{project_b / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    pb_b_url = str(app_b.state.parbaked.engine.url)
    assert pb_a_url != pb_b_url

    # Sanity: global now points at B.
    assert runtime._active is app_b.state.parbaked

    # Hit app A's ``/where`` — must report A's DB URL, not B's.
    client_a = TestClient(app_a)
    r = client_a.get("/where")
    assert r.status_code == 200, r.text
    assert r.json() == {"url": pb_a_url}


def test_session_scope_uses_request_app_engine(tmp_path: Path) -> None:
    """``session_scope(request)`` from inside a request handler must
    open against ``request.app.state.parbaked.engine``, not the
    module-level ``_active`` (which a sibling app boot may have
    overwritten).

    The contextmanager form is the hook / background-job surface;
    when a route handler does have a live :class:`Request` (e.g. it
    wants the auto-commit semantics from #681 without taking a
    Depends-driven session) it should forward the request to keep
    per-app isolation intact.
    """
    project_a = tmp_path / "app_a"
    project_a.mkdir()
    (project_a / "parbaked.toml").write_text('app_name = "app_a"\n')

    routes_a = project_a / "routes"
    routes_a.mkdir()
    (routes_a / "scope_url.py").write_text(
        "from fastapi import APIRouter, Request\n"
        "from parbaked import session_scope\n"
        "router = APIRouter()\n"
        "@router.get('')\n"
        "def scope_url(request: Request):\n"
        "    with session_scope(request) as session:\n"
        "        return {'url': str(session.bind.url)}\n"
    )

    app_a = runtime.create_app(
        config_path=project_a,
        secrets_file=project_a / ".parbaked.json",
        database_url=f"sqlite:///{project_a / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    pb_a_url = str(app_a.state.parbaked.engine.url)

    # Boot app B in the same process to overwrite the global.
    project_b = tmp_path / "app_b"
    project_b.mkdir()
    (project_b / "parbaked.toml").write_text('app_name = "app_b"\n')
    app_b = runtime.create_app(
        config_path=project_b,
        secrets_file=project_b / ".parbaked.json",
        database_url=f"sqlite:///{project_b / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    pb_b_url = str(app_b.state.parbaked.engine.url)
    assert pb_a_url != pb_b_url

    # Sanity: global is now B.
    assert runtime._active is app_b.state.parbaked

    client_a = TestClient(app_a)
    r = client_a.get("/scope_url")
    assert r.status_code == 200, r.text
    assert r.json() == {"url": pb_a_url}, (
        "session_scope(request) must resolve to the request's own app, "
        "not whichever Parbaked was last created in this process"
    )


def test_install_binds_parbaked_on_app_state(tmp_path: Path) -> None:
    """Building a Parbaked against a FastAPI app must stamp it on
    ``app.state.parbaked`` — that's the per-app lookup surface the
    helpers read off. Documents the contract directly so a future
    refactor can't quietly stop populating it."""
    from parbaked.app import Parbaked

    app = FastAPI()
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    assert app.state.parbaked is pb


def test_pb_from_request_raises_when_app_state_missing() -> None:
    """``_pb_from_request`` must raise a helpful ``RuntimeError`` when
    the FastAPI app on the request wasn't built via
    ``create_app()`` / ``Parbaked(app)``. Pin the diagnostic so a
    consumer wiring the helpers against a hand-rolled FastAPI app
    gets a clear message rather than ``AttributeError: 'State' has
    no attribute 'parbaked'``.
    """
    from types import SimpleNamespace

    # Fake the minimum surface ``_pb_from_request`` reads off — a
    # request whose ``.app.state`` is a bare object with no
    # ``parbaked`` attribute.
    fake_request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    with pytest.raises(RuntimeError, match="request.app.state.parbaked"):
        runtime._pb_from_request(fake_request)  # type: ignore[arg-type]


def test_get_active_emits_deprecation_warning(tmp_path: Path) -> None:
    """``_get_active()`` is the back-compat shim — it still works but
    must emit a ``DeprecationWarning`` pointing at the v1.5 removal
    and the ``request.app.state.parbaked`` migration path."""
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    with pytest.warns(DeprecationWarning, match="v1.5"):
        runtime._get_active()
