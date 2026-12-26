"""Regression tests for #797 (SPAFallbackMiddleware) and #837 (middleware stack ownership)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked.body_limit import BodySizeLimitMiddleware
from parbaked.config import FrontendConfig, ParbakedConfig
from parbaked.content_type_guard import ContentTypeGuardMiddleware
from parbaked.maintenance import MaintenanceModeMiddleware
from parbaked.ratelimit import (
    _PreHandlerRateLimitMiddleware,
    _RateLimitPolicyHeaderMiddleware,
)
from parbaked.runtime import (
    _MIDDLEWARE_STACK,
    SPAFallbackMiddleware,
    _install_middleware_stack,
    create_app,
)
from parbaked.security_headers import CSP_NONCE_PLACEHOLDER, SecurityHeadersMiddleware

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")


def _make_config(tmp_path: Path, *, with_frontend: bool = False) -> ParbakedConfig:
    frontend = None
    if with_frontend:
        web = tmp_path / "web"
        web.mkdir(exist_ok=True)
        (web / "index.html").write_text(
            "<html><body><h1>SPA</h1>"
            f'<script nonce="{CSP_NONCE_PLACEHOLDER}"></script>'
            "</body></html>"
        )
        (web / "app.js").write_text("console.log('ok');")
        frontend = FrontendConfig(source_dir="web")
    return ParbakedConfig(
        app_name="mw-ownership-test",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        frontend=frontend,
    )


def test_middleware_stack_order_at_startup_with_frontend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#837: create_app() registers middlewares in the exact documented order
    (Starlette user_middleware stores outermost-first)."""
    monkeypatch.chdir(tmp_path)
    cfg = _make_config(tmp_path, with_frontend=True)
    app = create_app(config=cfg, routes_dir=tmp_path / "routes", banner=False)

    registered = [m.cls for m in app.user_middleware]
    expected_outermost_first = [entry[0] for entry in reversed(_MIDDLEWARE_STACK)]
    assert registered == expected_outermost_first
    assert registered == [
        SecurityHeadersMiddleware,
        _RateLimitPolicyHeaderMiddleware,
        MaintenanceModeMiddleware,
        _PreHandlerRateLimitMiddleware,
        ContentTypeGuardMiddleware,
        BodySizeLimitMiddleware,
        SPAFallbackMiddleware,
    ]


def test_middleware_stack_order_at_startup_without_frontend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#837: when no frontend is configured, optional SPAFallbackMiddleware is
    omitted while all mandatory middlewares remain in exact order."""
    monkeypatch.chdir(tmp_path)
    cfg = _make_config(tmp_path, with_frontend=False)
    app = create_app(config=cfg, routes_dir=tmp_path / "routes", banner=False)

    registered = [m.cls for m in app.user_middleware]
    assert SPAFallbackMiddleware not in registered
    assert registered == [
        SecurityHeadersMiddleware,
        _RateLimitPolicyHeaderMiddleware,
        MaintenanceModeMiddleware,
        _PreHandlerRateLimitMiddleware,
        ContentTypeGuardMiddleware,
        BodySizeLimitMiddleware,
    ]


def test_mandatory_middlewares_cannot_be_removed_by_consumer_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#837: mandatory middlewares stay installed regardless of consumer config
    knobs, and _install_middleware_stack refuses to skip any mandatory entry."""
    monkeypatch.chdir(tmp_path)
    cfg = _make_config(tmp_path, with_frontend=False)
    app = create_app(config=cfg, routes_dir=tmp_path / "routes", banner=False)

    registered = {m.cls for m in app.user_middleware}
    mandatory_classes = {cls for cls, _kwargs, mandatory in _MIDDLEWARE_STACK if mandatory}
    assert mandatory_classes.issubset(registered)

    # Attempting to disable a mandatory middleware via a None kwargs factory
    # must fail loudly rather than silently dropping a security control.
    bad_stack = ((BodySizeLimitMiddleware, lambda _cfg, _spa: None, True),)
    monkeypatch.setattr("parbaked.runtime._MIDDLEWARE_STACK", bad_stack)
    with pytest.raises(RuntimeError, match="Mandatory middleware BodySizeLimitMiddleware"):
        _install_middleware_stack(FastAPI(), cfg)


def test_request_hits_middlewares_in_documented_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#837 property test: every HTTP request traverses middlewares in the
    exact outermost-to-innermost order documented in docs/middleware-ownership.md."""
    monkeypatch.chdir(tmp_path)
    cfg = _make_config(tmp_path, with_frontend=True)
    trace: list[str] = []

    def _make_traced(cls: type) -> type:
        class _Traced(cls):  # type: ignore[valid-type,misc]
            async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
                if scope["type"] == "http":
                    trace.append(cls.__name__)
                await super().__call__(scope, receive, send)

        _Traced.__name__ = f"Traced{cls.__name__}"
        return _Traced

    traced_stack = tuple(
        (_make_traced(cls), kwargs_spec, mandatory)
        for cls, kwargs_spec, mandatory in _MIDDLEWARE_STACK
    )
    monkeypatch.setattr("parbaked.runtime._MIDDLEWARE_STACK", traced_stack)

    app = create_app(config=cfg, routes_dir=tmp_path / "routes", banner=False)
    client = TestClient(app)

    expected_order = [
        "SecurityHeadersMiddleware",
        "_RateLimitPolicyHeaderMiddleware",
        "MaintenanceModeMiddleware",
        "_PreHandlerRateLimitMiddleware",
        "ContentTypeGuardMiddleware",
        "BodySizeLimitMiddleware",
        "SPAFallbackMiddleware",
    ]

    for path in ("/health", "/", "/dashboard", "/app.js", "/favicon.ico"):
        trace.clear()
        client.get(path)
        assert trace == expected_order, f"Wrong middleware order for GET {path}: {trace}"


def test_spa_fallback_middleware_owns_backend_prefixes_and_passes_lifespan(
    tmp_path: Path,
) -> None:
    """#797: SPAFallbackMiddleware owns its backend_prefixes configuration
    independently of runtime globals and passes non-HTTP scopes cleanly."""
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>Custom SPA</h1>")

    downstream_scopes: list[str] = []

    async def _downstream(scope: dict[str, Any], receive: Any, send: Any) -> None:
        downstream_scopes.append(scope["type"])
        if scope["type"] == "http":
            await send(
                {
                    "type": "http.response.start",
                    "status": 404,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": b'{"detail":"not found"}'})

    mw = SPAFallbackMiddleware(
        _downstream,
        spa_root=web,
        backend_prefixes=("/custom-api/",),
        backend_exact=frozenset({"/custom-health"}),
    )

    import asyncio

    async def _noop_receive() -> dict[str, Any]:
        return {}

    async def _noop_send(_msg: dict[str, Any]) -> None:
        pass

    # Lifespan scope passes through silently to downstream without AssertionError.
    asyncio.run(mw({"type": "lifespan"}, _noop_receive, _noop_send))
    assert downstream_scopes == ["lifespan"]

    # Custom backend prefix is owned by the instance, not runtime globals.
    assert mw._path_is_backend_reserved({"path": "/custom-api/items"}) is True
    assert mw._path_is_backend_reserved({"path": "/custom-health"}) is True
    assert mw._path_is_backend_reserved({"path": "/auth/login"}) is False


def test_spa_fallback_middleware_stamps_csp_nonce_and_consumer_route_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#797: SPAFallbackMiddleware stamps the per-request CSP nonce minted by
    SecurityHeadersMiddleware, while consumer FastAPI routes still take
    precedence over SPA fallback."""
    monkeypatch.chdir(tmp_path)
    routes_dir = tmp_path / "routes"
    routes_dir.mkdir()
    (routes_dir / "notes.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('')\n"
        "def list_notes():\n"
        "    return {'notes': ['hello']}\n"
    )
    cfg = _make_config(tmp_path, with_frontend=True)
    app = create_app(config=cfg, routes_dir=routes_dir, banner=False)
    client = TestClient(app)

    # Consumer route wins over SPA fallback
    r_notes = client.get("/notes")
    assert r_notes.status_code == 200
    assert r_notes.json() == {"notes": ["hello"]}

    # SPA fallback serves index.html with CSP nonce stamped and no-store
    r_spa = client.get("/dashboard/settings")
    assert r_spa.status_code == 200
    assert CSP_NONCE_PLACEHOLDER not in r_spa.text
    assert "nonce-" in r_spa.headers.get("content-security-policy", "")
    assert r_spa.headers.get("cache-control") == "no-store"


def test_spa_fallback_preserves_matched_route_404_and_serves_get_over_post_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#797: a matched GET route returning 404 must keep its 404 response
    (not be rewritten to 200 index.html), while a GET to a path that only
    has a POST route must still fall back to the SPA page."""
    monkeypatch.chdir(tmp_path)
    routes_dir = tmp_path / "routes"
    routes_dir.mkdir()
    (routes_dir / "items.py").write_text(
        "from fastapi import APIRouter, HTTPException\n"
        "router = APIRouter()\n"
        "@router.get('/refused')\n"
        "def refused_get():\n"
        "    raise HTTPException(\n"
        "        status_code=405,\n"
        "        detail='consumer refused GET',\n"
        "        headers={'Allow': 'POST'},\n"
        "    )\n"
        "@router.get('/{item_id}')\n"
        "def get_item(item_id: str):\n"
        "    raise HTTPException(status_code=404, detail='item not found')\n"
    )
    (routes_dir / "contact.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.post('')\n"
        "def submit_contact():\n"
        "    return {'ok': True}\n"
    )
    cfg = _make_config(tmp_path, with_frontend=True)
    app = create_app(config=cfg, routes_dir=routes_dir, banner=False)
    client = TestClient(app)

    # Matched GET route returning 404 must NOT be rewritten to 200 SPA HTML.
    r_missing = client.get("/items/999", headers={"Accept": "text/html"})
    assert r_missing.status_code == 404
    assert r_missing.json() == {"detail": "item not found"}

    # Matched GET route explicitly returning 405 must keep its 405 and Allow header.
    r_refused = client.get("/items/refused", headers={"Accept": "text/html"})
    assert r_refused.status_code == 405
    assert r_refused.json() == {"detail": "consumer refused GET"}
    assert r_refused.headers.get("allow") == "POST"

    # GET to a path with only a POST route must still serve the SPA page.
    r_contact = client.get("/contact", headers={"Accept": "text/html"})
    assert r_contact.status_code == 200
    assert "<h1>SPA</h1>" in r_contact.text
