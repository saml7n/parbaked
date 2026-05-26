"""API contract tests for the OpenAPI schema (#186).

Pins down three deliverables of "API contract polish":

* ``/openapi.json`` exposes the consumer's ``app_name`` as ``info.title``
  and the parbaked package version as ``info.version`` — not FastAPI's
  default "FastAPI" / "0.1.0".
* Routes that raise :class:`HTTPException` declare their error codes
  via ``responses=`` so OpenAPI consumers can see the contract
  (signup → 429, login → 401 / 403 / 429, ``/me`` → 401, etc.). Signup
  intentionally does NOT declare 409 — the duplicate-email branch
  returns the same 201 + SignupResponse shape as a fresh signup (#179)
  so the API can't be used to enumerate existing accounts.
* Rate-limited routes return ``X-RateLimit-*`` headers — slowapi's
  ``headers_enabled=True`` is wired in ``install_rate_limiting``.

Sibling test files (``test_create_app_stable.py``, ``test_ratelimit.py``,
``test_auth_flow.py``) cover behaviour. This one specifically guards the
on-wire contract that external consumers depend on.
"""

from __future__ import annotations

import os
from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from parbaked import __version__ as parbaked_version
from parbaked import runtime
from parbaked.email import ConsoleEmail

# ----------------------------- create_app fixture -----------------------------


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    """Clean cwd + env + module-level active instance per test.

    Mirrors ``test_create_app_stable.py`` so the OpenAPI assertions
    survive parallel test runs without leaking secrets into another
    suite's environment.
    """
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)
    runtime._reset_for_tests()
    yield
    runtime._reset_for_tests()


def _build_app(tmp_path: Path, app_name: str = "Test App", env: str = "development"):
    """Build a kernel app the same way ``parbaked dev`` does, but with
    a known ``app_name`` so we can assert the OpenAPI title.

    ``env`` defaults to development so the existing tests keep their
    relaxed prod-secret semantics. Tests that need production behaviour
    (e.g. ``/docs`` disabled) pass ``env="production"``.
    """
    from parbaked import ParbakedConfig

    # Production mode is incompatible with admin_email + ConsoleEmail
    # (Parbaked refuses to boot to avoid silent admin-mail misdelivery
    # via stdout — see #194). The openapi/docs tests don't exercise
    # any email path, so we just drop admin_email when building in
    # production. ``http://`` app_urls only log a warning in prod, but
    # https is closer to the production-typical config.
    config_kwargs: dict = dict(
        env=env,
        app_name=app_name,
        app_url="https://testserver" if env == "production" else "http://testserver",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        # #902: prod-mode floor on approval_token_secret is now >=48 chars;
        # this fixture is reused for both dev and prod builds so it must
        # clear the higher bar.
        approval_token_secret="test-approval-secret-at-least-48-bytes-long-padd",
        # Loose so the rate-limit-headers test still gets headers before
        # tripping the bucket on the first request.
        ratelimit_signup="100/minute",
        ratelimit_login="100/minute",
        ratelimit_global="10000/minute",
    )
    if env != "production":
        config_kwargs["admin_email"] = "admin@example.com"
    config = ParbakedConfig(**config_kwargs)
    return runtime.create_app(
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )


# ----------------------------- info.title / version --------------------------


def test_openapi_info_title_matches_app_name(tmp_path: Path) -> None:
    """``info.title`` is set from ``config.app_name`` — not "FastAPI"."""
    app = _build_app(tmp_path, app_name="My PoC")
    client = TestClient(app)
    spec = client.get("/openapi.json").json()
    assert spec["info"]["title"] == "My PoC"


def test_openapi_info_version_matches_parbaked_version(tmp_path: Path) -> None:
    """``info.version`` tracks ``parbaked.__version__`` — not "0.1.0"."""
    app = _build_app(tmp_path)
    client = TestClient(app)
    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == parbaked_version


def test_openapi_info_has_description(tmp_path: Path) -> None:
    """``info.description`` is set (FastAPI leaves it empty by default).

    Light sanity check — the exact copy can drift, but it must reference
    the consumer's app name so the Swagger UI banner isn't generic.
    """
    app = _build_app(tmp_path, app_name="Coolio")
    spec = TestClient(app).get("/openapi.json").json()
    desc = spec["info"].get("description", "")
    assert "Coolio" in desc


# ----------------------------- documented error responses --------------------


def test_signup_declares_422(tmp_path: Path) -> None:
    """Signup has a request body — FastAPI auto-declares 422. Pin it so
    a future refactor doesn't accidentally drop the body validation that
    powers it."""
    app = _build_app(tmp_path)
    spec = TestClient(app).get("/openapi.json").json()
    responses = spec["paths"]["/auth/signup"]["post"]["responses"]
    assert "422" in responses


def test_signup_declares_429_not_409(tmp_path: Path) -> None:
    """Signup declares 429 (rate limit) but NOT 409 — the duplicate-email
    branch returns the same 201 + SignupResponse as a fresh signup so the
    endpoint can't be used to enumerate existing accounts (#179). 409
    would re-introduce the enumeration vector at the OpenAPI contract
    layer even if it never actually fires."""
    app = _build_app(tmp_path)
    spec = TestClient(app).get("/openapi.json").json()
    responses = spec["paths"]["/auth/signup"]["post"]["responses"]
    assert "429" in responses
    assert "409" not in responses


def test_login_declares_401_and_403_and_429(tmp_path: Path) -> None:
    """Login can fail with 401 (bad creds), 403 (unverified / inactive)
    or 429 (rate limit) — all declared in the OpenAPI ``responses``."""
    app = _build_app(tmp_path)
    spec = TestClient(app).get("/openapi.json").json()
    responses = spec["paths"]["/auth/login"]["post"]["responses"]
    assert "401" in responses
    assert "403" in responses
    assert "429" in responses


def test_me_declares_401(tmp_path: Path) -> None:
    """``GET /auth/me`` is auth-gated — declares 401 so generated clients
    treat the unauth branch as a documented response, not an undefined
    500-ish blob."""
    app = _build_app(tmp_path)
    spec = TestClient(app).get("/openapi.json").json()
    responses = spec["paths"]["/auth/me"]["get"]["responses"]
    assert "401" in responses


def test_documented_error_responses_use_detail_shape(tmp_path: Path) -> None:
    """The error body shape is FastAPI's HTTPException default:
    ``{"detail": "..."}``. Pin that so a future ``ErrorResponse`` rename
    doesn't silently break downstream client codegen."""
    app = _build_app(tmp_path)
    spec = TestClient(app).get("/openapi.json").json()

    # Resolve the $ref the response points at, then assert the schema
    # has a ``detail`` string field. We pick login's 401 because signup's
    # 409 was retired in #179 (no-enumeration).
    login_401 = spec["paths"]["/auth/login"]["post"]["responses"]["401"]
    schema_ref = login_401["content"]["application/json"]["schema"]["$ref"]
    schema_name = schema_ref.rsplit("/", 1)[-1]
    schema = spec["components"]["schemas"][schema_name]
    assert "detail" in schema["properties"]
    assert schema["properties"]["detail"]["type"] == "string"


# ----------------------------- rate-limit headers ---------------------------


# ----------------------------- /docs gating (#220) ---------------------------


def test_docs_endpoints_404_in_production(tmp_path: Path) -> None:
    """``/docs`` + ``/redoc`` leak the full route surface to anonymous
    viewers. Disabled in production (#220). Pin so a future refactor
    doesn't accidentally re-enable them.
    """
    app = _build_app(tmp_path, env="production")
    client = TestClient(app)
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404


def test_docs_endpoints_200_in_development(tmp_path: Path) -> None:
    """The flip side: dev gets both endpoints because the explorer-driven
    iteration workflow depends on them. Without this, a future change
    that disables docs unconditionally would silently break the
    standard `parbaked dev` story."""
    app = _build_app(tmp_path, env="development")
    client = TestClient(app)
    assert client.get("/docs").status_code == 200
    assert client.get("/redoc").status_code == 200


def test_signup_response_has_rate_limit_headers(tmp_path: Path) -> None:
    """slowapi emits ``X-RateLimit-Limit`` / ``-Remaining`` / ``-Reset``
    when ``headers_enabled=True``. The kernel sets that in
    ``install_rate_limiting`` — verify it actually reaches the wire."""
    app = _build_app(tmp_path)
    client = TestClient(app)
    r = client.post(
        "/auth/signup",
        json={
            "email": "rl@example.com",
            "name": "RL",
            "password": "correcthorsebatterystaple",
        },
    )
    assert r.status_code == 201, r.text
    # slowapi sets these only on rate-limited endpoints; signup is one.
    header_names = {h.lower() for h in r.headers}
    assert "x-ratelimit-limit" in header_names
    assert "x-ratelimit-remaining" in header_names
    assert "x-ratelimit-reset" in header_names
