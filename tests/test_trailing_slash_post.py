"""Regression: ``POST /auth/login/`` (trailing slash) must NOT 405 (#568).

Initial fix attempt relied on Starlette's ``redirect_slashes=True``, which
covers POST under ``TestClient`` (it short-circuits the mount stack and
calls the ASGI app directly), but the tester demonstrated empirically that
real uvicorn behind ``parbaked dev`` still returned 405 for the
trailing-slash form. Diagnosis: ``redirect_slashes`` does not propagate
through ``APIRouter`` mount boundaries on the POST verb in the version
parbaked pins. ``TestClient`` and uvicorn diverge here.

The shipped fix is a route-level alias on ``/auth/login`` (and
``/auth/login/`` with ``include_in_schema=False``) so both shapes resolve
identically without depending on the redirect path. This test pins the
NOT-405 contract on the slash form.

Companion to the GET-side coverage in ``test_frontend.py`` —
``test_bare_auth_path_returns_404_json`` confirms ``/auth`` (no
trailing slash) doesn't get rewritten to the SPA index, this file
confirms ``/auth/login/`` (extra trailing slash) hits the login handler.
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


def test_post_login_trailing_slash_not_405(client: TestClient) -> None:
    """``POST /auth/login/`` must not 405. With the route-level alias
    landed under #568, the trailing-slash variant is a real route, so it
    reaches the login handler directly. Unknown credentials surface as
    401; any 405 here is the regression."""
    r = client.post(
        "/auth/login/",
        json={"email": "a@b.c", "password": "x" * 12},
        follow_redirects=False,
    )
    assert r.status_code != 405, (
        f"POST /auth/login/ should reach the handler (alias #568), "
        f"got {r.status_code} {r.text!r}"
    )
    assert r.status_code == 401, (
        f"expected 401 from the canonical login handler on bad creds, "
        f"got {r.status_code} {r.text!r}"
    )


def test_post_login_both_shapes_behave_identically(client: TestClient) -> None:
    """The trailing-slash alias must behave like the canonical route —
    same status, same body shape — on the same bad-credential input."""
    canonical = client.post(
        "/auth/login",
        json={"email": "a@b.c", "password": "x" * 12},
        follow_redirects=False,
    )
    aliased = client.post(
        "/auth/login/",
        json={"email": "a@b.c", "password": "x" * 12},
        follow_redirects=False,
    )
    assert canonical.status_code == aliased.status_code == 401
    # Body shape parity — both must surface the same structured 401.
    assert canonical.json() == aliased.json()


def test_post_login_trailing_slash_via_raw_asgi(tmp_path: Path) -> None:
    """Mimic uvicorn's wire path: drive the ASGI app with a synthetic
    scope that does NOT collapse trailing slashes (TestClient short-
    circuits the mount stack; uvicorn does not). Asserts no 405.

    This is the test that would have caught the original empirical
    discrepancy between TestClient (saw 307) and uvicorn (saw 405) on
    the pre-alias code.
    """
    import asyncio
    import json

    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    body_bytes = json.dumps({"email": "a@b.c", "password": "x" * 12}).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/auth/login/",
        "raw_path": b"/auth/login/",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body_bytes)).encode()),
        ],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 50000),
    }

    sent_messages: list[dict] = []
    body_sent = False

    async def receive() -> dict:
        nonlocal body_sent
        if body_sent:
            return {"type": "http.disconnect"}
        body_sent = True
        return {"type": "http.request", "body": body_bytes, "more_body": False}

    async def send(message: dict) -> None:
        sent_messages.append(message)

    asyncio.run(app(scope, receive, send))

    start = next(m for m in sent_messages if m["type"] == "http.response.start")
    assert start["status"] != 405, (
        f"raw-ASGI POST /auth/login/ should not 405 (alias #568), "
        f"got {start['status']}"
    )
