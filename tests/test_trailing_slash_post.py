"""Regression: ``POST /auth/login/`` (trailing slash) must redirect, not
405 (#568).

Issue #568 reported a 405 Method Not Allowed for a trailing-slash
``POST /auth/login/`` while the slash-less ``POST /auth/login`` worked,
making the auth surface inconsistent with GET's trailing-slash
behaviour (which 307s). The Starlette router's ``redirect_slashes=True``
default already covers all methods including POST in the version
parbaked pins (starlette >= 0.30), so the right fix here is to pin the
behaviour with a regression test rather than introduce a custom
path-normaliser. If a future Starlette upgrade flips the default or
narrows it to GET-only, this test fires first.

Companion to the GET-side coverage in ``test_frontend.py`` —
``test_bare_auth_path_returns_404_json`` confirms ``/auth`` (no
trailing slash) doesn't get rewritten to the SPA index, this file
confirms ``/auth/login/`` (extra trailing slash) gets redirected to the
canonical path with the body preserved.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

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


def test_post_login_trailing_slash_redirects(client: TestClient) -> None:
    """``POST /auth/login/`` must redirect (307) to ``/auth/login`` —
    not 405. The 307 status code preserves the method + body per RFC
    7231, so a client that follows redirects re-sends the original POST
    payload and the server-side login handler ultimately receives it.

    Starlette's ``redirect_slashes=True`` default covers this; the test
    pins the behaviour so a future upgrade that narrows the redirect to
    GET-only (or a custom path-normaliser regression) fires loudly.
    """
    r = client.post(
        "/auth/login/",
        json={"email": "a@b.c", "password": "x" * 12},
        follow_redirects=False,
    )
    # 307 (or 308) — both preserve method + body. Anything else (405,
    # 404, 400, 500) is the regression.
    assert r.status_code in (307, 308), (
        f"POST /auth/login/ should redirect (307/308), got {r.status_code} "
        f"{r.text!r}"
    )
    # Location must point at the canonical slash-less variant.
    location = r.headers.get("location", "")
    assert location.endswith("/auth/login"), (
        f"redirect should target /auth/login, got {location!r}"
    )


def test_post_login_trailing_slash_preserves_body_on_follow(
    client: TestClient,
) -> None:
    """End-to-end: following the redirect must replay the POST body
    against the canonical path. We send an invalid credential pair so
    the slash-less handler returns a structured 401 — proving the body
    survived the redirect (a 4xx from the auth handler, not a 405 from
    the router).
    """
    r = client.post(
        "/auth/login/",
        json={"email": "a@b.c", "password": "x" * 12},
        follow_redirects=True,
    )
    # The canonical handler returns 401 for unknown credentials. The
    # important assertion is "not 405" — any 4xx from the auth handler
    # confirms the body was preserved through the redirect.
    assert r.status_code != 405, (
        f"POST /auth/login/ followed should not 405; got {r.status_code} "
        f"{r.text!r}"
    )
    assert r.status_code == 401, (
        f"expected 401 from the canonical login handler, got "
        f"{r.status_code} {r.text!r}"
    )
