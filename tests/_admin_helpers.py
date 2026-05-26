"""Test helpers for admin endpoints with CSRF.

Admin POSTs (login, logout, approve, reject) require ``_csrf`` since
#39. These helpers wrap the GET-then-POST dance so tests stay readable.

Two sign-in helpers, one per #130 mode:

- :func:`admin_login` — POSTs the password to ``/auth/admin/login``.
  Use when the test runs against a config that's in *no-email mode*
  (i.e. ``admin_email`` is unset).
- :func:`admin_force_session` — drops a valid session cookie straight
  into the client's cookie jar by minting a signed token with the
  test's secret. Use when the test runs against a config that's in
  *email mode* but you don't need to exercise the magic-link flow —
  e.g. you're testing approve/reject side-effects, hook firing, audit
  events, anything downstream of "the admin is signed in".
"""

from __future__ import annotations

from fastapi.testclient import TestClient


def _csrf(client: TestClient) -> str:
    """Pull the current CSRF token from the test client's cookie jar."""
    token = client.cookies.get("parbaked_admin_csrf")
    assert token, "expected parbaked_admin_csrf cookie — did you GET an admin route first?"
    return token


def admin_login(client: TestClient, password: str = "testadmin"):
    """Log in as the admin via the password form. Returns the POST response.

    Only works in no-email mode (admin_email unset). In email mode the
    form is a single email field that sends a magic link, so password
    login is a 422. Use :func:`admin_force_session` instead.

    On success the client now has both a valid session cookie and a
    fresh CSRF cookie. Caller can then admin_post() any mutating route.
    """
    client.get("/auth/admin/login")  # plant the CSRF cookie
    r = client.post(
        "/auth/admin/login",
        data={"password": password, "_csrf": _csrf(client)},
        follow_redirects=False,
    )
    return r


def admin_force_session(client: TestClient, config) -> None:
    """Drop a valid admin session cookie into the client without logging in.

    Mints a signed ``parbaked-admin-session`` JWT using the same secret
    the running app verifies against, and also plants the CSRF cookie
    so subsequent admin_post() calls work. Used by tests that need an
    authenticated admin in #130 email mode (where the password login
    form is gone) without exercising the magic-link round-trip.
    """
    from parbaked.admin import _COOKIE_TTL_HOURS
    from parbaked.auth.tokens import create_admin_session_token

    token = create_admin_session_token(config, ttl_hours=_COOKIE_TTL_HOURS)
    # Path mirrors the kernel write site (#897 widened to ``/``): the
    # admin session cookie is sent on every route, so consumer admin
    # routes mounted outside /auth/admin/* receive it too.
    client.cookies.set("parbaked_admin_session", token, path="/")
    # GET the dashboard once so the server plants a fresh CSRF cookie.
    client.get("/auth/admin")


def admin_post(client: TestClient, url: str, data: dict | None = None):
    """POST to an admin URL with a fresh CSRF token plumbed in.

    Calls GET /auth/admin first to refresh the CSRF cookie so the value
    embedded in our form matches the value in the cookie jar. Caller must
    have already logged in.
    """
    client.get("/auth/admin")  # refresh CSRF cookie
    return client.post(
        url, data={**(data or {}), "_csrf": _csrf(client)}, follow_redirects=False
    )
