"""Verify rate limits actually trip — separate fixture so we can dial limits down."""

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
    trust_proxy_headers: bool = False,
    ratelimit_signup: str = "2/minute",
    ratelimit_login: str = "2/minute",
    ratelimit_password_reset: str | None = None,
    ratelimit_reset_token: str | None = None,
) -> TestClient:
    extra: dict = {}
    if ratelimit_password_reset is not None:
        extra["ratelimit_password_reset"] = ratelimit_password_reset
    if ratelimit_reset_token is not None:
        extra["ratelimit_reset_token"] = ratelimit_reset_token
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        ratelimit_signup=ratelimit_signup,
        ratelimit_login=ratelimit_login,
        ratelimit_global="100/minute",
        trust_proxy_headers=trust_proxy_headers,
        **extra,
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

    # Unrate-limited route — used to prove the policy header isn't sprayed
    # onto endpoints that aren't slowapi-decorated (#360).
    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    return TestClient(app)


def test_signup_rate_limit_trips() -> None:
    client = _tight_client()
    payload_a = {"email": "a@example.com", "name": "A", "password": "longenoughpassword"}
    payload_b = {"email": "b@example.com", "name": "B", "password": "longenoughpassword"}
    payload_c = {"email": "c@example.com", "name": "C", "password": "longenoughpassword"}

    assert client.post("/auth/signup", json=payload_a).status_code == 201
    assert client.post("/auth/signup", json=payload_b).status_code == 201
    third = client.post("/auth/signup", json=payload_c)
    assert third.status_code == 429


def _signup_payload(letter: str) -> dict:
    return {
        "email": f"{letter}@example.com",
        "name": letter.upper(),
        "password": "longenoughpassword",
    }


def test_xff_separates_buckets_when_proxy_trust_enabled() -> None:
    """#131: behind a trusted proxy each X-Forwarded-For IP gets its own
    bucket. Without this, every request shares the proxy's IP and
    ``ratelimit_signup`` becomes a global cap."""
    client = _tight_client(trust_proxy_headers=True)

    # Each XFF gets its own 2/minute bucket. Interleave to prove the
    # buckets really are independent, not just "the second IP started
    # later so it has more headroom".
    r1 = client.post(
        "/auth/signup", json=_signup_payload("a"),
        headers={"X-Forwarded-For": "203.0.113.1"},
    )
    r2 = client.post(
        "/auth/signup", json=_signup_payload("b"),
        headers={"X-Forwarded-For": "203.0.113.2"},
    )
    r3 = client.post(
        "/auth/signup", json=_signup_payload("c"),
        headers={"X-Forwarded-For": "203.0.113.1"},
    )
    r4 = client.post(
        "/auth/signup", json=_signup_payload("d"),
        headers={"X-Forwarded-For": "203.0.113.2"},
    )
    # Each IP has used 2 of its 2/minute allowance.
    assert (r1.status_code, r2.status_code, r3.status_code, r4.status_code) == (
        201, 201, 201, 201,
    )

    # 3rd request from IP1 trips the limit; IP2 still has nothing left either,
    # but the point is that they're independent — exhaust one, the other is
    # also exhausted on its own clock.
    r5 = client.post(
        "/auth/signup", json=_signup_payload("e"),
        headers={"X-Forwarded-For": "203.0.113.1"},
    )
    assert r5.status_code == 429


def test_xff_ignored_when_proxy_trust_disabled() -> None:
    """#134 / #131 interaction: when ``trust_proxy_headers=False`` (the
    safe default), XFF is ignored — every request shares one bucket per
    ``request.client.host`` (here "testclient" for both)."""
    client = _tight_client(trust_proxy_headers=False)

    r1 = client.post(
        "/auth/signup", json=_signup_payload("a"),
        headers={"X-Forwarded-For": "203.0.113.1"},
    )
    r2 = client.post(
        "/auth/signup", json=_signup_payload("b"),
        headers={"X-Forwarded-For": "203.0.113.2"},
    )
    r3 = client.post(
        "/auth/signup", json=_signup_payload("c"),
        headers={"X-Forwarded-For": "203.0.113.3"},
    )
    # First two should succeed (the shared bucket has 2/minute headroom);
    # the third must be blocked — XFF spoofing can't buy more requests.
    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r3.status_code == 429


# --- #722: rotating XFF must not buy fresh buckets in default-config dev ---


def test_xff_rotation_cannot_bypass_bucket_when_proxy_trust_disabled() -> None:
    """#722: a real-world bypass against ``parbaked dev`` rotates the
    ``X-Forwarded-For`` value on each request to mint a fresh rate-limit
    bucket. Under the safe default ``trust_proxy_headers=False`` (and the
    matching ``uvicorn --no-proxy-headers`` flag set by ``parbaked dev``),
    rotation MUST be ineffective — all spoofed values share the one
    socket-peer bucket. This test exercises the same shape as the issue's
    reproducer (10 attempts at /auth/login with rotating XFF) and asserts
    the limit trips on schedule. Without the #722 fix the route was
    effectively unlimited."""
    client = _tight_client(
        trust_proxy_headers=False, ratelimit_login="3/minute"
    )
    creds = {"email": "nobody@example.com", "password": "longenoughpassword"}
    statuses: list[int] = []
    for i in range(10):
        r = client.post(
            "/auth/login",
            json=creds,
            headers={"X-Forwarded-For": f"10.0.0.{i + 1}"},
        )
        statuses.append(r.status_code)
    # First 3 should pass slowapi (status 401 for bad creds, NOT 429).
    # 4th onwards must be 429 — the spoofed XFF doesn't get a fresh
    # bucket.
    assert all(s != 429 for s in statuses[:3]), statuses
    assert all(s == 429 for s in statuses[3:]), statuses


def test_xff_rotation_buys_new_buckets_when_proxy_trust_enabled() -> None:
    """#722 control: with ``trust_proxy_headers=True`` (operator opted in,
    behind a proxy that strips inbound XFF), each unique XFF value MUST
    still get its own bucket — that's the legitimate fly.io / Cloudflare
    behaviour from #131 and the reason ``trust_proxy_headers`` exists at
    all. Pin it so a future safe-default tightening doesn't accidentally
    break the trusted-proxy path."""
    client = _tight_client(
        trust_proxy_headers=True, ratelimit_login="2/minute"
    )
    creds = {"email": "nobody@example.com", "password": "longenoughpassword"}
    # Burn IP1's 2/minute budget — 3rd request from IP1 must 429.
    for _ in range(2):
        assert client.post(
            "/auth/login", json=creds,
            headers={"X-Forwarded-For": "203.0.113.1"},
        ).status_code != 429
    r3_ip1 = client.post(
        "/auth/login", json=creds,
        headers={"X-Forwarded-For": "203.0.113.1"},
    )
    assert r3_ip1.status_code == 429
    # IP2's first request MUST succeed — independent bucket.
    r1_ip2 = client.post(
        "/auth/login", json=creds,
        headers={"X-Forwarded-For": "203.0.113.2"},
    )
    assert r1_ip2.status_code != 429


# --- #360: x-ratelimit-policy companion header --------------------------


def test_signup_returns_ratelimit_policy_header() -> None:
    """#360: the slowapi-attached ``x-ratelimit-limit`` reports count
    without the window, so ``20/hour`` and ``10/minute`` look almost
    identical. Every rate-limited endpoint should also return
    ``x-ratelimit-policy: <count>/<window>`` so the count is
    interpretable."""
    client = _tight_client(ratelimit_signup="2/minute")
    response = client.post("/auth/signup", json=_signup_payload("a"))
    assert response.status_code == 201
    # slowapi's existing count-only header is still present...
    assert response.headers["x-ratelimit-limit"] == "2"
    # ...alongside our new policy header carrying the window.
    assert response.headers["x-ratelimit-policy"] == "2/minute"


def test_login_returns_ratelimit_policy_header() -> None:
    """Login endpoint reports its own (potentially different) policy."""
    client = _tight_client(ratelimit_login="3/minute")
    # An unknown-email 401 still flows through the slowapi decorator, so the
    # policy header should be attached regardless of auth outcome.
    response = client.post(
        "/auth/login",
        json={"email": "nobody@example.com", "password": "longenoughpassword"},
    )
    assert response.headers["x-ratelimit-policy"] == "3/minute"


def test_unrate_limited_endpoint_omits_policy_header() -> None:
    """Routes without a slowapi ``@limit`` shouldn't be polluted with the
    header — that would be misleading (there's no policy to report)."""
    client = _tight_client()
    response = client.get("/health")
    assert response.status_code == 200
    assert "x-ratelimit-policy" not in response.headers


def test_ratelimit_policy_reflects_config_override() -> None:
    """Override the signup policy string — the header should follow."""
    client = _tight_client(ratelimit_signup="1/second")
    response = client.post("/auth/signup", json=_signup_payload("a"))
    assert response.status_code == 201
    assert response.headers["x-ratelimit-policy"] == "1/second"


def test_ratelimit_policy_header_on_429() -> None:
    """A 429 response should also carry the policy header — the count
    alone (``x-ratelimit-limit: 2``) is exactly what's confusing without
    the window context."""
    client = _tight_client(ratelimit_signup="2/minute")
    assert client.post("/auth/signup", json=_signup_payload("a")).status_code == 201
    assert client.post("/auth/signup", json=_signup_payload("b")).status_code == 201
    third = client.post("/auth/signup", json=_signup_payload("c"))
    assert third.status_code == 429
    assert third.headers["x-ratelimit-policy"] == "2/minute"


# --- #565: forgot-password default standardised on 5/minute -------------


def test_forgot_password_default_is_five_per_minute() -> None:
    """#565: ``ratelimit_password_reset`` default was 3/minute in code while
    the docs / regression brief promised 5/minute. The standard is now
    5/minute (more forgiving for legit users on slow typing; the prior
    3/minute was unintended drift). The 6th request in 60s from the same
    IP returns 429."""
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
    )
    # Sanity: the default value carried in the model itself is "5/minute",
    # not "3/minute". If this changes we want the test to be the one that
    # breaks rather than letting silent drift back in.
    assert config.ratelimit_password_reset == "5/minute"

    client = _tight_client(ratelimit_password_reset="5/minute")
    # 5 requests should succeed; the 6th should 429.
    for i in range(5):
        r = client.post("/auth/forgot-password", json={"email": f"u{i}@example.com"})
        assert r.status_code == 202, (i, r.status_code, r.text)
    sixth = client.post("/auth/forgot-password", json={"email": "u5@example.com"})
    assert sixth.status_code == 429
    assert sixth.headers["x-ratelimit-policy"] == "5/minute"


# --- #566: /auth/reset/{token} now has its own rate-limit decorator -----


def test_reset_token_route_has_rate_limit_decorator() -> None:
    """#566: pre-fix ``POST /auth/reset/{token}`` had no ``@_limit``
    decorator at all — the route fell under the wide global 100/minute,
    leaving a same-IP attacker free to spray brute-force token guesses.
    Post-fix the route is capped at ``ratelimit_reset_token`` (default
    10/minute). With the limit dialled down to 10/minute, the 11th
    request from the same IP returns 429."""
    client = _tight_client(ratelimit_reset_token="10/minute")
    # POST against an invalid token would normally return 400 (form
    # error). Slowapi runs first so we observe the rate-limit transition
    # at the 11th request regardless of the underlying token-validity
    # response.
    statuses = []
    for _ in range(11):
        r = client.post(
            "/auth/reset/not-a-real-token",
            data={"password": "longenoughpassword", "confirm": "longenoughpassword"},
        )
        statuses.append(r.status_code)
    # First 10 must NOT be 429 (any 4xx for bad token is fine — the point
    # is they passed slowapi). The 11th must be 429.
    assert all(s != 429 for s in statuses[:10]), statuses
    assert statuses[10] == 429, statuses


def test_reset_token_get_form_also_rate_limited() -> None:
    """#566 (companion): the GET form-render share the bucket with POST
    — both are decorated. With a tight 2/minute limit the 3rd GET trips."""
    client = _tight_client(ratelimit_reset_token="2/minute")
    r1 = client.get("/auth/reset/not-a-real-token")
    r2 = client.get("/auth/reset/not-a-real-token")
    r3 = client.get("/auth/reset/not-a-real-token")
    # The bad token returns 400 from the route handler; what matters is
    # slowapi fires before the 3rd request resolves.
    assert r1.status_code != 429
    assert r2.status_code != 429
    assert r3.status_code == 429


def test_reset_token_default_is_ten_per_minute() -> None:
    """#566: document the default so future drift gets caught."""
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
    )
    assert config.ratelimit_reset_token == "10/minute"


# --- #691: trailing-slash alias shares the rate-limit bucket ------------


def test_login_trailing_slash_shares_bucket_with_canonical() -> None:
    """#691: pre-fix ``/auth/login`` and ``/auth/login/`` had INDEPENDENT
    slowapi buckets because the default ``key_style="url"`` keyed off
    ``request["path"]``. Effective brute-force budget was doubled —
    an attacker could rotate between the two forms and burn 2x the
    configured login allowance. Post-fix slowapi keys on the wrapped
    endpoint function's qualified name, so canonical + alias share ONE
    bucket and the documented limit is the actual ceiling."""
    client = _tight_client(ratelimit_login="3/minute")
    creds = {"email": "nobody@example.com", "password": "longenoughpassword"}
    # 3 hits to /auth/login burn the bucket — the 4th must 429.
    for i in range(3):
        r = client.post("/auth/login", json=creds)
        assert r.status_code != 429, (i, r.status_code, r.text)
    # The very first /auth/login/ request must already be over budget —
    # the buckets are now shared, not stacked.
    over_alias = client.post("/auth/login/", json=creds)
    assert over_alias.status_code == 429, over_alias.text


def test_signup_trailing_slash_shares_bucket_with_canonical() -> None:
    """#691 companion: signup alias pair shares one bucket too."""
    client = _tight_client(ratelimit_signup="2/minute")
    assert client.post("/auth/signup", json=_signup_payload("a")).status_code == 201
    assert client.post("/auth/signup", json=_signup_payload("b")).status_code == 201
    over_alias = client.post("/auth/signup/", json=_signup_payload("c"))
    assert over_alias.status_code == 429, over_alias.text


def test_forgot_password_trailing_slash_shares_bucket_with_canonical() -> None:
    """#691 companion: forgot-password alias pair shares one bucket too."""
    client = _tight_client(ratelimit_password_reset="3/minute")
    for i in range(3):
        r = client.post("/auth/forgot-password", json={"email": f"u{i}@example.com"})
        assert r.status_code != 429, (i, r.status_code, r.text)
    over_alias = client.post(
        "/auth/forgot-password/", json={"email": "u4@example.com"}
    )
    assert over_alias.status_code == 429, over_alias.text


def test_trailing_slash_alias_combined_budget_matches_documented_limit() -> None:
    """#691: total successful POSTs across BOTH alias forms equals the
    documented limit (5), not 2x the documented limit. Interleaves
    requests to ensure neither form has its own private bucket."""
    client = _tight_client(ratelimit_login="5/minute")
    creds = {"email": "nobody@example.com", "password": "longenoughpassword"}
    statuses: list[tuple[str, int]] = []
    for i in range(12):
        path = "/auth/login" if i % 2 == 0 else "/auth/login/"
        r = client.post(path, json=creds)
        statuses.append((path, r.status_code))
    non_429 = [s for s in statuses if s[1] != 429]
    # Exactly 5 requests should have passed slowapi — anything more means
    # the buckets weren't deduped.
    assert len(non_429) == 5, statuses


# --- #730: 5 sibling token-click GETs now share the #566 rate-limit -----
#
# Pre-fix only ``/auth/reset/{token}`` carried the per-IP decorator added
# in #566. The 5 sibling token-click GET routes (``/auth/verify/{token}``,
# ``/auth/approve/{token}``, ``/auth/reject/{token}``,
# ``/auth/admin/signin/{token}``, ``/auth/me/email/verify/{token}``) all
# accepted 250+ rotating-garbage requests with zero 429s — exposing
# audit-log spam, DB-lookup amplification, and timing-oracle surface.
# Option A close: same ``@_limit(config.ratelimit_reset_token)`` decorator
# applied to every sibling. Each test below mirrors
# ``test_reset_token_get_form_also_rate_limited`` exactly — tight 2/minute
# bucket, hit the route 3 times with garbage tokens, assert the 3rd is
# 429. Per-route to make any future regression point at the offending
# endpoint directly.


def test_verify_token_endpoint_rate_limited() -> None:
    """#730: ``GET /auth/verify/{token}`` MUST share the #566 per-IP
    rate-limit. Pre-fix it sat under the wide global 100/minute and
    accepted 250 rotating-garbage requests with zero 429s."""
    client = _tight_client(ratelimit_reset_token="2/minute")
    r1 = client.get("/auth/verify/not-a-real-token-1")
    r2 = client.get("/auth/verify/not-a-real-token-2")
    r3 = client.get("/auth/verify/not-a-real-token-3")
    # First 2 fall through to the route handler (400 opaque page); the
    # 3rd must be intercepted by slowapi.
    assert r1.status_code != 429, r1.status_code
    assert r2.status_code != 429, r2.status_code
    assert r3.status_code == 429, r3.status_code


def test_approve_token_endpoint_rate_limited() -> None:
    """#730: ``GET /auth/approve/{token}`` MUST share the #566 per-IP
    rate-limit."""
    client = _tight_client(ratelimit_reset_token="2/minute")
    r1 = client.get("/auth/approve/not-a-real-token-1")
    r2 = client.get("/auth/approve/not-a-real-token-2")
    r3 = client.get("/auth/approve/not-a-real-token-3")
    assert r1.status_code != 429, r1.status_code
    assert r2.status_code != 429, r2.status_code
    assert r3.status_code == 429, r3.status_code


def test_reject_token_endpoint_rate_limited() -> None:
    """#730: ``GET /auth/reject/{token}`` MUST share the #566 per-IP
    rate-limit."""
    client = _tight_client(ratelimit_reset_token="2/minute")
    r1 = client.get("/auth/reject/not-a-real-token-1")
    r2 = client.get("/auth/reject/not-a-real-token-2")
    r3 = client.get("/auth/reject/not-a-real-token-3")
    assert r1.status_code != 429, r1.status_code
    assert r2.status_code != 429, r2.status_code
    assert r3.status_code == 429, r3.status_code


def test_me_email_verify_token_endpoint_rate_limited() -> None:
    """#730: ``GET /auth/me/email/verify/{token}`` MUST share the #566
    per-IP rate-limit."""
    client = _tight_client(ratelimit_reset_token="2/minute")
    r1 = client.get("/auth/me/email/verify/not-a-real-token-1")
    r2 = client.get("/auth/me/email/verify/not-a-real-token-2")
    r3 = client.get("/auth/me/email/verify/not-a-real-token-3")
    assert r1.status_code != 429, r1.status_code
    assert r2.status_code != 429, r2.status_code
    assert r3.status_code == 429, r3.status_code


def test_admin_signin_token_endpoint_rate_limited(tmp_path) -> None:
    """#730: ``GET /auth/admin/signin/{token}`` MUST share the #566 per-IP
    rate-limit. Uses the full ``Parbaked`` harness because the admin
    router is wired by it (not by ``build_auth_router`` directly)."""
    from parbaked.app import Parbaked

    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="ops@example.com",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        ratelimit_reset_token="2/minute",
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
    client = TestClient(app)
    r1 = client.get("/auth/admin/signin/not-a-real-token-1", follow_redirects=False)
    r2 = client.get("/auth/admin/signin/not-a-real-token-2", follow_redirects=False)
    r3 = client.get("/auth/admin/signin/not-a-real-token-3", follow_redirects=False)
    assert r1.status_code != 429, r1.status_code
    assert r2.status_code != 429, r2.status_code
    assert r3.status_code == 429, r3.status_code
