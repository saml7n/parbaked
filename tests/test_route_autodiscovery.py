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


# -------------------- #874: routes/ sibling-relative imports --------------------


def test_scaffold_routes_example_demonstrates_absolute_imports() -> None:
    """The packaged ``routes/_example.py`` scaffold template must
    demonstrate the absolute-imports convention (#874).

    Background: route files are autoloaded under the synthetic
    ``parbaked_routes.*`` namespace via
    ``importlib.util.spec_from_file_location``. That namespace has
    no real parent package in ``sys.modules``, so sibling-relative
    imports (``from ..models import X``) raise
    ``attempted relative import beyond top-level package`` at boot.
    Pre-#874 the scaffold's ``_example.py`` was silent on this and
    new users discovered the constraint by stack trace; v1.4.1
    teaches the template to surface the rule + demonstrate the
    absolute form.

    Pin the template content so future drift can't silently delete
    the convention line. Brittle by design — if the convention
    changes (Path A in #874's brief, mounting under a consumer
    namespace) this test fires and forces the doc + template + this
    pin to all move in lockstep.
    """
    from parbaked.operations.scaffold import _starter_templates_dir

    example = _starter_templates_dir() / "routes" / "_example.py"
    body = example.read_text()
    # The convention is explained in the docstring.
    assert "absolute imports" in body, (
        "scaffold routes/_example.py must explain the absolute-imports "
        "convention in its docstring (#874)"
    )
    assert "parbaked_routes.*" in body, (
        "scaffold routes/_example.py must name the parbaked_routes.* "
        "namespace so the reader understands WHY relative imports fail "
        "(#874)"
    )
    # And demonstrates the absolute form (commented to keep _example
    # a no-op shape, but visible to anyone reading the template).
    assert "from models import" in body, (
        "scaffold routes/_example.py must demonstrate the absolute "
        "`from models import ...` form, not just describe it (#874)"
    )
    # And explicitly calls out the relative form as the wrong pattern.
    assert "from ..models" in body, (
        "scaffold routes/_example.py must explicitly mention the "
        "relative `from ..models` form as the wrong pattern so the "
        "agent reading the file can match the error message they "
        "saw (#874)"
    )


# -------------------- #905: scaffold self-doc extension --------------------


def test_scaffold_routes_example_self_documents_load_bearing_rules() -> None:
    """The packaged ``routes/_example.py`` scaffold template must
    self-contain short-form duplications of the load-bearing
    agent-DX rules so a scaffolded project remains discoverable
    offline-from-PyPI (#905).

    ``AGENTS.md`` is GitHub-hosted; the wheel doesn't ship a copy.
    Agents working off the installed package can't read it. The
    scaffold's docstring already demonstrates the absolute-imports
    rule (#874); v1.4.1 (#905) extends the same pattern to the
    other three rules that surface in the first hour of a new
    project:

    - ``require_admin`` usage (post-#873)
    - ``@ratelimit("5/minute")`` decorator (per #875)
    - Hyphen-rejection in route file names (per #875)

    Pin each rule by the smallest brittle marker that proves the
    docstring carries the convention — same shape as the #874 pin
    above. AGENTS.md stays canonical; the scaffold carries the
    irreducible-minimum subset.
    """
    from parbaked.operations.scaffold import _starter_templates_dir

    example = _starter_templates_dir() / "routes" / "_example.py"
    body = example.read_text()

    # require_admin: the canonical public-surface import + the
    # Depends(require_admin) pattern.
    assert "from parbaked import require_admin" in body, (
        "scaffold routes/_example.py must demonstrate the public "
        "`from parbaked import require_admin` import (post-#873, #905)"
    )
    assert "Depends(require_admin)" in body, (
        "scaffold routes/_example.py must demonstrate the "
        "`Depends(require_admin)` dependency-injection shape so a "
        "new agent can copy-paste the pattern (#905)"
    )

    # @ratelimit decorator + the up-to-5/6th-gets-429 semantics so
    # the agent reading the docstring knows the exact off-by-one
    # behaviour without needing to scroll AGENTS.md.
    assert '@ratelimit("5/minute")' in body, (
        "scaffold routes/_example.py must demonstrate the "
        '`@ratelimit("5/minute")` decorator one-liner (#875, #905)'
    )
    assert "429" in body, (
        "scaffold routes/_example.py must name the 429 response "
        "code so the rate-limit semantics are unambiguous (#905)"
    )

    # Hyphen-rejection: route file names are Python identifiers,
    # not URL slugs. Pin both the example payload and the rule.
    assert "/foo-bar" in body, (
        "scaffold routes/_example.py must show the rejected "
        "`/foo-bar` shape so the agent recognises the failure "
        "mode they will hit on `tool_add_route` (#875, #905)"
    )
    assert "/foo_bar" in body, (
        "scaffold routes/_example.py must show the corrected "
        "`/foo_bar` underscore form alongside the rejection (#905)"
    )
    assert "Python identifier" in body, (
        "scaffold routes/_example.py must name the "
        "`Python identifier` rule so the constraint is explicit "
        "(not just shown by example) (#875, #905)"
    )


def test_scaffold_routes_example_references_no_phantom_cli_verbs() -> None:
    """The scaffold template must not point agents at CLI verbs that
    don't exist (#1003).

    ``_example.py`` told first-run agents to try ``parbaked add-route``
    — but route-adding is MCP-only (``tool_add_route``); the CLI has no
    such verb, so an agent following the docstring hits a typer
    "No such command" error on its first route. The scaffold is the
    agent-native first-run surface; every command it names must
    actually resolve. Negative pin so the phantom can't return.
    """
    from parbaked.operations.scaffold import _starter_templates_dir

    example = _starter_templates_dir() / "routes" / "_example.py"
    body = example.read_text()
    assert "parbaked add-route" not in body, (
        "scaffold routes/_example.py references the nonexistent "
        "`parbaked add-route` CLI verb — route-adding is MCP-only "
        "(tool_add_route) (#1003)"
    )
    # The MCP form stays — that IS the supported route-adding surface.
    assert "tool_add_route" in body, (
        "scaffold routes/_example.py must keep naming the MCP "
        "tool_add_route surface for the hyphen-rejection rule (#1003)"
    )


def test_scaffold_routes_example_ratelimit_snippet_declares_request() -> None:
    """The ``@ratelimit`` snippet in ``routes/_example.py`` must show
    the ``request: Request`` parameter + its import (#995).

    slowapi keys the rate-limit bucket off the client IP it reads from
    the ``Request`` object, and a decorated handler WITHOUT the
    parameter fails at startup — so a snippet that omits it teaches a
    first-run boot stumble (the a7 Phase-4B finding). Pin the
    load-bearing lines, same shape as the #874/#905 pins above. The
    runtime "scaffolded example actually boots" check lives in the
    integration suite's scaffold-boot phase; this pin keeps the
    shipped documentation from regressing at authoring time.
    """
    from parbaked.operations.scaffold import _starter_templates_dir

    example = _starter_templates_dir() / "routes" / "_example.py"
    body = example.read_text()

    assert "from fastapi import Request" in body, (
        "scaffold routes/_example.py ratelimit snippet must show the "
        "`from fastapi import Request` import (#995)"
    )
    assert "def submit(request: Request" in body, (
        "scaffold routes/_example.py ratelimit snippet must declare "
        "`request: Request` on the decorated handler — slowapi reads "
        "the client IP off it and the route fails to start without "
        "it (#995)"
    )
    assert "slowapi reads the client IP off it" in body, (
        "scaffold routes/_example.py must explain WHY the handler "
        "needs `request: Request` (slowapi keys the bucket off the "
        "client IP it reads from the Request), not just show it (#995)"
    )
    # #1012: the snippet must also show where ``ratelimit`` itself
    # comes from — verbatim copy-paste hit ImportError without it
    # (the require_admin example below always showed its import;
    # same agent-native first-touch class as #1003).
    assert "from parbaked import ratelimit" in body, (
        "scaffold routes/_example.py ratelimit snippet must show the "
        "`from parbaked import ratelimit` import so a verbatim copy "
        "runs (#1012)"
    )


def _clear_consumer_tables_874() -> None:
    """Strip non-parbaked tables from ``SQLModel.metadata`` so the
    #874 pair of tests can each define a fresh model class without
    tripping SQLAlchemy's "Table 'X' is already defined" registry
    error. Mirrors the helper in ``test_models_autoload.py``.
    """
    from sqlmodel import SQLModel

    _parbaked_tables = {
        "users",
        "_parbaked_schema_version",
        "_parbaked_admin_signin_nonce",
        "_parbaked_admin_revocations",
        "_parbaked_jobs",
    }
    for name in list(SQLModel.metadata.tables):
        if name not in _parbaked_tables:
            SQLModel.metadata.remove(SQLModel.metadata.tables[name])


def test_routes_file_absolute_import_from_models_boots(tmp_path: Path) -> None:
    """End-to-end pin (#874): a ``routes/foo.py`` that uses
    ``from models import Note874Abs`` against the scaffold's
    root-level ``models.py`` boots cleanly and the route serves
    traffic.

    Duplicates the shape of ``test_models_autoload``'s round-trip
    test but with a narrower assertion — this is the contract the
    scaffold-template fix asks consumer code to follow, so an
    independent pin here insures #874's recommendation against
    quiet runtime-side drift. Uses a uniquely-named table
    (``Note874Abs``) so it can't collide with concurrent tests in
    the same session that define ``Note``.
    """
    _clear_consumer_tables_874()
    (tmp_path / "models.py").write_text(textwrap.dedent("""
        from sqlmodel import Field, SQLModel

        class Note874Abs(SQLModel, table=True):
            id: int | None = Field(default=None, primary_key=True)
            body: str
    """).lstrip())

    routes = tmp_path / "routes"
    routes.mkdir()
    (routes / "notes.py").write_text(textwrap.dedent("""
        from fastapi import APIRouter
        from models import Note874Abs

        router = APIRouter()

        @router.get("")
        def list_notes():
            return {"table": Note874Abs.__tablename__}
    """).lstrip())

    app = _build_app(tmp_path, routes_dir=routes)
    client = TestClient(app)
    r = client.get("/notes")
    assert r.status_code == 200, r.text
    assert r.json() == {"table": "note874abs"}
    _clear_consumer_tables_874()


def test_routes_file_sibling_relative_import_fails_with_diagnostic(
    tmp_path: Path,
) -> None:
    """Pin the CPython relative-import constraint (#874): a
    ``routes/foo.py`` using ``from ..models import X`` raises a
    ``RuntimeError`` at boot — and the diagnostic names the offending
    file so the agent can find it.

    This is the constraint v1.4.1 reclassifies as permanent (it's a
    CPython rule about ``__package__`` resolution, not a parbaked
    paper-cut we can fix without re-mounting under a consumer
    namespace). The scaffold + AGENTS.md both now route around it
    by documenting the absolute form. This test pins the failure
    mode so a future runtime change (e.g. Path A in #874's brief —
    synthesising parent packages in ``sys.modules``) makes a
    *deliberate* decision rather than a silent one.
    """
    _clear_consumer_tables_874()
    (tmp_path / "models.py").write_text(textwrap.dedent("""
        from sqlmodel import Field, SQLModel

        class Note874Rel(SQLModel, table=True):
            id: int | None = Field(default=None, primary_key=True)
            body: str
    """).lstrip())

    routes = tmp_path / "routes"
    routes.mkdir()
    (routes / "notes.py").write_text(textwrap.dedent("""
        from fastapi import APIRouter
        from ..models import Note874Rel  # noqa: TID252 — pinning the failure

        router = APIRouter()
    """).lstrip())

    with pytest.raises(RuntimeError) as exc_info:
        _build_app(tmp_path, routes_dir=routes)
    msg = str(exc_info.value)
    # The diagnostic must name the offending file so the agent can
    # find it without grepping.
    assert "notes.py" in msg, (
        f"#874: route-import-failure diagnostic must name the offending "
        f"file (got: {msg!r})"
    )
    # And the underlying ImportError text — surfaces the actual
    # CPython constraint so the reader knows it's not parbaked-fixable.
    assert "relative import" in msg, (
        f"#874: diagnostic must surface the CPython "
        f"'attempted relative import beyond top-level package' text "
        f"so the agent recognises it (got: {msg!r})"
    )
    _clear_consumer_tables_874()
