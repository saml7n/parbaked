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


def _tight_client() -> TestClient:
    config = ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        ratelimit_signup="2/minute",
        ratelimit_login="2/minute",
        ratelimit_global="100/minute",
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
