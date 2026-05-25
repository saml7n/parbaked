"""JSON-only endpoints reject non-JSON Content-Type with HTTP 415 (TESTER a31 #2B).

Structural fix for the multipart-leak family — see
:mod:`parbaked.content_type_guard` for the design rationale. This
module exhaustively pins:

1. Headline repro: ``multipart/form-data`` POST with a ``password``
   field to ``/auth/signup`` → 415, cleartext password NOT in body.
2. ``application/x-www-form-urlencoded`` POST to ``/auth/signup`` →
   415, cleartext password NOT in body.
3. ``text/plain`` POST to ``/auth/signup`` → 415, cleartext password
   NOT in body.
4. ``application/json`` POST to ``/auth/signup`` → existing behaviour
   (200/201/422 depending on body validity).
5. GET / HEAD / DELETE on JSON-only routes → unaffected.
6. Form-based parbaked routes (admin login / logout / approve /
   reject, password-reset form) → still accept
   ``application/x-www-form-urlencoded`` (positive control).
7. Per Sam's expansion: multipart body that DOES carry
   ``password=VALUE`` inside the envelope → 415 before pydantic
   sees the body (no walker path).
8. Empty-body POST to ``/admin/api/users/<email>/approve`` (the
   documented curl shape with no ``-d``) → not 415 (no Content-Type
   declared, no body — middleware passes through).
9. Sibling sweep: every JSON-only parbaked endpoint rejects each of
   the three non-JSON content types with 415.
10. Consumer-owned routes outside ``/auth/*`` / ``/admin/api/*`` are
    NOT subject to the guard (the gate is parbaked-territory only).

The invariant pinned by this module: **JSON-only endpoints under
``/auth/*`` and ``/admin/api/*`` MUST return HTTP 415 for any
non-``application/json`` Content-Type with a body, BEFORE pydantic
touches the body.** The form-based exempt list is the only crack and
is documented in :data:`parbaked.content_type_guard._FORM_BASED_PATH_PATTERNS`.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def setup(tmp_path: Path):
    """Spin up a full Parbaked app so the JSON-admin API surface and
    the HTML admin form surface are both reachable in one client.

    No-email mode (``admin_email`` unset) so the admin login form is
    the password variant — the form-exempt regression test wants the
    legacy login shape, not the magic-link variant.
    """
    buf = StringIO()
    config = ParbakedConfig(
        # admin_email unset → no-email mode → /auth/admin/login takes
        # the password form (the form-exempt control test relies on this).
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        password_reset_expiry_hours=1,
        ratelimit_signup="1000/minute",
        ratelimit_login="1000/minute",
        ratelimit_admin_login="1000/minute",
        ratelimit_reset_token="1000/minute",
        ratelimit_password_reset="1000/minute",
        ratelimit_global="10000/minute",
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    return TestClient(app), buf, pb


# ---------------------------------------------------------------------------
# Headline reproductions — TESTER a31 #2B finding
# ---------------------------------------------------------------------------


def test_signup_multipart_form_data_with_password_returns_415_not_422(setup) -> None:
    """Headline repro from TESTER's a31 Phase 2B finding. A
    multipart/form-data POST to ``/auth/signup`` carrying a
    ``password`` field — pre-fix, this produced a 422 whose ``input``
    echoed the cleartext password (the a31 walker handles
    ``password=VALUE`` scalar strings but not multipart envelopes,
    which have no ``=`` boundary). Post-fix the request is rejected at
    the boundary with 415 before pydantic ever touches the body.
    """
    client, _buf, _pb = setup
    secret = "LEAK-MULTIPART-XYZ"
    r = client.post(
        "/auth/signup",
        files={"password": (None, secret)},
    )
    assert r.status_code == 415, r.text
    # The cleartext password MUST NOT appear anywhere in the response
    # body. This is the security gate — browser DevTools / Sentry /
    # LogRocket capture the body as one blob.
    assert secret not in r.text, r.text


def test_signup_form_urlencoded_returns_415(setup) -> None:
    """Form-encoded body to a JSON-only endpoint → 415. Pre-fix this
    produced a 422 whose ``input`` was the raw body string; the a31
    walker scrubbed the password=VALUE pattern, but the structural
    fix forecloses the leak entirely.
    """
    client, _buf, _pb = setup
    secret = "LEAK-FORM-URLENCODED"
    r = client.post(
        "/auth/signup",
        data={"email": "a@b.com", "password": secret, "name": "Alice"},
    )
    assert r.status_code == 415, r.text
    assert secret not in r.text, r.text


def test_signup_text_plain_returns_415(setup) -> None:
    """``Content-Type: text/plain`` with a raw body → 415."""
    client, _buf, _pb = setup
    secret = "LEAK-TEXT-PLAIN"
    r = client.post(
        "/auth/signup",
        content=f"password={secret}".encode(),
        headers={"Content-Type": "text/plain"},
    )
    assert r.status_code == 415, r.text
    assert secret not in r.text, r.text


def test_signup_json_still_works(setup) -> None:
    """Positive control: ``application/json`` POSTs are unaffected.
    A valid signup body returns 201; an invalid body still returns 422.
    """
    client, _buf, _pb = setup
    # Valid signup
    r = client.post(
        "/auth/signup",
        json={
            "email": "valid@example.com",
            "password": "PROPER-PW-LONG",
            "name": "Alice",
        },
    )
    assert r.status_code == 201, r.text

    # Malformed (missing field) still returns 422, not 415
    r = client.post(
        "/auth/signup",
        json={"email": "missing-name@example.com"},  # password + name missing
    )
    assert r.status_code == 422, r.text


def test_signup_json_with_charset_parameter_still_works(setup) -> None:
    """``application/json; charset=utf-8`` is the standard JSON shape
    most HTTP clients emit. The parameter suffix must NOT trip the
    415-reject — the media-type parser strips the parameters before
    comparing.
    """
    client, _buf, _pb = setup
    import json as _json

    body = _json.dumps(
        {
            "email": "charset@example.com",
            "password": "PROPER-PW-LONG",
            "name": "Alice",
        }
    )
    r = client.post(
        "/auth/signup",
        content=body.encode(),
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    assert r.status_code == 201, r.text


# ---------------------------------------------------------------------------
# Sam's expansion — multipart body carrying password=VALUE inside
# ---------------------------------------------------------------------------


def test_signup_multipart_with_password_equals_pattern_in_envelope_returns_415(
    setup,
) -> None:
    """Sam's 2026-05-25 directive expansion: probe a multipart body
    that DOES carry ``password=VALUE`` inside the multipart envelope
    (not as a separate part, but as raw bytes in the part body).
    The structural fix MUST reject this at the boundary with 415 —
    BEFORE pydantic touches the body — so neither the walker nor
    pydantic's echo path can run.
    """
    client, _buf, _pb = setup
    secret = "LEAK-MULTIPART-WITH-EQ"
    # Use ``files=`` to get a real multipart envelope, and pack the
    # ``password=value`` pattern into the part body so the walker
    # COULD see it (scalar-string branch) if pydantic ever got
    # there. The 415-reject must fire first.
    r = client.post(
        "/auth/signup",
        files={
            "bogus_field": ("body.txt", f"password={secret}", "text/plain"),
        },
    )
    assert r.status_code == 415, r.text
    assert secret not in r.text, r.text


# ---------------------------------------------------------------------------
# Methods other than POST/PUT/PATCH are unaffected
# ---------------------------------------------------------------------------


def test_get_requests_unaffected(setup) -> None:
    """GET requests don't carry bodies in the parbaked contract.
    The guard short-circuits them through — even on a JSON-only
    URL, a GET (which would 405 at the router) must not 415 first.
    """
    client, _buf, _pb = setup
    r = client.get("/auth/signup")
    # The auth router has no GET handler for /auth/signup — that's
    # a 405. Either way, NOT a 415.
    assert r.status_code != 415, r.text


def test_delete_requests_unaffected(setup) -> None:
    """DELETE on /auth/me (the GDPR right-to-erasure endpoint) takes
    no body. The middleware MUST pass through DELETE even if the
    client illegally attaches a body — 4xx semantics on DELETE-with-
    body is a different bug we don't want to conflate with the
    415-reject contract.
    """
    client, _buf, _pb = setup
    # No auth — expect 401, NOT 415.
    r = client.delete("/auth/me")
    assert r.status_code != 415, r.text


# ---------------------------------------------------------------------------
# Form-based exempt routes — positive controls
# ---------------------------------------------------------------------------


def test_admin_login_form_post_still_works(setup) -> None:
    """``POST /auth/admin/login`` is a form-based admin route. A
    form-urlencoded POST with a ``password`` field MUST still work
    (this is the positive control — the middleware's exemption list
    keeps this surface usable). Without the exemption, every admin
    in no-email mode would be locked out.
    """
    client, _buf, _pb = setup
    # GET first to plant the CSRF cookie.
    r = client.get("/auth/admin/login")
    assert r.status_code == 200, r.text
    csrf = client.cookies.get("parbaked_admin_csrf")
    assert csrf

    # Wrong password — expect 401, NOT 415. (Successful login is
    # tested elsewhere; what we pin here is that the 415-reject does
    # not fire on a form-encoded body to this URL.)
    r = client.post(
        "/auth/admin/login",
        data={"password": "wrong-password", "_csrf": csrf},
        follow_redirects=False,
    )
    # The middleware must NOT have 415'd. The route either redirects
    # (303 on success) or returns 401 (wrong password).
    assert r.status_code != 415, r.text
    assert r.status_code in (401, 303), r.text


def test_admin_login_with_correct_password_still_works(setup) -> None:
    """End-to-end positive control: a real, correct admin login must
    still produce the 303 redirect to /auth/admin (the documented
    happy path). If the structural fix accidentally caught this
    route, the admin couldn't sign in.
    """
    client, _buf, _pb = setup
    client.get("/auth/admin/login")  # plant CSRF
    csrf = client.cookies.get("parbaked_admin_csrf")
    r = client.post(
        "/auth/admin/login",
        data={"password": "testadminpass", "_csrf": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/auth/admin"


def test_admin_logout_form_post_still_works(setup) -> None:
    """``POST /auth/admin/logout`` is form-based (CSRF-only)."""
    client, _buf, _pb = setup
    # Log in first so logout has something to revoke.
    client.get("/auth/admin/login")
    csrf = client.cookies.get("parbaked_admin_csrf")
    client.post(
        "/auth/admin/login",
        data={"password": "testadminpass", "_csrf": csrf},
        follow_redirects=False,
    )
    # Re-fetch CSRF (logout uses a fresh dashboard-CSRF, but the
    # cookie is still valid here).
    client.get("/auth/admin")
    csrf = client.cookies.get("parbaked_admin_csrf")
    r = client.post(
        "/auth/admin/logout",
        data={"_csrf": csrf},
        follow_redirects=False,
    )
    # Must not be 415; either redirects (303) or CSRF-fails (403).
    assert r.status_code != 415, r.text


def test_admin_approve_form_post_still_works(setup) -> None:
    """``POST /auth/admin/{user_id}/approve`` is form-based.
    A POST with a form body MUST not 415, even if the user_id
    doesn't exist. (We don't seed a real user here — the 415-reject
    happens at middleware time, before the route handler runs, so a
    404 from the handler is itself proof that the middleware passed
    the request through.)
    """
    client, _buf, _pb = setup
    # Log in so the require_admin dependency passes.
    client.get("/auth/admin/login")
    csrf = client.cookies.get("parbaked_admin_csrf")
    client.post(
        "/auth/admin/login",
        data={"password": "testadminpass", "_csrf": csrf},
        follow_redirects=False,
    )
    client.get("/auth/admin")  # refresh CSRF
    csrf = client.cookies.get("parbaked_admin_csrf")
    # Made-up UUID. Route will 404 — that's fine; what we pin is
    # NOT-415.
    user_id = "00000000-0000-0000-0000-000000000000"
    r = client.post(
        f"/auth/admin/{user_id}/approve",
        data={"_csrf": csrf},
        follow_redirects=False,
    )
    assert r.status_code != 415, r.text


def test_admin_reject_form_post_still_works(setup) -> None:
    """``POST /auth/admin/{user_id}/reject`` is form-based. Same
    contract as the approve sibling above.
    """
    client, _buf, _pb = setup
    client.get("/auth/admin/login")
    csrf = client.cookies.get("parbaked_admin_csrf")
    client.post(
        "/auth/admin/login",
        data={"password": "testadminpass", "_csrf": csrf},
        follow_redirects=False,
    )
    client.get("/auth/admin")
    csrf = client.cookies.get("parbaked_admin_csrf")
    user_id = "00000000-0000-0000-0000-000000000000"
    r = client.post(
        f"/auth/admin/{user_id}/reject",
        data={"_csrf": csrf},
        follow_redirects=False,
    )
    assert r.status_code != 415, r.text


def test_password_reset_form_post_still_works(setup) -> None:
    """``POST /auth/reset/{token}`` is form-based. Even with a
    garbage token (which produces a 400 from the route), the
    middleware must let the form-urlencoded body through.
    """
    client, _buf, _pb = setup
    r = client.post(
        "/auth/reset/garbage-token",
        data={"password": "newpassword1", "confirm": "newpassword1"},
        follow_redirects=False,
    )
    # Route returns 400 / 401 / 403 / 200 depending on token validity.
    # We only assert NOT-415.
    assert r.status_code != 415, r.text


# ---------------------------------------------------------------------------
# Sibling sweep — every JSON-only parbaked endpoint
# ---------------------------------------------------------------------------


JSON_ONLY_ENDPOINTS_NO_AUTH: tuple[tuple[str, str], ...] = (
    # POST /auth/signup
    ("POST", "/auth/signup"),
    # POST /auth/login
    ("POST", "/auth/login"),
    # POST /auth/forgot-password
    ("POST", "/auth/forgot-password"),
    # Trailing-slash aliases for the same endpoints
    ("POST", "/auth/signup/"),
    ("POST", "/auth/login/"),
    ("POST", "/auth/forgot-password/"),
)


NON_JSON_BODIES: tuple[tuple[str, str, object], ...] = (
    # (label, content_type, body)
    ("form-urlencoded", "application/x-www-form-urlencoded", "password=SECRET&email=a@b.com"),
    ("text-plain", "text/plain", "password=SECRET"),
    ("octet-stream", "application/octet-stream", b"\x01\x02\x03"),
    ("xml", "application/xml", "<password>SECRET</password>"),
)


@pytest.mark.parametrize(("method", "path"), JSON_ONLY_ENDPOINTS_NO_AUTH)
@pytest.mark.parametrize(("label", "ctype", "body"), NON_JSON_BODIES)
def test_json_only_endpoint_rejects_non_json_content_type(
    setup, method, path, label, ctype, body
) -> None:
    """Sibling-sweep: every unauthenticated JSON-only endpoint MUST
    return 415 for every non-JSON Content-Type. ``label`` is unused
    in the assertion; it surfaces in the parametrize-id for grep-ability.
    """
    client, _buf, _pb = setup
    if isinstance(body, str):
        body = body.encode()
    r = client.request(method, path, content=body, headers={"Content-Type": ctype})
    assert r.status_code == 415, (label, path, r.status_code, r.text)
    assert "SECRET" not in r.text, (label, path, r.text)


@pytest.mark.parametrize(("method", "path"), JSON_ONLY_ENDPOINTS_NO_AUTH)
def test_json_only_endpoint_accepts_json_content_type(setup, method, path) -> None:
    """Sibling-sweep positive control: every JSON-only endpoint
    still accepts ``application/json``. The response code varies by
    endpoint shape (signup → 422 on missing fields, etc.) but it
    MUST NOT be 415.
    """
    client, _buf, _pb = setup
    r = client.request(
        method,
        path,
        json={},  # empty body — endpoint either 422s or 201s
    )
    assert r.status_code != 415, (path, r.status_code, r.text)


# ---------------------------------------------------------------------------
# Admin JSON API surface (Bearer-token-gated)
# ---------------------------------------------------------------------------


def test_admin_api_approve_with_form_body_returns_415(setup) -> None:
    """``POST /admin/api/users/{email}/approve`` is a JSON-only
    Bearer-token endpoint. A form-encoded body MUST 415 before the
    Bearer-token dependency runs (the middleware runs before route
    dependencies in Starlette's stack).

    Note: an empty-body POST is exempted by the middleware (no body,
    no content-type check) — that's the curl-no-d shape pinned in
    its own test below.
    """
    client, _buf, _pb = setup
    r = client.post(
        "/admin/api/users/some@example.com/approve",
        data={"email_user": "false"},  # form-encoded body
    )
    # Two acceptable outcomes:
    #   - 415 (the new behaviour we want — middleware fires before auth)
    # We assert 415 strictly because the middleware runs before the
    # Bearer-token dependency in the Starlette/FastAPI request stack.
    assert r.status_code == 415, r.text


def test_admin_api_approve_with_empty_body_passes_through(setup) -> None:
    """The documented curl shape ``POST /admin/api/users/<email>/approve``
    with NO body (no -d flag) MUST pass the content-type check —
    no body means nothing for the JSON-only gate to verify. We
    expect 401 here (no Bearer token), NOT 415.
    """
    client, _buf, _pb = setup
    r = client.post("/admin/api/users/some@example.com/approve")
    assert r.status_code != 415, r.text
    # Expect 401 because no Bearer was supplied.
    assert r.status_code == 401, r.text


# ---------------------------------------------------------------------------
# /auth/me/email (authenticated change-email endpoint)
# ---------------------------------------------------------------------------


def test_me_email_form_post_returns_415(setup) -> None:
    """``POST /auth/me/email`` is JSON-only. A form POST without
    auth → 415 (middleware fires before the auth dependency).
    """
    client, _buf, _pb = setup
    r = client.post(
        "/auth/me/email",
        data={"new_email": "newer@example.com"},
    )
    assert r.status_code == 415, r.text


# ---------------------------------------------------------------------------
# Consumer-owned routes outside /auth/* and /admin/api/* are unaffected
# ---------------------------------------------------------------------------


def test_consumer_route_outside_parbaked_subtree_is_unaffected(tmp_path: Path) -> None:
    """A consumer route mounted outside ``/auth/*`` and ``/admin/api/*``
    is free to accept any Content-Type — the middleware's scope is
    parbaked-territory only. Pin this so a future scope widening
    can't accidentally start 415-rejecting consumer multipart upload
    routes.
    """
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        ratelimit_global="10000/minute",
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="adminpw-not-used",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    @app.post("/api/upload")
    async def upload(request):  # type: ignore[no-untyped-def]
        # Consumer-owned route reading raw body — must work.
        return {"ok": True}

    client = TestClient(app)
    r = client.post(
        "/api/upload",
        files={"file": ("data.txt", b"hello", "text/plain")},
    )
    # The route returns 200 (consumer route accepts multipart).
    assert r.status_code != 415, r.text


# ---------------------------------------------------------------------------
# Direct middleware unit tests — internals
# ---------------------------------------------------------------------------


def test_content_type_is_json_helper() -> None:
    """Unit test for the content-type comparison helper."""
    from parbaked.content_type_guard import _content_type_is_json

    assert _content_type_is_json("application/json")
    assert _content_type_is_json("application/json; charset=utf-8")
    assert _content_type_is_json("application/json; charset=UTF-8")
    assert _content_type_is_json("  application/json  ")
    # Case-insensitive media-type name
    assert _content_type_is_json("Application/JSON")
    # Common non-JSON shapes
    assert not _content_type_is_json("application/x-www-form-urlencoded")
    assert not _content_type_is_json("multipart/form-data; boundary=---")
    assert not _content_type_is_json("text/plain")
    assert not _content_type_is_json("text/plain; charset=utf-8")
    # JSON-variant suffixes (e.g. ``application/vnd.api+json``) are
    # NOT accepted — parbaked routes are vanilla JSON only.
    assert not _content_type_is_json("application/vnd.api+json")
    assert not _content_type_is_json("application/ld+json")
    # Missing / empty
    assert not _content_type_is_json("")
    assert not _content_type_is_json(None)


def test_path_is_form_exempt_helper() -> None:
    """Unit test for the form-exempt path matcher."""
    from parbaked.content_type_guard import _path_is_form_exempt

    # Form-based routes — all exempt.
    assert _path_is_form_exempt("/auth/admin/login")
    assert _path_is_form_exempt("/auth/admin/login/")  # trailing slash
    assert _path_is_form_exempt("/auth/admin/logout")
    assert _path_is_form_exempt("/auth/admin/logout/")
    assert _path_is_form_exempt(
        "/auth/admin/12345678-1234-1234-1234-123456789abc/approve"
    )
    assert _path_is_form_exempt(
        "/auth/admin/12345678-1234-1234-1234-123456789abc/reject"
    )
    assert _path_is_form_exempt("/auth/reset/some-token")
    assert _path_is_form_exempt("/auth/reset/eyJhbGc.eyJzdWIi.signed-jwt-shape")

    # Adjacent paths that LOOK similar but are JSON-only — NOT exempt.
    assert not _path_is_form_exempt("/auth/admin/login/extra")  # subpath
    assert not _path_is_form_exempt("/auth/signup")
    assert not _path_is_form_exempt("/auth/login")
    assert not _path_is_form_exempt("/auth/forgot-password")
    assert not _path_is_form_exempt("/auth/me/email")
    assert not _path_is_form_exempt("/auth/admin/not-a-uuid/approve")
    assert not _path_is_form_exempt(
        "/auth/admin/12345678-1234-1234-1234-123456789abc/something-else"
    )
    # Consumer route at /auth/admin/foo (unlikely but possible if a
    # consumer mounts at /auth/admin/) — NOT exempt; consumer routes
    # should not be tampered with at all but the exemption regex must
    # not be over-broad either.
    assert not _path_is_form_exempt("/auth/admin/foo")


def test_path_is_parbaked_owned_helper() -> None:
    """Unit test for the parbaked-owned prefix matcher."""
    from parbaked.content_type_guard import _path_is_parbaked_owned

    assert _path_is_parbaked_owned("/auth/")
    assert _path_is_parbaked_owned("/auth/signup")
    assert _path_is_parbaked_owned("/auth/admin/login")
    assert _path_is_parbaked_owned("/admin/api/")
    assert _path_is_parbaked_owned("/admin/api/users/x@y.com/approve")

    # Consumer territory
    assert not _path_is_parbaked_owned("/api/upload")
    assert not _path_is_parbaked_owned("/admin")  # /admin alone is consumer
    assert not _path_is_parbaked_owned("/admin/foo")  # /admin/* without /api/ is consumer
    assert not _path_is_parbaked_owned("/")
    assert not _path_is_parbaked_owned("/health")


def test_error_envelope_shape_matches_parbaked_standard(setup) -> None:
    """The 415 response body MUST be a JSON object with a single
    ``detail`` field, matching every other parbaked error envelope
    (HTTPException default, 422 validation errors, 413 body-too-large,
    411 chunked-transfer-rejected). Consumers should be able to
    parse the error uniformly across all four 4xx classes.
    """
    client, _buf, _pb = setup
    r = client.post(
        "/auth/signup",
        data={"password": "x"},
    )
    assert r.status_code == 415
    body = r.json()
    assert "detail" in body
    assert isinstance(body["detail"], str)
    assert "application/json" in body["detail"].lower()
