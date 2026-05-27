"""Tests for the public ``parbaked.ratelimit`` per-route decorator (#916).

The decorator is the canonical way for consumer-defined routes to opt
into the same per-IP slowapi bucket family the kernel auth routes use.
It replaces the AGENTS.md-documented v1.4.0/v1.4.1a-pre fictional API
that the docs advertised but never actually exported — a user
following the docs hit ``ImportError`` immediately. Same shape as
#873's ``require_admin`` paper-cut.

What this module locks in:

- Public surface: ``from parbaked import ratelimit`` works.
- Public surface: ``from parbaked.auth import ratelimit`` works and
  returns the same callable.
- ``parbaked.ratelimit`` (the package attribute) is the FUNCTION, not
  the internal slowapi-wrapper submodule (otherwise
  ``@ratelimit("5/minute")`` raises ``TypeError: 'module' object is
  not callable`` — the bug shape #916 names).
- Live ASGI: applying the decorator to a consumer route, then firing
  6 requests, returns 5× 200 + 1× 429 (window-based, IP-keyed,
  matching slowapi semantics + ``PARBAKED_RATELIMIT_*`` env-var
  shape).
- The 429 carries the ``x-ratelimit-*`` headers slowapi sets, so
  consumers can introspect the policy.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig, ratelimit
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail


def _make_app(tmp_path: Path) -> tuple[TestClient, Parbaked]:
    """Boot a parbaked app + register a consumer route gated by
    ``@ratelimit("5/minute")``. Returns (TestClient, Parbaked).
    """
    config = ParbakedConfig(
        # Keep the global limit well above the per-route 5/minute so the
        # 6th request fails on the route limit, not the global.
        ratelimit_global="1000/minute",
    )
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

    @router.post("/contact")
    @ratelimit("5/minute")
    def submit(request: Request) -> dict:
        return {"ok": True}

    app.include_router(router)
    return TestClient(app), pb


# ----------------------------- import surface ----------------------


def test_top_level_import() -> None:
    """``from parbaked import ratelimit`` works — locks the one-line
    consumer-facing surface AGENTS.md advertises."""
    from parbaked import ratelimit as top

    assert callable(top)


def test_auth_subpackage_import() -> None:
    """``from parbaked.auth import ratelimit`` works and is the same
    object as the top-level re-export (dual-export symmetric with
    ``require_admin``)."""
    import parbaked
    from parbaked.auth import ratelimit as auth_path

    assert callable(auth_path)
    assert parbaked.ratelimit is auth_path


def test_package_attribute_is_callable_not_module() -> None:
    """The package attribute ``parbaked.ratelimit`` must be the
    DECORATOR FUNCTION, not the internal slowapi-wrapper module —
    otherwise ``@ratelimit("5/minute")`` raises ``TypeError: 'module'
    object is not callable`` at module-import time, which is the
    exact bug shape #916 reported.

    The internal module ``parbaked.ratelimit`` (the slowapi wrapper)
    is still reachable via ``from parbaked.ratelimit import
    install_rate_limiting`` because Python resolves dotted submodule
    imports off ``sys.modules``, not off the package attribute table.
    """
    import parbaked

    assert callable(parbaked.ratelimit)
    # The module is still reachable for kernel-internal callers.
    from parbaked.ratelimit import install_rate_limiting

    assert callable(install_rate_limiting)


def test_listed_in_all() -> None:
    """``ratelimit`` is named in ``parbaked.__all__`` and
    ``parbaked.auth.__all__`` so ``from parbaked import *`` and IDE
    introspection both see it."""
    import parbaked
    import parbaked.auth

    assert "ratelimit" in parbaked.__all__
    assert "ratelimit" in parbaked.auth.__all__


# ----------------------------- live ASGI ---------------------------


def test_sixth_request_in_window_is_429(tmp_path: Path) -> None:
    """The headline contract: 5 requests in the window succeed; the
    6th returns 429. Pins window-based slowapi semantics — ``"5/minute"``
    means "up to 5 in the minute window, the 6th gets rate-limited".

    This is the live-ASGI test the issue explicitly calls out
    ("not just a unit test"). Drives the wrapped handler via
    ``TestClient`` so the whole slowapi pipeline runs — key extraction,
    bucket increment, ``RateLimitExceeded`` exception, and the
    pre-registered exception handler that turns it into 429.
    """
    client, _ = _make_app(tmp_path)

    statuses = [client.post("/contact").status_code for _ in range(6)]
    assert statuses[:5] == [200, 200, 200, 200, 200], statuses
    assert statuses[5] == 429, statuses


def test_429_response_carries_ratelimit_headers(tmp_path: Path) -> None:
    """The 429 response should carry slowapi's ``x-ratelimit-*``
    headers so consumers can introspect the bucket state — pinning
    that the decorator binds against the kernel limiter (which has
    ``headers_enabled=True``), not a parallel limiter."""
    client, _ = _make_app(tmp_path)

    for _ in range(5):
        client.post("/contact")
    r = client.post("/contact")
    assert r.status_code == 429
    # slowapi standard rate-limit headers — set on every limited
    # response, lowercase per ASGI convention.
    assert "x-ratelimit-limit" in r.headers
    assert "x-ratelimit-remaining" in r.headers


def test_unlimited_routes_not_affected(tmp_path: Path) -> None:
    """The decorator scopes the limit to the decorated function only —
    a sibling route on the same app without the decorator should keep
    serving past the 5/minute mark (modulo the high global limit we
    configured)."""
    config = ParbakedConfig(ratelimit_global="1000/minute")
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    router = APIRouter()

    @router.post("/limited")
    @ratelimit("2/minute")
    def limited(request: Request) -> dict:
        return {"ok": True}

    @router.post("/unlimited")
    def unlimited(request: Request) -> dict:
        return {"ok": True}

    app.include_router(router)
    client = TestClient(app)

    # Burn through the /limited bucket.
    assert client.post("/limited").status_code == 200
    assert client.post("/limited").status_code == 200
    assert client.post("/limited").status_code == 429

    # /unlimited continues to serve — proves the decorator is per-route.
    for _ in range(10):
        assert client.post("/unlimited").status_code == 200


def test_signature_without_request_raises_at_decoration_time() -> None:
    """#940: a handler decorated with ``@ratelimit(...)`` but missing
    the required ``request: Request`` parameter must raise the
    diagnostic ``RuntimeError`` at DECORATION TIME, not at request
    time.

    Pre-#940 the wrapper raised ``RuntimeError`` at request time,
    which FastAPI's exception handler swallowed into a silent HTTP
    500 with no traceback in the server log. The signature is a
    static property of the handler — there's no reason to wait for
    traffic to enforce it. Mirrors @webhook's import-time discipline.

    The error message must still name the fix so the developer can
    fix the signature without grepping the parbaked source tree.
    """
    import pytest

    def _try_decorate() -> None:
        @ratelimit("5/minute")
        def no_request() -> dict:  # type: ignore[misc]
            return {"ok": True}

    with pytest.raises(RuntimeError, match="request: Request"):
        _try_decorate()


def test_940_decoration_accepts_unannotated_request_param() -> None:
    """#940: the decoration-time check accepts a param literally named
    ``request`` regardless of annotation — mirrors slowapi's own
    name-based lookup. A handler with ``def fn(request, body)`` (no
    annotation) satisfies the contract."""
    @ratelimit("5/minute")
    def unannotated(request, body):  # type: ignore[misc, no-untyped-def]
        return {"ok": True}

    # If the guard mis-rejected this, the decorator would raise above.
    assert callable(unannotated)


def test_940_decoration_accepts_request_under_different_name_with_annotation() -> None:
    """#940: a handler with ``def fn(req: Request, body)`` (Request
    annotation under a different param name) also satisfies the
    contract — slowapi's request lookup also accepts an annotated
    Request param regardless of name."""
    @ratelimit("5/minute")
    def annotated_alt(req: Request, body: dict):
        return {"ok": True}

    assert callable(annotated_alt)


def test_940_decoration_accepts_kwargs_passthrough() -> None:
    """#940: ``**kwargs`` could absorb a ``request=`` kwarg at call
    time — the static check can't statically disprove the contract,
    so it falls through to the request-time check rather than
    refusing to decorate."""
    @ratelimit("5/minute")
    def with_kwargs(**kwargs):  # type: ignore[no-untyped-def]
        return {"ok": True}

    assert callable(with_kwargs)


# ----------------------------- semantics pins ----------------------


def test_rate_str_matches_env_var_shape(tmp_path: Path) -> None:
    """The decorator's rate-string argument follows the same syntax
    as ``PARBAKED_RATELIMIT_*`` env vars — same slowapi/limits parser
    on both sides. ``"3/minute"`` is window-based, IP-keyed, same as
    ``PARBAKED_RATELIMIT_SIGNUP=3/minute``.
    """
    config = ParbakedConfig(ratelimit_global="1000/minute")
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    router = APIRouter()

    @router.post("/threes")
    @ratelimit("3/minute")
    def threes(request: Request) -> dict:
        return {"ok": True}

    app.include_router(router)
    client = TestClient(app)

    statuses = [client.post("/threes").status_code for _ in range(4)]
    assert statuses == [200, 200, 200, 429], statuses


def test_per_app_isolation(tmp_path: Path) -> None:
    """Two parbaked apps in the same process must get independent
    rate-limit buckets — pins the #793 Lift 6 per-app contract
    (``app.state.parbaked.limiter`` is per-app, not module-level).

    Apply the same decorator + rate string in BOTH apps; burn the
    bucket on App A; App B should still serve fresh.
    """
    config_a = ParbakedConfig(ratelimit_global="1000/minute")
    app_a = FastAPI()
    Parbaked(
        app_a,
        config=config_a,
        secrets_file=tmp_path / "a.parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'a.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    config_b = ParbakedConfig(ratelimit_global="1000/minute")
    app_b = FastAPI()
    Parbaked(
        app_b,
        config=config_b,
        secrets_file=tmp_path / "b.parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'b.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    def _register(target_app: FastAPI) -> None:
        router = APIRouter()

        @router.post("/x")
        @ratelimit("2/minute")
        def x(request: Request) -> dict:
            return {"ok": True}

        target_app.include_router(router)

    _register(app_a)
    _register(app_b)
    client_a = TestClient(app_a)
    client_b = TestClient(app_b)

    # Burn the bucket on A.
    assert client_a.post("/x").status_code == 200
    assert client_a.post("/x").status_code == 200
    assert client_a.post("/x").status_code == 429
    # B's bucket is independent.
    assert client_b.post("/x").status_code == 200
    assert client_b.post("/x").status_code == 200
