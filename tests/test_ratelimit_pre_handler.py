"""Pre-handler rate-limit-bypass regression suite (#922).

Pre-fix, slowapi's ``@_limit(...)`` decorator wrapped the FastAPI route
*handler*. Anything that rejected before the handler ran — pydantic
422, :class:`parbaked.content_type_guard.ContentTypeGuardMiddleware`
415, :class:`parbaked.body_limit.BodySizeLimitMiddleware` 413, a 401
raised inside ``Depends(current_user)`` — never reached the wrapper,
the per-IP counter never incremented, and ``x-ratelimit-*`` headers
never emitted. An attacker who sprayed 200 malformed POSTs at
``/auth/signup`` got 200 × 422 with zero 429s, and ``ratelimit_global``
materially misled — the documented 100/minute cap was bypassable by
two orders of magnitude.

The structural fix lifts the counter call site out of the handler
wrapper into ASGI middleware (:class:`parbaked.ratelimit._PreHandlerRateLimitMiddleware`).
This module pins the post-fix invariant for every documented bypass
shape from the issue.

Invariant
---------
A request that reaches a parbaked-owned rate-limited route MUST
increment the per-IP bucket (per-route and global) BEFORE FastAPI's
body parser, the content-type guard, the body-size limit, or the
auth-dependency 401 path can short-circuit it. Every response (2xx
success, 4xx pre-handler reject, 429 over-limit) MUST carry the
``x-ratelimit-*`` headers.
"""

from __future__ import annotations

from io import StringIO

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine
from sqlmodel.pool import StaticPool

from parbaked import ParbakedConfig
from parbaked.auth import build_auth_router
from parbaked.email import ConsoleEmail
from parbaked.ratelimit import install_rate_limiting


def _tight_client(
    *,
    ratelimit_signup: str = "5/minute",
    ratelimit_login: str = "10/minute",
    ratelimit_password_reset: str = "5/minute",
    ratelimit_global: str = "1000/minute",
) -> TestClient:
    """Boot a minimal parbaked auth app with the limiter wired the
    same way the kernel does. Knobs tuned so the per-route limits trip
    before the global, except where we deliberately exercise the
    global in :func:`test_global_ratelimit_trips_on_pre_handler_422s`.
    """
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        ratelimit_signup=ratelimit_signup,
        ratelimit_login=ratelimit_login,
        ratelimit_password_reset=ratelimit_password_reset,
        ratelimit_global=ratelimit_global,
        trust_proxy_headers=False,
    )
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)

    def get_session():
        with Session(engine) as s:
            yield s

    app = FastAPI()
    limiter = install_rate_limiting(app, config)
    app.include_router(
        build_auth_router(config, get_session, ConsoleEmail(buffer=StringIO()), limiter=limiter)
    )
    return TestClient(app)


# --- 422 pre-handler rejection (pydantic body validation) ----------------


def test_signup_422_malformed_body_counts_against_per_ip_bucket() -> None:
    """#922 headline repro. ``POST /auth/signup`` with garbage JSON
    (pydantic raises 422 *before* the handler runs) MUST count against
    the per-IP signup bucket. Pre-fix: 200 × 422 → 0 × 429. Post-fix:
    the 6th malformed POST tips into 429.

    Dial ``ratelimit_signup=5/minute`` so the bucket exhausts inside
    the test loop; the 6th request from the same IP must be 429."""
    client = _tight_client(ratelimit_signup="5/minute")
    bad = {"only_garbage": True}  # missing email / name / password → 422
    statuses = [client.post("/auth/signup", json=bad).status_code for _ in range(6)]
    # First 5 must be 422 — the handler never runs because pydantic
    # rejects the body, but the middleware still counts.
    assert statuses[:5] == [422] * 5, statuses
    # 6th must be 429 — the bucket is exhausted by 422 sprays.
    assert statuses[5] == 429, statuses


def test_login_422_malformed_body_counts_against_per_ip_bucket() -> None:
    """#922 sibling. ``POST /auth/login`` with garbage JSON must count
    against ``ratelimit_login``."""
    client = _tight_client(ratelimit_login="3/minute")
    bad = {"only_garbage": True}
    statuses = [client.post("/auth/login", json=bad).status_code for _ in range(4)]
    assert statuses[:3] == [422] * 3, statuses
    assert statuses[3] == 429, statuses


def test_forgot_password_422_malformed_body_counts_against_per_ip_bucket() -> None:
    """#922 sibling. ``POST /auth/forgot-password`` with garbage JSON
    must count against ``ratelimit_password_reset``."""
    client = _tight_client(ratelimit_password_reset="3/minute")
    bad = {"only_garbage": True}
    statuses = [
        client.post("/auth/forgot-password", json=bad).status_code for _ in range(4)
    ]
    assert statuses[:3] == [422] * 3, statuses
    assert statuses[3] == 429, statuses


# --- 415 pre-handler rejection (ContentTypeGuardMiddleware) -------------


def _full_kernel_client(
    tmp_path,
    *,
    ratelimit_signup: str = "5/minute",
    ratelimit_login: str = "10/minute",
    ratelimit_password_reset: str = "5/minute",
    ratelimit_global: str = "1000/minute",
) -> TestClient:
    """Boot the full :class:`Parbaked` kernel — exercises
    :class:`BodySizeLimitMiddleware` + :class:`ContentTypeGuardMiddleware`
    + the auth router + the new pre-handler rate-limit middleware in
    their canonical install order. Used by the 415 / 413 tests where
    the minimal :func:`_tight_client` harness lacks the guard
    middlewares."""
    from parbaked.app import Parbaked

    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        ratelimit_signup=ratelimit_signup,
        ratelimit_login=ratelimit_login,
        ratelimit_password_reset=ratelimit_password_reset,
        ratelimit_global=ratelimit_global,
        trust_proxy_headers=False,
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x" * 16,
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app)


def test_signup_415_wrong_content_type_counts_against_per_ip_bucket(
    tmp_path,
) -> None:
    """#922 sibling. A POST to ``/auth/signup`` with a non-JSON
    Content-Type is rejected by :class:`ContentTypeGuardMiddleware`
    with HTTP 415 BEFORE the handler runs — pre-fix the rate-limit
    counter never saw it. Post-fix it counts.

    Uses :func:`_full_kernel_client` rather than the minimal harness
    because :class:`ContentTypeGuardMiddleware` is wired by
    :class:`Parbaked.install`, not by :func:`install_rate_limiting`
    directly."""
    client = _full_kernel_client(tmp_path, ratelimit_signup="5/minute")
    # text/plain → 415 from ContentTypeGuardMiddleware
    statuses = [
        client.post(
            "/auth/signup",
            content=b"plain text body, definitely not json",
            headers={"Content-Type": "text/plain"},
        ).status_code
        for _ in range(6)
    ]
    assert statuses[:5] == [415] * 5, statuses
    assert statuses[5] == 429, statuses


# --- 413 pre-handler rejection (BodySizeLimitMiddleware) ----------------


def test_signup_413_oversized_body_counts_against_per_ip_bucket(
    tmp_path,
) -> None:
    """#922 sibling. A POST to ``/auth/signup`` whose declared
    ``Content-Length`` exceeds the 8KB body-size cap is rejected with
    HTTP 413 by :class:`BodySizeLimitMiddleware` BEFORE the handler
    runs. Pre-fix this path bypassed the rate-limit counter; post-fix
    the middleware counts every 413 against the per-IP bucket.

    Uses :func:`_full_kernel_client` because
    :class:`BodySizeLimitMiddleware` is wired by
    :class:`Parbaked.install`, not by :func:`install_rate_limiting`
    directly."""
    client = _full_kernel_client(tmp_path, ratelimit_signup="5/minute")
    # 100KB body — well over the default 8KB cap → 413
    bloat = "a" * 100_000
    bad = {"only_garbage": bloat}
    statuses = [client.post("/auth/signup", json=bad).status_code for _ in range(6)]
    assert statuses[:5] == [413] * 5, statuses
    assert statuses[5] == 429, statuses


# --- 401 pre-handler rejection (Depends(current_user)) ------------------


def test_me_email_401_no_cookie_counts_against_per_ip_bucket() -> None:
    """#922 sibling. ``POST /auth/me/email`` requires a session
    cookie via ``Depends(current_user)`` — without it the dependency
    raises 401 BEFORE the slowapi-wrapped handler body runs. Pre-fix
    this path emitted no ``x-ratelimit-*`` headers and didn't count
    against the bucket. Post-fix the middleware counts each 401, and
    the headers are present on the response."""
    client = _tight_client(ratelimit_password_reset="5/minute")
    # No Authorization header / no session cookie → 401 from
    # ``Depends(current_user)``.
    body = {"new_email": "new@example.com"}
    statuses = [client.post("/auth/me/email", json=body).status_code for _ in range(6)]
    assert statuses[:5] == [401] * 5, statuses
    assert statuses[5] == 429, statuses


# --- global ratelimit on the affected per-route endpoints ----------------


def test_issue_repro_200_malformed_signup_posts_now_trip_429() -> None:
    """#922 issue-text verbatim repro. The TESTER's headline scenario:
    ``for i in range(200): client.post("/auth/signup", json={"only_garbage": True})``.

    Pre-fix outcome (per the issue): ``200 × 422, 0 × 429`` — counter
    never increments. Post-fix the per-route ``ratelimit_signup``
    (default 5/minute) fires at the 6th request, so within the first
    200 hits the 6th onwards must be 429. The per-route 5/minute is
    tighter than the documented ``ratelimit_global=100/minute``, so
    the per-route bucket gates first — but the headline is the same
    invariant: malformed POSTs cannot bypass the documented limit."""
    client = _tight_client(ratelimit_signup="5/minute", ratelimit_global="100/minute")
    bad = {"only_garbage": True}
    statuses = [client.post("/auth/signup", json=bad).status_code for _ in range(200)]
    # First 5 must be 422; from the 6th onwards must all be 429
    # (the per-route signup bucket is exhausted).
    assert statuses[:5] == [422] * 5, statuses[:10]
    assert all(s == 429 for s in statuses[5:]), (
        f"expected 195 × 429 after the bucket exhausted, got "
        f"{sum(1 for s in statuses[5:] if s == 429)} × 429 "
        f"out of {len(statuses) - 5}"
    )


def test_global_default_limit_does_not_apply_to_undecorated_route() -> None:
    """Scope-pin (#922 design boundary). slowapi's ``default_limits``
    only fires when slowapi is wired as request-middleware (i.e. via
    ``Limiter.init_app(...)``), which parbaked deliberately does NOT
    do — it would emit ``x-ratelimit-*`` headers on every unrelated
    response (the ``/health``, ``/docs``, every consumer route the
    framework knows nothing about). Pre-#922 the result was: the
    documented ``ratelimit_global`` knob was effectively dead on
    un-decorated routes, and ``test_unrate_limited_endpoint_omits_policy_header``
    pinned that invariant.

    #922 preserves the no-global-on-undecorated-routes behaviour —
    the structural fix scopes the new pre-handler middleware to
    routes that have a per-route ``@_limit(...)`` decorator. ``GET
    /auth/me`` has no per-route limit and falls outside the
    middleware's scope, so it is NOT capped by ``ratelimit_global``.
    Pin it explicitly so a future overreach into "count everything"
    breaks here rather than silently regressing
    ``test_unrate_limited_endpoint_omits_policy_header``.

    Operators who want a true global on every route (parbaked +
    consumer) should subclass and wire slowapi via ``init_app`` —
    that's a separate roadmap discussion and explicitly out of scope
    for #922's structural fix."""
    client = _tight_client(ratelimit_global="3/minute")
    # GET /auth/me → 401 (no Authorization) — no per-route limit.
    # All 10 requests must return 401, none must 429. The global
    # default is documented as fail-open on un-decorated routes.
    statuses = [client.get("/auth/me").status_code for _ in range(10)]
    assert all(s == 401 for s in statuses), statuses


# --- x-ratelimit-* headers present on pre-handler rejections -----------


def test_xrl_headers_present_on_422_response() -> None:
    """#922 invariant: ``x-ratelimit-limit``, ``-remaining``, and
    ``-reset`` MUST appear on the 422 response. Pre-fix none of the
    three were emitted on pre-handler rejections."""
    client = _tight_client(ratelimit_signup="5/minute")
    r = client.post("/auth/signup", json={"only_garbage": True})
    assert r.status_code == 422
    assert r.headers.get("x-ratelimit-limit") == "5", dict(r.headers)
    # Remaining starts at limit-1 after the first request lands.
    assert "x-ratelimit-remaining" in r.headers, dict(r.headers)
    assert "x-ratelimit-reset" in r.headers, dict(r.headers)


def test_xrl_headers_present_on_415_response(tmp_path) -> None:
    """#922 invariant: headers MUST appear on the 415 response too.

    Uses the full kernel harness because the 415 reject originates in
    :class:`ContentTypeGuardMiddleware`, which only gets wired by
    :class:`Parbaked.install`."""
    client = _full_kernel_client(tmp_path, ratelimit_signup="5/minute")
    r = client.post(
        "/auth/signup",
        content=b"not json",
        headers={"Content-Type": "text/plain"},
    )
    assert r.status_code == 415
    assert r.headers.get("x-ratelimit-limit") == "5", dict(r.headers)
    assert "x-ratelimit-remaining" in r.headers, dict(r.headers)


def test_xrl_headers_present_on_401_response() -> None:
    """#922 invariant: headers MUST appear on the 401 response."""
    client = _tight_client(ratelimit_password_reset="5/minute")
    r = client.post("/auth/me/email", json={"new_email": "x@example.com"})
    assert r.status_code == 401
    assert r.headers.get("x-ratelimit-limit") == "5", dict(r.headers)


# --- existing valid-body path still counts (no regression) --------------


def test_valid_signup_still_counted_after_fix() -> None:
    """Regression guard: lifting the counter to middleware mustn't
    double-count valid 201 requests. With ``ratelimit_signup=2/minute``
    the 3rd legitimate signup must 429 — same as pre-fix. Pins that
    the slowapi handler-wrapper's ``_rate_limiting_complete`` short-
    circuit fires correctly and the bucket sees exactly N requests,
    not 2N."""
    client = _tight_client(ratelimit_signup="2/minute")

    def payload(letter: str) -> dict[str, str]:
        return {
            "email": f"{letter}@example.com",
            "name": letter.upper(),
            "password": "longenoughpassword",
        }

    assert client.post("/auth/signup", json=payload("a")).status_code == 201
    assert client.post("/auth/signup", json=payload("b")).status_code == 201
    assert client.post("/auth/signup", json=payload("c")).status_code == 429


# --- 429 budget mixed across pre-handler and post-handler shapes -------


def test_mixed_2xx_and_422_share_the_same_bucket() -> None:
    """A successful 201 and a malformed-body 422 MUST count against the
    same per-IP signup bucket. Pre-fix the 422 sprays didn't count, so
    a clever attacker could keep an alternating pattern below the rate
    limit indefinitely. Post-fix each request — pre-handler-rejected
    or not — counts equally."""
    client = _tight_client(ratelimit_signup="3/minute")
    payload = {
        "email": "a@example.com",
        "name": "A",
        "password": "longenoughpassword",
    }
    bad = {"only_garbage": True}
    # 2 × 422 then 1 × 201 then 1 × 422 → total 4 requests, budget is 3.
    assert client.post("/auth/signup", json=bad).status_code == 422
    assert client.post("/auth/signup", json=bad).status_code == 422
    assert client.post("/auth/signup", json=payload).status_code == 201
    assert client.post("/auth/signup", json=bad).status_code == 429
