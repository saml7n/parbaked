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

    Post-#897 the kernel writes the cookie at ``Path=/`` natively, so
    ``admin_force_session`` from ``_admin_helpers`` would also produce
    a cookie that's sent on consumer routes. We keep this helper
    independent (mints directly, no GET round-trip) because some tests
    here only need the cookie planted, not a CSRF round-trip.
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

    Post-#897: no manual widening of the cookie Path. The kernel writes
    the cookie at ``Path=/`` directly, so a consumer route mounted
    OUTSIDE ``/auth/admin/*`` receives it on a normal browser session
    without the test having to re-plant the cookie. This is the
    headline #897 fix: the previous shape forced consumers to either
    mount under ``/auth/admin/...`` or manually widen the cookie, which
    contradicted #873's "any route" framing.
    """
    client, _ = app_setup
    # Kernel login.
    r = admin_login(client, "testadminpass")
    assert r.status_code == 303
    assert "parbaked_admin_session" in client.cookies

    # The consumer route is at ``/custom-admin`` — OUTSIDE the admin
    # tree. With #897 the cookie is sent here automatically; no
    # re-planting needed.
    r = client.get("/custom-admin")
    assert r.status_code == 200, r.text
    assert r.json()["sub"] == "admin"


def _session_cookie_attrs(response) -> str:
    """Pull the ``parbaked_admin_session`` Set-Cookie's attributes.

    HTTPX (which the FastAPI TestClient is built on) flattens multiple
    ``Set-Cookie`` headers into one comma-joined string in
    ``response.headers["set-cookie"]``. Cookie attributes themselves
    can also contain commas (``expires=Tue, 26-May-2026 ...``), so a
    naive ``split(",")`` is wrong. ``response.headers.get_list`` yields
    one entry per actual cookie — that's the right API.

    Returns the lowercased attribute string for the
    ``parbaked_admin_session`` cookie. Asserts the cookie is present.
    """
    cookies = response.headers.get_list("set-cookie")
    matches = [c for c in cookies if c.startswith("parbaked_admin_session=")]
    assert matches, f"no parbaked_admin_session cookie in {cookies!r}"
    # Last one wins if for some reason there are multiple — matches
    # browser behaviour.
    return matches[-1].lower()


def test_login_cookie_is_path_root_so_consumer_routes_see_it(app_setup) -> None:
    """The kernel's ``Set-Cookie: parbaked_admin_session`` on a
    successful login MUST advertise ``Path=/`` (not ``Path=/auth/admin``).

    This is the #897 invariant. With ``Path=/auth/admin`` a browser
    refuses to send the cookie on a consumer route mounted outside
    that subtree (e.g. ``/admin/stats`` or ``/dashboard/admin``), and
    ``parbaked.require_admin`` (#873) 401s in every browser test —
    breaking the headline v1.4.1 public-API improvement.

    We inspect the raw ``Set-Cookie`` header (not the TestClient
    cookie jar, which normalises ``Path``) so a future regression
    that silently re-scopes the cookie to the prefix fails here.
    """
    client, _ = app_setup
    r = admin_login(client, "testadminpass")
    assert r.status_code == 303
    attrs = _session_cookie_attrs(r)
    # ``Path=/`` must appear (matched by "; path=/;" or "; path=/" at
    # the end of the attribute string). We assert the substring
    # ``path=/`` exists AND ``path=/auth/admin`` does NOT.
    assert "path=/" in attrs, attrs
    assert "path=/auth/admin" not in attrs, (
        "regression: session cookie re-scoped to /auth/admin; browsers "
        "will refuse to send it on consumer routes outside that tree (#897)"
    )
    # Sibling invariants we don't want to lose while widening Path:
    assert "httponly" in attrs
    # ``Secure`` only emitted when the app URL is https. The default
    # test config is http://testserver, so we don't assert Secure here.


def test_logout_clears_cookie_at_path_root(app_setup) -> None:
    """``POST /auth/admin/logout`` must emit ``Set-Cookie:
    parbaked_admin_session=; ... Path=/`` so the browser actually
    deletes the cookie. Cookie deletion matches on (name, Path,
    Domain): if the login plants the cookie at ``Path=/`` but logout
    clears at ``Path=/auth/admin``, the browser keeps the Path=/
    cookie alive — visibly present in the jar post-logout, even
    though the revocation table would still reject any replay.
    """
    from tests._admin_helpers import admin_post

    client, _ = app_setup
    r = admin_login(client, "testadminpass")
    assert r.status_code == 303
    logout = admin_post(client, "/auth/admin/logout")
    assert logout.status_code == 303
    attrs = _session_cookie_attrs(logout)
    assert "path=/" in attrs, attrs
    assert "path=/auth/admin" not in attrs, (
        "regression: logout delete-cookie still scoped to /auth/admin; "
        "the browser will keep the Path=/ session cookie alive after "
        "sign-out (#897)"
    )


def test_consumer_route_outside_admin_tree_works_via_browser_jar(app_setup) -> None:
    """Browser-flavoured reproducer for #897.

    A consumer mounts an admin-gated route at ``/dashboard/admin`` —
    outside ``/auth/admin/*``. They sign in via the kernel's
    ``/auth/admin/login`` form. Their browser submits the resulting
    cookie on the consumer route. The route must return 200.

    The test client mirrors a browser by respecting cookie Path
    scoping: it will NOT send a ``Path=/auth/admin`` cookie on a
    ``GET /dashboard/admin`` request. Pre-#897 fix this asserted
    401; with the fix the cookie is ``Path=/`` and the test sees
    200 without any manual cookie re-plant.
    """
    client, pb = app_setup

    # Register a second consumer route at a path well outside the
    # admin tree, just to be extra sure we're not coincidentally
    # hitting a prefix that overlaps.
    @client.app.get("/dashboard/admin")
    def dashboard_admin(claims: dict = Depends(require_admin)) -> dict:
        return {"ok": True, "sub": claims["sub"]}

    r = admin_login(client, "testadminpass")
    assert r.status_code == 303
    assert "parbaked_admin_session" in client.cookies

    # No manual widening — this is the whole point of #897.
    r = client.get("/dashboard/admin")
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
