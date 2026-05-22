"""Regression: ``POST /auth/login/`` (trailing slash) must NOT 405 (#568).

Initial fix attempt relied on Starlette's ``redirect_slashes=True``, which
covers POST under ``TestClient`` (it short-circuits the mount stack and
calls the ASGI app directly), but the tester demonstrated empirically that
real uvicorn behind ``parbaked dev`` still returned 405 for the
trailing-slash form. Diagnosis: ``redirect_slashes`` does not propagate
through ``APIRouter`` mount boundaries on the POST verb in the version
parbaked pins. ``TestClient`` and uvicorn diverge here.

The shipped fix is a route-level alias on ``/auth/login`` (and
``/auth/login/`` with ``include_in_schema=False``) so both shapes resolve
identically without depending on the redirect path. This test pins the
NOT-405 contract on the slash form.

Companion to the GET-side coverage in ``test_frontend.py`` —
``test_bare_auth_path_returns_404_json`` confirms ``/auth`` (no
trailing slash) doesn't get rewritten to the SPA index, this file
confirms ``/auth/login/`` (extra trailing slash) hits the login handler.

#613 carries the same alias to the sibling POST endpoints —
``/auth/signup``, ``/auth/forgot-password``, ``/auth/me/email`` — that
#568 left unaliased. Same NOT-405 contract for each.

#618 closes the framework-level gap: per-route aliasing covers
``/auth/login`` + its siblings but NOT admin HTML form posts, the
``/admin/api/*`` JSON surface, or consumer routes from
``tool_add_route``. ``parbaked.runtime._add_post_trailing_slash_aliases``
walks every registered POST route once at boot and registers the
trailing form for any that doesn't already have one — preserving
``dependencies`` (rate-limit / auth), ``response_model``, ``status_code``,
and ``responses`` so the alias behaves identically to the canonical
form. The framework-level fix supersedes #568 / #613 in coverage; the
explicit stacked decorators stay as belt-and-braces (the dedup-set
check in the pass detects them and skips double registration).
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app)


def test_post_login_trailing_slash_not_405(client: TestClient) -> None:
    """``POST /auth/login/`` must not 405. With the route-level alias
    landed under #568, the trailing-slash variant is a real route, so it
    reaches the login handler directly. Unknown credentials surface as
    401; any 405 here is the regression."""
    r = client.post(
        "/auth/login/",
        json={"email": "a@b.c", "password": "x" * 12},
        follow_redirects=False,
    )
    assert r.status_code != 405, (
        f"POST /auth/login/ should reach the handler (alias #568), "
        f"got {r.status_code} {r.text!r}"
    )
    assert r.status_code == 401, (
        f"expected 401 from the canonical login handler on bad creds, "
        f"got {r.status_code} {r.text!r}"
    )


def test_post_login_both_shapes_behave_identically(client: TestClient) -> None:
    """The trailing-slash alias must behave like the canonical route —
    same status, same body shape — on the same bad-credential input."""
    canonical = client.post(
        "/auth/login",
        json={"email": "a@b.c", "password": "x" * 12},
        follow_redirects=False,
    )
    aliased = client.post(
        "/auth/login/",
        json={"email": "a@b.c", "password": "x" * 12},
        follow_redirects=False,
    )
    assert canonical.status_code == aliased.status_code == 401
    # Body shape parity — both must surface the same structured 401.
    assert canonical.json() == aliased.json()


def test_post_login_trailing_slash_via_raw_asgi(tmp_path: Path) -> None:
    """Mimic uvicorn's wire path: drive the ASGI app with a synthetic
    scope that does NOT collapse trailing slashes (TestClient short-
    circuits the mount stack; uvicorn does not). Asserts no 405.

    This is the test that would have caught the original empirical
    discrepancy between TestClient (saw 307) and uvicorn (saw 405) on
    the pre-alias code.
    """
    import asyncio
    import json

    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    body_bytes = json.dumps({"email": "a@b.c", "password": "x" * 12}).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/auth/login/",
        "raw_path": b"/auth/login/",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body_bytes)).encode()),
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
        return {"type": "http.request", "body": body_bytes, "more_body": False}

    async def send(message: dict) -> None:
        sent_messages.append(message)

    asyncio.run(app(scope, receive, send))

    start = next(m for m in sent_messages if m["type"] == "http.response.start")
    assert start["status"] != 405, (
        f"raw-ASGI POST /auth/login/ should not 405 (alias #568), "
        f"got {start['status']}"
    )


# ---------------------------------------------------------------------------
# #613: same alias pattern on signup / forgot-password / me-email
# ---------------------------------------------------------------------------


def test_post_signup_trailing_slash_not_405(client: TestClient) -> None:
    """``POST /auth/signup/`` must reach the signup handler (#613). A
    well-formed body returns 201 — any 405 is the regression."""
    r = client.post(
        "/auth/signup/",
        json={
            "email": "signup-slash@example.com",
            "name": "Slash User",
            "password": "correcthorsebatterystaple",
        },
        follow_redirects=False,
    )
    assert r.status_code != 405, (
        f"POST /auth/signup/ should reach the handler (alias #613), "
        f"got {r.status_code} {r.text!r}"
    )
    assert r.status_code == 201, (
        f"expected 201 from the canonical signup handler, "
        f"got {r.status_code} {r.text!r}"
    )


def test_post_signup_both_shapes_behave_identically(client: TestClient) -> None:
    """The trailing-slash alias must behave like the canonical signup
    route — same 201 + duplicate-suppressed shape on the second hit
    (#179 anti-enumeration is preserved through the alias)."""
    canonical = client.post(
        "/auth/signup",
        json={
            "email": "parity-signup@example.com",
            "name": "Parity",
            "password": "correcthorsebatterystaple",
        },
        follow_redirects=False,
    )
    aliased = client.post(
        "/auth/signup/",
        json={
            "email": "parity-signup@example.com",
            "name": "Parity",
            "password": "correcthorsebatterystaple",
        },
        follow_redirects=False,
    )
    assert canonical.status_code == aliased.status_code == 201
    # Both shapes return the same anti-enumeration response keys.
    assert set(canonical.json().keys()) == set(aliased.json().keys())


def test_post_forgot_password_trailing_slash_not_405(client: TestClient) -> None:
    """``POST /auth/forgot-password/`` must reach the handler (#613).
    Unknown email still returns 202 (anti-enumeration); 405 is the
    regression."""
    r = client.post(
        "/auth/forgot-password/",
        json={"email": "unknown@example.com"},
        follow_redirects=False,
    )
    assert r.status_code != 405, (
        f"POST /auth/forgot-password/ should reach the handler (alias #613), "
        f"got {r.status_code} {r.text!r}"
    )
    assert r.status_code == 202, (
        f"expected 202 from forgot-password handler, "
        f"got {r.status_code} {r.text!r}"
    )


def test_post_forgot_password_both_shapes_behave_identically(client: TestClient) -> None:
    canonical = client.post(
        "/auth/forgot-password",
        json={"email": "unknown@example.com"},
        follow_redirects=False,
    )
    aliased = client.post(
        "/auth/forgot-password/",
        json={"email": "unknown@example.com"},
        follow_redirects=False,
    )
    assert canonical.status_code == aliased.status_code == 202
    assert canonical.json() == aliased.json()


def _extract_link(buffer: StringIO, segment: str) -> str:
    """Pull the magic link for ``segment`` out of the buffer (mirrors the
    helper in ``test_auth_flow.py``)."""
    body = buffer.getvalue()
    marker = f"{segment}/"
    idx = body.find(marker)
    assert idx >= 0, f"no {segment} link in email buffer:\n{body}"
    start = idx + len(marker)
    end = start
    while end < len(body) and not body[end].isspace():
        end += 1
    return f"/auth/{segment}/{body[start:end]}"


def test_post_me_email_trailing_slash_not_405(tmp_path: Path) -> None:
    """``POST /auth/me/email/`` (authed) must reach the handler (#613).

    Builds a fresh app with a captured ConsoleEmail buffer so the
    signup→verify→approve→login handshake can read the magic-link tokens
    out of the same buffer the transport wrote into. ``admin_email`` is
    set so the deployment runs in email mode (``email_enabled=True``) —
    otherwise signup skips the verify-email round-trip entirely (#74)."""
    buf = StringIO()
    app = FastAPI()
    Parbaked(
        app,
        config=ParbakedConfig(admin_email="admin@example.com"),
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    c = TestClient(app)
    c.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "correcthorsebatterystaple",
        },
    )
    c.get(_extract_link(buf, "verify"))
    c.get(_extract_link(buf, "approve"))
    login = c.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "correcthorsebatterystaple"},
    ).json()
    token = login["access_token"]

    r = c.post(
        "/auth/me/email/",
        json={"new_email": "new-address@example.com"},
        headers={"Authorization": f"Bearer {token}"},
        follow_redirects=False,
    )
    assert r.status_code != 405, (
        f"POST /auth/me/email/ should reach the handler (alias #613), "
        f"got {r.status_code} {r.text!r}"
    )
    assert r.status_code == 202, (
        f"expected 202 from me/email handler, got {r.status_code} {r.text!r}"
    )


def test_post_signup_trailing_slash_via_raw_asgi(tmp_path: Path) -> None:
    """Raw-ASGI scope test mirroring uvicorn's wire path on the
    trailing-slash signup form (#613, same discipline as the #568
    login test above). The pre-fix code would have returned 405 here."""
    import asyncio
    import json

    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    body_bytes = json.dumps(
        {
            "email": "raw-asgi-signup@example.com",
            "name": "Raw",
            "password": "correcthorsebatterystaple",
        }
    ).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/auth/signup/",
        "raw_path": b"/auth/signup/",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body_bytes)).encode()),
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
        return {"type": "http.request", "body": body_bytes, "more_body": False}

    async def send(message: dict) -> None:
        sent_messages.append(message)

    asyncio.run(app(scope, receive, send))

    start = next(m for m in sent_messages if m["type"] == "http.response.start")
    assert start["status"] != 405, (
        f"raw-ASGI POST /auth/signup/ should not 405 (alias #613), "
        f"got {start['status']}"
    )


# ---------------------------------------------------------------------------
# #618: framework-level trailing-slash aliases on the entire POST surface
# ---------------------------------------------------------------------------
#
# Per-route aliasing (#568 + #613) only covers the auth POSTs. The
# framework-level pass in ``parbaked.runtime._add_post_trailing_slash_aliases``
# extends NOT-405 to admin HTML form posts, the ``/admin/api/*`` JSON
# surface, and consumer routes from ``tool_add_route``. These tests
# exercise ``create_app`` (the surface that invokes the pass) rather
# than ``Parbaked(app, ...)`` direct.


import textwrap

from parbaked import runtime
from parbaked.auth.jwt import create_jwt
from parbaked.auth.models import User, UserStatus
from parbaked.auth.tokens import create_admin_session_token


@pytest.fixture(autouse=False)
def _runtime_reset():
    """Isolate ``runtime._active`` across tests that build apps via
    ``create_app`` (which sets module-level state)."""
    runtime._reset_for_tests()
    yield
    runtime._reset_for_tests()


def _build_create_app(
    tmp_path: Path,
    *,
    routes_subdir: str | None = None,
    extra_env: dict[str, str] | None = None,
    monkeypatch=None,
    admin_email: str | None = None,
):
    """Drive ``runtime.create_app`` against ``tmp_path`` as the project
    root. Returns ``(app, pb)`` where ``pb`` is the active Parbaked
    instance the test can mint tokens against.

    Mirrors the test_admin_api pattern: ``monkeypatch.chdir`` +
    ``setenv`` so the test teardown restores cwd and env vars."""
    (tmp_path / "parbaked.toml").write_text('app_name = "trailing-test"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    # Loose limits so a multi-call test doesn't trip the bucket; the
    # rate-limit-still-fires test rebuilds with a tight policy.
    monkeypatch.setenv("PARBAKED_RATELIMIT_ADMIN_LOGIN", "1000/minute")
    monkeypatch.setenv("PARBAKED_RATELIMIT_GLOBAL", "10000/minute")
    if admin_email:
        monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", admin_email)
    for k, v in (extra_env or {}).items():
        monkeypatch.setenv(k, v)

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


def _seed_pending_user(pb, email: str = "alice@example.com") -> User:
    from datetime import UTC, datetime

    from sqlmodel import Session
    with Session(pb.engine) as s:
        u = User(
            email=email,
            name="Alice",
            password_hash="hashed",
            status=UserStatus.pending,
            email_verified_at=datetime.now(UTC),
        )
        s.add(u)
        s.commit()
        s.refresh(u)
        return u


def test_618_admin_html_login_trailing_slash_not_405(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """``POST /auth/admin/login/`` (admin HTML form) must reach the
    handler under the framework-level pass — pre-#618 it 405'd because
    per-route aliasing only covered ``/auth/login``. With the pass in
    place the body posts through; a missing ``_csrf`` cookie surfaces
    as 403 (the handler's own ``_check_csrf``), NOT 405 (the route
    layer rejecting the trailing form)."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    # GET the admin login form to plant the CSRF cookie.
    client.get("/auth/admin/login")
    csrf = client.cookies.get("parbaked_admin_csrf")
    assert csrf, "no CSRF cookie planted — admin login GET broken"
    r = client.post(
        "/auth/admin/login/",
        data={"_csrf": csrf, "password": "wrong"},
        follow_redirects=False,
    )
    assert r.status_code != 405, (
        f"POST /auth/admin/login/ should reach the handler (#618), "
        f"got {r.status_code} {r.text!r}"
    )
    # Bad password surfaces as 401 from the handler — the canonical
    # form's contract. Any non-401/non-405 status would mean the alias
    # is bypassing the handler.
    assert r.status_code == 401, (
        f"expected 401 from admin login handler on bad password, "
        f"got {r.status_code} {r.text!r}"
    )


def test_618_admin_html_login_canonical_and_alias_parity(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """The framework-level alias must behave identically to the
    canonical admin-login route on the same bad-password input."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    client.get("/auth/admin/login")
    csrf = client.cookies.get("parbaked_admin_csrf")
    canonical = client.post(
        "/auth/admin/login",
        data={"_csrf": csrf, "password": "wrong"},
        follow_redirects=False,
    )
    # Refresh CSRF — server may rotate.
    client.get("/auth/admin/login")
    csrf = client.cookies.get("parbaked_admin_csrf")
    aliased = client.post(
        "/auth/admin/login/",
        data={"_csrf": csrf, "password": "wrong"},
        follow_redirects=False,
    )
    assert canonical.status_code == aliased.status_code == 401


def test_618_admin_api_approve_trailing_slash_not_405(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """``POST /admin/api/users/{email}/approve/`` (JSON admin API)
    must reach the handler with the framework-level alias — pre-#618
    the slash form 405'd. The canonical handler is auth-gated, so a
    missing Bearer header surfaces as 401, NOT 405."""
    app, pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    _seed_pending_user(pb)
    client = TestClient(app)
    token = create_admin_session_token(pb.config, ttl_hours=12)
    r = client.post(
        "/admin/api/users/alice@example.com/approve/",
        headers={"Authorization": f"Bearer {token}"},
        json={"email_user": False},
    )
    assert r.status_code != 405, (
        f"POST /admin/api/users/.../approve/ should reach the handler "
        f"(#618), got {r.status_code} {r.text!r}"
    )
    # With a valid admin Bearer + a real pending user, approve returns
    # 200. Pre-fix the slash form would have 405'd before the auth dep
    # even ran.
    assert r.status_code == 200, (
        f"expected 200 from approve handler on valid input, "
        f"got {r.status_code} {r.text!r}"
    )


def test_618_admin_api_approve_alias_preserves_auth_dependency(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """The trailing-slash alias must carry the canonical route's auth
    ``dependencies`` — stripping them would make the alias reachable
    without a Bearer, a silent auth bypass. Pin: no Authorization
    header → 401 on BOTH shapes."""
    app, pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    _seed_pending_user(pb)
    client = TestClient(app)
    canonical = client.post(
        "/admin/api/users/alice@example.com/approve",
        json={"email_user": False},
    )
    aliased = client.post(
        "/admin/api/users/alice@example.com/approve/",
        json={"email_user": False},
    )
    assert canonical.status_code == 401, canonical.text
    assert aliased.status_code == 401, aliased.text
    # Same body — if dependency injection diverged the bodies would
    # too.
    assert canonical.json() == aliased.json()


def test_618_consumer_post_route_trailing_slash_not_405(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """A consumer POST route mounted via ``routes/`` autodiscovery must
    accept the trailing-slash form post-#618. Mirrors the shape
    ``tool_add_route("/api/things", http_method="post")`` produces."""
    routes = tmp_path / "routes" / "api"
    routes.mkdir(parents=True)
    (routes / "things.py").write_text(
        textwrap.dedent(
            """
            from fastapi import APIRouter
            from pydantic import BaseModel

            router = APIRouter()

            class _Body(BaseModel):
                name: str

            @router.post("")
            def create_thing(body: _Body) -> dict:
                return {"created": body.name}
            """
        ).lstrip()
    )
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    # Sanity-check: the canonical form works.
    canonical = client.post("/api/things", json={"name": "widget"})
    assert canonical.status_code == 200, (
        f"canonical /api/things broken — {canonical.status_code} "
        f"{canonical.text!r}"
    )
    aliased = client.post("/api/things/", json={"name": "widget"})
    assert aliased.status_code != 405, (
        f"consumer POST /api/things/ must reach the handler (#618), "
        f"got {aliased.status_code} {aliased.text!r}"
    )
    assert aliased.status_code == 200
    assert aliased.json() == canonical.json()


def test_618_existing_per_route_alias_not_double_registered(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """The #568 / #613 stacked-decorator aliases stay in place as
    belt-and-braces. The framework-level pass must skip any POST
    whose ``path + "/"`` is already registered — otherwise FastAPI
    would have two routes resolving the same path and the boot might
    accept it but ``/openapi.json`` (after dedup) would lie.

    Pin: ``/auth/login/`` resolves exactly once. Two POST entries at
    that path is the double-registration smell."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    # Count POST entries at the trailing-slash login path.
    from fastapi.routing import APIRoute
    matches = [
        r for r in app.routes
        if isinstance(r, APIRoute)
        and r.path == "/auth/login/"
        and "POST" in (r.methods or set())
    ]
    assert len(matches) == 1, (
        f"expected exactly one POST /auth/login/ route, got {len(matches)} "
        f"— framework-level pass double-registered the #568 alias."
    )


def test_618_rate_limit_dependency_preserved_on_alias(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """The trailing-slash form of ``/auth/login`` must still trip the
    rate-limit bucket. Stripping ``dependencies`` from the alias would
    surface as ``POST /auth/login/`` ignoring the 429 cap a real
    consumer relies on (#568 specifically flagged this; rate-limit is
    a slowapi decorator on the endpoint callable, not a ``dependencies=``
    kwarg, so the test really pins the slowapi-via-shared-endpoint
    invariant — same callable, same bucket).

    Issue a tight policy and confirm the Nth request to the slash form
    returns 429."""
    app, _pb = _build_create_app(
        tmp_path,
        monkeypatch=monkeypatch,
        extra_env={"PARBAKED_RATELIMIT_LOGIN": "2/minute"},
    )
    client = TestClient(app)
    # Burn the bucket — 2 allowed, the 3rd must 429.
    for _ in range(2):
        r = client.post(
            "/auth/login/",
            json={"email": "x@y.z", "password": "x" * 12},
        )
        # 401 = handler ran (bad creds). 429 too-early = bucket was
        # already burnt from earlier in the suite — but with the
        # per-test app rebuild that can't happen.
        assert r.status_code in {401, 429}, r.text
    r = client.post(
        "/auth/login/",
        json={"email": "x@y.z", "password": "x" * 12},
    )
    assert r.status_code == 429, (
        f"trailing-slash /auth/login/ must still rate-limit at 2/minute "
        f"— rate-limit dep stripped on the alias? got {r.status_code} "
        f"{r.text!r}"
    )


def test_618_openapi_does_not_list_trailing_slash_duplicates(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """The framework-level alias is ``include_in_schema=False``, so
    ``/openapi.json`` must list ``/auth/login`` exactly once — no
    duplicate ``/auth/login/`` entry. Pre-fix per-route aliases were
    already hidden; pin the framework-level alias inherits the same
    posture."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    spec = client.get("/openapi.json").json()
    paths = list(spec.get("paths", {}).keys())
    # Any trailing-slash entry on a path that also has a canonical
    # form is the regression.
    for p in paths:
        if p.endswith("/") and p != "/":
            canonical = p.rstrip("/")
            assert canonical not in paths, (
                f"OpenAPI lists both {canonical!r} and {p!r} — "
                f"trailing-slash alias leaked into the schema."
            )


def test_618_consumer_post_trailing_slash_via_raw_asgi(
    tmp_path: Path, monkeypatch, _runtime_reset
) -> None:
    """Raw-ASGI scope test for a consumer POST route's trailing form
    — same wire-path discipline as the #568 login raw-ASGI test.
    TestClient short-circuits the mount stack, so a green TestClient
    isn't proof the uvicorn wire works."""
    import asyncio
    import json

    routes = tmp_path / "routes" / "api"
    routes.mkdir(parents=True)
    (routes / "ping.py").write_text(
        textwrap.dedent(
            """
            from fastapi import APIRouter

            router = APIRouter()

            @router.post("")
            def ping() -> dict:
                return {"pong": True}
            """
        ).lstrip()
    )
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)

    body_bytes = b"{}"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/ping/",
        "raw_path": b"/api/ping/",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body_bytes)).encode()),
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
        return {"type": "http.request", "body": body_bytes, "more_body": False}

    async def send(message: dict) -> None:
        sent_messages.append(message)

    asyncio.run(app(scope, receive, send))

    start = next(m for m in sent_messages if m["type"] == "http.response.start")
    assert start["status"] != 405, (
        f"raw-ASGI POST /api/ping/ should not 405 (framework-level "
        f"alias, #618), got {start['status']}"
    )
    assert start["status"] == 200, (
        f"raw-ASGI POST /api/ping/ should reach handler, "
        f"got {start['status']}"
    )


def test_618_helper_is_idempotent(tmp_path: Path, monkeypatch, _runtime_reset) -> None:
    """Re-running ``_add_post_trailing_slash_aliases`` on an already-
    aliased app must be a no-op (dedup check). Otherwise repeated
    boots in a test harness or a hot-reload path could double-register
    every POST."""
    app, _pb = _build_create_app(tmp_path, monkeypatch=monkeypatch)
    before = len(app.routes)
    runtime._add_post_trailing_slash_aliases(app)
    after = len(app.routes)
    assert before == after, (
        f"second pass added {after - before} routes — helper is not "
        f"idempotent."
    )
