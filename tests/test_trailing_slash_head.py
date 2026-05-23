"""Regression: ``HEAD /health/`` must return 200 (matching ``HEAD /health``
from #564), not 404 (#685).

Verb-asymmetry carry-over from #666 + #564. #564 added HEAD to the
canonical ``/health`` route so load-balancer HEAD probes (fly machine
``health_check.method = "HEAD"``, Cloudflare, Pingdom) don't fail-route
the deployment. #666 generalised the framework-level trailing-slash
alias pass from POST-only to {GET, POST}, but didn't include HEAD in
``_ALIAS_METHODS``. The result: ``GET /health/`` returned 200 while
``HEAD /health/`` returned 404, breaking the standard LB-probe verb
on the standard LB-probe path-shape.

#685 adds HEAD to ``_ALIAS_METHODS``. The walker's intersection
(``methods & _ALIAS_METHODS``) means HEAD aliases only get registered
for routes that declare HEAD canonically — POST-only routes (login,
signup, admin actions) stay HEAD-free, which matches their canonical
behaviour.

Companion to ``test_trailing_slash_get.py`` (the GET half of the same
alias pass) and ``test_health.py``'s ``test_head_health_returns_200_with_empty_body``
(#564 HEAD on the canonical ``/health`` path).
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
    Mirrors the helpers in the sibling ``test_trailing_slash_*`` files."""
    (tmp_path / "parbaked.toml").write_text('app_name = "trailing-head-test"\n')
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


def test_685_head_health_trailing_slash_returns_200(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """``HEAD /health/`` must return 200, matching ``HEAD /health`` from
    #564. Pre-#685 it returned 404 because ``_ALIAS_METHODS`` was
    ``{"GET", "POST"}`` — the canonical route declares HEAD, but the
    alias pass dropped it."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    canonical = client.head("/health")
    aliased = client.head("/health/")
    assert canonical.status_code == 200, canonical.text
    assert aliased.status_code == 200, (
        f"HEAD /health/ should reach the handler (#685), got "
        f"{aliased.status_code} {aliased.text!r}"
    )


def test_685_head_admin_api_users_trailing_slash_requires_auth(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """``HEAD /admin/api/users/`` must behave like the canonical ``HEAD
    /admin/api/users``. Starlette auto-routes HEAD to GET for routes
    that declare GET (FastAPI registers HEAD implicitly on api_route
    when methods includes GET in some configurations), so the alias
    pass must preserve whichever HEAD-handling shape the canonical
    route exposes. Without a Bearer token the GET endpoint 401s; HEAD
    on the trailing form must surface the same status."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    canonical = client.head("/admin/api/users")
    aliased = client.head("/admin/api/users/")
    # The two shapes must agree — whatever the canonical does (401 if
    # HEAD is declared, 405 if it isn't), the alias must mirror it.
    assert canonical.status_code == aliased.status_code, (
        f"HEAD /admin/api/users/ ({aliased.status_code}) must match "
        f"HEAD /admin/api/users ({canonical.status_code}) — alias diverged"
    )


def test_685_post_only_route_does_not_get_head_alias(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """The intersection logic (``methods & _ALIAS_METHODS``) means a
    canonical POST-only route must NOT get a HEAD alias. Pin: a
    consumer route declared as POST-only stays HEAD-405 on both the
    canonical and trailing-slash shapes — the alias pass doesn't
    invent a HEAD verb the canonical handler never declared."""
    routes = tmp_path / "routes" / "api"
    routes.mkdir(parents=True)
    (routes / "actions.py").write_text(
        textwrap.dedent(
            """
            from fastapi import APIRouter

            router = APIRouter()

            @router.post("")
            def do_action() -> dict:
                return {"ok": True}
            """
        ).lstrip()
    )
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    canonical = client.head("/api/actions")
    aliased = client.head("/api/actions/")
    # Canonical POST-only returns 405 for HEAD; the trailing form must
    # also 405 (or 404 — the point is it MUST NOT 200). The intersection
    # discipline pins that the alias didn't fabricate a HEAD route.
    assert canonical.status_code != 200, (
        f"canonical POST-only /api/actions should not 200 on HEAD, got "
        f"{canonical.status_code}"
    )
    assert aliased.status_code != 200, (
        f"POST-only route's HEAD alias was fabricated (#685 intersection "
        f"broken): /api/actions/ HEAD returned 200"
    )


def test_685_head_alias_excluded_from_openapi(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """The HEAD aliases share the ``include_in_schema=False`` discipline
    from #618/#666 — ``/openapi.json`` lists each route exactly once."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    spec = client.get("/openapi.json").json()
    paths = list(spec.get("paths", {}).keys())
    for p in paths:
        if p.endswith("/") and p != "/":
            canonical = p.rstrip("/")
            assert canonical not in paths, (
                f"OpenAPI lists both {canonical!r} and {p!r} — HEAD "
                f"trailing-slash alias leaked into the schema (#685)."
            )


def test_685_helper_is_idempotent_with_head(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """Re-running the alias pass on an already-aliased app stays a
    no-op now that HEAD is in ``_ALIAS_METHODS``. The dedup set is
    verb-aware so a HEAD alias at ``/health/`` is detected on the
    second pass alongside the GET alias at the same path."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    before = len(app.routes)
    runtime._add_trailing_slash_aliases(app)
    after = len(app.routes)
    assert before == after, (
        f"second pass added {after - before} routes — alias pass is "
        f"not idempotent after HEAD addition (#685)."
    )


def test_685_alias_methods_contains_head() -> None:
    """Pin the constant directly. #685 adds HEAD to ``_ALIAS_METHODS``;
    if a future refactor drops it, every load-balancer HEAD probe on a
    trailing-slash URL silently goes 404 again."""
    assert "HEAD" in runtime._ALIAS_METHODS, (
        f"_ALIAS_METHODS must include HEAD (#685); got {runtime._ALIAS_METHODS}"
    )
    assert "GET" in runtime._ALIAS_METHODS  # carry-over from #666
    assert "POST" in runtime._ALIAS_METHODS  # carry-over from #618
