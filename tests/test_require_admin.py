"""Tests for the public ``parbaked.require_admin`` FastAPI dependency (#873).

The helper is the canonical way for consumer-defined routes to gate
on the kernel admin session cookie. It replaces the AGENTS.md-
documented v1.4.0 workaround that called
``parbaked.auth.tokens.verify_admin_session_token`` directly inside a
``Depends(...)``.

What this module locks in:

- Positive: a custom route with ``Depends(require_admin)`` and a
  valid admin session cookie runs the handler and is passed the
  decoded JWT payload (``sub`` / ``jti`` / ``exp``).
- Missing cookie → 401 with ``WWW-Authenticate: Cookie``.
- Forged cookie (wrong signature) → 401.
- Expired cookie → 401.
- Cross-app cookie (issuer mismatch — Lift 3 / #747) → 401.
- Revoked cookie (admin logged out) → 401 even though JWT ``exp``
  is still in the future.
- End-to-end: a consumer app uses the dependency on a normal route
  and the kernel admin login flow plants the right cookie that
  unlocks it.
"""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from pathlib import Path

import jwt
import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig, require_admin
from parbaked.app import Parbaked
from parbaked.auth._tokens_core import mint
from parbaked.auth.tokens import create_admin_session_token
from parbaked.email import ConsoleEmail
from tests._admin_helpers import admin_login


@pytest.fixture
def app_setup(tmp_path: Path):
    """Boot a parbaked app + register a consumer route gated by
    ``Depends(require_admin)``. Returns (TestClient, Parbaked).
    """
    config = ParbakedConfig()
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    router = APIRouter()

    @router.get("/custom-admin")
    def custom_admin(claims: dict = Depends(require_admin)) -> dict:
        return {"sub": claims["sub"], "has_jti": "jti" in claims}

    app.include_router(router)
    return TestClient(app), pb


def _force_admin_session(client: TestClient, config) -> None:
    """Plant a valid admin session cookie at the consumer route's path.

    ``admin_force_session`` from ``_admin_helpers`` scopes the cookie
    to ``/auth/admin``; the consumer route is mounted at root, so the
    cookie has to be scoped wide enough to be sent on
    ``GET /custom-admin``.
    """
    from parbaked.admin import _COOKIE_TTL_HOURS

    token = create_admin_session_token(config, ttl_hours=_COOKIE_TTL_HOURS)
    client.cookies.set("parbaked_admin_session", token, path="/")


# ----------------------------- positive ------------------------------


def test_valid_admin_session_runs_handler_and_returns_payload(app_setup) -> None:
    """The canonical positive case: with a valid admin session cookie,
    the handler runs and ``require_admin`` returns the decoded payload
    so the handler can inspect ``sub`` / ``jti`` / ``exp``."""
    client, pb = app_setup
    _force_admin_session(client, pb.config)

    r = client.get("/custom-admin")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sub"] == "admin"
    assert body["has_jti"] is True


# ----------------------------- negative ------------------------------


def test_missing_cookie_returns_401(app_setup) -> None:
    """No ``parbaked_admin_session`` cookie at all → 401."""
    client, _ = app_setup
    r = client.get("/custom-admin")
    assert r.status_code == 401
    assert r.headers.get("www-authenticate") == "Cookie"


def test_forged_cookie_returns_401(app_setup) -> None:
    """A garbage / wrong-signature cookie → 401."""
    client, _ = app_setup
    client.cookies.set("parbaked_admin_session", "not.a.jwt", path="/")
    r = client.get("/custom-admin")
    assert r.status_code == 401
    assert r.headers.get("www-authenticate") == "Cookie"


def test_wrong_secret_signed_cookie_returns_401(app_setup, tmp_path: Path) -> None:
    """A correctly-shaped JWT signed by a *different* secret → 401.
    Pins that the verify path uses the live ``ParbakedConfig`` secret,
    not just "any HS256 JWT with the right audience"."""
    client, _ = app_setup
    rogue_config = ParbakedConfig(approval_token_secret="z" * 32)
    rogue = create_admin_session_token(rogue_config, ttl_hours=12)
    client.cookies.set("parbaked_admin_session", rogue, path="/")

    r = client.get("/custom-admin")
    assert r.status_code == 401


def test_expired_cookie_returns_401(app_setup) -> None:
    """A token whose ``exp`` is in the past → 401 (signature is still
    valid; the ``ExpiredSignatureError`` from PyJWT is what fires)."""
    client, pb = app_setup
    secret = pb.config.effective_approval_secret()
    assert secret
    # Mint a token that expired one minute ago. ``mint`` accepts a
    # negative ``timedelta`` and produces a structurally valid JWT
    # with ``exp`` < now.
    expired = mint(
        {"sub": "admin", "jti": "expired-jti"},
        secret=secret,
        audience="parbaked-admin-session",
        expiry=timedelta(seconds=-60),
        config=pb.config,
    )
    client.cookies.set("parbaked_admin_session", expired, path="/")

    r = client.get("/custom-admin")
    assert r.status_code == 401


def test_cross_app_cookie_returns_401(app_setup, tmp_path: Path) -> None:
    """A cookie minted by App A (same secret, different ``app_name``)
    must not unlock App B. Pins the per-app ``iss`` binding from #747:
    parbaked refuses to accept tokens whose ``iss`` claim doesn't
    match ``parbaked:{app_name}`` of the verifying app — even when the
    HMAC secret is identical (the cloned-PoC threat model)."""
    client, pb = app_setup
    # Different app, same secret — issuer ("parbaked:Other App") will
    # not match the verifier's expected ("parbaked:{pb.config.app_name}").
    secret = pb.config.effective_approval_secret()
    other_config = ParbakedConfig(
        app_name="Other App",
        approval_token_secret=secret,
    )
    cross = create_admin_session_token(other_config, ttl_hours=12)
    client.cookies.set("parbaked_admin_session", cross, path="/")

    r = client.get("/custom-admin")
    assert r.status_code == 401


def test_revoked_cookie_returns_401(app_setup) -> None:
    """A cookie whose ``jti`` was revoked (admin clicked Sign out) →
    401 even though the JWT ``exp`` is still in the future. The
    revocation table is what makes the contract "logout invalidates
    the session" hold."""
    from sqlmodel import Session

    from parbaked.admin import _revoke_jti

    client, pb = app_setup
    # Mint a session cookie, then poison its ``jti`` into the
    # revocation table directly — same effect ``POST /auth/admin/logout``
    # has on a real client.
    token = create_admin_session_token(pb.config, ttl_hours=12)
    payload = jwt.decode(token, options={"verify_signature": False})
    with Session(pb.engine) as session:
        _revoke_jti(session, payload["jti"], float(payload["exp"]))

    client.cookies.set("parbaked_admin_session", token, path="/")
    r = client.get("/custom-admin")
    assert r.status_code == 401


# ----------------------------- integration ---------------------------


def test_end_to_end_kernel_login_unlocks_consumer_route(app_setup) -> None:
    """The whole loop: an operator signs in via the kernel's
    ``/auth/admin/login`` form, parbaked plants the
    ``parbaked_admin_session`` cookie, and the same cookie is what
    ``Depends(require_admin)`` recognises on the consumer-defined
    route. Locks in the contract that the public helper sits on top
    of the kernel admin session — no parallel cookie, no parallel
    verify path.
    """
    client, _ = app_setup
    # Kernel login.
    r = admin_login(client, "testadminpass")
    assert r.status_code == 303
    assert "parbaked_admin_session" in client.cookies

    # ``admin_login`` plants the cookie scoped to ``/auth/admin``;
    # widen it so the cookie is sent on the consumer-mounted route at
    # root. Real apps that put consumer admin routes under
    # ``/auth/admin/...`` (which is what the kernel scopes the cookie
    # to) don't need to do this — they're scoped right by construction.
    raw = client.cookies.get("parbaked_admin_session")
    client.cookies.set("parbaked_admin_session", raw, path="/")

    r = client.get("/custom-admin")
    assert r.status_code == 200, r.text
    assert r.json()["sub"] == "admin"


def test_public_surface_is_reexported_at_top_level() -> None:
    """``from parbaked import require_admin`` works — locks the
    one-line consumer-facing surface. The auth-subpackage path
    (``from parbaked.auth import require_admin``) is the same object."""
    import parbaked
    import parbaked.auth

    assert parbaked.require_admin is parbaked.auth.require_admin
    # The original lives in parbaked.auth.require.
    assert parbaked.require_admin is parbaked.auth.require.require_admin

    # Sanity: ``require_admin`` is named in __all__ so it shows up in
    # ``from parbaked import *`` and IDE introspection.
    assert "require_admin" in parbaked.__all__
    assert "require_admin" in parbaked.auth.__all__


# Bonus: confirm the docstring carries the agent-DX recipe so an
# agent reading the source on import gets the example.
def test_docstring_carries_example() -> None:
    body = require_admin.__doc__ or ""
    assert "parbaked_admin_session" in body
    assert "Depends(require_admin)" in body or "require_admin" in body
