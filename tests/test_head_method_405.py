"""Regression pin: ``HEAD`` on GET-only kernel routes returns 405, not 404 (#941).

Phase 4B observation: ``curl -I /auth/admin`` was reported as returning
404 instead of the spec-correct 405 ``Method Not Allowed``. Empirically
the current code path returns 405 correctly via FastAPI's
``APIRoute`` default — when ``methods=["GET"]`` is the only verb
registered, a HEAD request falls through to starlette's
"path matched, verb didn't" branch which emits 405. This file pins
that behaviour across the admin-HTML, admin-API, and trailing-slash
alias surfaces so a future refactor (e.g. swapping ``APIRoute`` for
starlette's plain ``Route``, which auto-handles HEAD as GET and would
return 200 instead — both wrong vs the 405 contract) can't silently
regress past this guard.

Companion to ``test_trailing_slash_head.py``: that file pins HEAD-
aliased routes return the same status as the canonical (i.e. 200 on
routes that declare HEAD canonically, 405 elsewhere). This file pins
the canonical 405 baseline for GET-only admin routes specifically.

The auto-reload note from #941 — ``parbaked dev`` silently dying
under default ``--reload`` — was filed as unreproducible. No assertion
here; documented in :mod:`parbaked.runtime` near the dev-server
spin-up for context.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from parbaked import runtime
from parbaked.email import ConsoleEmail


@pytest.fixture
def _runtime_reset():
    runtime._reset_for_tests()
    yield
    runtime._reset_for_tests()


def _build_app(tmp_path: Path, monkeypatch):
    (tmp_path / "parbaked.toml").write_text('app_name = "head-405-test"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_RATELIMIT_ADMIN_LOGIN", "1000/minute")
    monkeypatch.setenv("PARBAKED_RATELIMIT_GLOBAL", "10000/minute")
    return runtime.create_app(
        routes_dir=tmp_path / "routes",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )


@pytest.mark.parametrize(
    "path",
    [
        # Admin HTML surfaces — GET registered, no HEAD declared explicitly.
        # The 405 baseline is the FastAPI / starlette default; the test
        # is here so a refactor can't drop it.
        "/auth/admin",
        "/auth/admin/",
        "/auth/admin/login",
        "/auth/admin/login/",
        "/auth/admin/jobs",
        "/auth/admin/jobs/",
        # Admin JSON API — same GET-only shape.
        "/admin/api/users",
        "/admin/api/users/",
    ],
)
def test_941_head_on_get_only_admin_route_returns_405(
    tmp_path: Path, monkeypatch, _runtime_reset, path: str
) -> None:
    """``HEAD`` on a GET-only admin route returns 405, not 404.

    Pinning the spec-correct 405 (method-mismatch) rather than 404
    (path-mismatch). Pre-#941 this was filed as 404 in the Phase 4B
    sweep against a specific harness state; the current
    ``APIRoute``-based path emits 405 correctly. The test guards
    against a future regression that would land at either end:

    - 200 (someone swaps ``APIRoute`` for starlette's plain ``Route``
      that auto-handles HEAD as GET).
    - 404 (someone breaks the trailing-slash alias or the
      ``redirect_slashes`` interaction so HEAD falls through to the
      no-route branch).
    """
    app = _build_app(tmp_path, monkeypatch=monkeypatch)
    client = TestClient(app)
    response = client.head(path, follow_redirects=False)
    assert response.status_code == 405, (
        f"HEAD {path} returned {response.status_code} (expected 405). "
        f"#941: HEAD on a GET-only route must surface the method-mismatch "
        f"as 405, not 404 (path-mismatch) and not 200 (silent GET aliasing)."
    )
