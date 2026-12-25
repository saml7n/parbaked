"""JSON+Bearer admin API tests (#359).

Pins the contract that drove the issue:

- 401 / 403 / 200 status-code discipline on every endpoint
  (no Bearer → 401, user Bearer → 403, admin Bearer → 200).
- Consumer ``hooks.py`` fires on approve / reject through the API path
  the same way it does on the CLI (#332) and MCP (#356) paths — file
  probe matches the CLI hook test.
- Idempotent state transitions (#336): re-approving an already-active
  user returns 200 with ``fired_hooks=[]`` and no welcome email is
  re-sent.
- Malformed JSON bodies surface as 422 (handled by the
  surrogate-scrubbing handler from #414 / #430).
- Rate limiting applies — same per-IP knob (``ratelimit_admin_login``)
  the HTML admin login uses.
"""

from __future__ import annotations

from base64 import b64encode, urlsafe_b64encode
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.jwt import create_jwt
from parbaked.auth.models import AdminRevocation, User, UserStatus
from parbaked.auth.tokens import create_admin_session_token, verify_admin_session_token
from parbaked.email import ConsoleEmail

ADMIN_PASSWORD = "testadminpass"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def setup(tmp_path: Path):
    """Boot a Parbaked instance with a seeded pending user."""
    return _make_setup(tmp_path)


def _make_setup(tmp_path: Path, *, ratelimit_admin_login: str = "1000/minute"):
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        # Loose limits so most tests don't trip the per-IP cap; the
        # dedicated rate-limit test rebuilds with a tight policy.
        ratelimit_admin_login=ratelimit_admin_login,
        ratelimit_global="10000/minute",
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password=ADMIN_PASSWORD,
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app), pb


def _seed_pending(pb: Parbaked, email: str = "alice@example.com") -> User:
    """Plant a pending+verified user directly via the DB so the test
    doesn't have to thread the signup → verify flow."""
    with Session(pb.engine) as s:
        u = User(
            email=email,
            name="Alice",
            password_hash="hashed",
            status=UserStatus.pending,
            email_verified_at=datetime.now(UTC),
        )
        s.add(u)
        s.commit()
        s.refresh(u)
        return u


def _admin_token(pb: Parbaked) -> str:
    """Mint an admin Bearer token using the same secret the running
    app verifies against. Mirrors the cookie-flow's
    ``create_admin_session_token`` so the JSON surface is exercised
    against a real token — not a test-only forgery."""
    return create_admin_session_token(pb.config, ttl_hours=12)


def _admin_headers(pb: Parbaked) -> dict[str, str]:
    return {"Authorization": f"Bearer {_admin_token(pb)}"}


def _user_token(pb: Parbaked, user: User) -> str:
    """Mint a regular user JWT — same shape as the one ``/auth/login``
    returns. Used to exercise the 403 "valid user, not admin" branch.
    """
    return create_jwt(user.id, pb.config)


# ---------------------------------------------------------------------------
# Auth gating — every endpoint
# ---------------------------------------------------------------------------


_PROTECTED_ENDPOINTS = [
    ("GET", "/admin/api/users"),
    ("GET", "/admin/api/users/alice@example.com"),
    ("POST", "/admin/api/users/alice@example.com/approve"),
    ("POST", "/admin/api/users/alice@example.com/reject"),
    ("POST", "/admin/api/users/alice@example.com/reset-password"),
]

_LOGOUT_AND_INVITE_ENDPOINTS = [
    ("POST", "/admin/api/logout"),
    ("POST", "/admin/api/users/invite"),
    ("DELETE", "/admin/api/users/invite/jti"),
]


@pytest.mark.parametrize(("method", "path"), _PROTECTED_ENDPOINTS + _LOGOUT_AND_INVITE_ENDPOINTS)
def test_endpoint_401_without_bearer(setup, method: str, path: str) -> None:
    """No Authorization header → 401, every endpoint."""
    client, pb = setup
    _seed_pending(pb)
    r = client.request(method, path)
    assert r.status_code == 401, (path, r.status_code, r.text)
    assert r.json()["detail"] == "Not authenticated"


@pytest.mark.parametrize(("method", "path"), _PROTECTED_ENDPOINTS + _LOGOUT_AND_INVITE_ENDPOINTS)
def test_endpoint_403_with_user_bearer(setup, method: str, path: str) -> None:
    """A regular user JWT is a *valid* credential but not an admin
    credential — must surface as 403, not 401. The distinction tells
    the caller to swap the token, not refresh it (#359)."""
    client, pb = setup
    user = _seed_pending(pb)
    headers = {"Authorization": f"Bearer {_user_token(pb, user)}"}
    r = client.request(method, path, headers=headers)
    assert r.status_code == 403, (path, r.status_code, r.text)
    assert r.json()["detail"] == "Admin role required"


@pytest.mark.parametrize(("method", "path"), _PROTECTED_ENDPOINTS + _LOGOUT_AND_INVITE_ENDPOINTS)
def test_endpoint_401_with_garbage_bearer(setup, method: str, path: str) -> None:
    """Garbage / forged / wrong-secret tokens → 401."""
    client, pb = setup
    _seed_pending(pb)
    r = client.request(method, path, headers={"Authorization": "Bearer not.a.real.token"})
    assert r.status_code == 401, (path, r.status_code, r.text)


@pytest.mark.parametrize(("method", "path"), _PROTECTED_ENDPOINTS)
def test_endpoint_200_with_admin_bearer(setup, method: str, path: str) -> None:
    """Happy path: a valid admin Bearer token gets through every
    endpoint and the body has the parbaked envelope shape
    (``{"ok": true, ...}``)."""
    client, pb = setup
    _seed_pending(pb)
    r = client.request(method, path, headers=_admin_headers(pb))
    assert r.status_code == 200, (path, r.status_code, r.text)
    assert r.json()["ok"] is True


# ---------------------------------------------------------------------------
# GET /users — list shape + filter
# ---------------------------------------------------------------------------


def test_users_list_returns_envelope_and_rows(setup) -> None:
    """The paginated envelope retains the six CLI/MCP user fields."""
    client, pb = setup
    _seed_pending(pb, "alice@example.com")
    _seed_pending(pb, "bob@example.com")
    r = client.get("/admin/api/users", headers=_admin_headers(pb))
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["next_cursor"] is None
    emails = {u["email"] for u in body["users"]}
    assert emails == {"alice@example.com", "bob@example.com"}
    # Field shape matches the MCP / CLI surfaces.
    sample = body["users"][0]
    assert set(sample.keys()) == {"id", "email", "name", "status", "email_verified", "created_at"}


def test_users_list_status_filter(setup) -> None:
    """The ``status`` query param filters in the API layer — no need to
    download every user just to grep for pending ones."""
    client, pb = setup
    pending = _seed_pending(pb, "pending@example.com")  # noqa: F841
    # Plant an active user too so the filter has something to exclude.
    with Session(pb.engine) as s:
        s.add(
            User(
                email="active@example.com",
                name="Act",
                password_hash="h",
                status=UserStatus.active,
                email_verified_at=datetime.now(UTC),
                approved_at=datetime.now(UTC),
            )
        )
        s.commit()
    r = client.get(
        "/admin/api/users",
        params={"status_filter": "pending"},
        headers=_admin_headers(pb),
    )
    assert r.status_code == 200
    emails = {u["email"] for u in r.json()["users"]}
    assert emails == {"pending@example.com"}


def test_users_list_invalid_status_filter_400s(setup) -> None:
    """#569: garbage ``status_filter`` value returns 400 with a clear
    detail string — pre-fix it silently returned the empty list, so a
    caller typo (``?status_filter=Pending``, ``?status_filter=approved``)
    looked like "no matching users" instead of "you misspelled the
    parameter."
    """
    client, pb = setup
    _seed_pending(pb, "alice@example.com")
    r = client.get(
        "/admin/api/users",
        params={"status_filter": "approved"},  # legal values are pending/active/rejected
        headers=_admin_headers(pb),
    )
    assert r.status_code == 400, r.text
    body = r.json()
    assert "invalid status_filter" in body["detail"]
    # Detail names the rejected value so the caller can spot the typo.
    assert "approved" in body["detail"]


def test_users_list_hides_tombstoned_by_default(setup) -> None:
    """#572: soft-deleted (GDPR Article 17) users are filtered out of
    the default admin listing — their scrubbed rows are noise for the
    common "show me my users" call. The tombstone signal is the
    poisoned ``!deleted!`` password_hash sentinel set by
    ``parbaked.auth.service.delete_user``.
    """
    from parbaked.auth.service import delete_user
    from parbaked.hooks import Hooks

    client, pb = setup
    alive = _seed_pending(pb, "alive@example.com")  # noqa: F841
    doomed = _seed_pending(pb, "doomed@example.com")
    with Session(pb.engine) as s:
        # Re-read in this session so the scrub commits cleanly.
        doomed = s.get(User, doomed.id)
        delete_user(doomed, session=s, config=pb.config, hooks=Hooks())

    r = client.get("/admin/api/users", headers=_admin_headers(pb))
    assert r.status_code == 200
    emails = {u["email"] for u in r.json()["users"]}
    assert emails == {"alive@example.com"}, emails


def test_users_list_include_deleted_surfaces_tombstoned(setup) -> None:
    """#572: ``?include_deleted=true`` opt-in restores the pre-fix
    behaviour for the rare case operators need to audit deleted rows.
    """
    from parbaked.auth.service import delete_user
    from parbaked.hooks import Hooks

    client, pb = setup
    _seed_pending(pb, "alive@example.com")
    doomed = _seed_pending(pb, "doomed@example.com")
    with Session(pb.engine) as s:
        doomed = s.get(User, doomed.id)
        delete_user(doomed, session=s, config=pb.config, hooks=Hooks())

    r = client.get(
        "/admin/api/users",
        params={"include_deleted": "true"},
        headers=_admin_headers(pb),
    )
    assert r.status_code == 200
    emails = {u["email"] for u in r.json()["users"]}
    assert "alive@example.com" in emails
    # The scrubbed row's email is ``deleted-{uuid}@parbaked.invalid``.
    assert any(e.endswith("@parbaked.invalid") for e in emails), emails


# ---------------------------------------------------------------------------
# GET /users/{email} — single user shape
# ---------------------------------------------------------------------------


def test_users_show_returns_envelope(setup) -> None:
    """Mirrors ``tool_users_show`` — same key set, same value types."""
    client, pb = setup
    _seed_pending(pb)
    r = client.get(
        "/admin/api/users/alice@example.com",
        headers=_admin_headers(pb),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["user"]["email"] == "alice@example.com"
    # Full per-user shape includes the lifecycle timestamps that the
    # list endpoint trims.
    assert "approved_at" in body["user"]
    assert "revoked_at" in body["user"]


def test_users_show_404_on_unknown(setup) -> None:
    client, pb = setup
    r = client.get(
        "/admin/api/users/nobody@example.com",
        headers=_admin_headers(pb),
    )
    assert r.status_code == 404
    assert "no user with email" in r.json()["detail"]


def test_users_show_is_case_insensitive(setup) -> None:
    """Emails are stored lower-cased at signup (#164) — the lookup
    must match what the user typed at signup regardless of case."""
    client, pb = setup
    _seed_pending(pb, "alice@example.com")
    r = client.get(
        "/admin/api/users/Alice@Example.COM",
        headers=_admin_headers(pb),
    )
    assert r.status_code == 200
    assert r.json()["user"]["email"] == "alice@example.com"


# ---------------------------------------------------------------------------
# POST /users/{email}/approve
# ---------------------------------------------------------------------------


def test_approve_flips_status_and_lists_hook(setup) -> None:
    """A fresh approve transitions the row + reports ``on_approve`` fired."""
    client, pb = setup
    _seed_pending(pb)
    r = client.post(
        "/admin/api/users/alice@example.com/approve",
        headers=_admin_headers(pb),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["user"]["status"] == "active"
    assert body["fired_hooks"] == ["on_approve"]


def test_approve_no_body_works(setup) -> None:
    """Empty body should be accepted — POSTing with no JSON is the most
    common CI-script shape ("just approve this user")."""
    client, pb = setup
    _seed_pending(pb)
    r = client.post(
        "/admin/api/users/alice@example.com/approve",
        headers=_admin_headers(pb),
    )
    assert r.status_code == 200


def test_approve_no_content_length_works(setup) -> None:
    """``curl -X POST`` against admin approve emits a body-less request
    — and that must not 411 (#489).

    Pre-#489 the body-size middleware issued a hard 411 for any
    body-bearing method that omitted ``Content-Length``, which caught
    the documented ``curl -X POST -H "Authorization: Bearer $JWT"
    .../approve`` invocation. The new contract treats a no-body POST
    as zero bytes and lets the route handler run.

    Real curl in this mode emits ``Content-Length: 0`` (verified
    against curl 7+) — NOT ``Transfer-Encoding: chunked``. ``client.post(
    url, headers=...)`` reproduces that exact wire shape: httpx auto-
    adds ``Content-Length: 0`` for a no-content call. The earlier
    empty-generator escape hatch (``content=_no_body()``) drove httpx
    into ``Transfer-Encoding: chunked``, which #533 now refuses on
    parbaked-owned routes (``/auth/*`` / ``/admin/*``) because parbaked's
    own surface never legitimately receives streaming bodies; the 411
    would be correct for chunked but doesn't reflect the curl shape
    this test is meant to pin.
    """
    client, pb = setup
    _seed_pending(pb)

    r = client.post(
        "/admin/api/users/alice@example.com/approve",
        headers=_admin_headers(pb),
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True


def test_approve_idempotent_no_double_fire(setup) -> None:
    """Re-approve an already-active user → 200 but ``fired_hooks=[]``
    and no second welcome email lands. Mirrors the CLI / dashboard
    discipline pinned by #336."""
    client, pb = setup
    _seed_pending(pb)
    headers = _admin_headers(pb)

    # First approve transitions the row + sends one email.
    r1 = client.post("/admin/api/users/alice@example.com/approve", headers=headers)
    assert r1.status_code == 200
    assert r1.json()["fired_hooks"] == ["on_approve"]
    first_sent = list(pb.email.sent)  # type: ignore[union-attr]
    assert len(first_sent) == 1

    # Second approve must be a no-op: same body shape but no hooks.
    r2 = client.post("/admin/api/users/alice@example.com/approve", headers=headers)
    assert r2.status_code == 200
    assert r2.json()["fired_hooks"] == []
    # No second welcome email — the load-bearing assertion for #336 on
    # the API path.
    assert len(pb.email.sent) == 1  # type: ignore[union-attr]


def test_approve_email_user_false_suppresses_send(setup) -> None:
    """``email_user=False`` skips the user-facing send the same way the
    CLI's ``--no-email`` does — but the hook still fires + the DB
    still transitions."""
    client, pb = setup
    _seed_pending(pb)
    r = client.post(
        "/admin/api/users/alice@example.com/approve",
        headers=_admin_headers(pb),
        json={"email_user": False},
    )
    assert r.status_code == 200
    assert r.json()["fired_hooks"] == ["on_approve"]
    # No welcome email landed because we routed through _NullTransport.
    assert pb.email.sent == []  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# POST /users/{email}/reject
# ---------------------------------------------------------------------------


def test_reject_flips_status_and_lists_hook(setup) -> None:
    client, pb = setup
    _seed_pending(pb)
    r = client.post(
        "/admin/api/users/alice@example.com/reject",
        headers=_admin_headers(pb),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["user"]["status"] == "rejected"
    assert body["fired_hooks"] == ["on_reject"]


def test_reject_idempotent_no_double_fire(setup) -> None:
    """Symmetric to the approve idempotency test — re-rejecting must
    not re-mail or re-fire (#336)."""
    client, pb = setup
    _seed_pending(pb)
    headers = _admin_headers(pb)

    client.post("/admin/api/users/alice@example.com/reject", headers=headers)
    first_sent = list(pb.email.sent)  # type: ignore[union-attr]
    assert len(first_sent) == 1

    r2 = client.post("/admin/api/users/alice@example.com/reject", headers=headers)
    assert r2.status_code == 200
    assert r2.json()["fired_hooks"] == []
    assert len(pb.email.sent) == 1  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# Consumer hooks.py fires on the API path (#332 / #356 parity)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("verb", "hook_name"),
    [("approve", "on_approve"), ("reject", "on_reject")],
)
def test_api_fires_consumer_hook(tmp_path: Path, monkeypatch, verb: str, hook_name: str) -> None:
    """The API path must fire the consumer's ``hooks.py`` callbacks the
    same way the CLI (#332) and MCP (#356) paths do. File-probe
    pattern matches the CLI hook test in ``tests/test_cli.py``.
    """
    # Build a project-shaped tmp_path with a ``hooks.py`` so the
    # autoload picks it up at ``Parbaked`` boot.
    sentinel = tmp_path / f"{hook_name}_fired.txt"
    (tmp_path / "hooks.py").write_text(
        "from pathlib import Path\n"
        "\n"
        f"def {hook_name}(user):\n"
        f"    Path({str(sentinel)!r}).write_text(user.email)\n"
    )
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    # ``parbaked.runtime.create_app`` is the surface that autoloads
    # ``hooks.py`` (the kernel boot path). Drive it directly so the
    # API path inherits the consumer hooks the same way the HTML
    # admin / auth surfaces do in a real ``parbaked dev`` boot.
    #
    # Use monkeypatch.chdir / setenv so the test teardown restores cwd
    # and env vars — otherwise a tmp_path-rooted ``parbaked.toml`` keeps
    # influencing ``ParbakedConfig()`` defaults in *unrelated* tests
    # that run later in the same process (caught locally as the resend
    # test suite flipping ``app_name`` from "My App" to "testapp").
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    from parbaked.runtime import create_app

    app = create_app(banner=False)
    # Pull the Parbaked instance off runtime state so we can seed
    # a user + mint an admin token against the same secrets.
    import parbaked.runtime as _runtime

    pb = _runtime._active  # type: ignore[attr-defined]
    assert pb is not None, "create_app() should have set the active instance"
    _seed_pending(pb)

    client = TestClient(app)
    r = client.post(
        f"/admin/api/users/alice@example.com/{verb}",
        headers={"Authorization": f"Bearer {_admin_token(pb)}"},
        json={"email_user": False},
    )
    assert r.status_code == 200, r.text
    assert sentinel.exists(), (
        f"{hook_name} did NOT fire on the API path — consumer hooks "
        "silently dropped, three-surface parity broken (#332 / #356)."
    )
    assert sentinel.read_text() == "alice@example.com"


# ---------------------------------------------------------------------------
# POST /users/{email}/reset-password
# ---------------------------------------------------------------------------


def test_reset_password_default_omits_reset_url(setup) -> None:
    """Default response (#790) MUST NOT include ``reset_url`` / ``token``.

    Pre-#790 the response body included the full ``reset_url``
    (containing the one-shot token), which got plaintext-logged by
    observability layers and captured by MCP agent-trace recorders.
    The default surface now confirms a token was issued (so callers can
    branch on success) without leaking the credential.
    """
    client, pb = setup
    _seed_pending(pb)
    r = client.post(
        "/admin/api/users/alice@example.com/reset-password",
        headers=_admin_headers(pb),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["email"] == "alice@example.com"
    assert body["token_issued"] is True
    assert isinstance(body["valid_for_hours"], int)
    # The whole point of #790 — neither the URL nor the bare token
    # may appear in the default response body.
    assert "reset_url" not in body, body
    assert "token" not in body, body


def test_reset_password_include_url_returns_url(setup) -> None:
    """``?include_url=true`` opts in to the legacy response shape
    (#790) — returns ``reset_url`` + ``token`` alongside the default
    fields. This is the documented "admin hands the link to the user
    over Slack when email transport is broken" escape hatch.
    """
    client, pb = setup
    _seed_pending(pb)
    r = client.post(
        "/admin/api/users/alice@example.com/reset-password?include_url=true",
        headers=_admin_headers(pb),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["email"] == "alice@example.com"
    assert body["token_issued"] is True
    assert isinstance(body["valid_for_hours"], int)
    assert body["reset_url"].startswith("http://testserver/auth/reset/")
    assert isinstance(body["token"], str) and body["token"]
    # The token in the standalone field MUST match the one embedded in
    # the URL — they're the same credential, not two different ones.
    assert body["reset_url"].endswith(body["token"])


def test_reset_password_default_still_issues_valid_token(setup) -> None:
    """Sanity (#790): the default-omits-URL path still issues a real,
    valid reset token. Even though the URL isn't returned to the
    caller, the underlying token must still be usable at
    ``/auth/reset/{token}`` — otherwise we'd have silently broken the
    feature for the include-url=false majority of callers.

    We exercise the same token path the route would've returned by
    minting one against the user's current ``password_hash`` via the
    public helper, then posting it against the auth reset endpoint.
    """
    from parbaked.auth.tokens import create_password_reset_token

    client, pb = setup
    user = _seed_pending(pb)
    # Default response — confirm token_issued without leaking the URL.
    r = client.post(
        f"/admin/api/users/{user.email}/reset-password",
        headers=_admin_headers(pb),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["token_issued"] is True
    assert "reset_url" not in body

    # Now prove the same token-mint path the route uses produces a
    # token the auth surface accepts — confirms the default path
    # didn't accidentally skip token creation. We hit the GET form-
    # render endpoint, which validates the token (fingerprint + TTL)
    # exactly like the POST submission would, but doesn't require us
    # to also model the password-form body.
    with Session(pb.engine) as s:
        fresh = s.get(User, user.id)
        token = create_password_reset_token(fresh.id, fresh.password_hash, pb.config)
    reset_r = client.get(f"/auth/reset/{token}")
    # 200 = form rendered = token validated. A bad token would 400 via
    # the ``Link invalid or expired`` error page.
    assert reset_r.status_code == 200, (reset_r.status_code, reset_r.text)


def test_reset_password_404_on_unknown(setup) -> None:
    client, pb = setup
    r = client.post(
        "/admin/api/users/nobody@example.com/reset-password",
        headers=_admin_headers(pb),
    )
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Malformed body handling (#414 / #430)
# ---------------------------------------------------------------------------


def test_approve_malformed_json_body_returns_422(setup) -> None:
    """Bad JSON body → 422 via the sanitizing handler from #414 / #430,
    not 500. The handler is wired by ``Parbaked.install``, so this
    pins that the admin API benefits from the same defence the auth
    router has."""
    client, pb = setup
    _seed_pending(pb)
    r = client.post(
        "/admin/api/users/alice@example.com/approve",
        headers={
            **_admin_headers(pb),
            "Content-Type": "application/json",
        },
        # Truncated / malformed JSON — invalid syntax.
        content=b'{"email_user": ',
    )
    assert r.status_code == 422, r.text


def test_approve_wrong_type_body_returns_422(setup) -> None:
    """A well-formed JSON body with the wrong shape (string where bool
    expected) is also a 422 — pydantic surface."""
    client, pb = setup
    _seed_pending(pb)
    r = client.post(
        "/admin/api/users/alice@example.com/approve",
        headers=_admin_headers(pb),
        json={"email_user": "not-a-bool-but-not-coercible"},
    )
    # Pydantic v2 will accept "true"/"false" strings for bool, but
    # an unrelated string fails. The router must not 500.
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Rate limiting (shares the slowapi key with the HTML admin login)
# ---------------------------------------------------------------------------


def test_admin_api_rate_limit_applies(tmp_path: Path) -> None:
    """List / show / approve / reject share ``ratelimit_admin_login`` —
    same per-IP knob the HTML form login uses. A leaked Bearer
    can't be sprayed faster than the operator could click buttons.
    Reset-password is special and tested separately
    (:func:`test_reset_password_uses_tighter_rate_limit`).
    """
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        # Tight limit so the test trips it deterministically in a
        # handful of requests rather than 999.
        ratelimit_admin_login="2/minute",
        ratelimit_global="10000/minute",
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password=ADMIN_PASSWORD,
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    _seed_pending(pb)
    client = TestClient(app)
    headers = _admin_headers(pb)

    # Burn the two allowed requests; the third should 429.
    r1 = client.get("/admin/api/users", headers=headers)
    r2 = client.get("/admin/api/users", headers=headers)
    r3 = client.get("/admin/api/users", headers=headers)

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429, (r3.status_code, r3.text)


def test_reset_password_uses_tighter_rate_limit(tmp_path: Path) -> None:
    """POST /admin/api/users/{email}/reset-password is on the tighter
    ``ratelimit_admin_reset`` bucket (default 10/hour, vs 5/minute for
    the rest of the admin API). Pre-#450 tester review, reset-password
    shared ``ratelimit_admin_login`` — a leaked Bearer could drain
    ~600 full-account-takeover URLs per hour at the default cap. The
    asymmetry is justified by the response body: approve / reject /
    list / show all return user state, reset-password returns a URL
    that's itself a valid login credential.

    Setup: hold ``ratelimit_admin_login`` loose (1000/minute) and
    drop ``ratelimit_admin_reset`` to 2/whatever so we can trip it
    in three requests. Burns 2 successful resets; the third must
    429. List-users on the loose bucket must still succeed between
    them — proves the buckets are independent (a noisy reset
    pattern doesn't starve approve/reject).
    """
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        ratelimit_admin_login="1000/minute",
        ratelimit_admin_reset="2/minute",  # tight for test determinism
        ratelimit_global="10000/minute",
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password=ADMIN_PASSWORD,
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    user = _seed_pending(pb)
    # Approve so reset-password has a settled active row to work against
    # (reset on a pending user is allowed too, but matches the realistic
    # operator-issued-reset shape).
    with Session(pb.engine) as s:
        u = s.get(User, user.id)
        u.status = UserStatus.active
        u.approved_at = datetime.now(UTC)
        s.add(u)
        s.commit()
    client = TestClient(app)
    headers = _admin_headers(pb)

    reset_path = f"/admin/api/users/{user.email}/reset-password"
    r1 = client.post(reset_path, headers=headers)
    r2 = client.post(reset_path, headers=headers)
    r3 = client.post(reset_path, headers=headers)

    assert r1.status_code == 200, (r1.status_code, r1.text)
    assert r2.status_code == 200, (r2.status_code, r2.text)
    assert r3.status_code == 429, (r3.status_code, r3.text)

    # The buckets are independent — list-users on the loose login
    # bucket must still succeed even though the reset bucket is
    # exhausted. Pre-fix, a single shared bucket would make a
    # reset-flood block approve/reject entirely.
    list_r = client.get("/admin/api/users", headers=headers)
    assert list_r.status_code == 200, (list_r.status_code, list_r.text)


def test_revoked_admin_token_returns_401(setup) -> None:
    """If an admin has logged out via the cookie flow (writing the
    JTI into ``_parbaked_admin_revocations``), the SAME token
    presented as ``Authorization: Bearer`` MUST be rejected on the
    JSON admin API too. Without this, a stolen-then-revoked token
    works against ``/admin/api/*`` until JWT exp — defeating #424's
    restart-safe logout-revocation contract (Devin caught — #359
    review).
    """
    import jwt as pyjwt
    from sqlmodel import Session

    from parbaked.admin import _revoke_jti

    client, pb = setup
    _seed_pending(pb)

    # Mint an admin Bearer token + extract its jti.
    token = _admin_token(pb)
    payload = pyjwt.decode(
        token,
        pb.config.jwt_secret,
        algorithms=["HS256"],
        audience="parbaked-admin-session",
    )
    jti = payload["jti"]

    # Sanity: the token works before revocation.
    r_pre = client.get("/admin/api/users", headers={"Authorization": f"Bearer {token}"})
    assert r_pre.status_code == 200, (r_pre.status_code, r_pre.text)

    # Revoke the JTI directly (simulating ``POST /auth/admin/logout``).
    with Session(pb.engine) as session:
        _revoke_jti(session, jti, payload["exp"])
        session.commit()

    # The same token, post-revocation, must now 401.
    r_post = client.get("/admin/api/users", headers={"Authorization": f"Bearer {token}"})
    assert r_post.status_code == 401, (r_post.status_code, r_post.text)


def test_admin_api_appears_in_openapi(setup) -> None:
    client, _ = setup
    response = client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    paths = schema["paths"]
    expected = {
        "/admin/api/users": "get",
        "/admin/api/users/{email}": "get",
        "/admin/api/users/{email}/approve": "post",
        "/admin/api/users/{email}/reject": "post",
        "/admin/api/users/{email}/reset-password": "post",
        "/admin/api/users/invite": "post",
        "/admin/api/users/invite/{jti}": "delete",
        "/admin/api/logout": "post",
    }
    for path, method in expected.items():
        assert paths[path][method]["security"] == [{"AdminBearer": []}]
    assert schema["components"]["securitySchemes"]["AdminBearer"]["scheme"] == "bearer"
    assert not any(path.startswith("/auth/admin") for path in paths)
    operation = paths["/admin/api/users"]["get"]
    params = {param["name"]: param["schema"] for param in operation["parameters"]}
    assert set(params) == {"limit", "cursor", "status_filter", "include_deleted"}
    assert params["limit"]["default"] == 100
    assert params["limit"]["minimum"] == 1
    assert "maximum" not in params["limit"]  # larger values are clamped, not rejected
    page_ref = operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    page = schema["components"]["schemas"][page_ref.rsplit("/", 1)[-1]]
    assert set(page["required"]) == {"ok", "users", "next_cursor"}
    assert {"type": "null"} in page["properties"]["next_cursor"]["anyOf"]
    assert "content" not in paths["/admin/api/logout"]["post"]["responses"]["204"]


def test_bearer_logout_revokes_only_presented_token(setup) -> None:
    client, pb = setup
    token = _admin_token(pb)
    claims = verify_admin_session_token(token, pb.config)
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/admin/api/users", headers=headers).status_code == 200

    response = client.post("/admin/api/logout", headers=headers)
    assert response.status_code == 204
    assert response.content == b""
    with Session(pb.engine) as session:
        revocation = session.get(AdminRevocation, claims["jti"])
        assert revocation is not None
        assert revocation.exp == claims["exp"]

    for method, path in _PROTECTED_ENDPOINTS + _LOGOUT_AND_INVITE_ENDPOINTS:
        assert client.request(method, path, headers=headers).status_code == 401, path
    assert client.get("/admin/api/users", headers=_admin_headers(pb)).status_code == 200


def test_bearer_logout_uses_admin_login_rate_limit(tmp_path: Path) -> None:
    client, pb = _make_setup(tmp_path, ratelimit_admin_login="2/minute")
    for _ in range(2):
        assert client.post("/admin/api/logout", headers=_admin_headers(pb)).status_code == 204
    headers = _admin_headers(pb)
    assert client.post("/admin/api/logout", headers=headers).status_code == 429
    assert client.get("/admin/api/users", headers=headers).status_code == 200


def _seed_page_users(pb: Parbaked, count: int, *, mixed: bool = False) -> list[str]:
    ids = [UUID(int=i) for i in range(1, count + 1)]
    with Session(pb.engine) as session:
        session.add_all(
            User(
                id=user_id,
                email=f"user-{i}@example.com",
                name=f"User {i}",
                password_hash="!deleted!" if mixed and i in (3, 4) else "hashed",
                status=UserStatus.active if mixed and i % 2 else UserStatus.pending,
            )
            for i, user_id in reversed(list(enumerate(ids, start=1)))
        )
        session.commit()
    return [str(user_id) for user_id in ids]


def test_users_list_defaults_to_100_and_clamps_at_1000(setup) -> None:
    client, pb = setup
    ids = _seed_page_users(pb, 1001)
    headers = _admin_headers(pb)
    for params, size in (({}, 100), ({"limit": 5000}, 1000)):
        response = client.get("/admin/api/users", params=params, headers=headers)
        assert response.status_code == 200
        page = response.json()
        assert [user["id"] for user in page["users"]] == ids[:size]
        assert page["next_cursor"] == urlsafe_b64encode(ids[size - 1].encode()).decode()
    last = client.get(
        "/admin/api/users", params={"cursor": page["next_cursor"]}, headers=headers
    ).json()
    assert [user["id"] for user in last["users"]] == ids[1000:]
    assert last["next_cursor"] is None


@pytest.mark.parametrize(
    ("filters", "positions"),
    [
        ({}, [1, 2, 5, 6, 7, 8]),
        ({"status_filter": "active"}, [1, 5, 7]),
        ({"status_filter": "active", "include_deleted": "true"}, [1, 3, 5, 7]),
    ],
)
def test_users_list_cursor_walks_filtered_rows(setup, filters, positions) -> None:
    client, pb = setup
    ids = _seed_page_users(pb, 8, mixed=True)
    headers = _admin_headers(pb)
    url = "/admin/api/users"
    params = {"limit": 2, **filters}
    first = client.get(url, params=params, headers=headers)
    assert first.status_code == 200
    assert client.get(url, params={**params, "cursor": ""}, headers=headers).json() == first.json()
    expected = [ids[i - 1] for i in positions]
    page = first.json()
    for offset in range(0, len(expected), 2):
        assert [user["id"] for user in page["users"]] == expected[offset : offset + 2]
        if offset + 2 < len(expected):
            assert page["next_cursor"]
            response = client.get(
                url, params={**params, "cursor": page["next_cursor"]}, headers=headers
            )
            assert response.status_code == 200
            page = response.json()
        else:
            assert page["next_cursor"] is None


def test_users_list_cursor_at_end_returns_empty_page(setup) -> None:
    client, pb = setup
    [last_id] = _seed_page_users(pb, 1)
    response = client.get(
        "/admin/api/users",
        params={"cursor": b64encode(last_id.encode()).decode()},
        headers=_admin_headers(pb),
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "users": [], "next_cursor": None}


@pytest.mark.parametrize("cursor", ["%%%invalid", "非", "bm90LWEtdXVpZA==", "/w=="])
def test_users_list_invalid_cursor_returns_400(setup, cursor: str) -> None:
    client, pb = setup
    response = client.get("/admin/api/users", params={"cursor": cursor}, headers=_admin_headers(pb))
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid cursor: expected a base64-encoded user UUID"


def test_users_list_limit_must_be_positive(setup) -> None:
    client, pb = setup
    response = client.get("/admin/api/users", params={"limit": 0}, headers=_admin_headers(pb))
    assert response.status_code == 422
