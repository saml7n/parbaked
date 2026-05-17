"""Test helpers for admin endpoints with CSRF.

The admin POSTs (login, logout, approve, reject) require ``_csrf`` since
#39. These helpers wrap the GET-then-POST dance so tests stay readable.
"""

from __future__ import annotations

from fastapi.testclient import TestClient


def _csrf(client: TestClient) -> str:
    """Pull the current CSRF token from the test client's cookie jar."""
    token = client.cookies.get("parbaked_admin_csrf")
    assert token, "expected parbaked_admin_csrf cookie — did you GET an admin route first?"
    return token


def admin_login(client: TestClient, password: str = "testadmin"):
    """Log in as the admin. Returns the login POST response.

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
