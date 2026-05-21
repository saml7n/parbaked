"""v1.3 hardening-bundle regression tests (#167).

Three independent fixes packaged together:

1. bcrypt 72-byte truncation — signup + password-change reject anything
   that would silently lose entropy when bcrypt hashes it.
2. Request-body size limit — :class:`BodySizeLimitMiddleware` returns
   413 for declared Content-Length over 8KB.
3. Admin-login per-route rate limit — ``ratelimit_admin_login``
   (default 5/minute) caps brute-force attempts on the admin password.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine
from sqlmodel.pool import StaticPool

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth import build_auth_router
from parbaked.body_limit import MAX_BODY_BYTES, BodySizeLimitMiddleware
from parbaked.email import ConsoleEmail
from parbaked.ratelimit import install_rate_limiting
from tests._admin_helpers import _csrf

# ---------------------------------------------------------------------------
# Local fixtures: a full auth-router client with the body-size middleware
# attached, so bcrypt + body-limit + reset tests exercise the same wiring
# the production kernel uses.
# ---------------------------------------------------------------------------


@pytest.fixture
def auth_buffer() -> StringIO:
    return StringIO()


@pytest.fixture
def auth_client(auth_buffer: StringIO) -> TestClient:
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        ratelimit_signup="1000/minute",
        ratelimit_login="1000/minute",
        ratelimit_password_reset="1000/minute",
        ratelimit_admin_login="1000/minute",
        ratelimit_global="10000/minute",
    )
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)

    def get_session():
        with Session(engine) as s:
            yield s

    app = FastAPI()
    app.add_middleware(BodySizeLimitMiddleware)
    limiter = install_rate_limiting(app, config)
    app.include_router(
        build_auth_router(
            config, get_session, ConsoleEmail(buffer=auth_buffer), limiter=limiter
        )
    )
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. bcrypt 72-byte truncation
# ---------------------------------------------------------------------------


def test_signup_with_72_byte_password_succeeds(auth_client: TestClient) -> None:
    """72 bytes is the bcrypt boundary — the last byte parbaked will hash."""
    pw = "a" * 72
    r = auth_client.post(
        "/auth/signup",
        json={"email": "ok@example.com", "name": "Ok", "password": pw},
    )
    assert r.status_code == 201, r.text


def test_signup_with_73_byte_password_returns_422(auth_client: TestClient) -> None:
    """73 bytes would be silently truncated by bcrypt — reject it (#167)."""
    pw = "a" * 73
    r = auth_client.post(
        "/auth/signup",
        json={"email": "long@example.com", "name": "Long", "password": pw},
    )
    assert r.status_code == 422
    assert "too long" in r.text.lower()


def test_signup_with_multibyte_password_under_72_bytes_succeeds(
    auth_client: TestClient,
) -> None:
    """36 × 2-byte chars = 72 bytes — must pass."""
    pw = "é" * 36  # 'é' is 2 bytes in UTF-8 → 72 bytes total
    assert len(pw.encode("utf-8")) == 72
    r = auth_client.post(
        "/auth/signup",
        json={"email": "uni@example.com", "name": "Uni", "password": pw},
    )
    assert r.status_code == 201, r.text


def test_signup_with_multibyte_password_over_72_bytes_returns_422(
    auth_client: TestClient,
) -> None:
    """37 × 2-byte chars = 74 bytes > 72 — reject on byte count, not char count."""
    pw = "é" * 37
    assert len(pw.encode("utf-8")) == 74
    r = auth_client.post(
        "/auth/signup",
        json={"email": "uni2@example.com", "name": "Uni2", "password": pw},
    )
    assert r.status_code == 422


def test_password_reset_with_oversize_password_returns_422(
    auth_client: TestClient, auth_buffer: StringIO
) -> None:
    """The reset flow must enforce the same cap — a user resetting with a
    100-char passphrase would otherwise have their tail dropped."""
    auth_client.post(
        "/auth/signup",
        json={
            "email": "reset@example.com",
            "name": "R",
            "password": "shortpassword",
        },
    )
    auth_buffer.truncate(0)
    auth_buffer.seek(0)
    auth_client.post("/auth/forgot-password", json={"email": "reset@example.com"})
    body = auth_buffer.getvalue()
    idx = body.find("/auth/reset/")
    assert idx >= 0, f"no reset link in email buffer:\n{body}"
    start = idx + len("/auth/reset/")
    end = start
    while end < len(body) and not body[end].isspace():
        end += 1
    token = body[start:end]

    long_pw = "a" * 73
    r = auth_client.post(
        f"/auth/reset/{token}",
        data={"password": long_pw, "confirm": long_pw},
    )
    assert r.status_code == 422
    assert "too long" in r.text.lower()


# ---------------------------------------------------------------------------
# 2. Request-body size limit
# ---------------------------------------------------------------------------


def _app_with_body_limit() -> TestClient:
    app = FastAPI()
    app.add_middleware(BodySizeLimitMiddleware)

    @app.post("/echo")
    async def echo(body: dict) -> dict:
        return body

    @app.get("/ping")
    async def ping() -> dict:
        return {"ok": True}

    return TestClient(app)


def test_body_limit_passes_small_post() -> None:
    """A normal 100-byte payload is nowhere near the cap — pass."""
    client = _app_with_body_limit()
    r = client.post("/echo", json={"hello": "world"})
    assert r.status_code == 200


def test_body_limit_rejects_oversize_post() -> None:
    """A 16KB body exceeds the 8KB cap — return 413."""
    client = _app_with_body_limit()
    big = "x" * (16 * 1024)
    r = client.post("/echo", json={"blob": big})
    assert r.status_code == 413
    assert "too large" in r.text.lower()


def test_body_limit_lets_get_through() -> None:
    """GET requests have no body — the middleware must not touch them."""
    client = _app_with_body_limit()
    r = client.get("/ping")
    assert r.status_code == 200


def test_body_limit_lets_empty_post_without_content_length_through() -> None:
    """A POST that genuinely has no body must not 411 (#489).

    Pre-#489 the middleware issued 411 for any body-bearing method
    that omitted ``Content-Length`` — including ``curl -X POST`` with
    no ``-d``, which is the documented way to call empty-body admin
    routes (``/admin/api/users/<email>/approve``, ``.../reject``,
    ``.../reset-password``). curl in that mode emits NEITHER a body
    NOR a Content-Length, so the 411 fired on every documented admin
    invocation. The new contract treats missing Content-Length as
    zero bytes and lets the route handler run.
    """
    app = FastAPI()
    app.add_middleware(BodySizeLimitMiddleware)

    @app.post("/approve")
    async def approve() -> dict:
        # Mirrors admin's approve/reject signature: no body parameter,
        # so the route handler is happy with an empty request.
        return {"ok": True}

    client = TestClient(app)
    # Pass no body and explicitly suppress Content-Length so the test
    # exercises the missing-header path, matching ``curl -X POST`` with
    # no ``-d``. httpx adds ``Content-Length: 0`` automatically when
    # ``content=b""``, which would defeat the regression check.
    def _gen():
        # Empty generator → no chunks → no body, no Content-Length.
        if False:
            yield b""
    r = client.post("/approve", content=_gen())
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True}


def test_body_limit_lets_chunked_body_through_without_content_length() -> None:
    """A ``Transfer-Encoding: chunked`` POST with a real body also gets
    through after #489 — we deliberately traded the 411 belt-and-braces
    for the better empty-body UX.

    Consumer apps that legitimately accept chunked uploads must
    size-cap those routes themselves (or scope the middleware off
    them); parbaked's own routes never accept chunked input and so
    aren't a meaningful target on this path. The route handler-side
    body-size cap remains the load-bearing defence for genuinely
    streamed traffic. See ``BodySizeLimitMiddleware`` docstring.
    """
    client = _app_with_body_limit()
    # httpx's ``content=`` with a generator signals chunked transfer
    # (no Content-Length emitted by the client).
    def _gen():
        yield b'{"hello": "world"}'
    r = client.post(
        "/echo",
        content=_gen(),
        headers={"Content-Type": "application/json"},
    )
    # The route handler runs and echoes the body back. Pre-#489 this
    # would have returned 411 before the handler saw anything.
    assert r.status_code == 200, r.text
    assert r.json() == {"hello": "world"}


def test_body_limit_still_rejects_oversize_declared_length() -> None:
    """The 413 cap is the load-bearing defence post-#489: an explicit
    Content-Length that exceeds ``max_bytes`` still 413s, even though
    missing Content-Length is now treated as zero. This is the
    half-pair to the empty-body relax — agents drafting a real POST
    with too-large body still get the explicit rejection.
    """
    client = _app_with_body_limit()
    # 16KB body — httpx emits Content-Length: 16384 for a ``json=``
    # payload, which exceeds the default 8KB cap.
    big = "x" * (16 * 1024)
    r = client.post("/echo", json={"blob": big})
    assert r.status_code == 413
    assert "too large" in r.text.lower()


def test_signup_oversize_body_returns_413(tmp_path: Path) -> None:
    """End-to-end via the full Parbaked install — 16KB POST → 413 (#167)."""
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)

    big_name = "x" * (16 * 1024)
    r = client.post(
        "/auth/signup",
        json={"email": "big@example.com", "name": big_name, "password": "longenough"},
    )
    assert r.status_code == 413
    assert "too large" in r.text.lower()


def test_max_body_bytes_is_8kb() -> None:
    """Pin the cap so a future refactor can't silently widen it."""
    assert MAX_BODY_BYTES == 8 * 1024


def test_max_body_kb_config_widens_the_cap(tmp_path: Path) -> None:
    """``config.max_body_kb`` lets consumer routes accept larger payloads
    without ejecting (#261 item 4). A 16KB body fits under a 64KB cap.
    """
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        max_body_kb=64,
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'wide.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    @app.post("/consumer/notes")
    async def notes(body: dict) -> dict:
        return {"received": len(body.get("text", ""))}

    client = TestClient(app)

    # 16KB body is rejected at the default 8KB cap but accepted at 64KB.
    r = client.post("/consumer/notes", json={"text": "x" * (16 * 1024)})
    assert r.status_code == 200, r.text

    # 128KB still exceeds the 64KB cap — middleware still active.
    r2 = client.post("/consumer/notes", json={"text": "x" * (128 * 1024)})
    assert r2.status_code == 413


def test_max_body_kb_default_is_8(tmp_path: Path) -> None:
    """Default knob value matches the historical hard-coded cap so existing
    deployments behave identically without setting the field.
    """
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
    )
    assert config.max_body_kb == 8


# ---------------------------------------------------------------------------
# Chunked-transfer-encoding bypass (#533)
# ---------------------------------------------------------------------------
#
# Pre-#533 the middleware rejected POSTs whose declared ``Content-Length``
# exceeded the cap, but ``Transfer-Encoding: chunked`` requests carry no
# ``Content-Length`` — Starlette buffered the full chunked body into
# memory before any size check fired. A 2MB chunked POST to
# ``/auth/signup`` returned 422 (JSON parse error) *after* the body was
# buffered, never tripping the 8KB cap. Unauthenticated memory-
# exhaustion vector. The fix scopes a chunked-transfer rejection to
# parbaked-owned URL prefixes (``/auth/*``, ``/admin/*``) because
# parbaked's own routes never legitimately receive streaming bodies;
# consumer-owned routes outside those prefixes still accept chunked
# input so legitimate streaming uploads (consumer's ``routes/api/*.py``,
# webhook receivers, etc.) keep working.


def test_chunked_body_on_auth_signup_returns_411(tmp_path: Path) -> None:
    """``POST /auth/signup`` with ``Transfer-Encoding: chunked`` and a
    16KB body must be refused with 411 *before* the body is buffered
    (#533). Pre-fix, the same request returned 422 (JSON parse failure
    after the full body was read) — that's the DoS vector: an attacker
    flooding the endpoint with chunked multi-MB bodies pins memory
    while the JSON parser walks each one.
    """
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'chunked.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)

    # httpx's ``content=<generator>`` signals chunked transfer (no
    # Content-Length emitted by the client). 16KB body would otherwise
    # blow the 8KB cap, but the load-bearing assertion is that the
    # response is 411 — the rejection fires on the framing alone, BEFORE
    # the body has any chance to be read.
    def _chunks():
        yield b'{"email":"a@example.com","name":"a","password":"longenough'
        yield b'x' * (16 * 1024)
        yield b'"}'

    r = client.post(
        "/auth/signup",
        content=_chunks(),
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 411, r.text
    body = r.json()
    # Error message names the cap so the operator can correlate with
    # the configured ``max_body_kb``.
    assert "chunked" in body["detail"].lower()
    assert "8192" in body["detail"]


def test_chunked_body_on_admin_api_route_returns_411(tmp_path: Path) -> None:
    """The chunked-transfer refusal applies across the whole
    parbaked-owned ``/admin/*`` prefix, not just ``/auth/*`` (#533).
    Pin both prefixes so a future refactor that narrows the rejection
    surface gets caught."""
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'admin_chunked.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)

    def _chunks():
        yield b'{"email": "victim@example.com"}'

    # ``/admin/api/users/<email>/approve`` is one of the documented
    # parbaked-owned admin API routes; we don't care that it returns
    # 401 without auth — what we DO care is that the chunked-transfer
    # rejection fires first, at the middleware, before the route is
    # reached.
    r = client.post(
        "/admin/api/users/victim@example.com/approve",
        content=_chunks(),
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 411, r.text
    assert "chunked" in r.json()["detail"].lower()


def test_chunked_body_on_consumer_route_still_allowed(tmp_path: Path) -> None:
    """A chunked POST to a consumer-owned route (NOT under ``/auth/*``
    or ``/admin/*``) must still be accepted (#533). The fix is
    deliberately narrow: parbaked refuses streaming bodies on its OWN
    routes; consumer apps that have legitimately wired a streaming
    upload route shouldn't be forced into the parbaked-shaped rejection
    contract.
    """
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'consumer_chunked.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    @app.post("/some/consumer/route")
    async def consumer_route(body: dict) -> dict:
        return {"received": True}

    client = TestClient(app)

    def _chunks():
        yield b'{"hello":"world"}'

    r = client.post(
        "/some/consumer/route",
        content=_chunks(),
        headers={"Content-Type": "application/json"},
    )
    # The chunked-rejection middleware does NOT touch consumer routes —
    # the request reaches the handler and round-trips.
    assert r.status_code == 200, r.text
    assert r.json() == {"received": True}


def test_chunked_body_on_unit_middleware_with_auth_path_returns_411() -> None:
    """Unit test pinning the middleware-only behaviour with no full
    Parbaked install — keeps the regression net cheap to run and
    isolates the chunked-rejection logic from auth-router / admin-router
    wiring. Mirrors the existing
    ``test_body_limit_lets_chunked_body_through_without_content_length``
    pattern but on a parbaked-owned path."""
    app = FastAPI()
    app.add_middleware(BodySizeLimitMiddleware)

    @app.post("/auth/signup")
    async def signup(body: dict) -> dict:
        # The route handler would have to be matched for control to
        # reach here. The middleware short-circuits the request first;
        # if this handler runs, the fix has regressed.
        return body

    client = TestClient(app)

    def _gen():
        yield b'{"hello": "world"}'

    r = client.post(
        "/auth/signup",
        content=_gen(),
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 411, r.text
    assert "chunked" in r.json()["detail"].lower()


# ---------------------------------------------------------------------------
# 3. Admin-login per-route rate limit
# ---------------------------------------------------------------------------


@pytest.fixture
def admin_brute_client(tmp_path: Path) -> TestClient:
    """Parbaked app with a tight admin-login rate limit for brute-force test."""
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        # No-email mode (admin_email unset) so the login form is the
        # password form, which is what we're rate-limiting.
        ratelimit_admin_login="5/minute",
        ratelimit_global="1000/minute",
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app)


def test_admin_login_brute_force_trips_at_6th_attempt(
    admin_brute_client: TestClient,
) -> None:
    """5/minute means the 6th rapid wrong-password attempt must 429 (#167)."""
    client = admin_brute_client

    # First 5 attempts: 401 (wrong password, rate-limit untouched). The
    # error response re-mints the CSRF cookie, so we re-read it for each
    # attempt rather than caching the first value.
    for _ in range(5):
        client.get("/auth/admin/login")
        csrf = _csrf(client)
        r = client.post(
            "/auth/admin/login",
            data={"password": "wrong", "_csrf": csrf},
            follow_redirects=False,
        )
        assert r.status_code == 401, r.status_code

    # 6th attempt within the minute: 429.
    client.get("/auth/admin/login")
    csrf = _csrf(client)
    r = client.post(
        "/auth/admin/login",
        data={"password": "wrong", "_csrf": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 429, r.status_code


def test_admin_signin_magic_link_not_in_admin_login_bucket(tmp_path: Path) -> None:
    """The magic-link verify endpoint (``GET /auth/admin/signin/{token}``)
    must NOT share the brute-force bucket — it's protected by the signed
    token, and rate-limiting it would let an attacker DoS a legitimate
    admin out of the admin panel by burning their bucket with garbage
    tokens.
    """
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        ratelimit_admin_login="2/minute",
        ratelimit_global="1000/minute",
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)

    # 10 bogus signin attempts — all 400 (bad token), none 429.
    for _ in range(10):
        r = client.get("/auth/admin/signin/not-a-real-token")
        assert r.status_code == 400, r.status_code


def test_config_has_ratelimit_admin_login_field() -> None:
    """Schema canary — ``ParbakedConfig.ratelimit_admin_login`` must exist
    with a sensible default that mirrors ``ratelimit_login``.
    """
    config = ParbakedConfig()
    assert hasattr(config, "ratelimit_admin_login")
    # Default is a slowapi rule string like "5/minute".
    assert "/minute" in config.ratelimit_admin_login
