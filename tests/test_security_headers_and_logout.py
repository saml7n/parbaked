"""Defence-in-depth security headers + admin-logout JWT revocation (#200, #262).

Two related fixes covered in one test module:

1. HTML responses (admin login, dashboard, claim pages) carry a small
   bouquet of browser-honoured headers: ``X-Content-Type-Options``,
   ``X-Frame-Options``, ``Referrer-Policy``, ``Content-Security-Policy``.
   JSON API responses do *not* — the headers are pointless there and
   the CSP would just be cargo-culted into clients' logs.

   The CSP carries a fresh, per-response ``nonce`` (#262) so the
   starter ``web/index.html``'s inline ``<script>`` can execute under
   ``script-src 'self' 'nonce-...'`` without falling back to
   ``'unsafe-inline'``.

2. ``POST /auth/admin/logout`` now drops the current cookie's ``jti``
   into an in-memory revocation set so an attacker who captured the
   cookie before logout can no longer replay it against the admin
   surface until ``exp``.
"""

from __future__ import annotations

import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig, runtime
from parbaked.app import Parbaked
from parbaked.config import Environment, FrontendConfig
from parbaked.email import ConsoleEmail
from tests._admin_helpers import admin_login, admin_post

# Matches ``script-src ... 'nonce-XXXX' ...`` and captures the nonce.
# Stops at the next directive terminator (``;``) or end of string.
_CSP_SCRIPT_SRC_NONCE = re.compile(r"script-src[^;]*'nonce-([^']+)'", re.IGNORECASE)

ADMIN_PASSWORD = "testadminpass"


@pytest.fixture
def setup(tmp_path: Path):
    """No-email-mode parbaked app — the password login form is reachable
    so we can drive the full login → logout flow against it.
    """
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password=ADMIN_PASSWORD,
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app), pb


# -------------------- security headers --------------------


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.parametrize("env", ["production", "development"])
def test_hsts_header_only_in_production(env: Environment, tmp_path: Path) -> None:
    app = FastAPI()
    Parbaked(
        app,
        config=ParbakedConfig(
            env=env,
            app_url="https://testserver",
            jwt_secret="test-jwt-secret-at-least-32-bytes-long",
            approval_token_secret="test-approval-secret-at-least-32-bytes-long",
            ratelimit_signup="1/minute",
        ),
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password=ADMIN_PASSWORD,
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    with TestClient(app, base_url="https://testserver") as client:
        for path, status in [("/auth/admin/login", 200), ("/health", 200), ("/missing", 404)]:
            response = client.get(path)
            assert response.status_code == status
            if env == "production":
                assert response.headers["Strict-Transport-Security"] == (
                    "max-age=31536000; includeSubDomains"
                )
            else:
                assert "Strict-Transport-Security" not in response.headers

        assert client.post("/auth/signup", json={}).status_code == 422
        response = client.post("/auth/signup", json={})
        assert response.status_code == 429
        assert response.headers["X-RateLimit-Policy"] == "1/minute"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
        if env == "production":
            assert response.headers["Strict-Transport-Security"] == (
                "max-age=31536000; includeSubDomains"
            )
        else:
            assert "Strict-Transport-Security" not in response.headers


def test_html_response_has_all_security_headers(setup) -> None:
    """The admin login form is HTML — every defence-in-depth header
    should be present on the response.
    """
    client, _ = setup
    r = client.get("/auth/admin/login")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    csp = r.headers["Content-Security-Policy"]
    # Must lock down the default and explicitly allow inline styles
    # (the dashboard inlines its CSS) plus data: image URIs.
    assert "default-src 'self'" in csp
    assert "style-src 'self' 'unsafe-inline'" in csp
    assert "img-src 'self' data:" in csp
    assert "frame-ancestors 'none'" in csp
    # script-src must carry a per-response nonce, NOT 'unsafe-inline'
    # (#262: the previous PR #265 took the unsafe-inline shortcut and
    # was rejected). The nonce mints fresh on every request.
    match = _CSP_SCRIPT_SRC_NONCE.search(csp)
    assert match, f"script-src must carry a 'nonce-...' directive, got: {csp!r}"
    assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0], (
        "script-src must not include 'unsafe-inline' — #262 requires nonces"
    )


def test_csp_nonce_changes_per_request(setup) -> None:
    """Nonces must NOT be reused across responses — replay would
    re-enable inline-script execution for a captured response forever.
    """
    client, _ = setup
    nonces = set()
    for _ in range(5):
        r = client.get("/auth/admin/login")
        match = _CSP_SCRIPT_SRC_NONCE.search(r.headers["Content-Security-Policy"])
        assert match
        nonces.add(match.group(1))
    # 5 fresh requests → 5 distinct nonces. ``secrets.token_urlsafe(16)``
    # is 128 bits of entropy; the collision probability is negligible.
    assert len(nonces) == 5, f"expected 5 unique nonces, got {nonces!r}"


def test_spa_mount_substitutes_csp_nonce_placeholder_on_html(tmp_path: Path, monkeypatch) -> None:
    """The SPA static-files mount must substitute ``{{__CSP_NONCE__}}``
    in served HTML with the per-response nonce, and the substituted
    value must match the CSP header's ``script-src 'nonce-...'``.

    End-to-end-style: serve a starter-like ``index.html`` with the
    placeholder, fetch it, parse the CSP, parse the ``<script nonce=...>``,
    assert equality. This is the contract the starter relies on.

    ``monkeypatch.chdir(tmp_path)`` makes ``tmp_path`` the project root
    so the static-mount containment guard (#528) accepts the
    ``tmp_path/web`` source_dir as a strict subpath of the project
    root. Pre-#528 the test got away with cwd=repo-root because there
    was no containment check; with the guard in place the test fixture
    needs to match the runtime contract.
    """
    monkeypatch.chdir(tmp_path)
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text(
        "<!doctype html><html><body>"
        '<script nonce="{{__CSP_NONCE__}}">console.log("starter");</script>'
        "</body></html>"
    )
    runtime._reset_for_tests()
    try:
        app = runtime.create_app(
            config=ParbakedConfig(
                app_name="x",
                jwt_secret="x" * 32,
                approval_token_secret="x" * 32,
                frontend=FrontendConfig(source_dir="web"),
            ),
            secrets_file=tmp_path / ".parbaked.json",
            database_url=f"sqlite:///{tmp_path / 'pb.db'}",
            admin_password="x" * 16,
            email=ConsoleEmail(buffer=StringIO()),
            banner=False,
        )
        client = TestClient(app)
        r = client.get("/", headers={"Accept": "text/html"})
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/html")
        # Placeholder must be replaced — leaving it in-place would be a
        # silent breakage of every starter project.
        assert "{{__CSP_NONCE__}}" not in r.text
        # Extract the script-tag's nonce attribute and the CSP-header's
        # nonce directive; they must match exactly.
        tag_match = re.search(r'<script nonce="([^"]+)"', r.text)
        assert tag_match, f"no <script nonce='...'> in served HTML: {r.text!r}"
        csp_match = _CSP_SCRIPT_SRC_NONCE.search(r.headers["Content-Security-Policy"])
        assert csp_match, "CSP missing nonce directive"
        assert tag_match.group(1) == csp_match.group(1), (
            f"script-tag nonce {tag_match.group(1)!r} != CSP nonce {csp_match.group(1)!r}"
        )
    finally:
        runtime._reset_for_tests()


def test_spa_mount_disables_cache_on_nonce_rewritten_html(tmp_path: Path, monkeypatch) -> None:
    """#262 (Devin): the nonce-rewritten HTML's body differs on every
    request, so the FileResponse's stat-derived ETag / Last-Modified
    headers would trigger conditional-request 304s that pin the nonce
    to whatever value was minted on first fetch — defeating per-request
    rotation. ``cache-control: no-store`` must be set, and the
    file-stat headers must NOT be forwarded.

    ``monkeypatch.chdir(tmp_path)`` keeps the ``tmp_path/web``
    source_dir inside the project root so the static-mount containment
    guard (#528) accepts it — same pattern as
    ``test_spa_mount_substitutes_csp_nonce_placeholder_on_html``.
    """
    monkeypatch.chdir(tmp_path)
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text(
        "<!doctype html><html><body>"
        '<script nonce="{{__CSP_NONCE__}}">console.log("x");</script>'
        "</body></html>"
    )
    runtime._reset_for_tests()
    try:
        app = runtime.create_app(
            config=ParbakedConfig(
                app_name="x",
                jwt_secret="x" * 32,
                approval_token_secret="x" * 32,
                frontend=FrontendConfig(source_dir="web"),
            ),
            secrets_file=tmp_path / ".parbaked.json",
            database_url=f"sqlite:///{tmp_path / 'pb.db'}",
            admin_password="x" * 16,
            email=ConsoleEmail(buffer=StringIO()),
            banner=False,
        )
        client = TestClient(app)
        r = client.get("/", headers={"Accept": "text/html"})
        assert r.status_code == 200
        # Nonce-rewritten HTML MUST be uncacheable, otherwise the nonce
        # gets pinned across responses.
        assert r.headers.get("cache-control") == "no-store", (
            f"nonce-rewritten HTML must not be cacheable: "
            f"cache-control={r.headers.get('cache-control')!r}"
        )
        # Stat-derived headers must not leak through onto the
        # nonce-rewritten body.
        assert "etag" not in {k.lower() for k in r.headers}, (
            "ETag must not be forwarded — it would enable nonce-pinning 304s"
        )
        assert "last-modified" not in {k.lower() for k in r.headers}, (
            "Last-Modified must not be forwarded — same reason as ETag"
        )
    finally:
        runtime._reset_for_tests()


def test_starter_template_uses_nonce_placeholder() -> None:
    """The shipped starter ``web/index.html`` must carry the CSP-nonce
    placeholder on its inline ``<script>`` — otherwise the SPA mount's
    substitution has nothing to substitute and the browser refuses to
    execute the signup/login JS (#262).
    """
    from parbaked.security_headers import CSP_NONCE_PLACEHOLDER

    starter_html = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "parbaked"
        / "cli"
        / "templates"
        / "starter"
        / "web"
        / "index.html"
    ).read_text()
    # The starter has exactly one inline <script> and it must carry the
    # placeholder.
    assert f'<script nonce="{CSP_NONCE_PLACEHOLDER}"' in starter_html, (
        "starter web/index.html must stamp the CSP-nonce placeholder on its inline <script>"
    )


def test_admin_api_json_carries_nosniff(setup) -> None:
    """The admin JSON API at ``/admin/api/*`` — the most security-critical
    JSON surface parbaked exposes — must carry ``X-Content-Type-Options:
    nosniff`` (#567). Pre-fix the bouquet was gated on HTML, leaving
    the admin API headers-naked.

    Uses the 401 path (no bearer token) so we don't need a full login
    dance — the middleware fires regardless of status code, and the
    401 JSON body is precisely the response a misconfigured client
    would receive in production.
    """
    client, _ = setup
    r = client.get("/admin/api/users")
    # Don't assume 401 vs 403 — what matters is the response is JSON
    # and the middleware stamped the universal-safe headers on it.
    assert r.headers["content-type"].startswith("application/json")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"


def test_json_response_has_universal_safe_headers_but_no_csp(setup) -> None:
    """JSON responses now carry the universal-safe headers (#567) but
    still skip the HTML-only ``Content-Security-Policy``.

    Before #567 the entire bouquet (including ``nosniff`` /
    ``X-Frame-Options`` / ``Referrer-Policy``) was gated on
    ``Content-Type: text/html``, which left the admin JSON API without
    ``X-Content-Type-Options: nosniff``. A response with a stray
    ``Content-Type`` (or a sniff-friendly body) could be re-interpreted
    by the browser as HTML — exactly the case ``nosniff`` exists to
    block. The CSP stays HTML-only because it carries a per-request
    nonce that's meaningful only when the response body is rendered as
    a document.
    """
    client, _ = setup
    r = client.post(
        "/auth/signup",
        json={
            "email": "u@example.com",
            "name": "U",
            "password": "longenoughpassword",
        },
    )
    # The exact status code isn't load-bearing — what matters is the
    # response is JSON and carries the universal-safe set but no CSP.
    assert r.headers["content-type"].startswith("application/json")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "Content-Security-Policy" not in r.headers


# -------------------- logout JWT revocation --------------------


def test_logout_revokes_the_jwt_for_subsequent_requests(setup) -> None:
    """The fix for #200.2: after ``POST /auth/admin/logout``, an
    attacker who copied the session cookie can't reuse it. We simulate
    the capture by reading the cookie out of the test client's jar,
    logging out (which clears the jar), then re-planting the captured
    cookie on a *fresh* client and confirming the dashboard rejects it.
    """
    client, _ = setup
    r = admin_login(client, ADMIN_PASSWORD)
    assert r.status_code == 303
    captured_jwt = client.cookies.get("parbaked_admin_session")
    assert captured_jwt, "expected a session cookie after successful login"

    # Sanity: cookie works before logout.
    pre = client.get("/auth/admin", follow_redirects=False)
    assert pre.status_code == 200, "pre-logout dashboard access should succeed"

    # Logout — this should add the cookie's jti to the revocation set.
    logout = admin_post(client, "/auth/admin/logout")
    assert logout.status_code == 303

    # Replay the captured cookie on a fresh client. The cookie is still
    # cryptographically valid (signature OK, exp in future) but the
    # server-side revocation set should reject it.
    attacker_app = client.app
    attacker = TestClient(attacker_app)
    # Cookie scope mirrors the admin router's write site (#897 widened
    # to Path=/), otherwise the test client won't send the cookie on
    # the replay GET below.
    attacker.cookies.set("parbaked_admin_session", captured_jwt, path="/")
    replay = attacker.get("/auth/admin", follow_redirects=False)
    # GET endpoints redirect to login when the session is rejected
    # (matches the path an expired or forged cookie would take).
    assert replay.status_code == 303
    assert replay.headers["location"] == "/auth/admin/login"


def test_unrevoked_session_still_works(setup) -> None:
    """Sanity check the revocation set isn't a hammer that kills every
    session: a separate, never-logged-out cookie minted from the same
    secret continues to authenticate even after another session has
    been revoked.
    """
    client, _ = setup

    # Session A: logs in and immediately logs out → its jti is revoked.
    a = TestClient(client.app)
    r = admin_login(a, ADMIN_PASSWORD)
    assert r.status_code == 303
    admin_post(a, "/auth/admin/logout")

    # Session B: logs in fresh — different jti, never logged out.
    b = TestClient(client.app)
    r = admin_login(b, ADMIN_PASSWORD)
    assert r.status_code == 303

    # B's cookie must still authenticate against the dashboard.
    dash = b.get("/auth/admin", follow_redirects=False)
    assert dash.status_code == 200
    assert "parbaked admin" in dash.text
