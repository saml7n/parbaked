"""Regression: ``GET /health/`` etc. must reach the route handler with
the same 200 payload as the canonical form (#666).

a13's #618 closed the POST trailing-slash gap by walking the route
table once at boot and registering an ``include_in_schema=False``
duplicate at ``path + "/"``. GET stayed shadowed: ``/health/`` /
``/openapi.json/`` / ``/admin/api/users/`` returned 404 because the
route handler didn't accept the trailing form, even though the
SPA-leak fix #650/#656 normalised the path in
``_path_is_backend_reserved`` and correctly declined to rewrite the
404 into the SPA shell.

#666 generalises the #618 pass to cover ``{"GET", "POST"}``. The same
attribute-preservation contract holds (auth ``dependencies``,
``response_model``, ``status_code``, ``responses``), the same
idempotency guarantee holds, and the same belt-and-braces
``_path_is_backend_reserved`` normalisation stays in place so a route
the pass misses still fails closed (404, not SPA HTML).

Companion to ``test_trailing_slash_post.py`` (the POST half of the
same alias pass) and to ``test_frontend.py``'s SPA-fallback gating
tests (#650/#656 belt-and-braces).
"""

from __future__ import annotations

import textwrap
from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from parbaked import runtime
from parbaked.auth.tokens import create_admin_session_token
from parbaked.email import ConsoleEmail


@pytest.fixture(autouse=False)
def _runtime_reset():
    runtime._reset_for_tests()
    yield
    runtime._reset_for_tests()


def _build_create_app(tmp_path: Path, *, monkeypatch, routes_subdir: str | None = None):
    """Drive ``runtime.create_app`` against ``tmp_path`` as project root.
    Mirrors the helper in ``test_trailing_slash_post.py`` so the two
    suites exercise the alias pass through the same surface."""
    (tmp_path / "parbaked.toml").write_text('app_name = "trailing-get-test"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_RATELIMIT_ADMIN_LOGIN", "1000/minute")
    monkeypatch.setenv("PARBAKED_RATELIMIT_GLOBAL", "10000/minute")

    routes_dir = tmp_path / (routes_subdir or "routes")
    app = runtime.create_app(
        routes_dir=routes_dir,
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    pb = runtime._active
    assert pb is not None
    return app, pb


# ---------------------------------------------------------------------------
# #666: framework-level GET trailing-slash aliases
# ---------------------------------------------------------------------------


def test_666_health_trailing_slash_returns_200(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """``GET /health/`` must return 200 with the same JSON payload as
    ``GET /health``. Pre-#666 the trailing form returned 404 because
    only the SPA fallback was patched (#650/#656) — the actual route
    handler stayed shadowed."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    canonical = client.get("/health")
    aliased = client.get("/health/")
    assert canonical.status_code == 200, canonical.text
    assert aliased.status_code == 200, (
        f"GET /health/ should reach the handler (#666), got "
        f"{aliased.status_code} {aliased.text!r}"
    )
    assert canonical.json() == aliased.json()


def test_666_openapi_json_trailing_slash_returns_200(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """``GET /openapi.json/`` must serve the OpenAPI document (200), not
    404. The trailing form is what monitoring scrapers and SDK
    generators produce when they normalise their base URLs."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    canonical = client.get("/openapi.json")
    aliased = client.get("/openapi.json/")
    assert canonical.status_code == 200, canonical.text
    assert aliased.status_code == 200, (
        f"GET /openapi.json/ should serve the spec (#666), got "
        f"{aliased.status_code} {aliased.text[:200]!r}"
    )
    assert canonical.json() == aliased.json()


def test_666_admin_api_users_trailing_slash_returns_200(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """``GET /admin/api/users/`` (admin JSON API) with a valid admin
    Bearer must return the users list (200), not 404. JS consumers
    building URLs via ``new URL("/admin/api/users", baseURL)`` with a
    trailing-slash baseURL produce this exact shape and used to get
    404 from the route layer."""
    app, pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    token = create_admin_session_token(pb.config, ttl_hours=12)
    canonical = client.get(
        "/admin/api/users",
        headers={"Authorization": f"Bearer {token}"},
    )
    aliased = client.get(
        "/admin/api/users/",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert canonical.status_code == 200, canonical.text
    assert aliased.status_code == 200, (
        f"GET /admin/api/users/ should reach the handler (#666), got "
        f"{aliased.status_code} {aliased.text!r}"
    )
    # Envelope parity — same body shape on both forms.
    assert canonical.json() == aliased.json()


def test_666_admin_api_users_trailing_slash_preserves_auth(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """The alias must carry the canonical route's ``dependencies`` —
    stripping ``require_admin`` would make the trailing form reachable
    without a Bearer, a silent auth bypass. Pin: no Authorization
    header → 401 on BOTH shapes."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    canonical = client.get("/admin/api/users")
    aliased = client.get("/admin/api/users/")
    assert canonical.status_code == 401, canonical.text
    assert aliased.status_code == 401, (
        f"GET /admin/api/users/ must still require auth — alias stripped "
        f"the require_admin dependency? got {aliased.status_code} "
        f"{aliased.text!r}"
    )
    assert canonical.json() == aliased.json()


def test_666_consumer_get_route_trailing_slash_returns_200(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """A consumer GET route mounted via ``routes/`` autodiscovery must
    accept the trailing-slash form. Mirrors ``tool_add_route`` shape."""
    routes = tmp_path / "routes" / "api"
    routes.mkdir(parents=True)
    (routes / "things.py").write_text(
        textwrap.dedent(
            """
            from fastapi import APIRouter

            router = APIRouter()

            @router.get("")
            def list_things() -> dict:
                return {"things": [1, 2, 3]}
            """
        ).lstrip()
    )
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    canonical = client.get("/api/things")
    aliased = client.get("/api/things/")
    assert canonical.status_code == 200, canonical.text
    assert aliased.status_code == 200, (
        f"consumer GET /api/things/ must reach the handler (#666), got "
        f"{aliased.status_code} {aliased.text!r}"
    )
    assert canonical.json() == aliased.json()


def test_666_root_path_still_serves_spa(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """``GET /`` (root) is the SPA's own entry point — UNAFFECTED by
    the alias pass. The pass skips paths that already end in ``/``
    (the bare root and any pre-existing trailing form), so the SPA
    mount at ``/`` keeps serving ``index.html`` (when a frontend is
    configured) or 404s cleanly (backend-only mode)."""
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>SPA root</h1>")
    (tmp_path / "parbaked.toml").write_text(
        textwrap.dedent(
            """
            app_name = "trailing-get-spa"

            [frontend]
            source_dir = "web"
            """
        ).lstrip()
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    app = runtime.create_app(
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)
    r = client.get("/")
    assert r.status_code == 200
    assert "SPA root" in r.text


def test_666_unknown_trailing_slash_route_still_404s(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """A bogus path with a trailing slash that isn't backend-reserved
    AND doesn't correspond to any registered route must still 404 with
    a JSON body (no SPA-HTML leak). This is the belt-and-braces case:
    the framework-level alias pass only adds aliases for routes that
    exist; ``/no-such-route/`` has no canonical form to alias, so the
    SPA fallback decides — and with ``Accept: application/json`` the
    fallback yields the honest 404."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    r = client.get("/no-such-route/", headers={"Accept": "application/json"})
    assert r.status_code == 404, (
        f"unknown trailing-slash path should 404, got {r.status_code} "
        f"{r.text[:200]!r}"
    )
    assert "text/html" not in r.headers.get("content-type", "").lower()


def test_666_alias_excluded_from_openapi(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """The GET aliases are ``include_in_schema=False`` (matching the
    POST aliases from #618), so ``/openapi.json`` lists each route
    exactly once — no duplicate ``/health/`` entry alongside
    ``/health``."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    spec = client.get("/openapi.json").json()
    paths = list(spec.get("paths", {}).keys())
    for p in paths:
        if p.endswith("/") and p != "/":
            canonical = p.rstrip("/")
            assert canonical not in paths, (
                f"OpenAPI lists both {canonical!r} and {p!r} — GET "
                f"trailing-slash alias leaked into the schema (#666)."
            )


def test_666_helper_is_idempotent(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """Re-running the generalised alias pass on an already-aliased app
    is a no-op (mirrors the #618 idempotency contract for the POST
    case). The dedup set is verb-aware so a GET alias at ``/x/`` is
    detected on the second pass even if the original POST alias at the
    same path is also present."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    before = len(app.routes)
    runtime._add_trailing_slash_aliases(app)
    after = len(app.routes)
    assert before == after, (
        f"second pass added {after - before} routes — generalised "
        f"helper is not idempotent."
    )


def test_666_back_compat_alias_name_preserved() -> None:
    """The pre-#666 helper name ``_add_post_trailing_slash_aliases``
    must still resolve to the generalised pass. The #618 test suite
    imports it directly to pin idempotency; renaming without a back-
    compat alias would silently break a sibling test file."""
    assert runtime._add_post_trailing_slash_aliases is runtime._add_trailing_slash_aliases


def test_666_get_route_trailing_slash_via_raw_asgi(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """Raw-ASGI scope test mirroring uvicorn's wire path on the
    trailing-slash GET form. TestClient short-circuits the mount stack,
    so a green TestClient isn't proof the uvicorn wire works — same
    discipline as the #568/#618 raw-ASGI tests."""
    import asyncio

    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/health/",
        "raw_path": b"/health/",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"accept", b"*/*"),
        ],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 50000),
    }
    sent_messages: list[dict] = []
    body_sent = False

    async def receive() -> dict:
        nonlocal body_sent
        if body_sent:
            return {"type": "http.disconnect"}
        body_sent = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent_messages.append(message)

    asyncio.run(app(scope, receive, send))

    start = next(m for m in sent_messages if m["type"] == "http.response.start")
    assert start["status"] == 200, (
        f"raw-ASGI GET /health/ should reach the handler (#666), "
        f"got {start['status']}"
    )
