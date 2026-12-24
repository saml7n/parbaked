"""CLI ↔ MCP ↔ HTTP-admin-API rejection parity for email-shape (#965, #981).

The structural lock for the #965 / #981 fixes. v1.4.1a5 shipped #934
("invalid-email-up-front") on the MCP surface only — the parallel CLI
verbs never got the same guard, AND ``tool_users_issue_reset`` (the
4th MCP tool) was missed by the original PR #957. #965 closed both the
CLI gap and the missed MCP tool by hoisting the predicate + envelope
into the shared ``parbaked.auth._email_shape`` helper. But #965's
"CLI/MCP parity" framing UNDER-SCOPED the real invariant: the JSON+
Bearer HTTP admin API (``/admin/api/users/{email}`` + .../approve /
.../reject / .../reset-password) was a THIRD email-input surface that
never adopted the helper, so a malformed ``{email}`` path-param fell
through to a misleading ``no user with email ...`` 404 instead of the
canonical rejection (#981).

The invariant this module now locks: EVERY email-input surface (CLI,
MCP, HTTP admin API) validates email shape via the SINGLE shared
``_email_shape`` helper and produces the SAME canonical rejection, so a
NEW (4th) surface that re-implements the check inline — or skips it —
fails the parity matrix instead of silently drifting.

For every malformed-email payload, every email-arg verb across ALL
THREE surfaces must produce an EQUIVALENT rejection:

- the error string core (``invalid email format: '<value>'``) is
  identical across CLI plain mode / CLI ``--json`` mode / MCP tool
  output / HTTP admin API JSON ``detail``;
- the failure lands on each surface's failure channel (stderr for CLI,
  ``ok=False`` dict for MCP, a 400 with ``detail`` for the HTTP API —
  matching the sibling ``invalid status_filter`` 400 in admin_api);
- the DB lookup is never reached — the canonical rejection is returned
  in place of the misleading ``no user with email '...'`` miss the
  pre-fix code produced.

The parity matrix is parametrized over

  ``(surface ∈ {cli_plain, cli_json, mcp, http}) × (verb ∈ {show,
  approve, reject, issue-reset}) × (payload ∈ representative malformed
  shapes)``

so adding a new payload OR a new verb extends coverage automatically.

This is the regression test PR #957 lacked AND that #965 under-scoped:
the three-surface matrix means a future 4th-surface email entrypoint
that doesn't go through the shared helper fails here.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session
from typer.testing import CliRunner

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth._email_shape import (
    SURROGATE_EMAIL_ERROR,
    email_shape_error_envelope,
)
from parbaked.auth.models import User, UserStatus
from parbaked.auth.tokens import create_admin_session_token
from parbaked.cli.main import app as cli_app
from parbaked.email import ConsoleEmail
from parbaked.mcp import server as mcp

runner = CliRunner()

# ANSI escape stripper — CLI plain-mode rejection goes through rich
# ``error()`` which colours the ✗ glyph. Tests assert against the
# unstyled body so the parity check doesn't accidentally turn into a
# styling pin.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub("", s)


# Representative malformed-email payloads. The MCP-side #934 tests
# (``test_934_users_show_rejects_invalid_email_shape``) pin the same
# shapes — re-using them here means the parity test catches a future
# divergence where the CLI's predicate drifts from the MCP's. Stays in
# sync via the shared ``parbaked.auth._email_shape`` helper.
MALFORMED_PAYLOADS = [
    "not-an-email",
    "@",
    "foo@",
    "@bar",
    "no-at-sign",
]


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch):
    """Tmp parbaked project + booted DB + one verified user.

    We need a real project so the ``require_in_project`` guard
    passes and the rejection envelope under test is the SHAPE guard,
    not the no-project guard. We seed one verified user so a
    well-formed (but absent) email could still reach the DB lookup —
    confirming the shape guard fires BEFORE that lookup.
    """
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'parbaked.db'}")
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    _sys_path_snapshot = list(sys.path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'parbaked.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    client = TestClient(app)
    client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "longenoughpassword",
        },
    )

    yield tmp_path

    sys.path[:] = _sys_path_snapshot
    sys.modules.pop("parbaked_consumer_hooks", None)


# -------------------- shared predicate --------------------


def test_shared_helper_is_single_source_of_truth() -> None:
    """The MCP tool's ``_email_shape_error``, the CLI's
    ``_reject_invalid_email_shape``, AND the HTTP admin API's
    ``_find_user_by_email`` ALL route through
    ``parbaked.auth._email_shape.email_shape_error_envelope`` — that's
    the structural lock that prevents the #934/#965/#981 drift from
    recurring. This test is a brittle import-pin on purpose: if a
    future PR re-implements any surface's check inline, this fails
    and forces the author to reconcile.
    """
    import inspect

    from parbaked import admin_api
    from parbaked.auth import _email_shape
    from parbaked.cli import users as cli_users
    from parbaked.mcp.tools import users as mcp_users

    # The shared module exports the canonical predicate + envelope.
    assert hasattr(_email_shape, "is_valid_email_shape")
    assert hasattr(_email_shape, "email_shape_error_envelope")

    # All three surfaces use the SAME helper module (not a local
    # re-impl). We check by exercising the envelope helper and asserting
    # the rejection string matches what each surface emits below.
    envelope = _email_shape.email_shape_error_envelope("not-an-email")
    assert envelope is not None
    assert envelope["ok"] is False
    assert envelope["error"] == "invalid email format: 'not-an-email'"

    # The CLI / MCP helpers exist and delegate.
    assert callable(cli_users._reject_invalid_email_shape)
    assert callable(mcp_users._email_shape_error)

    # The HTTP admin API's shared ``{email}`` resolver (#981) calls the
    # canonical envelope helper by name — source-level pin so an inline
    # re-implementation on the third surface is caught here too.
    admin_src = inspect.getsource(admin_api._find_user_by_email)
    assert "email_shape_error_envelope" in admin_src


def test_no_surface_reflects_caller_email_raw() -> None:
    """Source-level lock for the #965 → #981 → #994 missed-sibling chain.

    Each link in that chain fixed one raw ``{email}`` reflection and
    missed a sibling of the SAME invariant (#994 — the admin-API 404
    branch — was the third). The behavioural tests in this module pin
    the sites we already know about; this pin catches the NEXT one at
    authoring time: every f-string across the three error-emitting
    surface modules that interpolates the caller-supplied ``email``
    parameter must repr-escape it (``{email!r}``), so a malformed or
    control-character payload can never be reflected verbatim.

    The pin walks the AST rather than grepping text so it can't be
    fooled by comments, docstrings, or route-template strings like
    ``"/users/{email}"`` (not f-strings). DB-validated values
    (``{user.email}`` in CLI success output) are deliberately exempt —
    they are not caller-controlled reflection; the invariant is scoped
    to the parameter names each surface binds the caller's input to
    (``email`` on the users surfaces, ``recipient`` on ``email test``).

    #998 grew the family to a 4th module (``parbaked.cli.email`` — the
    ``email test`` verb). Per the PM ruling on that finding, this
    module list MUST grow with the family: a 5th email-taking surface
    that reflects its caller value raw fails here at authoring time.
    """
    import ast
    import inspect

    from parbaked import admin_api
    from parbaked.cli import email as cli_email
    from parbaked.cli import users as cli_users
    from parbaked.mcp.tools import users as mcp_users

    caller_email_names = {"email", "recipient"}
    offenders: list[str] = []
    for mod in (admin_api, cli_users, cli_email, mcp_users):
        tree = ast.parse(inspect.getsource(mod))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.FormattedValue)
                and isinstance(node.value, ast.Name)
                and node.value.id in caller_email_names
                and node.conversion != ord("r")
            ):
                offenders.append(f"{mod.__name__}:{node.lineno}")
    assert not offenders, (
        "caller-supplied email value reflected without !r (the #994 invariant) at: "
        + ", ".join(offenders)
    )


# -------------------- MCP parity (4 tools × N payloads) --------------------


@pytest.mark.parametrize("payload", MALFORMED_PAYLOADS)
@pytest.mark.parametrize(
    "verb,tool",
    [
        ("show", mcp.tool_users_show),
        ("approve", mcp.tool_users_approve),
        ("reject", lambda e: mcp.tool_users_reject(e, no_email=True)),
        ("issue-reset", mcp.tool_users_issue_reset),
    ],
)
def test_mcp_tool_rejects_malformed_email_shape(
    project_dir: Path, verb: str, tool, payload: str
) -> None:
    """All 4 ``tool_users_*`` tools must return the canonical
    ``invalid email format: '<value>'`` envelope on malformed input.

    Pre-#965, ``tool_users_issue_reset`` was missed by #957 — the 4th
    tool reached the DB lookup and surfaced ``no user with email``
    instead. The parametrize over all 4 tools is the structural pin.
    """
    result = tool(payload)
    assert result["ok"] is False, (verb, payload, result)
    assert result["error"] == f"invalid email format: {payload!r}", (
        verb,
        payload,
        result,
    )
    # NOT the no-user miss message — that's the regression #965 closes.
    assert "no user with email" not in result["error"], (verb, payload, result)


# -------------------- CLI --json parity (4 verbs × N payloads) --------------------


@pytest.mark.parametrize("payload", MALFORMED_PAYLOADS)
@pytest.mark.parametrize(
    "verb,argv_tail",
    [
        ("show", ["--json"]),
        ("approve", ["--no-email", "--json"]),
        ("reject", ["--no-email", "--json"]),
        ("issue-reset", ["--json"]),
    ],
)
def test_cli_json_rejects_malformed_email_shape(
    project_dir: Path, verb: str, argv_tail: list[str], payload: str
) -> None:
    """All 4 CLI verbs in ``--json`` mode must emit the same
    rejection envelope MCP returns — same ``ok`` + same ``error``
    string. The shared helper guarantees byte-for-byte parity.

    Pre-#965, the CLI never got the #934 fix at all: a malformed
    payload reached ``_find_user`` and surfaced ``{"ok": false,
    "error": "no user with email 'not-an-email'"}`` — divergent from
    the MCP envelope. Now both produce ``invalid email format``.
    """
    argv = ["users", verb, payload, *argv_tail]
    result = runner.invoke(cli_app, argv)
    assert result.exit_code == 1, (verb, payload, result.output)
    # Envelope lands on stderr — the #510 contract for --json error
    # envelopes (stdout must stay parse-clean).
    last_stderr_line = _strip_ansi(result.stderr).strip().split("\n")[-1]
    payload_dict = json.loads(last_stderr_line)
    assert payload_dict == {
        "ok": False,
        "error": f"invalid email format: {payload!r}",
    }, (verb, payload, result.stderr)


# -------------------- CLI plain mode parity (4 verbs × N payloads) --------------------


@pytest.mark.parametrize("payload", MALFORMED_PAYLOADS)
@pytest.mark.parametrize(
    "verb,argv_tail",
    [
        ("show", []),
        ("approve", ["--no-email"]),
        ("reject", ["--no-email"]),
        ("issue-reset", []),
    ],
)
def test_cli_plain_rejects_malformed_email_shape(
    project_dir: Path, verb: str, argv_tail: list[str], payload: str
) -> None:
    """Plain-mode CLI rejection emits the same ``invalid email format``
    substring the MCP envelope carries, prefixed by the house ``✗``
    glyph. The substring parity is the contract — an agent matching
    on ``"invalid email format"`` resolves the same way against either
    surface in any mode.
    """
    argv = ["users", verb, payload, *argv_tail]
    result = runner.invoke(cli_app, argv)
    assert result.exit_code == 1, (verb, payload, result.output)
    combined = _strip_ansi(result.output + (result.stderr or ""))
    assert f"invalid email format: {payload!r}" in combined, (
        verb,
        payload,
        combined,
    )
    # NOT the no-user miss message — the regression #965 closes is
    # exactly this substring leaking when the real error was an argv
    # shape failure.
    assert "no user with email" not in combined, (verb, payload, combined)


# -------------------- DB-lookup-never-reached invariant --------------------


def test_malformed_email_never_reaches_db_lookup_cli(project_dir: Path, monkeypatch) -> None:
    """The shape guard MUST fire before any DB I/O — pinning the
    "boundary, not bleed" invariant the #604 / #716 / #934 family is
    built on.

    We monkeypatch ``open_session`` to raise; if any CLI verb tried to
    open a session despite the malformed argv, the test would surface
    that exception instead of the canonical rejection envelope.
    """
    from parbaked.cli import users as cli_users

    def _explode(*args, **kwargs):
        raise AssertionError("DB session opened despite malformed email arg")

    monkeypatch.setattr(cli_users, "open_session", _explode)

    for verb, argv_tail in [
        ("show", ["--json"]),
        ("approve", ["--no-email", "--json"]),
        ("reject", ["--no-email", "--json"]),
        ("issue-reset", ["--json"]),
    ]:
        result = runner.invoke(cli_app, ["users", verb, "not-an-email", *argv_tail])
        assert result.exit_code == 1, (verb, result.output)
        # Crucially: no AssertionError in the output — open_session
        # was never called.
        assert "DB session opened" not in (result.output + (result.stderr or "")), (
            verb,
            result.output,
            result.stderr,
        )


# ==================== HTTP admin API parity (#981) ====================
#
# The THIRD email-input surface. Pre-#981 the four ``/admin/api/users/
# {email}`` handlers called ``_find_user_by_email`` with NO shape guard,
# so a malformed ``{email}`` path-param fell through to a misleading
# ``no user with email ...`` 404 instead of the canonical
# ``invalid email format: '<value>'`` rejection the CLI + MCP emit.
# #981 routes all four through the shared helper → 400 with the same
# core message. These tests lock the third surface alongside CLI/MCP.


@pytest.fixture
def http_admin(tmp_path: Path):
    """Boot a real Parbaked app + admin Bearer headers + one seeded user.

    Mirrors ``tests/test_admin_api.py``'s setup. A seeded verified user
    means a well-formed-but-absent email could still reach the DB lookup
    — confirming the shape guard fires BEFORE that lookup (the 404 path
    only triggers for *valid* shapes).
    """
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        ratelimit_admin_login="1000/minute",
        ratelimit_admin_reset="1000/minute",
        ratelimit_global="10000/minute",
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'http.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    with Session(pb.engine) as s:
        s.add(
            User(
                email="alice@example.com",
                name="Alice",
                password_hash="hashed",
                status=UserStatus.pending,
                email_verified_at=datetime.now(UTC),
            )
        )
        s.commit()
    headers = {"Authorization": f"Bearer {create_admin_session_token(pb.config, ttl_hours=12)}"}
    return TestClient(app), headers


# (method, path-template) for each of the four ``{email}`` routes. The
# ``{email}`` placeholder is substituted with the raw payload; httpx
# percent-encodes the path segment so ``@`` / spaces ride through.
_HTTP_ROUTES = [
    ("show", "GET", "/admin/api/users/{email}"),
    ("approve", "POST", "/admin/api/users/{email}/approve"),
    ("reject", "POST", "/admin/api/users/{email}/reject"),
    ("issue-reset", "POST", "/admin/api/users/{email}/reset-password"),
]


@pytest.mark.parametrize("payload", MALFORMED_PAYLOADS)
@pytest.mark.parametrize("verb,method,path_tmpl", _HTTP_ROUTES)
def test_http_admin_api_rejects_malformed_email_shape(
    http_admin, verb: str, method: str, path_tmpl: str, payload: str
) -> None:
    """All four ``/admin/api/users/{email}`` routes must reject a
    malformed path-param with a 400 carrying the SAME canonical
    ``invalid email format: '<value>'`` core message CLI + MCP emit
    (#981). Byte-consistent with the MCP envelope's ``error`` field and
    the CLI's stderr envelope.
    """
    client, headers = http_admin
    path = path_tmpl.format(email=payload)
    r = client.request(method, path, headers=headers)
    assert r.status_code == 400, (verb, payload, r.status_code, r.text)
    detail = r.json()["detail"]
    # Same canonical core the MCP/CLI envelope carries, byte-for-byte.
    assert detail == f"invalid email format: {payload!r}", (verb, payload, detail)
    # NOT the misleading no-user 404 detail — the #981 regression is
    # exactly this leaking when the real error was a malformed argv.
    assert "no user with email" not in detail, (verb, payload, detail)


@pytest.mark.parametrize("verb,method,path_tmpl", _HTTP_ROUTES)
def test_http_admin_api_core_message_matches_other_surfaces(
    http_admin, verb: str, method: str, path_tmpl: str
) -> None:
    """The HTTP surface's rejection ``detail`` equals the shared
    helper's canonical envelope ``error`` string — the cross-surface
    parity assertion. If the admin API ever stops delegating to the
    shared helper, this drifts and fails.
    """
    from parbaked.auth._email_shape import email_shape_error_envelope

    client, headers = http_admin
    payload = "not-an-email"
    canonical = email_shape_error_envelope(payload)
    assert canonical is not None
    r = client.request(method, path_tmpl.format(email=payload), headers=headers)
    assert r.status_code == 400, (verb, r.text)
    assert r.json()["detail"] == canonical["error"], (verb, r.json())


def test_http_admin_api_no_raw_email_reflection(http_admin) -> None:
    """Phase 2G LOW (#981): a malformed path-param must not be reflected
    verbatim/unsanitised into the JSON body. The canonical message
    embeds the value via ``repr`` (the shared helper's ``!r``), which
    escapes control bytes / newlines — so a control-char or
    HTML-looking payload can't inject raw bytes into the ``detail``.

    We probe with an HTML-looking and a control-char payload and assert
    (a) the response is the structured 400 envelope, not the reflecting
    404, and (b) the raw control byte never appears verbatim in the
    body (it's escaped by ``repr``). The angle-bracket bytes ARE present
    (repr doesn't escape ``<>``), but the response is ``application/json``
    + ``X-Content-Type-Options: nosniff`` so there is no HTML render /
    XSS surface — consistent with CLI/MCP, which also repr the value.
    """
    client, headers = http_admin

    # Control char (newline) — the log-injection concern. We send it
    # PERCENT-ENCODED (``%0A``) so it survives httpx's own URL validation
    # and is decoded back to a raw 0x0A by the ASGI server before the
    # handler sees it. repr (the shared helper's ``!r``) then escapes it
    # to a literal ``\n`` two-char sequence, so the raw 0x0A byte must
    # NOT survive into the JSON ``detail``.
    r = client.get("/admin/api/users/bad%0Aline@x", headers=headers)
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "\n" not in detail, repr(detail)  # raw byte escaped, not reflected
    assert "\\n" in detail, repr(detail)  # escaped two-char form present
    # Not the reflecting 404 path.
    assert "no user with email" not in r.text, r.text
    # Content-type is JSON + nosniff (no HTML render surface), so even
    # the (repr-preserved) angle-bracket bytes of an HTML-looking payload
    # carry no XSS surface.
    assert r.headers["content-type"].startswith("application/json")
    assert r.headers.get("x-content-type-options") == "nosniff"

    # HTML-looking payload: repr does NOT escape ``<>`` (matching CLI/MCP
    # exactly — parity over paranoia), but the nosniff JSON response
    # means no browser HTML-render. Assert it lands on the structured
    # 400, not the reflecting 404.
    r2 = client.get("/admin/api/users/%3Cscript%3E@x.com", headers=headers)
    assert r2.status_code == 400, r2.text
    assert r2.json()["detail"] == "invalid email format: '<script>@x.com'", r2.json()
    assert "no user with email" not in r2.text, r2.text


# -------------------- surrogate-email TEXT parity (#983) --------------------
#
# #714/#727 added a surrogate-codepoint pre-guard to the MCP tools that
# emitted ``"email contains surrogate codepoints (not valid UTF-8)"``,
# while the CLI fell through to the generic ``"invalid email format:
# '...'"`` for the SAME lone-surrogate input — a CLI/MCP error-TEXT
# divergence on a path this parity test didn't cover. #983 folds the
# surrogate detection + canonical message into the shared
# ``email_shape_error_envelope`` helper so all surfaces emit the SAME,
# more-diagnostic surrogate message. These tests pin that:
#
#  (a) CLI + MCP produce byte-identical core text for a surrogate email;
#  (b) that text is the diagnostic surrogate string, DISTINCT from the
#      generic ``invalid email format`` used for non-surrogate malformed
#      input (so a consumer can still tell the two failure modes apart).

# A lone high surrogate (U+D800) in the local part — a valid Python str
# but not encodable to UTF-8. A real shell argv is always UTF-8 so the
# CLI can't receive this in practice, but the JSON-RPC MCP channel can;
# the parity contract still requires identical text if it ever does.
#
# ``SURROGATE_EMAIL_ERROR`` is imported from the shared helper at module
# top so this test fails loudly if the canonical wording is changed in
# only one place.
_SURROGATE_EMAIL = "\ud800@x.com"


def test_surrogate_message_is_distinct_from_generic_malformed() -> None:
    """The surrogate email yields the diagnostic surrogate message; a
    non-surrogate malformed email yields the generic ``invalid email
    format`` string. The two failure modes stay textually distinct.
    """
    surrogate_env = email_shape_error_envelope(_SURROGATE_EMAIL)
    assert surrogate_env == {"ok": False, "error": SURROGATE_EMAIL_ERROR}
    assert SURROGATE_EMAIL_ERROR == (
        "email contains surrogate codepoints (not valid UTF-8)"
    )

    generic_env = email_shape_error_envelope("not-an-email")
    assert generic_env == {
        "ok": False,
        "error": "invalid email format: 'not-an-email'",
    }
    # Distinct messages — a consumer can branch on which failure it hit.
    assert surrogate_env["error"] != generic_env["error"]
    assert "surrogate" not in generic_env["error"]
    assert "invalid email format" not in surrogate_env["error"]


@pytest.mark.parametrize(
    "verb,tool",
    [
        ("show", mcp.tool_users_show),
        ("approve", mcp.tool_users_approve),
        ("reject", lambda e: mcp.tool_users_reject(e, no_email=True)),
        ("issue-reset", mcp.tool_users_issue_reset),
    ],
)
def test_mcp_surrogate_email_emits_diagnostic_message(
    project_dir: Path, verb: str, tool
) -> None:
    """All 4 MCP tools reject a lone-surrogate email with the shared
    diagnostic surrogate message (no longer an inline MCP-only string).
    """
    result = tool(_SURROGATE_EMAIL)
    assert result["ok"] is False, (verb, result)
    assert result["error"] == SURROGATE_EMAIL_ERROR, (verb, result)


@pytest.mark.parametrize(
    "verb,argv_tail",
    [
        ("show", ["--json"]),
        ("approve", ["--no-email", "--json"]),
        ("reject", ["--no-email", "--json"]),
        ("issue-reset", ["--json"]),
    ],
)
def test_cli_json_surrogate_email_matches_mcp_text(
    project_dir: Path, verb: str, argv_tail: list[str]
) -> None:
    """CLI ``--json`` now emits the SAME surrogate message MCP does for
    a lone-surrogate email — the #983 text-parity fix. Byte-identical
    ``ok``/``error`` envelope.
    """
    argv = ["users", verb, _SURROGATE_EMAIL, *argv_tail]
    result = runner.invoke(cli_app, argv)
    assert result.exit_code == 1, (verb, result.output)
    last_stderr_line = _strip_ansi(result.stderr).strip().split("\n")[-1]
    payload_dict = json.loads(last_stderr_line)
    assert payload_dict == {
        "ok": False,
        "error": SURROGATE_EMAIL_ERROR,
    }, (verb, result.stderr)


@pytest.mark.parametrize(
    "verb,argv_tail",
    [
        ("show", []),
        ("approve", ["--no-email"]),
        ("reject", ["--no-email"]),
        ("issue-reset", []),
    ],
)
def test_cli_plain_surrogate_email_matches_mcp_text(
    project_dir: Path, verb: str, argv_tail: list[str]
) -> None:
    """Plain-mode CLI surfaces the same diagnostic surrogate substring
    MCP returns, prefixed by the house ✗ glyph — and NOT the generic
    ``invalid email format`` string.
    """
    argv = ["users", verb, _SURROGATE_EMAIL, *argv_tail]
    result = runner.invoke(cli_app, argv)
    assert result.exit_code == 1, (verb, result.output)
    combined = _strip_ansi(result.output + (result.stderr or ""))
    assert SURROGATE_EMAIL_ERROR in combined, (verb, combined)
    assert "invalid email format" not in combined, (verb, combined)
    assert "no user with email" not in combined, (verb, combined)


# ==================== email-test surface (#998) ====================
#
# The 4th email-arg CLI verb — and the one #965/#981/#994 all missed,
# because it isn't a ``users`` verb. Pre-#998 ``parbaked email test``
# had NO shape guard: a lone-surrogate recipient crashed the rich-
# console echo with a raw ``UnicodeEncodeError`` traceback, and any
# malformed shape was round-tripped to Resend just to be rejected
# remotely. #998 routes the recipient through the same shared guard
# the ``users`` verbs use — these tests extend the parity matrix to
# the new surface in both output modes.


@pytest.mark.parametrize("mode_tail", [[], ["--json"]], ids=["plain", "json"])
@pytest.mark.parametrize("payload", MALFORMED_PAYLOADS)
def test_cli_email_test_rejects_malformed_email_shape(
    project_dir: Path, payload: str, mode_tail: list[str]
) -> None:
    """``email test`` rejects a malformed recipient with the SAME
    canonical message every other email-arg surface emits, in both
    output modes, BEFORE any config/key resolution or outbound call.

    No ``PARBAKED_RESEND_KEY`` is set in this fixture — if the shape
    guard fired after key resolution the error would be the ``no API
    key`` message instead, so its absence pins the guard's position.
    """
    with patch("parbaked.cli.email.post_json") as mock_post:
        result = runner.invoke(cli_app, ["email", "test", payload, *mode_tail])
    mock_post.assert_not_called()
    assert result.exit_code == 1, (payload, mode_tail, result.output)
    combined = _strip_ansi(result.output + (result.stderr or ""))
    assert f"invalid email format: {payload!r}" in combined, (payload, combined)
    assert "no API key" not in combined, (payload, combined)


@pytest.mark.parametrize("mode_tail", [[], ["--json"]], ids=["plain", "json"])
def test_cli_email_test_surrogate_recipient_no_traceback(
    project_dir: Path, mode_tail: list[str]
) -> None:
    """The #998 headline repro: a lone-surrogate recipient must produce
    the diagnostic surrogate envelope — NOT the raw
    ``UnicodeEncodeError`` traceback the unguarded console echo / JSON
    encode raised pre-fix.
    """
    with patch("parbaked.cli.email.post_json") as mock_post:
        result = runner.invoke(cli_app, ["email", "test", _SURROGATE_EMAIL, *mode_tail])
    mock_post.assert_not_called()
    assert result.exit_code == 1, (mode_tail, result.output)
    # CliRunner records an uncaught exception on ``result.exception``;
    # a clean rejection exits via typer.Exit → SystemExit only.
    assert result.exception is None or isinstance(result.exception, SystemExit), (
        repr(result.exception)
    )
    combined = _strip_ansi(result.output + (result.stderr or ""))
    assert SURROGATE_EMAIL_ERROR in combined, combined
    assert "UnicodeEncodeError" not in combined, combined
    assert "Traceback" not in combined, combined


# ==================== whitespace normalization (#1001) ====================
#
# Pydantic's ``EmailStr`` ACCEPTS a whitespace-padded address (it
# validates the stripped form) — so pre-#1001 the padded raw string
# passed every surface's shape guard and then MISSED the DB lookup as a
# confusing ``no user with email`` error. The shared
# ``normalize_email`` strip now runs before validation + lookup on all
# three surfaces; a padded-but-valid address must resolve the seeded
# user everywhere.

_PADDED_VARIANTS = [
    "alice@example.com ",
    " alice@example.com",
    "alice@example.com\t",
]


@pytest.mark.parametrize("padded", _PADDED_VARIANTS)
def test_cli_padded_email_resolves_after_normalization(
    project_dir: Path, padded: str
) -> None:
    result = runner.invoke(cli_app, ["users", "show", padded, "--json"])
    assert result.exit_code == 0, (repr(padded), result.output, result.stderr)
    combined = result.output + (result.stderr or "")
    assert "no user with email" not in combined, (repr(padded), combined)
    assert "alice@example.com" in combined, (repr(padded), combined)


@pytest.mark.parametrize("padded", _PADDED_VARIANTS)
def test_mcp_padded_email_resolves_after_normalization(
    project_dir: Path, padded: str
) -> None:
    result = mcp.tool_users_show(padded)
    assert result["ok"] is True, (repr(padded), result)
    assert result["user"]["email"] == "alice@example.com", result


def test_http_padded_email_resolves_after_normalization(http_admin) -> None:
    """Trailing-space path-param (``%20``) resolves the seeded user on
    the HTTP admin surface instead of the pre-#1001 confusing 404."""
    client, headers = http_admin
    r = client.get("/admin/api/users/alice@example.com%20", headers=headers)
    assert r.status_code == 200, (r.status_code, r.text)
    assert r.json()["user"]["email"] == "alice@example.com", r.json()


# ==================== --from sender surface (#1004) ====================
#
# Surface #5 of the #965→#981→#994→#998→#1004 family — and the one
# #998's own sibling-checklist explicitly (and wrongly) disposed as
# "deliberately not shape-validated". Two facts the a9 full suite
# established: a surrogate ``--from`` crashed the PERSIST path
# (``_write_env`` → ``write_text`` raises ``UnicodeEncodeError``
# before any Resend semantics), and ``mail_from`` is bare-address-only
# by contract — the display name is composed from ``app_name`` by
# ``effective_mail_from_header()`` (``"{app_name} <{addr}>"``), so a
# display-name value would nest into a malformed header. Both verbs'
# explicit ``--from`` now routes through the shared guard.


@pytest.mark.parametrize("mode_tail", [[], ["--json"]], ids=["plain", "json"])
@pytest.mark.parametrize(
    "argv_head",
    [
        ["email", "setup", "--key", "re_testkey123"],
        ["email", "test", "ok@example.com", "--key", "re_testkey123"],
    ],
    ids=["setup", "test"],
)
def test_cli_from_option_rejects_malformed_sender(
    project_dir: Path, argv_head: list[str], mode_tail: list[str]
) -> None:
    """Both email verbs reject a malformed ``--from`` with the
    canonical message, in both modes, before persisting or sending
    anything."""
    with patch("parbaked.cli.email.post_json") as mock_post:
        result = runner.invoke(
            cli_app, [*argv_head, "--from", "not-a-sender", *mode_tail]
        )
    mock_post.assert_not_called()
    assert result.exit_code == 1, (argv_head, mode_tail, result.output)
    combined = _strip_ansi(result.output + (result.stderr or ""))
    assert "invalid email format: 'not-a-sender'" in combined, combined
    # Nothing persisted — the .env write happens after the guard.
    env = project_dir / ".env"
    if env.exists():
        assert "not-a-sender" not in env.read_text()


@pytest.mark.parametrize("mode_tail", [[], ["--json"]], ids=["plain", "json"])
@pytest.mark.parametrize(
    "argv_head",
    [
        ["email", "setup", "--key", "re_testkey123"],
        ["email", "test", "ok@example.com", "--key", "re_testkey123"],
    ],
    ids=["setup", "test"],
)
def test_cli_from_option_surrogate_no_traceback_nothing_persisted(
    project_dir: Path, argv_head: list[str], mode_tail: list[str]
) -> None:
    """The #1004 headline repro: a surrogate ``--from`` must produce
    the diagnostic envelope — NOT the raw ``UnicodeEncodeError`` the
    unguarded ``_write_env`` → ``write_text`` raised pre-fix — and
    must persist nothing."""
    with patch("parbaked.cli.email.post_json") as mock_post:
        result = runner.invoke(
            cli_app, [*argv_head, "--from", _SURROGATE_EMAIL, *mode_tail]
        )
    mock_post.assert_not_called()
    assert result.exit_code == 1, (argv_head, mode_tail, result.output)
    assert result.exception is None or isinstance(result.exception, SystemExit), (
        repr(result.exception)
    )
    combined = _strip_ansi(result.output + (result.stderr or ""))
    assert SURROGATE_EMAIL_ERROR in combined, combined
    assert "UnicodeEncodeError" not in combined, combined
    env = project_dir / ".env"
    if env.exists():
        assert "PARBAKED_MAIL_FROM" not in env.read_text()


def test_cli_setup_valid_from_persists_normalized(project_dir: Path) -> None:
    """Positive twin: a valid (whitespace-padded) ``--from`` persists
    the NORMALIZED bare address — the guard validates and strips in
    one pass (#1001 + #1004)."""
    result = runner.invoke(
        cli_app,
        ["email", "setup", "--key", "re_testkey123", "--from", "hello@mydomain.com "],
    )
    assert result.exit_code == 0, result.output
    env_text = (project_dir / ".env").read_text()
    assert "PARBAKED_MAIL_FROM=hello@mydomain.com\n" in env_text, env_text


# ==================== parameter-binding lock (#1004 meta-ruling) ====================


def test_every_email_typed_param_routes_through_shared_guard() -> None:
    """Enumeration lock for the whole email-typed parameter surface.

    The #965→#981→#994→#998→#1004 family reached five surfaces because
    each fix guarded the sites it knew about and the NEXT email-typed
    parameter arrived unguarded. The reflection AST-lock above can't
    see a ``write_text`` crash (it scans interpolations, not parameter
    flow), so this lock works at the BINDING level: introspect every
    CLI command and every MCP tool, and for every parameter whose name
    says "this is an email" assert the function's source routes that
    parameter through the shared guard.

    A new email-taking CLI verb or MCP tool whose author forgets the
    guard fails here at authoring time — surface #6 can't land
    silently. (HTTP body fields are ``EmailStr``-typed and validated
    natively by pydantic; the admin ``{email}`` path-params route
    through ``_find_user_by_email`` — both pinned elsewhere in this
    module.)
    """
    import inspect
    import re as _re

    # Tier 1 — names KNOWN to carry an email value. Every match must
    # route through the shared guard, no exceptions.
    EMAIL_PARAM_NAMES = {"email", "recipient", "mail_from", "sender", "to_addr"}

    # Tier 2 — names that merely SMELL email-ish. A match must either
    # be guarded (tier-1 treatment) or be explicitly classified below
    # as not-an-address. This is the load-bearing part: a surface #6
    # arriving under a NOVEL name (``from_addr``, ``cc``, ``address``)
    # fails this test asking to be classified, instead of slipping the
    # allowlist silently — the exact miss mode the #1004 meta-ruling
    # targets.
    EMAIL_SMELL = _re.compile(
        r"email|mail|recip|sender|addr|^to$|^to_|_to$|^cc$|^bcc$|^from_|_from$"
    )
    #: ``(surface, function, param) -> why it is NOT an email address``.
    #: Every entry must justify itself; an unjustifiable entry is a
    #: review smell, not a loophole.
    NOT_AN_ADDRESS = {
        ("cli", "approve", "no_email"): "bool flag (skip the approval email)",
        ("cli", "reject", "no_email"): "bool flag (skip the rejection email)",
        ("mcp", "tool_users_reject", "no_email"): "bool flag (skip the email)",
    }

    offenders: list[str] = []
    unclassified: list[str] = []

    def _check(surface: str, fname: str, fn, guard_patterns: list[str]) -> None:
        try:
            src = inspect.getsource(fn)
        except (OSError, TypeError):
            return
        for p in inspect.signature(fn).parameters:
            guarded = any(
                _re.search(pat.format(param=p), src) for pat in guard_patterns
            )
            if p in EMAIL_PARAM_NAMES:
                if not guarded:
                    offenders.append(f"{surface}:{fname}({p})")
            elif (
                EMAIL_SMELL.search(p)
                and not guarded
                and (surface, fname, p) not in NOT_AN_ADDRESS
            ):
                unclassified.append(f"{surface}:{fname}({p})")

    # --- CLI: walk every registered typer command, including sub-apps.
    from parbaked.cli.main import app as root_app

    def _walk(app):
        for cmd in app.registered_commands:
            yield cmd.callback
        for grp in app.registered_groups:
            yield from _walk(grp.typer_instance)

    cli_guards = [r"_?reject_invalid_email_shape\(\s*{param}\b"]
    for fn in _walk(root_app):
        if fn is not None:
            _check("cli", fn.__name__, fn, cli_guards)

    # --- MCP: every tool_* callable on the server module.
    from parbaked.mcp import server as mcp_server

    mcp_guards = [r"(_email_shape_error|email_shape_error_envelope)\(\s*{param}\b"]
    for name in dir(mcp_server):
        if name.startswith("tool_") and callable(getattr(mcp_server, name)):
            _check("mcp", name, getattr(mcp_server, name), mcp_guards)

    assert not offenders, (
        "email-typed parameters not routed through the shared guard "
        "(the #1004 family invariant): " + ", ".join(offenders)
    )
    assert not unclassified, (
        "parameters with email-ish names that are neither guarded nor "
        "classified in NOT_AN_ADDRESS — classify or guard them (don't "
        "let surface #6 land silently): " + ", ".join(unclassified)
    )


# ==================== bare-address-only (#1011) ====================
#
# Surface-#5's completeness gap: pydantic's EmailStr EXTRACTS the
# addr-spec from RFC 5322 name-addr form ("Spoof <attacker@evil.com>"
# validates, returning "attacker@evil.com"), so the #1004 guard let
# the RAW display-name string flow on — on the --from path nesting
# into a spoofable '"{app_name} <Spoof <attacker@evil.com>>"' header.
# The shared predicate is now valid-AND-bare (structural angle-bracket
# reject — RFC name-addr REQUIRES the brackets; round-trip equality
# would false-reject case/IDN-normalized bare addresses). These cases
# pin the reject side AND the positive side (the #1001 × #1011
# interaction: uppercase-domain + padded bare addresses MUST keep
# being accepted).

_DISPLAY_NAME_PAYLOADS = [
    "Spoof <attacker@evil.com>",
    "<a@b.com>",
    "Nested <Spoof <attacker@evil.com>>",
]


@pytest.mark.parametrize("payload", _DISPLAY_NAME_PAYLOADS)
def test_helper_rejects_display_name_forms(payload: str) -> None:
    from parbaked.auth._email_shape import (
        DISPLAY_NAME_EMAIL_ERROR,
        is_valid_email_shape,
    )

    assert not is_valid_email_shape(payload), payload
    envelope = email_shape_error_envelope(payload)
    assert envelope is not None, payload
    # The nested form fails pydantic outright → generic message is
    # fine; the parseable forms get the diagnostic.
    if envelope["error"] != f"invalid email format: {payload!r}":
        assert envelope["error"] == DISPLAY_NAME_EMAIL_ERROR, envelope


@pytest.mark.parametrize("bare", ["A@B.com", "a@b.com", "weird+tag@sub.example.io"])
def test_helper_accepts_bare_addresses_case_preserved(bare: str) -> None:
    """The #1011 tighten must NOT regress bare addresses pydantic
    case-folds during extraction — `A@B.com` is bare and stays valid
    (parbaked preserves case at storage, COLLATE NOCASE at lookup)."""
    from parbaked.auth._email_shape import is_valid_email_shape

    assert is_valid_email_shape(bare), bare
    assert email_shape_error_envelope(bare) is None, bare


@pytest.mark.parametrize("mode_tail", [[], ["--json"]], ids=["plain", "json"])
@pytest.mark.parametrize(
    "argv_head",
    [
        ["email", "setup", "--key", "re_testkey123"],
        ["email", "test", "ok@example.com", "--key", "re_testkey123"],
    ],
    ids=["setup", "test"],
)
def test_cli_from_option_rejects_display_name_form(
    project_dir: Path, argv_head: list[str], mode_tail: list[str]
) -> None:
    """The #1011 headline repro: a display-name ``--from`` must be
    refused with the diagnostic message and persist NOTHING — pre-fix
    ``email setup --from 'Spoof <attacker@evil.com>'`` returned ok and
    persisted the spoofable sender to .env."""
    from parbaked.auth._email_shape import DISPLAY_NAME_EMAIL_ERROR

    payload = "Spoof <attacker@evil.com>"
    with patch("parbaked.cli.email.post_json") as mock_post:
        result = runner.invoke(cli_app, [*argv_head, "--from", payload, *mode_tail])
    mock_post.assert_not_called()
    assert result.exit_code == 1, (argv_head, mode_tail, result.output)
    combined = _strip_ansi(result.output + (result.stderr or ""))
    assert DISPLAY_NAME_EMAIL_ERROR in combined, combined
    env = project_dir / ".env"
    if env.exists():
        assert "attacker@evil.com" not in env.read_text()


@pytest.mark.parametrize("verb", ["show", "issue-reset"])
def test_cli_users_verbs_reject_display_name_form(
    project_dir: Path, verb: str
) -> None:
    """The shared-helper tighten reaches the users verbs too — a
    name-addr argument is an argv shape error, not a 'no user' miss."""
    from parbaked.auth._email_shape import DISPLAY_NAME_EMAIL_ERROR

    result = runner.invoke(
        cli_app, ["users", verb, "Alice <alice@example.com>", "--json"]
    )
    assert result.exit_code == 1, (verb, result.output)
    last_stderr_line = _strip_ansi(result.stderr).strip().split("\n")[-1]
    payload_dict = json.loads(last_stderr_line)
    assert payload_dict == {"ok": False, "error": DISPLAY_NAME_EMAIL_ERROR}, (
        verb,
        payload_dict,
    )


def test_http_admin_api_rejects_display_name_form(http_admin) -> None:
    from parbaked.auth._email_shape import DISPLAY_NAME_EMAIL_ERROR

    client, headers = http_admin
    r = client.get("/admin/api/users/Alice <alice@example.com>", headers=headers)
    assert r.status_code == 400, (r.status_code, r.text)
    assert r.json()["detail"] == DISPLAY_NAME_EMAIL_ERROR, r.json()


def test_mcp_rejects_display_name_form(project_dir: Path) -> None:
    from parbaked.auth._email_shape import DISPLAY_NAME_EMAIL_ERROR

    result = mcp.tool_users_show("Alice <alice@example.com>")
    assert result == {"ok": False, "error": DISPLAY_NAME_EMAIL_ERROR}, result


def test_effective_mail_from_header_composes_cleanly_from_bare_address() -> None:
    """The positive twin the PM ruling asked for: parbaked COMPOSES the
    display-name form itself — a bare validated address produces
    exactly one well-formed name-addr header, no nesting."""
    config = ParbakedConfig(
        app_name="myapp",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        mail_from="hello@mydomain.com",
    )
    header = config.effective_mail_from_header()
    assert header == "myapp <hello@mydomain.com>", header
    assert header.count("<") == 1 and header.count(">") == 1, header
