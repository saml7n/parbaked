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


def _tight_client(*, trust_proxy_headers: bool = False) -> TestClient:
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        ratelimit_signup="2/minute",
        ratelimit_login="2/minute",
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
