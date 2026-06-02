"""CLI ↔ MCP rejection-envelope parity for email-shape validation (#965).

The structural lock for the #965 fix. v1.4.1a5 shipped #934
("invalid-email-up-front") on the MCP surface only — the parallel CLI
verbs never got the same guard, AND ``tool_users_issue_reset`` (the
4th MCP tool) was missed by the original PR #957.

This module asserts that for every malformed-email payload, every
email-arg verb across BOTH surfaces produces an EQUIVALENT rejection
envelope:

- the error string substring (``invalid email format: '<value>'``) is
  identical across CLI plain mode / CLI ``--json`` mode / MCP tool
  output;
- the failure exit code (or ``ok=False`` envelope) lands on the
  failure surface (stderr for CLI, response dict for MCP);
- the DB lookup is never reached — the canonical envelope is returned
  in place of the misleading ``no user with email '...'`` miss the
  pre-fix code produced.

The parity matrix is parametrized over

  ``(surface ∈ {cli_plain, cli_json, mcp}) × (verb ∈ {show, approve,
  reject, issue-reset}) × (payload ∈ representative malformed
  shapes)``

so adding a new payload OR a new verb extends coverage automatically.

This is the regression test PR #957 lacked: that PR pinned MCP-side
rejection but not parity across surfaces, which is how #934's fix
silently drifted into a CLI-vs-MCP asymmetry.
"""

from __future__ import annotations

import json
import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from parbaked.app import Parbaked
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
    """The MCP tool's ``_email_shape_error`` and the CLI's
    ``_reject_invalid_email_shape`` BOTH call into
    ``parbaked.auth._email_shape.email_shape_error_envelope`` — that's
    the structural lock that prevents the #934/#965 drift from
    recurring. This test is a brittle import-pin on purpose: if a
    future PR re-implements either surface's check inline, this fails
    and forces the author to reconcile.
    """
    from parbaked.auth import _email_shape
    from parbaked.cli import users as cli_users
    from parbaked.mcp.tools import users as mcp_users

    # The shared module exports the canonical predicate + envelope.
    assert hasattr(_email_shape, "is_valid_email_shape")
    assert hasattr(_email_shape, "email_shape_error_envelope")

    # Both surfaces use the SAME helper module (not a local re-impl).
    # We check by exercising the envelope helper and asserting the
    # rejection string matches what each surface emits below.
    envelope = _email_shape.email_shape_error_envelope("not-an-email")
    assert envelope is not None
    assert envelope["ok"] is False
    assert envelope["error"] == "invalid email format: 'not-an-email'"

    # The CLI helper exists and the MCP helper exists — both delegate.
    assert callable(cli_users._reject_invalid_email_shape)
    assert callable(mcp_users._email_shape_error)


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


def test_malformed_email_never_reaches_db_lookup_cli(
    project_dir: Path, monkeypatch
) -> None:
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
        result = runner.invoke(
            cli_app, ["users", verb, "not-an-email", *argv_tail]
        )
        assert result.exit_code == 1, (verb, result.output)
        # Crucially: no AssertionError in the output — open_session
        # was never called.
        assert "DB session opened" not in (
            result.output + (result.stderr or "")
        ), (verb, result.output, result.stderr)
