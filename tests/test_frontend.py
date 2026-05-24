"""``[frontend]`` config + multi-stage Dockerfile + runtime mount (#115, v1.3).

Pins:
- Backend-only mode (no ``[frontend]`` block) unchanged from v1.0
- ``[frontend]`` with no ``build_command`` → backend-only Dockerfile
  (static files ship via ``COPY . .``)
- ``[frontend]`` with ``build_command`` → multi-stage Dockerfile with
  Node build stage feeding the runtime
- Runtime mounts ``source_dir`` (or ``source_dir/dist_subpath`` if
  build_command set) at ``/`` with ``html=True`` SPA fallback
- ``/auth/*`` still routes through parbaked's auth router (frontend
  mount is registered last)
- Missing frontend dir → runtime skips silently (dev who hasn't built yet)
"""

from __future__ import annotations

import logging
import os
import textwrap
from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig, runtime
from parbaked.cli.deploy_gen import generate
from parbaked.config import FrontendConfig
from parbaked.email import ConsoleEmail
from parbaked.exceptions import ParbakedConfigError


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    runtime._reset_for_tests()
    yield
    runtime._reset_for_tests()


# -------------------- Dockerfile selection --------------------


def test_backend_only_dockerfile_when_no_frontend_block(tmp_path: Path) -> None:
    cfg = ParbakedConfig(app_name="x")
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    # Backend-only template — no frontend stage
    assert "AS frontend" not in body
    assert "node:" not in body.lower()
    # Still the kernel CMD
    assert "parbaked.runtime:create_app" in body


def test_static_only_uses_backend_template(tmp_path: Path) -> None:
    """[frontend] with empty build_command = static-only. The runtime
    image gets source_dir via ``COPY . .`` so no Node build needed."""
    cfg = ParbakedConfig(
        app_name="x",
        frontend=FrontendConfig(source_dir="web", build_command=""),
    )
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    assert "AS frontend" not in body
    assert "node:" not in body.lower()


def test_multistage_dockerfile_when_build_command_set(tmp_path: Path) -> None:
    cfg = ParbakedConfig(
        app_name="x",
        frontend=FrontendConfig(
            source_dir="web",
            build_command="npm ci && npm run build",
            dist_subpath="dist",
        ),
    )
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    # Two stages with the right names
    assert "AS frontend" in body
    assert "FROM node:20-alpine" in body
    # #158: runtime stage uses the official uv image (bundles uv,
    # smaller than python:3.12-slim + pip install uv) so we can do
    # ``uv sync --frozen`` against a copied-in uv.lock. #247: tag is
    # ``python3.12-bookworm-slim`` (variant after distro).
    assert "FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim" in body
    # The build command is substituted in
    assert "npm ci && npm run build" in body
    # Dist subpath copy lands at source_dir/dist_subpath. ``--chown`` is
    # required so the non-root runtime user (#803) can read the built
    # assets without a separate chown step.
    assert "COPY --from=frontend --chown=parbaked:parbaked /build/dist ./web/dist" in body
    # Runtime CMD invokes the kernel runtime through the venv uvicorn
    # (uv sync installs into .venv, not the system interpreter)
    assert "parbaked.runtime:create_app" in body
    assert ".venv/bin/uvicorn" in body


def test_multistage_honours_custom_build_image_and_dist(tmp_path: Path) -> None:
    """Bun / pnpm / pinned Node versions are config overrides — never
    parbaked-prescribed. Same for the dist subpath (Next: out, Astro: dist)."""
    cfg = ParbakedConfig(
        app_name="x",
        frontend=FrontendConfig(
            source_dir="webapp",
            build_command="bun install && bun run build",
            dist_subpath="out",
            build_image="oven/bun:1",
        ),
    )
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    assert "FROM oven/bun:1 AS frontend" in body
    assert "bun install && bun run build" in body
    assert "COPY --from=frontend --chown=parbaked:parbaked /build/out ./webapp/out" in body


# -------------------- runtime mount --------------------


def _build_app(tmp_path: Path, config: ParbakedConfig):
    return runtime.create_app(
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )


def test_runtime_does_not_mount_when_no_frontend_block(tmp_path: Path) -> None:
    """Absent block = backend-only mode. No StaticFiles mount, no behaviour change."""
    cfg = ParbakedConfig(app_name="x")
    app = _build_app(tmp_path, cfg)
    client = TestClient(app)
    # / 404s because no route claims it
    r = client.get("/")
    assert r.status_code == 404


def test_runtime_serves_static_source_dir(tmp_path: Path) -> None:
    """``[frontend]`` with no build_command → serve source_dir directly."""
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>placeholder</h1>")
    (web / "main.js").write_text("console.log('hi');")
    # ``source_dir`` is documented as project-root-relative; the autouse
    # fixture chdirs to ``tmp_path`` so ``"web"`` resolves to ``web``.
    # An absolute path is now rejected at the config layer (#603).
    cfg = ParbakedConfig(
        app_name="x",
        frontend=FrontendConfig(source_dir="web"),
    )
    app = _build_app(tmp_path, cfg)
    client = TestClient(app)
    r = client.get("/")
    assert r.status_code == 200
    assert "placeholder" in r.text
    r2 = client.get("/main.js")
    assert r2.status_code == 200
    assert "console.log" in r2.text


def test_runtime_serves_dist_subpath_when_build_command_set(tmp_path: Path) -> None:
    web = tmp_path / "web"
    dist = web / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<h1>built</h1>")
    # Plain source_dir should NOT be served — only the dist subpath
    (web / "src.tsx").write_text("// raw source, must not ship")
    cfg = ParbakedConfig(
        app_name="x",
        frontend=FrontendConfig(
            source_dir="web",
            build_command="npm run build",
            dist_subpath="dist",
        ),
    )
    app = _build_app(tmp_path, cfg)
    client = TestClient(app)
    r = client.get("/")
    assert r.status_code == 200
    assert "built" in r.text


def test_runtime_skips_mount_when_dir_missing(tmp_path: Path) -> None:
    """Dev who hasn't built yet can still hit the API. No crash."""
    cfg = ParbakedConfig(
        app_name="x",
        frontend=FrontendConfig(
            source_dir="does-not-exist",
            build_command="npm run build",
        ),
    )
    app = _build_app(tmp_path, cfg)
    client = TestClient(app)
    # /health is parbaked's, still works
    assert client.get("/health").status_code == 200
    # / 404s because the frontend dir wasn't there to mount
    assert client.get("/").status_code == 404


def test_frontend_mount_logs_warning_when_index_missing(
    tmp_path: Path, caplog
) -> None:
    """``[frontend] source_dir = "web"`` with an *empty* web/ directory
    used to mount StaticFiles silently and serve 404s for ``/`` with no
    diagnostic anywhere — a 20-minute debug rabbit hole. The runtime now
    warns clearly at boot so the misconfig is visible without ``-v`` (#171).
    """
    web = tmp_path / "web"
    web.mkdir()  # directory exists, but no index.html in it
    cfg = ParbakedConfig(
        app_name="x",
        frontend=FrontendConfig(source_dir="web"),
    )
    with caplog.at_level(logging.WARNING, logger="parbaked"):
        _build_app(tmp_path, cfg)
    msgs = [rec.getMessage() for rec in caplog.records]
    matches = [m for m in msgs if "index.html" in m or "frontend mount" in m]
    assert matches, f"expected an index.html / frontend-mount warning, got: {msgs}"


def test_auth_routes_take_precedence_over_frontend_mount(tmp_path: Path) -> None:
    """Frontend mount is registered LAST, so /auth/admin/login still
    serves parbaked's login form, not a frontend 404."""
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>SPA</h1>")
    cfg = ParbakedConfig(
        app_name="x",
        frontend=FrontendConfig(source_dir="web"),
    )
    app = _build_app(tmp_path, cfg)
    client = TestClient(app)
    r = client.get("/auth/admin/login")
    assert r.status_code == 200
    assert "parbaked admin" in r.text.lower()


def test_user_routes_take_precedence_over_frontend_mount(tmp_path: Path) -> None:
    """``routes/api/users.py`` claims ``/api/users`` before the
    frontend mount, so the user's API routes win."""
    routes = tmp_path / "routes"
    routes.mkdir()
    (routes / "api").mkdir()
    (routes / "api" / "things.py").write_text(textwrap.dedent("""
        from fastapi import APIRouter
        router = APIRouter()
        @router.get("")
        def list_things():
            return ["a", "b"]
    """).lstrip())
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>SPA</h1>")

    cfg = ParbakedConfig(
        app_name="x",
        routes_dir=str(routes),
        frontend=FrontendConfig(source_dir="web"),
    )
    app = _build_app(tmp_path, cfg)
    client = TestClient(app)
    r = client.get("/api/things")
    assert r.status_code == 200
    assert r.json() == ["a", "b"]


def test_spa_fallback_serves_index_html_for_unmatched_paths(tmp_path: Path) -> None:
    """``html=True`` gives HTML5 history routing fallback so React
    Router / Vue Router work without server changes."""
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>SPA root</h1>")
    cfg = ParbakedConfig(
        app_name="x",
        frontend=FrontendConfig(source_dir="web"),
    )
    app = _build_app(tmp_path, cfg)
    client = TestClient(app)
    # No file at /some/deep/route — but the SPA fallback serves index.html
    r = client.get("/some/deep/route")
    assert r.status_code == 200
    assert "SPA root" in r.text


# -------------------- SPA fallback Accept-header gating (#132) --------------------
#
# Without the gate, JSON-API consumers hitting a typo'd route silently
# get a 200 + HTML body. The fallback should only fire when the client
# is actually a browser (or wildcard-accepting client).


def _spa_app(tmp_path: Path):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>SPA root</h1>")
    cfg = ParbakedConfig(
        app_name="x",
        frontend=FrontendConfig(source_dir="web"),
    )
    return _build_app(tmp_path, cfg)


def test_spa_fallback_returns_404_for_json_clients(tmp_path: Path) -> None:
    """``Accept: application/json`` → no SPA rewrite, real 404 propagates."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/nonexistent", headers={"Accept": "application/json"})
    assert r.status_code == 404
    assert "SPA root" not in r.text


def test_spa_fallback_serves_html_for_text_html_accept(tmp_path: Path) -> None:
    """Real browser → ``Accept: text/html,...`` → SPA index served."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get(
        "/nonexistent",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        },
    )
    assert r.status_code == 200
    assert "SPA root" in r.text


def test_spa_fallback_serves_html_for_wildcard_accept(tmp_path: Path) -> None:
    """``Accept: */*`` (curl default) still gets the SPA so a hand-pasted
    URL works without futzing with headers."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/nonexistent", headers={"Accept": "*/*"})
    assert r.status_code == 200
    assert "SPA root" in r.text


def test_spa_fallback_serves_html_when_no_accept_header(tmp_path: Path) -> None:
    """Some HTTP clients (httpx with ``headers={}``) omit Accept entirely.
    Treat absence the same as ``*/*`` — serve the SPA."""
    app = _spa_app(tmp_path)
    # Use a raw TestClient call without our normal default headers.
    # httpx adds a default ``Accept: */*`` but TestClient is httpx-based;
    # explicitly send an empty Accept by setting it to ``*/*`` is the
    # closest to "no header" we can portably get here. Cover the truly
    # empty case by also verifying the helper directly.
    client = TestClient(app)
    r = client.get("/nonexistent")
    assert r.status_code == 200
    assert "SPA root" in r.text

    # Direct check of the gate's "no Accept" branch — most robust way
    # to pin "absence == */*" without fighting httpx's defaults.
    # Inspect the inner SPAStaticFiles instance via the mounted app's routes.
    spa_mount = next(r for r in app.routes if getattr(r, "name", None) == "frontend")
    spa_app = spa_mount.app  # type: ignore[attr-defined]
    assert spa_app._accepts_html({"headers": []}) is True
    assert (
        spa_app._accepts_html({"headers": [(b"accept", b"application/json")]}) is False
    )
    # Case-insensitive header key matching
    assert spa_app._accepts_html({"headers": [(b"Accept", b"text/html")]}) is True
    # Multi-value Accept with q-params
    assert (
        spa_app._accepts_html(
            {"headers": [(b"accept", b"text/html;q=0.9,application/json;q=0.8")]}
        )
        is True
    )
    # Opaque non-html JSON-ish mime → no fallback
    assert (
        spa_app._accepts_html(
            {"headers": [(b"accept", b"application/vnd.custom+json")]}
        )
        is False
    )


# -------------------- SPA fallback static-asset gating (#304) --------------------
#
# A browser asking for /favicon.ico, /robots.txt, /apple-touch-icon.png,
# etc. should get a real 404 when the file is absent — NOT the SPA's
# index.html body served as text/html. The browser silently fails to
# render 10KB of HTML as a favicon and the developer sees "favicon.ico
# served as text/html" in their Network tab with no console error.


def test_favicon_returns_404_when_missing_not_index_html(tmp_path: Path) -> None:
    """``GET /favicon.ico`` against a frontend with no favicon.ico must
    return 404, not 200 + index.html body (#304). Browsers request
    /favicon.ico unsolicited on every page load; serving HTML for it is
    the silent-broken-favicon footgun from the issue repro."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/favicon.ico")
    assert r.status_code == 404
    assert "SPA root" not in r.text


def test_robots_txt_returns_404_when_missing_not_index_html(tmp_path: Path) -> None:
    """Same shape as favicon — crawlers fetch /robots.txt and getting
    HTML back makes parbaked look like it's misconfigured."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/robots.txt")
    assert r.status_code == 404
    assert "SPA root" not in r.text
    # Content-type must not advertise HTML for what is conventionally a
    # text/plain asset request.
    assert "text/html" not in r.headers.get("content-type", "").lower()


def test_static_asset_paths_return_404_when_missing(tmp_path: Path) -> None:
    """The fix is path-extension-based: any non-``.html`` extension is
    treated as a static-asset request and gets a real 404 if missing.
    Covers the conventional browser-asset set (#304) plus arbitrary
    deep paths like ``/static/main.abc123.js`` so the SPA fallback
    can't hide a missing JS bundle behind the HTML shell."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    for asset_path in (
        "/favicon.ico",
        "/apple-touch-icon.png",
        "/manifest.json",
        "/robots.txt",
        "/sitemap.xml",
        "/logo.svg",
        "/hero.webp",
        "/photo.jpg",
        "/static/main.abc123.js",
        "/static/styles.css",
    ):
        r = client.get(asset_path)
        assert r.status_code == 404, f"{asset_path} should 404, got {r.status_code}"
        assert "SPA root" not in r.text, f"{asset_path} leaked index.html"


def test_spa_fallback_still_serves_index_for_extensionless_routes(
    tmp_path: Path,
) -> None:
    """The static-asset gate must NOT regress the SPA fallback for
    real client-side routes (no file extension). React Router /
    Vue Router rely on this for ``/dashboard``, ``/profile/edit``,
    etc."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    for spa_path in ("/dashboard", "/profile", "/profile/edit", "/some/deep/route"):
        r = client.get(spa_path)
        assert r.status_code == 200, f"{spa_path} should fall back to SPA"
        assert "SPA root" in r.text, f"{spa_path} did not get index.html"


def test_html_extension_still_falls_back_to_spa(tmp_path: Path) -> None:
    """Paths ending in ``.html`` (e.g. a developer mid-migration with
    bookmarks pointing at ``/about.html``) should still fall back to
    the SPA, because the SPA is itself HTML — the fallback isn't lying
    about the content type."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/about.html")
    assert r.status_code == 200
    assert "SPA root" in r.text


# -------------------- SPA fallback backend-prefix gating (#331) --------------------
#
# Unmatched paths under documented backend prefixes (/auth/, /api/,
# /webhooks/) and the parbaked-owned /health must surface as the natural
# FastAPI 404 JSON, NOT get silently rewritten to a 200 + index.html
# body. This is the wider form of #132: a JSON-API consumer typo-ing a
# parbaked or consumer endpoint (e.g. ``/auth/loginz``) gets HTML back
# and a 200 status — the request looks like it succeeded but the
# response body is a webpage. Browsers send ``Accept: text/html`` so the
# #132 Accept-header gate doesn't catch this case; the fix needs an
# explicit prefix-based gate.


def test_spa_fallback_refuses_auth_prefix(tmp_path: Path) -> None:
    """``/auth/nonsense`` → 404 JSON, not 200 + SPA index.html (#331).

    Browsers (Accept: text/html) used to get the SPA shell for any
    typo'd /auth/* path because the SPA mount is registered last. The
    backend-prefix gate now refuses the rewrite for documented API
    namespaces so the natural FastAPI 404 JSON surfaces."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get(
        "/auth/nonsense",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        },
    )
    assert r.status_code == 404
    assert "SPA root" not in r.text
    assert "application/json" in r.headers.get("content-type", "").lower()
    assert r.json() == {"detail": "Not Found"}


def test_spa_fallback_refuses_api_prefix(tmp_path: Path) -> None:
    """``/api/bogus`` → 404 JSON. Consumer's ``routes/api/*.py`` mounts
    live under this prefix; a typo must not get the SPA shell."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get(
        "/api/bogus",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        },
    )
    assert r.status_code == 404
    assert "SPA root" not in r.text
    assert "application/json" in r.headers.get("content-type", "").lower()
    assert r.json() == {"detail": "Not Found"}


def test_spa_fallback_refuses_webhooks_prefix(tmp_path: Path) -> None:
    """``/webhooks/missing`` → 404 JSON. Consumer webhook surface; a
    third-party POST-ing to a typo'd path needs a real failure response,
    not 200 HTML."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get(
        "/webhooks/missing",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        },
    )
    assert r.status_code == 404
    assert "SPA root" not in r.text
    assert "application/json" in r.headers.get("content-type", "").lower()
    assert r.json() == {"detail": "Not Found"}


def test_spa_fallback_refuses_bare_auth(tmp_path: Path) -> None:
    """``GET /auth`` (bare, no trailing slash) → 404 JSON, not 200 + SPA
    index.html (#357). The #331 prefix gate only covered ``/auth/`` so
    bare ``/auth`` fell through to the SPA fallback — a JSON consumer
    or agent typing ``curl /auth`` got an HTML body and a 200 status."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get(
        "/auth",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        },
    )
    assert r.status_code == 404
    assert "SPA root" not in r.text
    assert "application/json" in r.headers.get("content-type", "").lower()
    assert r.json() == {"detail": "Not Found"}


def test_spa_fallback_refuses_bare_api(tmp_path: Path) -> None:
    """``GET /api`` (bare) → 404 JSON (#357). REST conventions commonly
    expose a root ``/api`` endpoint returning service metadata — a
    consumer hitting it expecting JSON must not silently receive HTML."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get(
        "/api",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        },
    )
    assert r.status_code == 404
    assert "SPA root" not in r.text
    assert "application/json" in r.headers.get("content-type", "").lower()
    assert r.json() == {"detail": "Not Found"}


def test_spa_fallback_refuses_bare_webhooks(tmp_path: Path) -> None:
    """``GET /webhooks`` (bare) → 404 JSON (#357). Third-party senders
    that POST to a wrong root path need a real failure response, not a
    200 + HTML body that masks the misconfiguration."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get(
        "/webhooks",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        },
    )
    assert r.status_code == 404
    assert "SPA root" not in r.text
    assert "application/json" in r.headers.get("content-type", "").lower()
    assert r.json() == {"detail": "Not Found"}


def test_spa_fallback_refuses_admin_api_prefix(tmp_path: Path) -> None:
    """``/admin/api/usurs`` (typo) → 404 JSON, not 200 + SPA index.html
    (#532). The ``/admin/api/*`` JSON namespace landed in v1.4.0a2
    (#359) but was missed by the SPA backend-prefix list, so a typo'd
    path returned the SPA shell with status 200. Agents reading the
    response saw "200" and parsed HTML as if it were the API envelope.

    Pin the Accept: */* / curl-default case explicitly — the issue
    repro noted that ``Accept: application/json`` already worked; only
    wildcard / browser-style accepts hit the bug.
    """
    app = _spa_app(tmp_path)
    client = TestClient(app)
    # Default httpx Accept (``*/*``) — the curl-default / fetch-default
    # case from the issue's repro.
    r = client.get("/admin/api/usurs")
    assert r.status_code == 404, (
        f"/admin/api/<typo> must return 404 — got {r.status_code} "
        f"with body {r.text[:200]!r}"
    )
    assert "SPA root" not in r.text
    assert "application/json" in r.headers.get("content-type", "").lower()
    assert r.json() == {"detail": "Not Found"}


def test_spa_fallback_refuses_admin_api_prefix_browser_accept(tmp_path: Path) -> None:
    """Browser ``Accept: text/html,...`` → still 404 JSON for
    ``/admin/api/*`` typos, not the SPA shell. Symmetric to the
    ``/auth/*`` / ``/api/*`` cases above (#532)."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get(
        "/admin/api/usurs",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        },
    )
    assert r.status_code == 404
    assert "SPA root" not in r.text
    assert "application/json" in r.headers.get("content-type", "").lower()
    assert r.json() == {"detail": "Not Found"}


def test_spa_fallback_still_serves_consumer_admin_route(tmp_path: Path) -> None:
    """The fix narrows on ``/admin/api/`` specifically, not the broader
    ``/admin/`` — a consumer SPA route at ``/admin`` (an in-app admin
    dashboard distinct from parbaked's ``/auth/admin/*``) must still
    fall back to ``index.html`` for client-side routing (#532)."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get(
        "/admin",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        },
    )
    # Consumer SPA route — gets the shell back, not a 404.
    assert r.status_code == 200
    assert "SPA root" in r.text
    # And a deeper consumer admin route also falls through.
    r2 = client.get(
        "/admin/dashboard",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        },
    )
    assert r2.status_code == 200
    assert "SPA root" in r2.text


def test_health_route_preserved(tmp_path: Path) -> None:
    """``/health`` is a parbaked-owned route — the backend-prefix gate
    on the SPA mount must not break it (the route resolves before the
    SPA mount sees the request, but pin the existing 200 behaviour)."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200


def test_spa_fallback_still_serves_for_non_backend_prefixes(
    tmp_path: Path,
) -> None:
    """The backend-prefix gate must NOT regress client-side routing for
    paths outside the reserved set. ``/dashboard/settings`` (no
    extension, no backend prefix) is a legitimate SPA route and still
    falls back to ``index.html`` so React Router / Vue Router work."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get(
        "/dashboard/settings",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        },
    )
    assert r.status_code == 200
    assert "SPA root" in r.text


def test_path_is_backend_reserved_helper(tmp_path: Path) -> None:
    """Pin the helper's decision table — cheaper regression net than
    the integration tests above and the obvious thing to grep when the
    next backend prefix lands."""
    app = _spa_app(tmp_path)
    spa_mount = next(r for r in app.routes if getattr(r, "name", None) == "frontend")
    spa_app = spa_mount.app  # type: ignore[attr-defined]
    reserved = spa_app._path_is_backend_reserved
    # Backend prefixes → True
    assert reserved({"path": "/auth/loginz"}) is True
    assert reserved({"path": "/auth/admin/anything"}) is True
    assert reserved({"path": "/api/userz"}) is True
    assert reserved({"path": "/api/v1/things"}) is True
    assert reserved({"path": "/webhooks/stripe"}) is True
    # /admin/api/* added in #532 — parbaked's admin JSON API surface.
    # A typo here must NOT fall through to the SPA shell or agents
    # parse HTML as the API envelope.
    assert reserved({"path": "/admin/api/usurs"}) is True
    assert reserved({"path": "/admin/api/jobs"}) is True
    # /health exact match → True
    assert reserved({"path": "/health"}) is True
    # Bare backend roots (no trailing slash) → True (#357). The #331
    # prefix tuple only catches ``/auth/`` etc.; the exact-match set
    # carries the bare forms so a JSON consumer typing ``/auth`` gets
    # the natural 404 JSON instead of the SPA shell.
    assert reserved({"path": "/auth"}) is True
    assert reserved({"path": "/api"}) is True
    assert reserved({"path": "/webhooks"}) is True
    # Bare ``/admin/api`` (no trailing slash) — Devin caught the gap
    # on PR #548: the original #532 fix added ``/admin/api/`` to the
    # prefix tuple but NOT ``/admin/api`` to the exact set, so a bare
    # ``GET /admin/api`` would fall through to the SPA and serve 200
    # HTML. Same shape as the ``/auth`` / ``/api`` / ``/webhooks``
    # trailing-slash gap #357 closed for those three.
    assert reserved({"path": "/admin/api"}) is True
    # Non-backend paths → False (SPA fallback still applies)
    assert reserved({"path": "/dashboard"}) is False
    assert reserved({"path": "/dashboard/settings"}) is False
    assert reserved({"path": "/profile/edit"}) is False
    assert reserved({"path": "/"}) is False
    # Lookalike paths that AREN'T backend prefixes (no trailing slash on
    # the segment boundary) must NOT be reserved. ``/authentic`` is a
    # consumer's marketing page, not an auth route.
    assert reserved({"path": "/authentic"}) is False
    assert reserved({"path": "/apidocs"}) is False
    assert reserved({"path": "/webhookservice"}) is False
    # /health must match exactly — ``/healthcheck`` is a legitimate SPA
    # route name a consumer might claim.
    assert reserved({"path": "/healthcheck"}) is False
    # ``/admin`` (consumer SPA route, no ``/api/`` subpath) is NOT
    # reserved — the fix narrows on ``/admin/api/`` so consumer admin
    # dashboards keep falling through to ``index.html`` (#532).
    assert reserved({"path": "/admin"}) is False
    assert reserved({"path": "/admin/dashboard"}) is False
    assert reserved({"path": "/admin/users"}) is False
    # Missing path key (defensive) → False, not a crash.
    assert reserved({}) is False


def test_path_is_backend_reserved_normalises_bypass_shapes(tmp_path: Path) -> None:
    """#576: uvicorn does not collapse leading double-slashes, percent-encoded
    NUL bytes, or apply lowercase, so ``//health`` / ``///admin/api`` /
    ``/Auth/login`` / ``/health%00`` all reached the SPA fallback verbatim
    and silently returned 200 + ``index.html`` instead of the backend's
    JSON 404. JS consumers building URLs via
    ``new URL("/admin/api/users", baseURL)`` with a trailing-slash baseURL
    produce ``//admin/api/users``, which is the exact shape that breaks on
    ``JSON.parse``. The helper must treat each as backend-reserved.
    """
    app = _spa_app(tmp_path)
    spa_mount = next(r for r in app.routes if getattr(r, "name", None) == "frontend")
    spa_app = spa_mount.app  # type: ignore[attr-defined]
    reserved = spa_app._path_is_backend_reserved
    # Leading double-/triple-slash (uvicorn passes verbatim) — the
    # ``new URL(..., baseURL-with-trailing-slash)`` shape.
    assert reserved({"path": "//health"}) is True
    assert reserved({"path": "///health"}) is True
    assert reserved({"path": "//admin/api"}) is True
    assert reserved({"path": "///admin/api"}) is True
    assert reserved({"path": "//admin/api/users"}) is True
    assert reserved({"path": "//auth"}) is True
    assert reserved({"path": "//auth/login"}) is True
    assert reserved({"path": "//api"}) is True
    assert reserved({"path": "//webhooks"}) is True
    # Internal runs of ``/`` (less common but same normalisation).
    assert reserved({"path": "/admin//api"}) is True
    assert reserved({"path": "/auth//login"}) is True
    # Case mismatch — parbaked-owned paths are lowercase by convention.
    assert reserved({"path": "/Auth/login"}) is True
    assert reserved({"path": "/AUTH/login"}) is True
    assert reserved({"path": "/Health"}) is True
    assert reserved({"path": "/Admin/Api/users"}) is True
    # Percent-encoded NUL — never legitimate, always reserved so the
    # underlying 404 propagates instead of an SPA 200.
    assert reserved({"path": "/health%00"}) is True
    assert reserved({"path": "/auth/login%00"}) is True
    assert reserved({"path": "/admin/api%00"}) is True
    # Upper-case percent-encoding of NUL.
    assert reserved({"path": "/health%00extra"}) is True
    # Literal NUL byte in the path string (belt-and-braces).
    assert reserved({"path": "/health\x00"}) is True
    # Trailing slash on backend-reserved paths (#650). ``GET /health/``
    # used to fall through to the SPA fallback and return 200 HTML to
    # monitoring scrapers (curl/requests default ``Accept: */*``). The
    # helper now strips a single trailing ``/`` so ``/health/`` matches
    # ``_BACKEND_EXACT``.
    assert reserved({"path": "/health/"}) is True
    assert reserved({"path": "/auth/"}) is True
    assert reserved({"path": "/api/"}) is True
    assert reserved({"path": "/webhooks/"}) is True
    assert reserved({"path": "/admin/api/"}) is True
    assert reserved({"path": "/auth/login/"}) is True
    assert reserved({"path": "/admin/api/users/"}) is True
    # Combined: double-slash, case mismatch, trailing slash.
    assert reserved({"path": "//Health/"}) is True
    assert reserved({"path": "/Auth/Login/"}) is True
    # Lookalikes that should still fall through to the SPA — the
    # normalisation must not over-reach.
    assert reserved({"path": "//dashboard"}) is False
    assert reserved({"path": "//admin"}) is False
    assert reserved({"path": "//admin/dashboard"}) is False
    assert reserved({"path": "//apidocs"}) is False
    assert reserved({"path": "//healthcheck"}) is False
    # Trailing slash on a non-backend path stays non-reserved — a
    # consumer SPA route at ``/dashboard/`` must still fall back to
    # ``index.html``.
    assert reserved({"path": "/dashboard/"}) is False
    assert reserved({"path": "/healthcheck/"}) is False
    assert reserved({"path": "/admin/"}) is False
    assert reserved({"path": "/admin/dashboard/"}) is False
    # The root path ``/`` is len==1 and MUST NOT be stripped to empty —
    # the SPA's own entry point. Stays non-reserved.
    assert reserved({"path": "/"}) is False


def test_spa_fallback_refuses_double_slash_bypass(tmp_path: Path) -> None:
    """End-to-end check that the bypass shapes from #576 do NOT return
    the SPA shell. We construct the ASGI scope directly because
    httpx-based TestClient normalises ``//path`` -> ``/path`` before
    the request leaves the client — uvicorn (which the issue
    repro'd against) preserves the bypass shape verbatim, so a raw
    ASGI scope is the only honest reproduction.

    Browser-style Accept header is the worst-case — that's the path
    the original gate only blocked for the canonical form. The exact
    status code depends on which backend route the normalised path
    resolves to (404 for typos, 401 if the route exists but requires
    auth) — what matters is the response is NOT the SPA index.
    """
    import asyncio

    app = _spa_app(tmp_path)

    async def request(path: str) -> tuple[int, bytes]:
        scope = {
            "type": "http",
            "http_version": "1.1",
            "asgi": {"version": "3.0"},
            "method": "GET",
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "root_path": "",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [
                (b"accept", b"text/html,application/xhtml+xml,*/*;q=0.8"),
                (b"host", b"testserver"),
            ],
        }
        messages: list[dict] = []

        async def receive() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict) -> None:
            messages.append(message)

        await app(scope, receive, send)
        status = next(
            m["status"] for m in messages if m["type"] == "http.response.start"
        )
        body = b"".join(
            m.get("body", b"") for m in messages if m["type"] == "http.response.body"
        )
        return status, body

    for bypass in (
        "//health",
        "///health",
        "//admin/api",
        "///admin/api",
        "//admin/api/users",
        "//auth",
        "//auth/loginz",
        "//api/userz",
        "//webhooks/stripe",
        "/Auth/login",
        "/health%00",
    ):
        status, body = asyncio.run(request(bypass))
        assert b"SPA root" not in body, (
            f"{bypass!r} fell through to SPA shell — got status "
            f"{status} with body {body[:200]!r}"
        )
        assert status != 200, (
            f"{bypass!r} returned 200 — likely SPA fallback "
            f"(body: {body[:200]!r})"
        )


# -------------------- SPA fallback trailing-slash gating (#650) --------------------
#
# Monitoring scrapers (curl/requests/wget with default ``Accept: */*``)
# hitting ``GET /health/`` used to receive 200 HTML — the SPA shell —
# instead of the expected JSON health payload. Same JSON-consumer
# corruption family as #331 / #532 / #548 / #576 but specifically the
# GET trailing-slash case. a13's #618 added a framework-level POST
# trailing-slash alias; GET stayed shadowed for backend-owned routes.
#
# The fix lives in ``_path_is_backend_reserved`` (Option B): strip a
# single trailing ``/`` during normalisation so ``/health/`` matches
# ``_BACKEND_EXACT``. The 404 JSON propagates instead of the SPA shell,
# stopping the HTML-to-JSON-consumer corruption. (Returning the actual
# health payload would require Option A — GET trailing-slash route
# aliases — which is broader scope than the SPA bug.)


def test_spa_fallback_refuses_health_trailing_slash(tmp_path: Path) -> None:
    """``GET /health/`` with default ``Accept: */*`` (curl/requests/wget
    monitoring scraper) → never the SPA shell (#650 belt-and-braces,
    #666 fixes the route itself).

    Pre-#650 the SPA fallback caught the trailing-slash form because
    ``_path_is_backend_reserved`` only knew ``/health`` exactly — and
    monitoring tooling parsing the response as JSON silently broke.
    #650/#656 stripped a single trailing slash inside
    ``_path_is_backend_reserved`` so the backend's 404 propagated
    instead of being rewritten to HTML.

    #666 generalised the #618 framework-level alias pass to GET, so
    ``/health/`` now returns 200 + JSON (the health payload). This
    test no longer pins the status code — the invariant that matters
    for the SPA-leak family is "not HTML", which #650/#656 keeps as
    belt-and-braces for any route the alias pass misses."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/health/")
    assert "SPA root" not in r.text
    assert "text/html" not in r.headers.get("content-type", "").lower()


def test_spa_fallback_refuses_openapi_trailing_slash(tmp_path: Path) -> None:
    """``GET /openapi.json/`` → not the SPA shell (#650). The static-asset
    gate already caught the canonical form via the ``.json`` extension on
    ``openapi.json`` (Starlette's ``get_path`` strips trailing slashes
    before the helper sees the path), so this is regression-pinning."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/openapi.json/")
    assert "SPA root" not in r.text
    assert "text/html" not in r.headers.get("content-type", "").lower()


def test_spa_fallback_refuses_auth_trailing_slash(tmp_path: Path) -> None:
    """``GET /auth/login/`` → not the SPA shell (#650). The ``/auth/``
    prefix already covered this baseline; pin the GET form alongside
    the POST alias from #618 so a future refactor can't regress it."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/auth/login/")
    assert "SPA root" not in r.text
    assert "text/html" not in r.headers.get("content-type", "").lower()


def test_spa_fallback_refuses_admin_api_trailing_slash(tmp_path: Path) -> None:
    """``GET /admin/api/users/`` (admin JSON API with trailing slash) →
    not the SPA shell (#650). The ``/admin/api/`` prefix already covered
    this baseline; pin it alongside the new ``/health/`` case."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/admin/api/users/")
    assert "SPA root" not in r.text
    assert "text/html" not in r.headers.get("content-type", "").lower()


def test_root_path_still_serves_spa(tmp_path: Path) -> None:
    """``GET /`` (root) is the SPA's own entry point — the ``len > 1``
    guard on the trailing-slash strip ensures the root path is left
    alone and ``index.html`` still serves (#650)."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/")
    assert r.status_code == 200
    assert "SPA root" in r.text


def test_spa_fallback_still_fires_for_non_backend_trailing_slash(
    tmp_path: Path,
) -> None:
    """The trailing-slash strip must NOT regress SPA client-side
    routing. A consumer SPA route ending in ``/`` (e.g.
    ``/dashboard/`` from React Router's ``<NavLink to="/dashboard/">``)
    must still fall back to ``index.html`` (#650)."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get(
        "/dashboard/",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        },
    )
    assert r.status_code == 200
    assert "SPA root" in r.text


# -------------------- SPA fallback /docs/ + /redoc/ gating (#664) --------------------
#
# Same family as #650: a13's trailing-slash strip in
# ``_path_is_backend_reserved`` only helps if the normalised bare form
# is in ``_BACKEND_EXACT``. ``/docs`` / ``/redoc`` (FastAPI's swagger /
# redoc UIs) weren't on that list, so ``GET /docs/`` and
# ``GET /redoc/`` still fell to the SPA shell and JSON consumers got
# 200 HTML instead of FastAPI's response. #664 adds the doc paths to
# the exact set so the strip kicks in and the FastAPI handler (or
# its 404 when ``docs_url=None`` in prod) runs.


def test_spa_fallback_refuses_docs_trailing_slash(tmp_path: Path) -> None:
    """``GET /docs/`` → not the SPA shell (#664). In dev FastAPI serves
    the Swagger UI HTML at ``/docs``; #650's trailing-slash strip now
    routes ``/docs/`` to that handler. In prod (``docs_url=None``)
    FastAPI 404s, which is still strictly better than handing back the
    parbaked SPA shell with status 200."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/docs/")
    assert "SPA root" not in r.text, (
        f"/docs/ returned the SPA shell (status {r.status_code}, "
        f"body {r.text[:200]!r}) — _BACKEND_EXACT is missing /docs"
    )


def test_spa_fallback_refuses_redoc_trailing_slash(tmp_path: Path) -> None:
    """``GET /redoc/`` → not the SPA shell (#664). Mirror of the /docs/
    case for FastAPI's ReDoc UI."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/redoc/")
    assert "SPA root" not in r.text, (
        f"/redoc/ returned the SPA shell (status {r.status_code}, "
        f"body {r.text[:200]!r}) — _BACKEND_EXACT is missing /redoc"
    )


def test_docs_no_trailing_slash_still_serves_swagger(tmp_path: Path) -> None:
    """Sanity: ``GET /docs`` (no trailing slash) keeps working in dev
    after the #664 change. The trailing-slash strip only fires when the
    URL ends in ``/`` — adding ``/docs`` to ``_BACKEND_EXACT`` must not
    interfere with FastAPI's own ``/docs`` handler resolving first
    (route order: FastAPI routes precede the SPA mount)."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/docs")
    # Dev default: FastAPI serves the Swagger UI HTML — pin that the
    # response is the swagger UI, NOT the parbaked SPA.
    assert r.status_code == 200
    assert "SPA root" not in r.text
    assert "swagger-ui" in r.text.lower()


def test_docs_trailing_slash_returns_json_not_html_spa(tmp_path: Path) -> None:
    """Tighter: ``GET /docs/`` returns JSON-shaped content (FastAPI's
    404 envelope or its swagger HTML — either way NOT the parbaked SPA
    ``index.html``). The SPA mount's static handler is what intercepts
    the request before FastAPI's own redirect_slashes can run, so the
    backend-reserved check is the only gate between ``/docs/`` and the
    SPA shell. Pin the content-type to ensure HTML SPA can never leak
    here (#664)."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/docs/")
    assert "SPA root" not in r.text
    # Either FastAPI's 404 JSON envelope, or its swagger HTML — both
    # are acceptable. What's NOT acceptable is the parbaked SPA HTML
    # shell with a 200 status code.
    content_type = r.headers.get("content-type", "").lower()
    if r.status_code == 200:
        # If anything 200s, it must be the swagger UI, not the SPA.
        assert "swagger-ui" in r.text.lower()
    else:
        # Otherwise it's a 404 envelope — must be JSON, not HTML.
        assert "application/json" in content_type, (
            f"/docs/ {r.status_code} response should be JSON envelope, "
            f"got content-type {content_type!r}, body {r.text[:200]!r}"
        )


def test_redoc_trailing_slash_returns_json_not_html_spa(tmp_path: Path) -> None:
    """Mirror of /docs/ — ``GET /redoc/`` must not return the parbaked
    SPA shell (#664). Either FastAPI's redoc HTML or a JSON 404 is fine;
    HTML SPA at 200 is the bug."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/redoc/")
    assert "SPA root" not in r.text
    content_type = r.headers.get("content-type", "").lower()
    if r.status_code == 200:
        # FastAPI's redoc handler embeds "redoc" in script/title.
        assert "redoc" in r.text.lower()
    else:
        assert "application/json" in content_type, (
            f"/redoc/ {r.status_code} response should be JSON envelope, "
            f"got content-type {content_type!r}, body {r.text[:200]!r}"
        )


def test_docs_subpath_not_spa(tmp_path: Path) -> None:
    """#671: /docs/foo /redoc/x /openapi.json/x subpaths must NOT fall
    to SPA. The exact-trailing-slash case is #664; subpaths are the
    broader-scope extension."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    for path in ("/docs/foo", "/redoc/x", "/openapi.json/x"):
        r = client.get(path)
        assert "SPA root" not in r.text, (
            f"{path} returned SPA HTML (status {r.status_code}, "
            f"body[:80]={r.text[:80]!r})"
        )


def test_path_looks_like_static_asset_helper(tmp_path: Path) -> None:
    """Pin the helper's decision table — easier to grep than reading
    the integration tests above and the cheapest regression net for
    future asset-type changes."""
    app = _spa_app(tmp_path)
    spa_mount = next(r for r in app.routes if getattr(r, "name", None) == "frontend")
    spa_app = spa_mount.app  # type: ignore[attr-defined]
    looks = spa_app._path_looks_like_static_asset
    # Static-asset paths (extension that isn't .html) → True
    assert looks("favicon.ico") is True
    assert looks("robots.txt") is True
    assert looks("apple-touch-icon.png") is True
    assert looks("manifest.json") is True
    assert looks("static/main.js") is True
    assert looks("static/build/main.abc123.js") is True
    # SPA-route paths (no extension) → False
    assert looks("") is False
    assert looks("dashboard") is False
    assert looks("profile/edit") is False
    # Path with a dot in a non-final segment but no extension on the
    # final segment is still a route, not an asset (rare but real:
    # ``/v1.2/dashboard``).
    assert looks("v1.2/dashboard") is False
    # HTML extensions are treated as routes — the SPA itself is HTML.
    assert looks("about.html") is False
    assert looks("about.htm") is False
    # Trailing-dot edge case (``foo.``) — no real extension, treat as route.
    assert looks("foo.") is False


# -------------------- static-mount containment (#528) --------------------
#
# ``parbaked dev`` mounts ``frontend.source_dir`` (optionally suffixed by
# ``dist_subpath``) as a ``StaticFiles`` directory at ``/``. The mounted
# path is consumer-controlled via ``parbaked.toml`` and pre-fix had no
# containment check: ``source_dir = "."`` served the project root
# (exposing ``.parbaked.json`` — the JWT secret — plus ``.env``,
# ``parbaked.db``, every source file), ``source_dir = ".."`` escaped the
# project root entirely, ``source_dir = "/etc"`` served an arbitrary
# absolute filesystem path, and ``dist_subpath = ".."`` escaped within
# source_dir. The boot-time validator now rejects all four shapes with a
# typed :class:`ParbakedConfigError` naming the rejected path and the
# reason so an operator with a typo can self-diagnose.
#
# Mirrors the build-time containment guard ``parbaked deploy`` /
# ``parbaked eject`` already apply (#121,
# ``deploy_gen._validate_frontend_inside_project_root``) — same family of
# rejection, runtime-side.


def test_frontend_mount_rejects_source_dir_equal_to_project_root(
    tmp_path: Path,
) -> None:
    """``source_dir = "."`` resolves to the project root itself — the
    static mount would expose ``.parbaked.json`` (JWT secret), ``.env``,
    ``parbaked.db`` and every source file to anyone who can reach the
    dev server (#528 repro 1).

    Post-#603 the Pydantic validator on :class:`FrontendConfig` rejects
    ``"."``-style values at config-load time before the runtime check
    ever runs. ``"."`` itself doesn't contain a literal ``..`` segment
    so it falls through to the runtime guard — keep the runtime guard
    test against ``ParbakedConfig.model_construct`` (the Pydantic
    bypass) to pin the belt-and-braces layer."""
    # Bypass the new field_validator so the runtime check is exercised
    # end-to-end. ``model_construct`` is Pydantic's documented escape
    # hatch that skips validators — perfect for pinning "the runtime
    # guard still fires when something gets past the validator layer."
    fc = FrontendConfig.model_construct(source_dir=".", dist_subpath="dist")
    cfg = ParbakedConfig(app_name="x")
    cfg.frontend = fc
    with pytest.raises(ParbakedConfigError) as exc_info:
        _build_app(tmp_path, cfg)
    message = str(exc_info.value)
    # Error must name the rejected field, the raw value, AND the reason
    # (containment) so the operator can self-diagnose without grepping
    # the source.
    assert "source_dir" in message
    assert "'.'" in message
    assert "project root" in message
    assert "containment" in message.lower()


def test_frontend_mount_rejects_source_dir_parent_escape(
    tmp_path: Path,
) -> None:
    """``source_dir = "../something"`` escapes the project root (#528
    repro 3). Post-#603 the Pydantic validator on
    :class:`FrontendConfig` rejects ``..`` segments at config-load — so
    construction itself fails. The runtime guard (#528) stays as belt-
    and-braces but never runs for this shape."""
    with pytest.raises(ValueError, match=r"\.\.|containment"):
        FrontendConfig(source_dir="../escape")


def test_frontend_mount_rejects_absolute_source_dir_outside_root(
    tmp_path: Path,
) -> None:
    """``source_dir = "/etc"`` (#528 repro 4). Post-#603 absolute paths
    are rejected at the Pydantic validator layer — construction fails,
    the runtime guard is unreached for this shape (which is fine; the
    point is the failure surfaces earlier)."""
    with pytest.raises(ValueError, match="absolute path"):
        FrontendConfig(source_dir="/etc")


def test_frontend_mount_rejects_dist_subpath_parent_escape(
    tmp_path: Path,
) -> None:
    """``source_dir = "web"`` + ``dist_subpath = ".."`` — the
    camouflaged variant from #528 repro 2. ``source_dir`` looks
    innocuous (it's the documented default!) but the traversal hides
    one field down. Post-#603 the validator catches it at config-load
    on the ``dist_subpath`` field."""
    with pytest.raises(ValueError, match=r"\.\.|containment"):
        FrontendConfig(
            source_dir="web",
            build_command="true",
            dist_subpath="..",
        )


def test_frontend_mount_accepts_documented_default_source_dir(
    tmp_path: Path,
) -> None:
    """``source_dir = "web"`` (the documented default) MUST keep
    booting cleanly. Pin the regression net for the containment guard:
    the validator must not over-fire on the canonical layout the
    starter scaffolds."""
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>OK</h1>")
    cfg = ParbakedConfig(
        app_name="x",
        frontend=FrontendConfig(source_dir="web"),
    )
    # No exception — the documented happy path.
    app = _build_app(tmp_path, cfg)
    client = TestClient(app)
    r = client.get("/")
    assert r.status_code == 200
    assert "OK" in r.text


def test_frontend_mount_rejects_absolute_path_at_config_layer(
    tmp_path: Path,
) -> None:
    """Absolute paths are now rejected at the Pydantic-validator layer
    (#603) — even ones that happen to resolve inside the project root.
    Pre-#603 the runtime guard allowed absolute-inside-cwd, but the
    field is documented as project-root-relative and absolute paths
    don't survive ``parbaked deploy`` anyway (the Dockerfile ``COPY``
    can't reach outside the build context). Tighten config-layer to
    match the docstring contract."""
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>OK</h1>")
    with pytest.raises(ValueError, match="absolute path"):
        FrontendConfig(source_dir=str(web))


# -------------------- #603 config-layer containment --------------------
#
# #528 closed the runtime-side leak: ``parbaked dev`` refuses to boot
# when ``frontend.source_dir`` escapes the project root. That guard
# fires at ``create_app`` time — late enough that misconfigured TOML
# parses cleanly and ``ParbakedConfig`` constructs without complaint,
# and any caller that builds a config without then calling
# ``create_app`` (tests, custom scripts, ``parbaked status``-style
# introspection) never sees the guard at all.
#
# #603 closes the same shape at the Pydantic-validator layer on
# :class:`FrontendConfig`: absolute paths, ``..`` segments, and NUL
# bytes are rejected at config-load. The runtime check stays as belt-
# and-braces. Both layers fire at the right time.


def test_603_source_dir_rejects_absolute_path() -> None:
    """``FrontendConfig(source_dir="/etc")`` must fail at construction.

    The runtime ``_validate_frontend_mount_containment`` would also
    reject this, but #603 lifts the rejection one layer up so the
    error fires at TOML-load before any HTTP serving."""
    with pytest.raises(ValueError, match="absolute path"):
        FrontendConfig(source_dir="/etc")


def test_603_source_dir_rejects_dot_dot_segment() -> None:
    """``FrontendConfig(source_dir="../etc")`` must fail at construction
    — ``..`` segments are the documented containment-escape shape from
    #528 repro 3."""
    with pytest.raises(ValueError, match=r"\.\."):
        FrontendConfig(source_dir="../etc")


def test_603_source_dir_rejects_embedded_dot_dot_segment() -> None:
    """``FrontendConfig(source_dir="frontend/../etc")`` — a ``..``
    segment buried mid-path is still a containment-escape (it would
    resolve to ``./etc``, dropping the ``frontend/`` prefix). Catch it
    syntactically rather than relying on resolution semantics that
    depend on cwd."""
    with pytest.raises(ValueError, match=r"\.\."):
        FrontendConfig(source_dir="frontend/../etc")


def test_603_source_dir_rejects_nul_byte() -> None:
    """NUL bytes in path strings crash ``Path``/``StaticFiles`` with a
    raw stdlib ``ValueError`` from deep inside the mount call. Catch at
    config-load so the failure surfaces cleanly."""
    with pytest.raises(ValueError, match="NUL"):
        FrontendConfig(source_dir="frontend\x00etc")


def test_603_source_dir_accepts_normal_case() -> None:
    """``frontend/dist`` (the canonical relative shape) MUST keep
    constructing cleanly — pin the regression net so the validator
    can't over-fire on the documented happy path."""
    fc = FrontendConfig(source_dir="frontend/dist")
    assert fc.source_dir == "frontend/dist"


def test_603_dist_subpath_rejects_absolute_path() -> None:
    """``dist_subpath`` mirrors ``source_dir``: absolute paths refused."""
    with pytest.raises(ValueError, match="absolute path"):
        FrontendConfig(dist_subpath="/etc")


def test_603_dist_subpath_rejects_dot_dot_segment() -> None:
    """``dist_subpath = ".."`` is #528 repro 2 — the camouflaged variant
    where ``source_dir`` looks innocuous (``"web"``) but the traversal
    hides one field down. Caught syntactically at the validator."""
    with pytest.raises(ValueError, match=r"\.\."):
        FrontendConfig(dist_subpath="../etc")


def test_603_dist_subpath_rejects_embedded_dot_dot_segment() -> None:
    with pytest.raises(ValueError, match=r"\.\."):
        FrontendConfig(dist_subpath="frontend/../etc")


def test_603_dist_subpath_rejects_nul_byte() -> None:
    with pytest.raises(ValueError, match="NUL"):
        FrontendConfig(dist_subpath="frontend\x00etc")


def test_603_dist_subpath_accepts_normal_case() -> None:
    fc = FrontendConfig(dist_subpath="frontend/dist")
    assert fc.dist_subpath == "frontend/dist"


def test_603_validator_fires_before_runtime_containment_check(
    tmp_path: Path,
) -> None:
    """The early Pydantic validator must fire BEFORE the runtime
    ``_validate_frontend_mount_containment`` (#528) ever runs —
    construction itself must fail, not just ``create_app``.

    This pins the layering contract: a misconfigured ``parbaked.toml``
    can never reach the point of building a FastAPI app, even if the
    consumer constructs ``ParbakedConfig`` programmatically and never
    calls ``create_app``. The runtime check stays as belt-and-braces."""
    # The runtime check is at
    # ``parbaked.app._validate_frontend_mount_containment``. Monkey-spy
    # on it so we can prove it isn't entered.
    import parbaked.app as _app_mod

    calls: list[object] = []
    original = _app_mod._validate_frontend_mount_containment

    def _spy(config: object) -> None:
        calls.append(config)
        return original(config)  # type: ignore[arg-type]

    _app_mod._validate_frontend_mount_containment = _spy  # type: ignore[assignment]
    try:
        # Each of these must fail at FrontendConfig construction —
        # before any ParbakedConfig wrap, before any create_app call.
        for bad in ("/etc", "../etc", "frontend/../etc", "x\x00y"):
            with pytest.raises(ValueError):
                FrontendConfig(source_dir=bad)
        # Zero runtime invocations means the early gate handled all
        # four shapes — the construction failures short-circuited
        # everything downstream.
        assert calls == [], (
            "runtime _validate_frontend_mount_containment must not be "
            f"invoked when FrontendConfig itself rejects the value; "
            f"unexpected calls: {calls!r}"
        )
    finally:
        _app_mod._validate_frontend_mount_containment = original  # type: ignore[assignment]


def test_603_runtime_check_still_fires_for_model_construct_bypass(
    tmp_path: Path,
) -> None:
    """The runtime check (#528) stays as belt-and-braces: a caller that
    uses Pydantic's ``model_construct`` escape hatch (which deliberately
    skips validators) still hits the runtime containment guard at
    ``create_app`` time. Both layers fire at the right time."""
    # model_construct bypasses the field_validator from #603, simulating
    # the residual case where something gets past the config layer.
    fc = FrontendConfig.model_construct(
        source_dir=".", dist_subpath="dist", build_command="", build_image=""
    )
    cfg = ParbakedConfig(app_name="x")
    cfg.frontend = fc
    with pytest.raises(ParbakedConfigError) as exc_info:
        _build_app(tmp_path, cfg)
    assert "containment" in str(exc_info.value).lower()


# -------------------- #737: WS upgrades to the SPA mount --------------------
#
# Pre-fix, starlette's ``StaticFiles.__call__`` asserts
# ``scope["type"] == "http"`` (starlette/staticfiles.py:91). Any WS
# upgrade routed through the catch-all SPA mount crashed with a 500 +
# raw ``AssertionError`` traceback BEFORE slowapi's ``@_limit``
# decorators could see the request. That gave attackers two free
# wins: ~150x log-volume amplification (~30 lines of Rich traceback
# per probe) and a fresh-bucket brute-force-protection bypass on
# ``/auth/login`` etc. The ``SPAStaticFiles.__call__`` override
# short-circuits non-``http`` scopes (1008 close for websocket,
# silent passthrough otherwise).


def test_websocket_upgrade_does_not_crash_static_mount(tmp_path: Path) -> None:
    """#737: WS upgrades to the catch-all SPA mount close cleanly
    instead of bubbling a starlette ``AssertionError`` (500). Probe
    several paths — root, an auth-prefixed path (most attacker-
    interesting), and a nonexistent path — they all share the same
    catch-all routing through ``SPAStaticFiles``."""
    from starlette.testclient import WebSocketDisconnect

    app = _spa_app(tmp_path)
    client = TestClient(app)

    for path in ("/", "/auth/login", "/nonexistent"):
        # Starlette's TestClient.websocket_connect surfaces the close
        # frame as a WebSocketDisconnect when the server refuses the
        # handshake. The PRE-fix behaviour was a 500 with an
        # AssertionError — TestClient surfaces that as a raw
        # AssertionError bubbling out of the call. Any clean exception
        # (or successful close) is acceptable; an AssertionError is
        # the bug.
        try:
            with client.websocket_connect(path):
                # If the WS happened to accept (it should not — there
                # are no @router.websocket endpoints), close it
                # explicitly so the test cleans up.
                pass
        except WebSocketDisconnect as exc:
            # Cleanly rejected — that's the post-fix behaviour. 1008
            # is what the override sends; accept any close code other
            # than the test client's "no close frame" sentinel.
            assert exc.code == 1008, (
                f"WS upgrade to {path} closed with unexpected code {exc.code}"
            )
        except AssertionError:  # pragma: no cover - regression sentinel
            pytest.fail(
                f"WS upgrade to {path} raised AssertionError — #737 regression "
                "(SPAStaticFiles inherited the HTTP-only assertion)"
            )


def test_websocket_upgrade_does_not_consume_ratelimit(tmp_path: Path) -> None:
    """#737: malicious WS upgrades to ``/auth/login`` must not consume
    the brute-force rate-limit bucket. Pre-fix, the limiter never saw
    them (the static mount crashed first), so attackers got both a
    crashy 500 AND an empty bucket to brute-force from.

    Post-fix the limiter still doesn't see them — but for the right
    reason (the SPA mount refuses the upgrade cleanly, the request
    never reaches the auth router, and the bucket stays at 0). This
    test pins the user-facing invariant: 20 WS upgrades + 1 bad-creds
    POST must NOT 429.
    """
    from starlette.testclient import WebSocketDisconnect

    # Build a real create_app() with a TIGHT login limit so a 429
    # would surface obviously if the limiter accidentally counted WS
    # upgrades against it. ``_spa_app`` uses the loosened conftest
    # defaults — we need our own config here.
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>SPA root</h1>")
    cfg = ParbakedConfig(
        app_name="x",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        ratelimit_login="3/minute",
        ratelimit_signup="3/minute",
        ratelimit_global="100/minute",
        frontend=FrontendConfig(source_dir="web"),
    )
    app = _build_app(tmp_path, cfg)
    client = TestClient(app)

    # Fire 20 WS upgrades to /auth/login. Each should close cleanly
    # without raising AssertionError and without ticking the limiter.
    for _ in range(20):
        try:
            with client.websocket_connect("/auth/login"):
                pass
        except WebSocketDisconnect:
            pass
        except AssertionError:  # pragma: no cover - regression sentinel
            pytest.fail("WS upgrade raised AssertionError — #737 regression")

    # Now a regular POST with bad creds — should be 401 (unauthenticated),
    # NOT 429 (rate-limited). If this returned 429 the WS upgrades
    # consumed the bucket — that's the bug.
    r = client.post(
        "/auth/login", json={"email": "nobody@example.com", "password": "wrong"}
    )
    assert r.status_code != 429, (
        f"POST /auth/login returned 429 — WS upgrades incorrectly "
        f"consumed the rate-limit bucket. Body: {r.text!r}"
    )
    # The endpoint typically responds 401 for bad creds; pin that as
    # the expected shape so a future refactor that flips the error
    # code surfaces.
    assert r.status_code in (400, 401, 403), (
        f"unexpected status {r.status_code} for bad-creds login: {r.text!r}"
    )


def test_static_http_request_still_works_after_ws_guard(tmp_path: Path) -> None:
    """#737 sanity: the scope-guard short-circuits only non-HTTP
    scopes — a regular GET / still serves the SPA's index.html."""
    app = _spa_app(tmp_path)
    client = TestClient(app)
    r = client.get("/")
    assert r.status_code == 200
    assert "SPA root" in r.text


def test_websocket_upgrade_to_static_asset_path_does_not_crash(
    tmp_path: Path,
) -> None:
    """#737: probe extension-bearing paths too — pre-fix every path
    reached the assertion (the scope check fires before any path-
    specific logic). Pin the invariant for /favicon.ico-shaped paths
    as well so a future refactor that reorders the override doesn't
    silently reintroduce the bug on a subset of paths."""
    from starlette.testclient import WebSocketDisconnect

    app = _spa_app(tmp_path)
    client = TestClient(app)

    for path in ("/favicon.ico", "/robots.txt", "/static/main.js"):
        try:
            with client.websocket_connect(path):
                pass
        except WebSocketDisconnect as exc:
            assert exc.code == 1008
        except AssertionError:  # pragma: no cover - regression sentinel
            pytest.fail(
                f"WS upgrade to {path} raised AssertionError — #737 regression"
            )
