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
) -> TestClient:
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
