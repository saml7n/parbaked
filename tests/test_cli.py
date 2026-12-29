"""Tests for `parbaked users` and `parbaked admin` CLI subcommands.

Each test cd's into a tmp directory with a fresh DB so commands operate
against a clean slate.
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

runner = CliRunner()

# ANSI escape stripper — rich/typer line-wrap output on Python 3.11 CI
# and inject SGR codes for colour even when stdout isn't a TTY. Define
# once at module scope so both the #334 exit-code tests and the #317
# version-flag tests can share it. Used via :func:`_strip_ansi`.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch):
    """Spin up a tmp project with a parbaked DB and a few seeded users."""
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'parbaked.db'}")
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    # CliRunner runs in-process, so the project-root-on-sys.path
    # mutation #409 added persists across tests. Snapshot now so the
    # teardown can restore — otherwise a long test run accumulates
    # stale tmp_path entries that could mask a future regression.
    _sys_path_snapshot = list(sys.path)
    # Marker file — every long-running command (`status`, `dev`,
    # `init`, `deploy`, `admin reset-password`, …) refuses to run
    # without it. The fixture name says "project dir", so it should
    # actually look like one. (#390.)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    # Boot a Parbaked instance so the schema is created + seed users via the
    # public API (signup flow).
    app = FastAPI()
    pb = Parbaked(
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
        json={"email": "alice@example.com", "name": "Alice", "password": "longenoughpassword"},
    )
    client.post(
        "/auth/signup",
        json={"email": "bob@example.com", "name": "Bob", "password": "longenoughpassword"},
    )
    # alice verifies; bob does not
    body = pb.email._buffer.getvalue()  # type: ignore[union-attr]
    # First verify URL in the buffer is alice's (she signed up first)
    first_verify = re.search(r"http://testserver/auth/verify/\S+", body)
    assert first_verify is not None
    # Convert absolute URL to TestClient path
    path = first_verify.group(0).replace("http://testserver", "")
    client.get(path)

    yield tmp_path

    sys.path[:] = _sys_path_snapshot
    # Drop the autoloaded hooks module so the next test gets a fresh
    # exec_module — mirrors the test_hooks_autoload teardown.
    sys.modules.pop("parbaked_consumer_hooks", None)


# -------------------- users list — outside-project guard (#470) --------------------


def test_users_list_outside_project_errors_friendly(tmp_path: Path, monkeypatch) -> None:
    """Pre-1.4 regression: `parbaked users list` run outside a parbaked
    project dumped a raw SQLAlchemy traceback. Now it should report the
    standard "No parbaked.toml found" error like every other
    project-scoped command (#470), naming the actual command so the
    remediation hint is correct (#499)."""
    monkeypatch.chdir(tmp_path)  # no parbaked.toml here
    result = runner.invoke(cli_app, ["users", "list"])
    assert result.exit_code == 1, result.output
    assert "No parbaked.toml found" in result.output
    # Remediation hint names the command the user actually typed (#499).
    assert "parbaked users list" in result.output
    assert "Traceback" not in result.output  # no raw stack trace


def test_users_list_outside_project_json_emits_clean_envelope(tmp_path: Path, monkeypatch) -> None:
    """The JSON envelope mode must surface the same friendly error in
    structured form, not a raw traceback (#470). The remediation names
    the command the user typed (#499)."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, ["users", "list", "--json"])
    assert result.exit_code == 1
    # The envelope is the only thing printed before the typer.Exit.
    last_line = result.output.strip().split("\n")[-1]
    payload = json.loads(last_line)
    assert payload == {
        "ok": False,
        "error": "No parbaked.toml found. Run `parbaked users list` at your project root.",
    }


@pytest.mark.parametrize(
    "argv,cmd_name",
    [
        (["users", "show", "alice@example.com", "--json"], "users show"),
        (["users", "list", "--json"], "users list"),
        (["jobs", "list", "--json"], "jobs list"),
        (["jobs", "retry", "1", "--json"], "jobs retry"),
        (["jobs", "cancel", "1", "--json"], "jobs cancel"),
        (["jobs", "purge", "--json"], "jobs purge"),
    ],
)
def test_outside_project_json_envelope_goes_to_stderr_not_stdout(
    tmp_path: Path,
    monkeypatch,
    argv: list[str],
    cmd_name: str,
) -> None:
    """The outside-project `--json` error envelope must land on STDERR,
    not stdout. The documented `users show --json` contract (and every
    other `--json` flag on the CLI surface) keeps stdout clean so a
    downstream ``| jq`` pipeline doesn't accidentally parse the error
    envelope as if it were the success envelope it was expecting.

    Pre-#510-review the `_project.require_in_project` helper wrote
    the envelope to stdout, silently regressing the contract. Caught
    by the tester (B2 finding on PR #510). This test parametrises
    every helper-routed `--json` subcommand to lock the contract
    against future drift."""
    monkeypatch.chdir(tmp_path)
    # Click 8.2+ always keeps stdout/stderr separate on
    # ``Result``; ``result.stdout`` and ``result.stderr`` are
    # independent attributes regardless of any mix_stderr setting.
    result = runner.invoke(cli_app, argv)
    assert result.exit_code == 1
    # stdout must be empty so `| jq` doesn't see the error envelope.
    assert result.stdout == "", (
        f"expected empty stdout for outside-project {argv!r} error envelope, got: {result.stdout!r}"
    )
    payload = json.loads(result.stderr.strip().split("\n")[-1])
    assert payload == {
        "ok": False,
        "error": f"No parbaked.toml found. Run `parbaked {cmd_name}` at your project root.",
    }


def test_eject_outside_project_uses_standard_guard_wording(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Pre-#510-review, `parbaked eject` used its own custom guard
    message ("eject must run at the project root") — different
    phrasing from every other project-scoped command. #499's
    centralisation was supposed to collapse the drift; eject was
    missed. Now it routes through the shared helper, so the message
    follows the standard "Run `parbaked eject` at your project root"
    shape that every other guarded command uses."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, ["eject", "--output", str(tmp_path / "out")])
    assert result.exit_code == 1, result.output
    assert "Run `parbaked eject` at your project root" in result.output
    # The old drifted phrasing must be gone.
    assert "eject must run at the project root" not in result.output


# -------------------- users <sub> outside-project — #498 + #499 --------------------


@pytest.mark.parametrize(
    "argv,cmd_name",
    [
        (["users", "show", "alice@example.com"], "users show"),
        (["users", "approve", "alice@example.com"], "users approve"),
        (["users", "reject", "alice@example.com"], "users reject"),
        (["users", "issue-reset", "alice@example.com"], "users issue-reset"),
    ],
)
def test_users_subcmd_outside_project_errors_friendly(
    tmp_path: Path, monkeypatch, argv, cmd_name
) -> None:
    """#498: ``users show / approve / reject / issue-reset`` outside a
    parbaked project used to dump a raw SQLAlchemy traceback AND leak
    a 0-byte ``parbaked.db`` into cwd. Now each fires the standard
    project-context guard, self-referencing the command name (#499)."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, argv)
    assert result.exit_code == 1, result.output
    assert "No parbaked.toml found" in result.output
    assert f"parbaked {cmd_name}" in result.output
    assert "Traceback" not in result.output
    # #498 acceptance: no 0-byte ``parbaked.db`` left behind in cwd.
    assert not (tmp_path / "parbaked.db").exists()


# -------------------- users list — never-booted DB (#500) --------------------


def test_users_list_in_project_no_db_errors_friendly(tmp_path: Path, monkeypatch) -> None:
    """#500: in a freshly scaffolded project that hasn't been booted
    with ``parbaked dev`` (no DB yet, or one without the ``users``
    table), ``parbaked users list`` surfaces the same friendly hint
    ``parbaked jobs list`` does for ``_parbaked_jobs`` — not a raw
    SQLAlchemy traceback."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    # Touch a 0-byte ``pb.db`` so SQLAlchemy connects successfully but
    # the ``users`` table doesn't exist — mirrors a fresh-project state.
    (tmp_path / "pb.db").touch()
    result = runner.invoke(cli_app, ["users", "list"])
    assert result.exit_code == 1, result.output
    assert "users table not initialized" in result.output
    assert "parbaked dev" in result.output
    assert "Traceback" not in result.output


# -------------------- admin reset-password / signin outside project (#501) --------------------


@pytest.mark.parametrize(
    "argv,cmd_name",
    [
        (["admin", "reset-password"], "admin reset-password"),
        (["admin", "signin"], "admin signin"),
    ],
)
def test_admin_subcmd_outside_project_uses_standard_guard(
    tmp_path: Path, monkeypatch, argv, cmd_name
) -> None:
    """#501: ``admin reset-password`` used to print non-standard wording
    ("in this directory" + a "run parbaked new" hint that didn't help
    an operator with an existing project), and ``admin signin`` ran
    the JWT-secret check BEFORE confirming a parbaked project — so an
    operator in the wrong cwd saw "set PARBAKED_JWT_SECRET" instead of
    "you're not in a parbaked project." Both now use the shared guard,
    same shape as every other project-scoped CLI command, and
    self-reference the command the user typed (#499)."""
    monkeypatch.chdir(tmp_path)
    # Clear PARBAKED_ env so admin signin's secret check would otherwise
    # be the first failure — proves the project-context guard fires first.
    import os

    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    result = runner.invoke(cli_app, argv)
    assert result.exit_code == 1, result.output
    assert "No parbaked.toml found" in result.output
    assert f"parbaked {cmd_name}" in result.output
    # Non-standard pre-fix phrasing must be gone.
    assert "in this directory" not in result.output
    # ``admin signin`` must not surface its secret-missing error first.
    assert "PARBAKED_JWT_SECRET" not in result.output


# -------------------- users list --------------------


def test_users_list_shows_all(project_dir: Path) -> None:
    result = runner.invoke(cli_app, ["users", "list"])
    assert result.exit_code == 0, result.output
    assert "alice@example.com" in result.output
    assert "bob@example.com" in result.output


def test_users_list_marks_verified(project_dir: Path) -> None:
    result = runner.invoke(cli_app, ["users", "list"])
    assert result.exit_code == 0
    # Alice verified (✓), Bob didn't (blank). The list now renders as a
    # rich.Table, so the ✓ glyph lives inside the V column rather than at
    # column 0 — assert per-row presence/absence of the glyph instead of
    # ``startswith``.
    lines = result.output.splitlines()
    alice_line = next(line for line in lines if "alice@example.com" in line)
    bob_line = next(line for line in lines if "bob@example.com" in line)
    assert "✓" in alice_line
    assert "✓" not in bob_line


def test_users_list_escapes_rich_markup_in_user_names(tmp_path: Path, monkeypatch) -> None:
    """#221 Devin: rich.Table parses cell values as markup, so a user
    with name ``[red]Evil[/red]`` would render as styled "Evil" instead
    of the literal string. The CLI escapes user-supplied fields so the
    display matches what's in the DB.
    """
    import os

    from sqlmodel import Session, SQLModel, create_engine

    from parbaked.app import Parbaked
    from parbaked.auth.models import User, UserStatus
    from parbaked.config import ParbakedConfig

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    pb = Parbaked.__new__(Parbaked)
    pb.config = config
    engine = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    SQLModel.metadata.create_all(engine)
    pb.engine = engine

    with Session(engine) as s:
        s.add(
            User(
                email="evil@example.com",
                name="[red]Evil[/red]",
                password_hash="x" * 60,
                status=UserStatus.active,
            )
        )
        s.commit()

    # Force the CLI to point at this DB.
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    # Write a .parbaked.json so load_config doesn't fail.
    import json

    (tmp_path / ".parbaked.json").write_text(
        json.dumps(
            {
                "jwt_secret": "x" * 32,
                "approval_token_secret": "x" * 32,
            }
        )
    )
    # Mark the directory as a parbaked project so the #470 / #467
    # in-project guard added in v1.4.0a7 is satisfied.
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    result = runner.invoke(cli_app, ["users", "list"])
    assert result.exit_code == 0, result.output
    # Strip ANSI escapes so the assertion is robust to terminal styling
    # and to rich's line-wrapping on Python 3.11 CI.
    import re

    stripped = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    # The literal bracketed name must appear in the output — if rich
    # parsed it as markup, the brackets would be gone.
    assert "[red]Evil[/red]" in stripped, (
        f"rich markup leaked through; user name was parsed as style: {stripped!r}"
    )


# -------------------- users show --------------------


def test_users_show_existing(project_dir: Path) -> None:
    result = runner.invoke(cli_app, ["users", "show", "alice@example.com"])
    assert result.exit_code == 0
    assert "alice@example.com" in result.output
    assert "status:" in result.output
    assert "verified:" in result.output


# -------------------- users list / show --json (#318 partial) --------------------
#
# ``--json`` on the two read-only ``users`` commands emits the same
# dict the MCP ``tool_users_list`` / ``tool_users_show`` tools return —
# field names match exactly so shell pipelines and agents that don't
# speak MCP can read parbaked state structurally. ANSI styling is
# stripped, and not-found errors emit a JSON object to stderr with a
# non-zero exit (per #334).


def test_users_list_json_emits_seeded_users(project_dir: Path) -> None:
    result = runner.invoke(cli_app, ["users", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    # Envelope shape mirrors the MCP ``tool_users_list`` exactly:
    # ``{"ok": true, "users": [...]}`` — the CLI and MCP surfaces are
    # byte-for-byte interchangeable so a consumer's ``jq`` query (e.g.
    # ``.users[].email``) works against either.
    assert payload["ok"] is True
    rows = payload["users"]
    assert isinstance(rows, list)
    emails = {row["email"] for row in rows}
    assert "alice@example.com" in emails
    assert "bob@example.com" in emails
    # Each row must carry the MCP ``tool_users_list`` per-row shape —
    # if a field drops out, an agent swapping between the CLI surface
    # and the MCP tool would silently get inconsistent data.
    for row in rows:
        assert set(row.keys()) == {
            "id",
            "email",
            "name",
            "status",
            "email_verified",
            "created_at",
        }


def test_users_list_json_strips_ansi(project_dir: Path) -> None:
    """``--json`` mode must not emit ANSI escape codes — the whole
    point is feeding the output to ``jq`` or another parser.
    """
    result = runner.invoke(cli_app, ["users", "list", "--json"])
    assert result.exit_code == 0, result.output
    assert "\x1b[" not in result.stdout


def test_users_show_json_emits_full_user_dict(project_dir: Path) -> None:
    result = runner.invoke(cli_app, ["users", "show", "alice@example.com", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    user = payload["user"]
    assert user["email"] == "alice@example.com"
    # Verified status + lifecycle timestamps are the fields a caller
    # inspecting a single user cares about — match MCP
    # ``tool_users_show``'s shape exactly.
    for key in (
        "id",
        "email",
        "name",
        "status",
        "email_verified",
        "email_verified_at",
        "created_at",
        "approved_at",
        "revoked_at",
    ):
        assert key in user, f"missing field {key!r} in {user!r}"
    # Alice verified in the fixture → ``email_verified`` is True and the
    # timestamp is populated. Bob did not — the parallel check would
    # show None there.
    assert user["email_verified"] is True
    assert user["email_verified_at"] is not None


def test_users_show_json_strips_ansi(project_dir: Path) -> None:
    result = runner.invoke(cli_app, ["users", "show", "alice@example.com", "--json"])
    assert result.exit_code == 0, result.output
    assert "\x1b[" not in result.stdout


def test_users_show_json_missing_user_exits_nonzero_with_json_error(
    project_dir: Path,
) -> None:
    """User-not-found in --json mode: stdout must be empty (so ``jq``
    doesn't try to parse human prose), stderr carries a JSON error
    object, exit 1 (matches the #334 contract).

    The module-level ``runner`` is a default ``CliRunner()`` which on
    click 8.x mixes stderr into stdout (and raises ``ValueError`` on
    ``result.stderr``). To validate the stream separation contract we
    need a dedicated runner with ``mix_stderr=False`` — mirroring the
    pattern already used in ``test_cli_ops.py`` and ``test_no_email_mode.py``.
    """
    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        # click 8.2+ removed the ``mix_stderr`` kwarg — stderr is
        # always separate, default-constructed runner is fine.
        split_runner = CliRunner()
    result = split_runner.invoke(cli_app, ["users", "show", "nobody@example.com", "--json"])
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    # The stderr payload must itself be valid JSON — an agent watching
    # both streams should be able to ``json.loads`` either.
    err_payload = json.loads(result.stderr)
    # Error envelope mirrors the MCP ``tool_users_show`` error shape so
    # a consumer branching on ``payload["ok"]`` works against either
    # surface — KeyError-on-error would break that contract.
    assert err_payload == {
        "ok": False,
        # Post-#556 the email is wrapped in single quotes — matches the
        # wording every sibling ``users`` subcommand (``approve`` /
        # ``reject`` / ``issue-reset``) already used via ``_find_user``.
        # Pre-fix ``show`` was the lone outlier emitting the bare
        # address without quotes.
        "error": "no user with email 'nobody@example.com'",
    }


# -------------------- never-booted DB friendly hint (#514) --------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["users", "show", "alice@example.com"],
        ["users", "approve", "alice@example.com"],
        ["users", "reject", "alice@example.com"],
        ["users", "issue-reset", "alice@example.com"],
    ],
)
def test_users_subcommands_friendly_on_never_booted_db(
    tmp_path: Path,
    monkeypatch,
    argv: list[str],
) -> None:
    """In-project but never-booted (no DB file or no ``users`` table)
    → friendly hint pointing at ``parbaked dev``, not a 60-line
    SQLAlchemy traceback. ``users list`` already had this from #500;
    extended to the other 4 subcommands per #514."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')
    # Important: no .parbaked.json, no DB, no `parbaked dev` ever run.
    result = runner.invoke(cli_app, argv)
    assert result.exit_code == 1, result.output
    assert "users table not initialized" in result.output
    assert "parbaked dev" in result.output
    assert "Traceback" not in result.output
    assert "OperationalError" not in result.output


# -------------------- --json parity with MCP (#515) --------------------


def test_users_approve_json_envelope_matches_mcp(project_dir: Path) -> None:
    """`parbaked users approve <email> --json` returns the same
    envelope shape as ``tool_users_approve`` — ok / email (canonical
    lower-cased) / status / changed. #515 closed the parity gap."""
    result = runner.invoke(
        cli_app,
        ["users", "approve", "alice@example.com", "--no-email", "--json"],
    )
    assert result.exit_code == 0, result.output
    # Find the JSON line in the output (rich/typer may emit other lines).
    payload = None
    for line in result.output.splitlines():
        try:
            payload = json.loads(line)
            break
        except (json.JSONDecodeError, ValueError):
            continue
    assert payload is not None, result.output
    assert payload["ok"] is True
    assert payload["email"] == "alice@example.com"
    assert payload["status"] == "active"
    assert payload["changed"] is True


def test_users_reject_json_envelope_matches_mcp(project_dir: Path) -> None:
    """Reject mirrors approve's envelope shape — status: rejected."""
    result = runner.invoke(
        cli_app,
        ["users", "reject", "alice@example.com", "--no-email", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = None
    for line in result.output.splitlines():
        try:
            payload = json.loads(line)
            break
        except (json.JSONDecodeError, ValueError):
            continue
    assert payload is not None, result.output
    assert payload["ok"] is True
    assert payload["status"] == "rejected"
    assert payload["changed"] is True


def test_users_issue_reset_json_envelope_matches_mcp(project_dir: Path) -> None:
    """issue-reset --json returns the same envelope as
    ``tool_users_issue_reset``: ok / email / url / valid_for_hours."""
    result = runner.invoke(
        cli_app,
        ["users", "issue-reset", "alice@example.com", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = None
    for line in result.output.splitlines():
        try:
            payload = json.loads(line)
            if isinstance(payload, dict) and payload.get("url"):
                break
        except (json.JSONDecodeError, ValueError):
            continue
    assert payload is not None, result.output
    assert payload["ok"] is True
    assert payload["email"] == "alice@example.com"
    assert payload["url"].startswith("http")
    assert "/auth/reset/" in payload["url"]
    assert isinstance(payload["valid_for_hours"], int)


# -------------------- #627 stdout-leak under --json --------------------
#
# Pre-fix: `parbaked users approve <id> --json` in dashboard-only mode
# (no PARBAKED_RESEND_KEY) called ConsoleEmail.send() during
# approve_user() — which dumps the 2KB+ rendered welcome-email preview
# to stdout BEFORE the JSON envelope. `parbaked users approve alice
# --json | jq` failed with "parse error: Invalid numeric literal" on
# the first non-JSON line of email body. Same `--json` discipline
# regression family as #514 / #515 / #555: stdout must be pure JSON
# under `--json` so shell pipelines work. Fix redirects stdout to
# stderr inside the service call when `--json` is set, so the email
# side-effect (console log surface) is preserved.


def test_users_approve_json_stdout_is_pure_json(project_dir: Path) -> None:
    """#627: with the default (console-email) transport, `parbaked
    users approve <id> --json` previously leaked the 60+ line rendered
    welcome email to stdout before the JSON envelope. stdout must
    parse as JSON cleanly."""
    # NB: no --no-email — we want the real console transport to fire so
    # the regression has something to leak.
    result = runner.invoke(
        cli_app,
        ["users", "approve", "alice@example.com", "--json"],
    )
    assert result.exit_code == 0, result.output
    # Pre-fix this raises json.JSONDecodeError because the divider
    # line "──...──" is the first thing on stdout.
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is True
    assert payload["email"] == "alice@example.com"
    assert payload["status"] == "active"
    assert payload["changed"] is True
    # The email side-effect must still happen — assert it landed on
    # stderr (or the captured-non-stdout surface), not silently dropped.
    combined_non_stdout = result.stderr if hasattr(result, "stderr") else ""
    assert "Subject:" in combined_non_stdout, (
        f"console-email body should land on stderr under --json, got stderr={combined_non_stdout!r}"
    )


def test_users_reject_json_stdout_is_pure_json(project_dir: Path) -> None:
    """#627 mirror for reject — same stdout-leak diagnosis, same fix."""
    result = runner.invoke(
        cli_app,
        ["users", "reject", "alice@example.com", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is True
    assert payload["email"] == "alice@example.com"
    assert payload["status"] == "rejected"
    assert payload["changed"] is True
    combined_non_stdout = result.stderr if hasattr(result, "stderr") else ""
    assert "Subject:" in combined_non_stdout, (
        f"console-email body should land on stderr under --json, got stderr={combined_non_stdout!r}"
    )


def test_users_issue_reset_json_stdout_is_pure_json(project_dir: Path) -> None:
    """#627 family-check: `issue-reset --json` doesn't send an email
    (it just mints a URL), but the contract is the same — stdout must
    be pure JSON so ``| jq`` works. Locks the contract against any
    future addition of a transactional email on this path."""
    result = runner.invoke(
        cli_app,
        ["users", "issue-reset", "alice@example.com", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is True
    assert payload["email"] == "alice@example.com"
    assert "/auth/reset/" in payload["url"]


# -------------------- #927 no-traceback-on-email-failure --------------------
#
# Pre-fix: ``parbaked users approve <email> --json`` against a deployment
# whose Resend key had rotated dumped a ~35-line Python traceback to
# stderr (``logger.exception`` inside ``safe_send``). The stdout envelope
# was clean, but agent tooling watching stderr for "real" errors saw
# noise on the happy path. Fix demotes the log call to
# ``logger.warning("Email send failed: %s", exc)`` — terse, no
# ``exc_info``, no stack frames rendered. Same ``--json`` discipline
# regression family as #514 / #515 / #555 / #627 / #662 / #643.


def _failing_resend_transport_factory():
    """Return a Resend-like transport whose ``send`` raises a 401-shaped
    exception. Mirrors what ``ResendEmail.send`` does on a 4xx response —
    ``RuntimeError`` with a status-coded message — so the test catches the
    same code path real operators hit."""

    class _Failing401Transport:
        def send(self, message) -> None:
            raise RuntimeError(
                "Resend API returned 401: invalid_api_key — API key is missing or invalid"
            )

    return _Failing401Transport()


def test_users_approve_json_no_traceback_when_email_fails(
    project_dir: Path, monkeypatch, caplog
) -> None:
    """#927: when the email transport raises (Resend 401, rotated key,
    sandbox restriction), ``parbaked users approve <email> --json`` must:

      1. Exit 0 — the DB row still flipped to active; email is a
         best-effort side-effect (``safe_send`` swallows by design).
      2. Emit the clean ``{ok:true,...}`` envelope on stdout (parse-able
         by ``jq``).
      3. NOT dump a Python traceback to stderr — the failure is logged
         at WARNING level as one line, no ``exc_info``.

    Pre-fix the ``logger.exception`` call inside ``safe_send`` emitted
    ~35 lines of stack frames on every email-send failure, polluting
    the operator's stderr / their agent-tooling stderr-watcher.
    """
    import logging as _logging

    # Force every CLI-side email-transport construction to return a
    # transport that raises a Resend-401-shaped RuntimeError. Patch in
    # both ``cli.users`` (where the import lands) and ``cli._db`` (the
    # symbol's definition site) so neither path escapes the override.
    failing = _failing_resend_transport_factory()
    monkeypatch.setattr("parbaked.cli.users.make_email_transport", lambda _cfg: failing)

    # Run with a split stdout/stderr so we can assert the streams
    # separately — see ``test_users_show_outside_project_json_envelope``
    # for the same idiom.
    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()

    with caplog.at_level(_logging.WARNING, logger="parbaked.auth"):
        result = split_runner.invoke(cli_app, ["users", "approve", "alice@example.com", "--json"])

    # (1) Exit 0 — the DB transition still committed.
    assert result.exit_code == 0, (result.stdout, result.stderr)

    # (2) stdout is pure JSON envelope.
    payload = json.loads(result.stdout.strip())
    assert payload == {
        "ok": True,
        "email": "alice@example.com",
        "status": "active",
        "changed": True,
    }

    # (3) No traceback on stderr. The ``Traceback (most recent call last):``
    # banner is the load-bearing marker — its absence is what differentiates
    # the post-#927 terse warning from the pre-#927 ``logger.exception``.
    assert "Traceback" not in result.stderr, (
        f"stderr should not contain a Python traceback under --json on an "
        f"email-send failure (#927); got stderr={result.stderr!r}"
    )

    # And the failure IS logged (we don't want a silent swallow either) —
    # one-line warning, no ``exc_info`` attached.
    matching = [
        r
        for r in caplog.records
        if r.name.startswith("parbaked.auth") and "Email send failed" in r.message
    ]
    assert matching, [(r.name, r.message) for r in caplog.records]
    rec = matching[0]
    assert rec.levelno == _logging.WARNING
    assert rec.exc_info is None
    # Operator must still be able to tell which transport failure
    # occurred — keep the exception detail in the message.
    assert "401" in rec.message


# -------------------- #662 missing-secret envelope discipline --------------------
#
# Pre-fix: `parbaked users issue-reset <id> --json` with no JWT /
# approval-token secret configured raised RuntimeError from
# ``create_password_reset_token`` — leaking the raw traceback to the
# operator instead of the standard ``{ok: false, error: ...}`` envelope
# the rest of the ``--json`` surface promises. Same family as #627 / #643.


def test_users_issue_reset_json_missing_secret_emits_envelope(
    project_dir: Path, monkeypatch
) -> None:
    """#662: ``users issue-reset --json`` with no signing secret must
    emit the standard envelope on stderr (stdout empty / parseable),
    exit 1 — not a raw RuntimeError traceback."""
    import os

    # Wipe any signing secret the operator's shell might have set, then
    # blank the ones the fixture's ``.parbaked.json`` auto-generated so
    # ``effective_approval_secret()`` returns the empty string.
    for k in list(os.environ):
        if "JWT_SECRET" in k or "APPROVAL_TOKEN_SECRET" in k:
            monkeypatch.delenv(k, raising=False)
    secrets_file = project_dir / ".parbaked.json"
    if secrets_file.exists():
        stored = json.loads(secrets_file.read_text())
        stored["jwt_secret"] = ""
        stored["approval_token_secret"] = ""
        secrets_file.write_text(json.dumps(stored))

    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()
    result = split_runner.invoke(cli_app, ["users", "issue-reset", "alice@example.com", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout == "", (
        f"stdout must stay JSON-parseable / empty under --json on failure; got {result.stdout!r}"
    )
    assert "Traceback" not in result.stderr, result.stderr
    payload = json.loads(result.stderr.strip().splitlines()[-1])
    assert payload["ok"] is False
    # The error message originates from
    # ``create_password_reset_token`` — surface the secret-config hint
    # verbatim so the operator knows what env var to set.
    assert "secret" in payload["error"].lower()


def test_users_issue_reset_json_happy_path_still_works(
    project_dir: Path,
) -> None:
    """#662 sanity-check: the happy path is unchanged — wrapping the
    JWT-mint in try/except must NOT corrupt the success envelope."""
    result = runner.invoke(cli_app, ["users", "issue-reset", "alice@example.com", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is True
    assert payload["email"] == "alice@example.com"
    assert "/auth/reset/" in payload["url"]


def test_jobs_list_unknown_status_wording_matches_mcp(project_dir: Path) -> None:
    """CLI `--status garbage` and MCP `tool_jobs_list(status='garbage')`
    return textually-identical error strings (#516). Pre-fix the CLI
    said ``unknown --status`` and MCP said ``unknown status``."""
    result = runner.invoke(cli_app, ["jobs", "list", "--status", "garbage"])
    assert result.exit_code == 1
    # The exact prefix MCP uses — matched in both surfaces post-#516.
    assert "unknown status 'garbage'" in result.output


# -------------------- exit code on user-not-found (#334) --------------------
#
# Every ``parbaked users <cmd> <email>`` that prints "✗ no user with
# email ..." must exit non-zero so shell-chained commands and CI scripts
# can detect the failure (``parbaked users show nope && do_thing``
# previously ran ``do_thing`` regardless).


@pytest.mark.parametrize(
    "argv",
    [
        ["users", "show", "nobody@example.com"],
        ["users", "approve", "nobody@example.com", "--no-email"],
        ["users", "reject", "nobody@example.com", "--no-email"],
        ["users", "issue-reset", "nobody@example.com"],
    ],
    ids=["show", "approve", "reject", "issue-reset"],
)
def test_users_missing_user_exits_nonzero(project_dir: Path, argv: list[str]) -> None:
    result = runner.invoke(cli_app, argv)
    assert result.exit_code == 1, result.output
    combined = _ANSI_RE.sub(
        "", result.output + (result.stderr if hasattr(result, "stderr") else "")
    )
    assert "no user with email" in combined


# -------------------- users approve --------------------


@pytest.mark.parametrize(
    ("flag", "verb", "status"),
    [
        ("--quiet", "approve", "active"),
        ("-q", "reject", "rejected"),
    ],
)
def test_users_mutation_quiet_preserves_json_and_errors(
    project_dir: Path, flag: str, verb: str, status: str
) -> None:
    args = [flag, "users", verb, "alice@example.com", "--no-email"]
    result = runner.invoke(cli_app, args)
    assert result.exit_code == 0, result.output
    assert result.stdout == ""

    result = runner.invoke(cli_app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "ok": True,
        "email": "alice@example.com",
        "status": status,
        "changed": False,
    }

    result = runner.invoke(cli_app, [*args[:3], "missing@example.com", "--no-email"])
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert "no user with email" in result.stderr


def test_users_approve_flips_to_active(project_dir: Path) -> None:
    result = runner.invoke(cli_app, ["users", "approve", "alice@example.com", "--no-email"])
    assert result.exit_code == 0, result.output
    assert "approved alice@example.com" in result.output

    show = runner.invoke(cli_app, ["users", "show", "alice@example.com"])
    assert "status:       active" in show.output


@pytest.mark.parametrize(
    ("args", "prefix"),
    [
        (["users", "api-keys", "create", "alice@example.com", "--name", "test"], "pbk_"),
        (["users", "invite"], "http://testserver/auth/invite/"),
        (["users", "issue-reset", "alice@example.com"], "http://testserver/auth/reset/"),
        (["admin", "signin"], "http://testserver/auth/admin/signin/"),
    ],
)
def test_quiet_prints_only_the_credential(project_dir: Path, args: list[str], prefix: str) -> None:
    if prefix == "pbk_":
        result = runner.invoke(cli_app, ["users", "approve", "alice@example.com", "--no-email"])
        assert result.exit_code == 0, result.output

    result = runner.invoke(cli_app, ["--quiet", *args])
    assert result.exit_code == 0, result.stderr
    assert re.fullmatch(re.escape(prefix) + r"[-\w.]+", result.stdout.strip())


def test_users_approve_unverified_also_marks_verified(project_dir: Path) -> None:
    # Bob is unverified. Approving him should also set email_verified_at.
    result = runner.invoke(cli_app, ["users", "approve", "bob@example.com", "--no-email"])
    assert result.exit_code == 0

    show = runner.invoke(cli_app, ["users", "show", "bob@example.com"])
    assert "status:       active" in show.output
    assert "(not yet)" not in show.output.split("verified:")[1].split("\n")[0]


# -------------------- users reject --------------------


def test_users_reject_flips_to_rejected(project_dir: Path) -> None:
    result = runner.invoke(cli_app, ["users", "reject", "alice@example.com", "--no-email"])
    assert result.exit_code == 0

    show = runner.invoke(cli_app, ["users", "show", "alice@example.com"])
    assert "status:       rejected" in show.output


def test_users_reject_sets_revoked_at_to_kill_existing_sessions(
    project_dir: Path,
) -> None:
    """The CLI reject path must set revoked_at, same as the HTTP routes (#37).

    Caught by Devin Review on PR #56 — without this, an admin who SSHs in
    and runs ``parbaked users reject <email>`` leaves the rejected user's
    JWT valid for up to 7 days.
    """
    from sqlalchemy import create_engine
    from sqlmodel import Session, select

    from parbaked.auth.models import User

    runner.invoke(cli_app, ["users", "reject", "alice@example.com", "--no-email"])

    db = project_dir / "parbaked.db"
    engine = create_engine(f"sqlite:///{db}")
    with Session(engine) as s:
        user = s.exec(select(User).where(User.email == "alice@example.com")).first()
        assert user is not None
        assert user.revoked_at is not None


def test_users_approve_does_not_claim_email_sent_when_transport_fails(
    project_dir: Path, monkeypatch
) -> None:
    """Caught by Devin Review on PR #58. Old code gated 'email sent' on the
    send not raising; after the refactor ``safe_send`` swallows the
    exception, so the CLI needed a recording-transport to stay honest.
    """

    # Patch make_email_transport to return one that always raises.
    class _Boom:
        def send(self, message):
            raise RuntimeError("Resend is down")

    import parbaked.cli.users as users_mod

    monkeypatch.setattr(users_mod, "make_email_transport", lambda config: _Boom())

    result = runner.invoke(cli_app, ["users", "approve", "alice@example.com"])
    assert result.exit_code == 0
    assert "✓ approved alice@example.com" in result.output
    # CRUCIAL: must NOT lie about a successful email send
    assert "welcome email sent" not in result.output
    # SHOULD report the failure so the operator can find it in the log
    combined = result.output + (result.stderr if hasattr(result, "stderr") else "")
    assert "welcome email failed" in combined or "email failed" in combined


# -------------------- CLI fires consumer hooks (#332) --------------------
#
# The HTTP path bakes the autoloaded ``hooks.py`` into the ``Parbaked``
# instance via ``runtime.create_app``. The CLI runs in a separate process
# and would otherwise instantiate an empty ``Hooks()``, silently dropping
# the consumer's lifecycle callbacks. These tests pin the CLI-side
# autoload so AGENTS.md's "CLI ≡ admin UI" contract holds.


@pytest.mark.parametrize(
    ("subcommand", "hook_name"),
    [("approve", "on_approve"), ("reject", "on_reject")],
)
def test_users_cli_fires_consumer_hook(project_dir: Path, subcommand: str, hook_name: str) -> None:
    sentinel = project_dir / f"{hook_name}_fired.txt"
    (project_dir / "hooks.py").write_text(
        "from pathlib import Path\n"
        "\n"
        f"def {hook_name}(user):\n"
        f"    Path({str(sentinel)!r}).write_text(user.email)\n"
    )

    result = runner.invoke(cli_app, ["users", subcommand, "alice@example.com", "--no-email"])
    assert result.exit_code == 0, result.output
    assert sentinel.exists(), (
        f"{hook_name} did NOT fire on the CLI path — autoload missing, "
        "consumer hooks silently dropped (#332)."
    )
    assert sentinel.read_text() == "alice@example.com"


def test_users_approve_cli_no_hooks_py_does_not_crash(project_dir: Path) -> None:
    """Missing ``hooks.py`` is a silent no-op — approve still succeeds
    (pins the empty-kwargs branch of ``_autoload_consumer_hooks`` on the
    CLI path).
    """
    assert not (project_dir / "hooks.py").exists()
    result = runner.invoke(cli_app, ["users", "approve", "alice@example.com", "--no-email"])
    assert result.exit_code == 0, result.output
    assert "approved alice@example.com" in result.output


def test_users_approve_cli_hook_exception_does_not_crash(project_dir: Path) -> None:
    """A raising consumer hook is swallowed + logged (same defensive
    behaviour the HTTP path has via ``Hooks.fire``); the DB transition
    still commits.
    """
    (project_dir / "hooks.py").write_text(
        "def on_approve(user):\n    raise RuntimeError('consumer hook is broken')\n"
    )

    result = runner.invoke(cli_app, ["users", "approve", "alice@example.com", "--no-email"])
    assert result.exit_code == 0, result.output
    assert "approved alice@example.com" in result.output

    show = runner.invoke(cli_app, ["users", "show", "alice@example.com"])
    assert "status:       active" in show.output


def test_users_approve_cli_hook_can_import_project_root_siblings(
    project_dir: Path,
) -> None:
    """#409: a hook that does ``from utils import slack_ping`` inside its
    body must successfully resolve the sibling module — the project root
    has to be on ``sys.path`` at hook-fire time. Without the fix the
    hook fires, raises ``ModuleNotFoundError``, the traceback is
    swallowed by ``Hooks.fire``, and the CLI prints ✓ approved with no
    side-effects (the silent worst case #409 documents).

    This is the exact-shape repro from the issue: lazy import inside the
    callback body, not top-of-file.
    """
    # Use a unique helper-module name so collisions with anything
    # else on PYTHONPATH can't hide a real regression.
    helper_name = "cli_sibling_409_helper"
    (project_dir / f"{helper_name}.py").write_text(
        'def slack_ping(email):\n    return f"pinged {email}"\n'
    )
    sentinel = project_dir / "sibling_fired.txt"
    (project_dir / "hooks.py").write_text(
        "from pathlib import Path\n"
        "\n"
        "def on_approve(user):\n"
        f"    from {helper_name} import slack_ping\n"
        f"    Path({str(sentinel)!r}).write_text(slack_ping(user.email))\n"
    )

    result = runner.invoke(cli_app, ["users", "approve", "alice@example.com", "--no-email"])
    assert result.exit_code == 0, result.output
    assert "approved alice@example.com" in result.output
    assert sentinel.exists(), (
        "on_approve's lazy ``from <sibling> import ...`` raised "
        "ModuleNotFoundError inside Hooks.fire — #409 silent-fail. "
        "Project root must be on sys.path at hook-fire time."
    )
    assert sentinel.read_text() == "pinged alice@example.com"


# -------------------- duplicate-state transitions (#336) --------------------
#
# Symmetric to the service-layer tests in test_approve_service.py: assert
# the CLI surface treats a second ``approve``/``reject`` of an
# already-in-state user as informational (exit 0, no email re-send, no
# duplicate audit / hook). #334 fixes the unrelated unknown-user exit code
# to 1 but explicitly carves out this case: "already active" /
# "already rejected" is informational, exit 0.


def test_users_approve_already_active_is_informational_no_email(
    project_dir: Path, monkeypatch
) -> None:
    """#336: a second ``parbaked users approve <already-active>`` must not
    re-send the welcome email.

    Recording transport pins the assertion at the CLI surface — the
    service-layer test in test_approve_service.py pins the same thing one
    level down. We need both: the service-layer guard is the actual
    defence, but a future CLI rewrite that grew its own email send before
    calling the service would slip past the service-level test.
    """
    sent: list = []

    class _Recording:
        def send(self, message) -> None:
            sent.append(message)

    import parbaked.cli.users as users_mod

    monkeypatch.setattr(users_mod, "make_email_transport", lambda config: _Recording())

    # First approve: transitions pending → active and sends the welcome.
    first = runner.invoke(cli_app, ["users", "approve", "alice@example.com"])
    assert first.exit_code == 0, first.output
    assert "approved alice@example.com" in first.output
    assert len(sent) == 1, "first approve should send one welcome email"

    # Second approve: row is already active. Informational message, no
    # second send. ``info()`` writes to stdout — same convention #334
    # carves out for the "is already X" no-op branch.
    second = runner.invoke(cli_app, ["users", "approve", "alice@example.com"])
    assert second.exit_code == 0, second.output
    assert "already active" in second.output
    assert "approved alice@example.com" not in second.output
    assert len(sent) == 1, (
        f"duplicate approve must NOT re-send the welcome email (got {len(sent)} sends, expected 1)"
    )


def test_users_reject_already_rejected_is_informational_no_email(
    project_dir: Path, monkeypatch
) -> None:
    """#336: a second ``parbaked users reject <already-rejected>`` must not
    re-send the rejection email. Symmetric to the approve case above.
    """
    sent: list = []

    class _Recording:
        def send(self, message) -> None:
            sent.append(message)

    import parbaked.cli.users as users_mod

    monkeypatch.setattr(users_mod, "make_email_transport", lambda config: _Recording())

    first = runner.invoke(cli_app, ["users", "reject", "alice@example.com"])
    assert first.exit_code == 0, first.output
    assert "rejected alice@example.com" in first.output
    assert len(sent) == 1, "first reject should send one rejection email"

    second = runner.invoke(cli_app, ["users", "reject", "alice@example.com"])
    assert second.exit_code == 0, second.output
    assert "already rejected" in second.output
    assert "rejected alice@example.com" not in (
        # Only match the success line; the "already rejected" message
        # legitimately contains the email after a different word.
        "\n".join(line for line in second.output.splitlines() if "✓" in line)
    )
    assert len(sent) == 1, (
        f"duplicate reject must NOT re-send the rejection email (got {len(sent)} sends, expected 1)"
    )


# -------------------- admin reset-password --------------------


def test_admin_reset_password_writes_new_value(project_dir: Path) -> None:
    secrets_file = project_dir / ".parbaked.json"
    old = json.loads(secrets_file.read_text()).get("admin_password")

    result = runner.invoke(cli_app, ["admin", "reset-password"])
    assert result.exit_code == 0, result.output
    new = json.loads(secrets_file.read_text())["admin_password"]
    assert new and new != old


def test_admin_reset_password_does_not_print_password_to_stdout(
    project_dir: Path,
) -> None:
    """#337: the new password must NEVER appear in command output.

    Printing it to stdout leaks the credential to terminal scrollback,
    tmux/screen capture buffers, asciinema/script recordings, and
    pair-programming screenshots. The user reads it back from
    ``.parbaked.json`` instead.
    """
    secrets_file = project_dir / ".parbaked.json"

    result = runner.invoke(cli_app, ["admin", "reset-password"])
    assert result.exit_code == 0, result.output

    new_password = json.loads(secrets_file.read_text())["admin_password"]
    assert new_password, "fixture sanity: a password was actually written"
    assert new_password not in result.output, (
        "admin reset-password leaked the new password to stdout — "
        "this is the #337 regression. The password must only land in "
        f".parbaked.json, never in command output. Got: {result.output!r}"
    )
    # The user still needs to know WHERE to read it from.
    assert ".parbaked.json" in result.output
    # And HOW to read it (no guessing the jq incantation).
    assert "jq" in result.output and "admin_password" in result.output


def test_admin_reset_password_preserves_other_secrets(project_dir: Path) -> None:
    secrets_file = project_dir / ".parbaked.json"
    before = json.loads(secrets_file.read_text())

    runner.invoke(cli_app, ["admin", "reset-password"])
    after = json.loads(secrets_file.read_text())

    assert after["jwt_secret"] == before["jwt_secret"]
    assert after["approval_token_secret"] == before["approval_token_secret"]
    assert after["admin_password"] != before.get("admin_password")


def test_admin_reset_password_outside_project_refuses(tmp_path: Path, monkeypatch) -> None:
    """#390: running `admin reset-password` outside a parbaked project
    must refuse with the same `No parbaked.toml in this directory`
    error every other long-running command uses — and must NOT write
    a ``.parbaked.json`` into the operator's cwd. The previous
    behaviour silently rotated the admin password and dropped a
    secrets file wherever cwd happened to be (often ``/tmp``), while
    the real project kept the old password.
    """
    monkeypatch.chdir(tmp_path)
    assert not (tmp_path / "parbaked.toml").exists(), (
        "fixture sanity: this test runs in a dir with NO parbaked.toml"
    )

    result = runner.invoke(cli_app, ["admin", "reset-password"])

    assert result.exit_code == 1, result.output
    combined = result.output + (result.stderr if hasattr(result, "stderr") else "")
    assert "parbaked.toml" in combined
    # The destructive side-effect the bug was about: a brand-new
    # ``.parbaked.json`` materialising in a non-project directory.
    assert not (tmp_path / ".parbaked.json").exists(), (
        "admin reset-password leaked a .parbaked.json into a non-project "
        "directory — this is the #390 regression."
    )


# -------------------- email status (#338) --------------------
#
# ``parbaked email status`` mirrors the MCP ``email_setup_status`` tool
# via the shared :mod:`parbaked.operations.email_status` op. The CLI
# prints a human-readable summary by default; ``--json`` emits the
# exact dict the MCP tool returns so the two surfaces stay in lockstep.


@pytest.fixture
def email_project(tmp_path: Path, monkeypatch) -> Path:
    """A minimal parbaked project root — just ``parbaked.toml``.

    The ``status`` command only needs ``ParbakedConfig`` + cwd
    detection; no DB / schema work required.
    """
    import os

    monkeypatch.chdir(tmp_path)
    # Strip any inherited PARBAKED_* env vars so each test controls the
    # exact env it cares about (the CI runner sometimes carries
    # PARBAKED_ADMIN_EMAIL from earlier tests).
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    return tmp_path


def test_email_status_without_parbaked_toml_errors(tmp_path: Path, monkeypatch) -> None:
    """Outside a parbaked project the command must fail with a clear
    pointer rather than crashing on a missing ``parbaked.toml``.
    """
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, ["email", "status"])
    assert result.exit_code == 1, result.output
    # error() prints to stderr in real terminals but CliRunner mixes
    # them by default — check the combined output.
    combined = result.output + (result.stderr if hasattr(result, "stderr") else "")
    assert "No parbaked.toml" in combined or "parbaked.toml" in combined


def test_email_status_reports_disabled(email_project: Path) -> None:
    """No resend_key + no admin_email = dashboard-only mode."""
    result = runner.invoke(cli_app, ["email", "status"])
    assert result.exit_code == 0, result.output
    assert "disabled" in result.output.lower()
    # The next-step hint is the whole reason this command exists.
    assert "parbaked email setup" in result.output


def test_email_status_reports_console_when_admin_email_set(
    email_project: Path, monkeypatch
) -> None:
    """admin_email but no resend_key = console transport."""
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "ops@example.com")
    result = runner.invoke(cli_app, ["email", "status"])
    assert result.exit_code == 0, result.output
    assert "Console" in result.output
    # Hint points operator toward real delivery setup.
    assert "parbaked email setup" in result.output


def test_email_status_reports_resend_when_key_set(email_project: Path, monkeypatch) -> None:
    """resend_key set = Resend transport. With the default mail_from
    that's the sandbox sender — the hint must call that out.
    """
    monkeypatch.setenv("PARBAKED_RESEND_KEY", "re_xxx")
    result = runner.invoke(cli_app, ["email", "status"])
    assert result.exit_code == 0, result.output
    assert "Resend" in result.output
    assert "sandbox" in result.output.lower()


def test_email_status_no_sandbox_hint_when_mail_from_set(email_project: Path, monkeypatch) -> None:
    """A non-default ``PARBAKED_MAIL_FROM`` flips off the sandbox flag —
    the operator has presumably verified a domain at this point.
    """
    monkeypatch.setenv("PARBAKED_RESEND_KEY", "re_xxx")
    monkeypatch.setenv("PARBAKED_MAIL_FROM", "hello@mydomain.com")
    result = runner.invoke(cli_app, ["email", "status"])
    assert result.exit_code == 0, result.output
    assert "hello@mydomain.com" in result.output
    # When configured for a real domain we don't want the sandbox
    # warning to fire — it would be misleading.
    assert "Resend sandbox sender" not in result.output


def test_email_status_never_prints_resend_key(email_project: Path, monkeypatch) -> None:
    """The key value itself must NOT appear in human output, only
    whether one is configured. Admin tooling that prints secrets is
    how secrets end up in shell history.
    """
    monkeypatch.setenv("PARBAKED_RESEND_KEY", "re_supersecret_must_not_leak_1234")
    result = runner.invoke(cli_app, ["email", "status"])
    assert result.exit_code == 0, result.output
    assert "supersecret_must_not_leak" not in result.output
    assert "re_supersecret" not in result.output


def test_email_status_json_matches_mcp_tool_shape(email_project: Path, monkeypatch) -> None:
    """``--json`` emits the exact dict the MCP tool returns — the two
    surfaces share :func:`parbaked.operations.email_status.email_status_dict`
    so an agent can read the CLI's JSON output without re-learning a
    second schema.
    """
    monkeypatch.setenv("PARBAKED_RESEND_KEY", "re_xxx")
    monkeypatch.setenv("PARBAKED_MAIL_FROM", "hello@mydomain.com")
    result = runner.invoke(cli_app, ["email", "status", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["mode"] == "resend"
    assert payload["transport"] == "Resend"
    assert payload["enabled"] is True
    assert payload["from"] == "hello@mydomain.com"
    assert payload["sandbox_sender"] is False
    assert payload["key_configured"] is True


def test_email_status_json_never_includes_resend_key_value(
    email_project: Path, monkeypatch
) -> None:
    """Same secret-leak discipline as the human output: the JSON
    payload must not carry the raw key, only the ``key_configured``
    boolean.
    """
    monkeypatch.setenv("PARBAKED_RESEND_KEY", "re_supersecret_must_not_leak_1234")
    result = runner.invoke(cli_app, ["email", "status", "--json"])
    assert result.exit_code == 0, result.output
    assert "supersecret_must_not_leak" not in result.output


def test_email_status_json_disabled_payload_has_no_secrets_or_from(
    email_project: Path,
) -> None:
    """In disabled mode the payload should not advertise a fake
    sender — the CLI human output skips the row too.
    """
    result = runner.invoke(cli_app, ["email", "status", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["mode"] == "disabled"
    assert payload["enabled"] is False
    assert payload["key_configured"] is False
    assert "from" not in payload  # disabled mode has no sender


# -------------------- parbaked status --json (#318 partial) --------------------
#
# ``--json`` on ``parbaked status`` emits the same dict the MCP
# ``tool_status`` returns — field names match exactly so shell pipelines
# and agents that don't speak MCP can read parbaked deploy / runtime
# state structurally. ANSI styling is stripped, and the
# not-in-a-project error path emits a JSON envelope to stderr with
# stdout empty and exit 1 (mirrors the precedent set by #380 for
# ``users show --json``).


@pytest.fixture
def status_project(tmp_path: Path, monkeypatch) -> Path:
    """A minimal parbaked project root with a deploy state file and
    a ``.parbaked.json`` so the ``status`` payload has interesting
    blocks to assert on.
    """
    import os

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "ops@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://localhost:8000")

    (tmp_path / "parbaked.toml").write_text(
        'app_name = "demo"\napp_url = "http://localhost:8000"\n'
    )
    (tmp_path / ".parbaked.json").write_text(
        json.dumps(
            {
                "jwt_secret": "S3CRET-NOT-PRINTED",
                "approval_token_secret": "S3CRET-NOT-PRINTED-EITHER",
            }
        )
    )
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        json.dumps(
            {
                "fly_app_name": "demo-abc12",
                "first_deploy_at": "2025-01-01T00:00:00Z",
            }
        )
    )
    return tmp_path


def test_status_json_matches_mcp_tool_shape(status_project: Path) -> None:
    """``parbaked status --json`` from inside a project must emit the
    same dict ``tool_status`` returns — same keys, same value types,
    byte-for-byte interchangeable with the MCP surface.
    """
    result = runner.invoke(cli_app, ["status", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    # Envelope shape mirrors ``tool_status`` exactly: ``{"ok": true, ...}``
    # — the CLI and MCP surfaces are interchangeable so a consumer's
    # ``jq`` query works against either.
    assert payload["ok"] is True
    # Top-level keys must match the MCP tool's return shape exactly —
    # if a field drops out, an agent swapping between the CLI surface
    # and the MCP tool would silently get inconsistent data.
    expected_keys = {
        "ok",
        "parbaked_version",
        "app_name",
        "app_url",
        "env",
        "database_url",
        "email",
        "deploy",
        "migrations",
        "secrets",
    }
    assert expected_keys.issubset(set(payload.keys())), (
        f"missing top-level fields: {expected_keys - set(payload.keys())}"
    )
    assert payload["app_name"] == "demo"
    assert payload["app_url"] == "http://localhost:8000"
    # Deploy block flattens the cached state.
    assert payload["deploy"]["deployed"] is True
    assert payload["deploy"]["fly_app_name"] == "demo-abc12"
    assert payload["deploy"]["url"] == "https://demo-abc12.fly.dev"
    # Secret values are NEVER returned — only the names.
    assert payload["secrets"]["names"] == [
        "approval_token_secret",
        "jwt_secret",
    ]
    assert "S3CRET-NOT-PRINTED" not in result.stdout


def test_status_json_strips_ansi(status_project: Path) -> None:
    """``--json`` mode must not emit ANSI escape codes — the whole
    point is feeding the output to ``jq`` or another parser.
    """
    result = runner.invoke(cli_app, ["status", "--json"])
    assert result.exit_code == 0, result.output
    assert "\x1b[" not in result.stdout


def test_status_json_outside_project_exits_nonzero_with_json_error(
    tmp_path: Path, monkeypatch
) -> None:
    """Outside a parbaked project in ``--json`` mode: stdout must be
    empty (so ``jq`` doesn't try to parse human prose), stderr carries
    a JSON error object, exit 1 — mirroring the precedent set by
    ``users show --json`` for the not-found path (#380).

    The module-level ``runner`` is a default ``CliRunner()`` which on
    click 8.x mixes stderr into stdout (and raises ``ValueError`` on
    ``result.stderr``). To validate the stream separation contract we
    need a dedicated runner with ``mix_stderr=False`` — falling back
    to a default-constructed runner on click 8.2+ where the kwarg is
    gone and stderr is always separate.
    """
    monkeypatch.chdir(tmp_path)
    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()
    result = split_runner.invoke(cli_app, ["status", "--json"])
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    # The stderr payload must itself be valid JSON — an agent watching
    # both streams should be able to ``json.loads`` either.
    err_payload = json.loads(result.stderr)
    # Error envelope mirrors the MCP ``tool_status`` error shape so a
    # consumer branching on ``payload["ok"]`` works against either
    # surface — KeyError-on-error would break that contract.
    assert err_payload["ok"] is False
    assert "parbaked.toml" in err_payload["error"]


def test_email_status_json_strips_ansi(email_project: Path) -> None:
    """``--json`` mode must not emit ANSI escape codes — the whole
    point is feeding the output to ``jq`` or another parser.
    """
    result = runner.invoke(cli_app, ["email", "status", "--json"])
    assert result.exit_code == 0, result.output
    assert "\x1b[" not in result.stdout


def test_email_status_json_outside_project_exits_nonzero_with_json_error(
    tmp_path: Path, monkeypatch
) -> None:
    """Outside a parbaked project in ``--json`` mode: stdout must be
    empty (so ``jq`` doesn't try to parse human prose), stderr carries
    a JSON error object, exit 1 — mirroring the precedent set by
    ``users show --json`` for the not-found path (#380) and
    ``status --json`` for the not-in-a-project path (#383).

    The module-level ``runner`` is a default ``CliRunner()`` which on
    click 8.x mixes stderr into stdout (and raises ``ValueError`` on
    ``result.stderr``). To validate the stream separation contract we
    need a dedicated runner with ``mix_stderr=False`` — falling back
    to a default-constructed runner on click 8.2+ where the kwarg is
    gone and stderr is always separate.
    """
    monkeypatch.chdir(tmp_path)
    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()
    result = split_runner.invoke(cli_app, ["email", "status", "--json"])
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    # The stderr payload must itself be valid JSON — an agent watching
    # both streams should be able to ``json.loads`` either.
    err_payload = json.loads(result.stderr)
    # Error envelope mirrors the MCP ``tool_email_setup_status`` error
    # shape so a consumer branching on ``payload["ok"]`` works against
    # either surface — KeyError-on-error would break that contract.
    assert err_payload["ok"] is False
    assert "parbaked.toml" in err_payload["error"]


# -------------------- parbaked deploy status --json (#318 partial) --------------------
#
# ``--json`` on ``parbaked deploy status`` emits the same dict the MCP
# ``tool_deploy_status`` returns — same field names, same value types,
# byte-for-byte interchangeable. ANSI styling is stripped, and the
# not-in-a-project error path emits a JSON envelope to stderr with
# stdout empty and exit 1 (mirrors the precedent set by #380 for
# ``users show --json`` and #383 for ``status --json``).


@pytest.fixture
def deployed_project(tmp_path: Path, monkeypatch) -> Path:
    """A minimal parbaked project root with a cached deploy state — the
    shape ``parbaked init`` writes on first successful deploy.
    """
    import os

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    (tmp_path / "parbaked.toml").write_text('app_name = "demo"\n')
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        json.dumps(
            {
                "fly_app_name": "demo-abc12",
                "first_deploy_at": "2025-01-01T00:00:00Z",
            }
        )
    )
    return tmp_path


def test_deploy_status_json_matches_mcp_tool_shape(deployed_project: Path) -> None:
    """``parbaked deploy status --json`` from inside a deployed project
    must emit the same dict ``tool_deploy_status`` returns — same keys,
    same value types, byte-for-byte interchangeable with the MCP surface.
    """
    result = runner.invoke(cli_app, ["deploy", "status", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    # Envelope shape mirrors ``tool_deploy_status`` exactly:
    # ``{"ok": true, "deployed": true, ...}`` — the CLI and MCP surfaces
    # are interchangeable so a consumer's ``jq`` query works against
    # either.
    assert payload["ok"] is True
    assert payload["deployed"] is True
    assert payload["fly_app_name"] == "demo-abc12"
    assert payload["url"] == "https://demo-abc12.fly.dev"
    assert payload["first_deploy_at"] == "2025-01-01T00:00:00Z"


def test_deploy_status_json_not_yet_deployed(tmp_path: Path, monkeypatch) -> None:
    """In a parbaked project that hasn't run ``parbaked init`` yet,
    ``--json`` must still emit ``{"ok": true, "deployed": false}`` —
    no error envelope, just the structural answer to "is it deployed?"
    """
    import os

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    (tmp_path / "parbaked.toml").write_text('app_name = "demo"\n')
    result = runner.invoke(cli_app, ["deploy", "status", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload == {"ok": True, "deployed": False}


def test_deploy_status_json_strips_ansi(deployed_project: Path) -> None:
    """``--json`` mode must not emit ANSI escape codes — the whole
    point is feeding the output to ``jq`` or another parser.
    """
    result = runner.invoke(cli_app, ["deploy", "status", "--json"])
    assert result.exit_code == 0, result.output
    assert "\x1b[" not in result.stdout


def test_deploy_status_json_outside_project_exits_nonzero_with_json_error(
    tmp_path: Path, monkeypatch
) -> None:
    """Outside a parbaked project in ``--json`` mode: stdout must be
    empty (so ``jq`` doesn't try to parse human prose), stderr carries
    a JSON error object, exit 1 — mirroring the precedent set by
    ``users show --json`` for the not-found path (#380) and
    ``status --json`` for the not-in-a-project path (#383).
    """
    monkeypatch.chdir(tmp_path)
    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()
    result = split_runner.invoke(cli_app, ["deploy", "status", "--json"])
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    # The stderr payload must itself be valid JSON — an agent watching
    # both streams should be able to ``json.loads`` either.
    err_payload = json.loads(result.stderr)
    # Error envelope mirrors the MCP ``tool_deploy_status`` error shape
    # so a consumer branching on ``payload["ok"]`` works against either
    # surface — KeyError-on-error would break that contract.
    assert err_payload["ok"] is False
    assert "parbaked.toml" in err_payload["error"]


def test_deploy_status_human_reports_deployed(deployed_project: Path) -> None:
    """Default (no ``--json``) output is human-readable rows. The fly
    app name + url must appear so the operator can copy-paste them.
    """
    result = runner.invoke(cli_app, ["deploy", "status"])
    assert result.exit_code == 0, result.output
    assert "demo-abc12" in result.output
    assert "https://demo-abc12.fly.dev" in result.output


def test_deploy_no_subcommand_still_invokes_deploy(tmp_path: Path, monkeypatch) -> None:
    """``parbaked deploy`` (no subcommand) must keep delegating to the
    underlying ``fly deploy`` orchestration — converting ``deploy`` into
    a typer group with a ``status`` subcommand must not break the
    headline verb. The project has no parbaked.toml so the deploy bails
    early with the friendly "no parbaked.toml" message — exit 1 but
    via the deploy code path, not click's "missing subcommand" error.
    """
    monkeypatch.chdir(tmp_path)
    # ``ops.deploy`` shells out to ``fly`` after the parbaked.toml
    # check. Without parbaked.toml the command fails early with our own
    # friendly message — proving ``parbaked deploy`` still routes
    # through ``ops.deploy`` and not click's "missing subcommand" path.
    result = runner.invoke(cli_app, ["deploy"])
    assert result.exit_code == 1, result.output
    combined = result.output + (result.stderr if hasattr(result, "stderr") else "")
    # The deploy code path can fail at one of three pre-flight checks:
    #   - parbaked.toml missing (local dev with no project)
    #   - Dockerfile missing (project exists but never deployed)
    #   - fly not found (CI runners without flyctl installed)
    # Any of the three proves the deploy command was actually invoked
    # (vs click's "missing subcommand" error, which is what we're
    # explicitly testing isn't happening).
    assert "parbaked.toml" in combined or "Dockerfile" in combined or "fly not found" in combined, (
        combined
    )


# -------------------- --help surface (doc-vs-reality fixes #148) --------------------


def test_top_level_help_uses_new_tagline() -> None:
    """``parbaked --help`` advertises the actual scope, not a generic blurb."""
    result = runner.invoke(cli_app, ["--help"])
    assert result.exit_code == 0
    assert "Signup + admin approval" in result.output
    assert "fly.io" in result.output
    assert "Agent-friendly" in result.output


def test_deploy_help_uses_function_docstring() -> None:
    """``parbaked deploy --help`` picks up the full ops.deploy docstring,
    not the old one-liner ``help=`` override.
    """
    result = runner.invoke(cli_app, ["deploy", "--help"])
    assert result.exit_code == 0
    assert "Dockerfile" in result.output
    assert "fly.toml" in result.output


def test_admin_help_lists_what_it_manages() -> None:
    """``parbaked admin --help`` describes the actual sub-surface."""
    result = runner.invoke(cli_app, ["admin", "--help"])
    assert result.exit_code == 0
    assert "DB migrations" in result.output


def test_no_help_output_leaks_github_issue_numbers() -> None:
    """No ``parbaked <cmd> --help`` text contains a ``#NN`` reference —
    those are code-comment shorthand, not for end users.
    """
    targets = [
        ["--help"],
        ["dev", "--help"],
        ["tunnel", "--help"],
        ["deploy", "--help"],
        ["logs", "--help"],
        ["secrets", "--help"],
        ["destroy", "--help"],
        ["eject", "--help"],
        ["new", "--help"],
        ["init", "--help"],
        ["mcp", "--help"],
        ["version", "--help"],
        ["users", "--help"],
        ["users", "list", "--help"],
        ["users", "show", "--help"],
        ["users", "approve", "--help"],
        ["users", "reject", "--help"],
        ["users", "issue-reset", "--help"],
        ["admin", "--help"],
        ["admin", "reset-password", "--help"],
        ["admin", "invite", "--help"],
        ["admin", "migrate", "--help"],
        ["email", "--help"],
        ["email", "status", "--help"],
        ["deploy", "status", "--help"],
    ]
    leaks: list[tuple[str, str]] = []
    for argv in targets:
        result = runner.invoke(cli_app, argv)
        # Some --help paths exit 2 (no_args_is_help); we only care about the text.
        match = re.search(r"#\d+", result.output)
        if match:
            leaks.append((" ".join(argv), match.group(0)))
    assert not leaks, f"Issue refs leaked into --help: {leaks}"


# -------------------- --version / -V (#317) --------------------
#
# ``parbaked --version`` / ``-V`` is the de-facto Unix convention (git,
# python, node, uv, ruff, …). Before #317 the only way to read the
# version was the ``parbaked version`` subcommand — the flag form
# crashed with "No such option". These tests pin the flag *and* preserve
# the existing subcommand.
#
# CI gotcha: rich/typer wraps long output at the terminal width, so
# version output may contain ANSI escapes / line-wrapping whitespace.
# We strip ANSI and collapse whitespace before asserting.


def _flatten(text: str) -> str:
    """Strip ANSI escapes and collapse whitespace for terminal-width-safe
    assertions."""
    return " ".join(_ANSI_RE.sub("", text).split())


def test_version_flag_long_prints_version_and_exits_zero() -> None:
    """``parbaked --version`` prints ``parbaked <version>`` and exits 0."""
    from parbaked import __version__

    result = runner.invoke(cli_app, ["--version"])
    assert result.exit_code == 0, result.output
    assert f"parbaked {__version__}" in _flatten(result.output)


def test_version_flag_short_prints_version_and_exits_zero() -> None:
    """``parbaked -V`` matches ``--version`` (#317)."""
    from parbaked import __version__

    result = runner.invoke(cli_app, ["-V"])
    assert result.exit_code == 0, result.output
    assert f"parbaked {__version__}" in _flatten(result.output)


def test_version_subcommand_still_works() -> None:
    """The existing ``parbaked version`` subcommand stays as-is — the
    --version flag is additive, not a replacement. Post-#967 the
    subcommand emits ``parbaked <v>`` (matching ``--version`` / ``-V``)
    rather than the bare version string.
    """
    from parbaked import __version__

    result = runner.invoke(cli_app, ["version"])
    assert result.exit_code == 0, result.output
    assert f"parbaked {__version__}" in _flatten(result.output)


def test_version_subcommand_matches_flag_shape() -> None:
    """``parbaked version`` and ``parbaked --version`` / ``-V`` emit the
    same ``parbaked <v>`` string (#967). Pre-#967 the subcommand printed
    the bare version with no ``parbaked `` prefix, so agents parsing
    both surfaces got different strings — pinned here so the parity
    can't drift again.
    """
    from parbaked import __version__

    sub_out = _flatten(runner.invoke(cli_app, ["version"]).output).strip()
    long_out = _flatten(runner.invoke(cli_app, ["--version"]).output).strip()
    short_out = _flatten(runner.invoke(cli_app, ["-V"]).output).strip()
    expected = f"parbaked {__version__}"
    assert sub_out == expected
    assert long_out == expected
    assert short_out == expected


def test_version_flag_listed_in_root_help() -> None:
    """``parbaked --help`` advertises ``--version`` / ``-V`` under
    root-level Options — agents and humans scanning ``--help`` should
    discover it without falling back to the subcommand.
    """
    result = runner.invoke(cli_app, ["--help"])
    assert result.exit_code == 0
    flat = _flatten(result.output)
    assert "--version" in flat
    assert "-V" in flat


# -------------------- version --json (#393 part 2) --------------------
#
# ``parbaked version --json`` mirrors the JSON envelope pattern from
# ``parbaked status --json`` (#383) / ``email setup status --json``
# (#385) / ``deploy status --json`` (#385) so shell pipelines and
# agents that want to verify the install structurally have a
# byte-stable surface rather than parsing the human-readable
# ``parbaked --version`` string. The payload is a single line of
# pretty-printed JSON with ``ok``, ``parbaked_version``,
# ``python_version``, and ``install_path``.


@pytest.mark.parametrize("flags", [[], ["--quiet"]])
def test_version_subcommand_json_emits_envelope(flags: list[str]) -> None:
    """``parbaked version --json`` exits 0 and emits a parseable JSON
    document with the documented keys (#393 part 2). The CLI surface
    mirrors the MCP-style ``{"ok": true, ...}`` envelope used elsewhere
    so consumers can branch on ``payload["ok"]`` uniformly.
    """
    from parbaked import __version__

    result = runner.invoke(cli_app, [*flags, "version", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["parbaked_version"] == __version__
    # ``python_version`` is a dotted string like ``3.14.2`` —
    # ``platform.python_version()`` always returns "X.Y.Z" so the
    # leading digit / dot test is enough to pin the shape without
    # tying the test to a specific interpreter version.
    assert isinstance(payload["python_version"], str)
    assert payload["python_version"][:1].isdigit()
    assert "." in payload["python_version"]
    # ``install_path`` is the on-disk path of the loaded ``parbaked``
    # package — present whenever the package was loaded from a file
    # (the only case we don't cover is a future zipapp / pyoxidizer
    # build, where the key would be ``None``). In normal pytest /
    # ``uv run`` invocations it's a non-empty string.
    assert payload["install_path"] is None or isinstance(payload["install_path"], str)


def test_version_subcommand_default_shape() -> None:
    """``parbaked version`` without ``--json`` emits ``parbaked <v>``
    (matching ``--version`` / ``-V``). Pinned so adding the ``--json``
    branch can't regress the default surface, and so the post-#967
    prefix can't drift back to the bare string an agent parsing both
    surfaces would have to special-case.
    """
    from parbaked import __version__

    result = runner.invoke(cli_app, ["version"])
    assert result.exit_code == 0, result.output
    assert f"parbaked {__version__}" in _flatten(result.output)


def test_version_subcommand_help_advertises_json() -> None:
    """``parbaked version --help`` lists the ``--json`` flag so
    operators scanning ``--help`` discover the structured surface
    without having to read the source (#393 part 2).
    """
    result = runner.invoke(cli_app, ["version", "--help"])
    assert result.exit_code == 0, result.output
    assert "--json" in _flatten(result.output)


# -------------------- -h shortcut + --install-completion (#318 partial) --------------------
#
# ``-h`` as an alias for ``--help`` is the de-facto Unix convention every
# dev tool a vibe-coder reaches for already honours (git, docker, fly,
# uv, gh, ruff). Same story for ``--install-completion`` —
# bash/zsh/fish/powershell tab-completion is what makes the CLI
# discoverable from inside an editor or fresh shell. Both ship with
# typer for free; #318 just hadn't enabled them.


def test_dash_h_shortcut_matches_help() -> None:
    """``parbaked -h`` exits 0 and prints the same help surface as
    ``parbaked --help`` (#318 partial). The flag-options output varies
    slightly (one shows ``-h, --help``, the other shows the resolved
    flag), so we assert the load-bearing pieces: exit code, the
    ``Usage:`` header, and the tagline that pins it to root help.
    """
    short = runner.invoke(cli_app, ["-h"])
    long = runner.invoke(cli_app, ["--help"])
    assert short.exit_code == 0, short.output
    assert long.exit_code == 0, long.output
    assert "Usage:" in short.output
    assert "Signup + admin approval" in short.output
    assert "Signup + admin approval" in long.output


def test_dash_h_propagates_to_subcommand_groups() -> None:
    """``-h`` works on each ``add_typer`` group too — typer doesn't
    propagate the root ``context_settings`` automatically, so each
    sub-Typer (``users``, ``admin``, ``email``) repeats the opt-in.
    Regression-guard so a future group added without the opt-in fails
    here rather than surprising a user.
    """
    for group in ("users", "admin", "email"):
        result = runner.invoke(cli_app, [group, "-h"])
        assert result.exit_code == 0, (group, result.output)
        assert "Usage:" in result.output, (group, result.output)


def test_help_advertises_install_completion_options() -> None:
    """``parbaked --help`` lists ``--install-completion`` and
    ``--show-completion`` — typer ships the callbacks for free with
    ``add_completion=True`` (#318 partial). Without this assertion a
    future ``add_completion=False`` regression would silently strip
    shell-completion support.
    """
    result = runner.invoke(cli_app, ["--help"])
    assert result.exit_code == 0, result.output
    flat = _flatten(result.output)
    assert "--install-completion" in flat
    assert "--show-completion" in flat


# -------------------- --install/show-completion $SHELL auto-detect (#392) --------------------
#
# v1.3.1a2 wired ``add_completion=True`` on the root Typer (#376), which
# delegated shell detection to typer's bundled ``shellingham`` path. On
# many real environments shellingham can't see the parent shell (CI,
# sandboxed subprocesses, ``uv tool run``, nested invocations) and
# silently returns ``None`` — so ``parbaked --install-completion``
# would print the infamous ``Shell None is not supported.`` and exit 1
# with no actionable hint. #392 replaces typer's detection with a
# ``$SHELL``-basename lookup: ``/bin/zsh`` → ``zsh``,
# ``/usr/local/bin/fish`` → ``fish``. Unrecognised / missing ``$SHELL``
# now prints a friendly error pointing at the dedicated
# ``parbaked completions <shell>`` subcommand instead of leaking the
# internal ``None`` value.


def test_show_completion_auto_detects_zsh_from_shell_env(monkeypatch) -> None:
    """``parbaked --show-completion`` with ``$SHELL=/bin/zsh`` prints
    the zsh completion script and exits 0 (#392). Pins the basename
    parse: ``/bin/zsh`` must canonicalise to ``zsh``."""
    monkeypatch.setenv("SHELL", "/bin/zsh")
    result = runner.invoke(cli_app, ["--show-completion"])
    assert result.exit_code == 0, result.output
    # ``#compdef parbaked`` is the zsh-specific marker in typer's
    # template — same assertion the ``parbaked completions zsh`` test
    # uses, so the auto-detect path and the explicit-shell path stay
    # in lockstep.
    assert "#compdef parbaked" in result.output
    assert "_PARBAKED_COMPLETE" in result.output


def test_show_completion_auto_detects_fish_from_full_path(monkeypatch) -> None:
    """``parbaked --show-completion`` with
    ``$SHELL=/usr/local/bin/fish`` (homebrew fish location on macOS)
    prints the fish completion script (#392). Pins that basename
    extraction handles deep paths, not just ``/bin/<shell>``."""
    monkeypatch.setenv("SHELL", "/usr/local/bin/fish")
    result = runner.invoke(cli_app, ["--show-completion"])
    assert result.exit_code == 0, result.output
    assert "_PARBAKED_COMPLETE" in result.output
    # ``complete`` is the fish-completion built-in that typer's
    # template emits; combined with the env-var marker above, this
    # uniquely identifies the fish script.
    assert "complete" in result.output


def test_show_completion_auto_detects_bash(monkeypatch) -> None:
    """``parbaked --show-completion`` with ``$SHELL=/bin/bash`` prints
    the bash completion script (#392)."""
    monkeypatch.setenv("SHELL", "/bin/bash")
    result = runner.invoke(cli_app, ["--show-completion"])
    assert result.exit_code == 0, result.output
    assert "_parbaked_completion" in result.output
    assert "complete -o default -F _parbaked_completion parbaked" in result.output


def test_show_completion_unset_shell_prints_friendly_error(monkeypatch) -> None:
    """``parbaked --show-completion`` with ``$SHELL`` unset exits 1
    with a friendly error pointing at ``parbaked completions <shell>``
    — instead of leaking typer's ``Shell None is not supported`` (the
    #392 bug)."""
    monkeypatch.delenv("SHELL", raising=False)
    result = runner.invoke(cli_app, ["--show-completion"])
    assert result.exit_code == 1, result.output
    # The error must mention the explicit-shell escape hatch AND list
    # every supported shell, so the user can fix the typo without
    # re-reading the manpage. We never want to print the literal
    # string "None" — that's the #392 regression itself.
    combined = result.output + (result.stderr if result.stderr_bytes else "")
    assert "None" not in combined, combined
    assert "parbaked completions" in combined
    for valid in ("bash", "zsh", "fish", "powershell"):
        assert valid in combined, f"missing valid shell {valid!r} in error: {combined!r}"


def test_show_completion_unsupported_shell_prints_friendly_error(monkeypatch) -> None:
    """``parbaked --show-completion`` with ``$SHELL=/bin/csh`` (a
    shell typer's renderer doesn't support) exits 1 with the same
    friendly error as the unset case — not the leaky ``Shell None is
    not supported`` (#392). csh / tcsh / ksh / nushell all land here."""
    monkeypatch.setenv("SHELL", "/bin/csh")
    result = runner.invoke(cli_app, ["--show-completion"])
    assert result.exit_code == 1, result.output
    combined = result.output + (result.stderr if result.stderr_bytes else "")
    assert "None" not in combined, combined
    assert "parbaked completions" in combined
    # The supported-shell list must surface so the operator knows
    # what canonical name to feed ``parbaked completions``.
    for valid in ("bash", "zsh", "fish", "powershell"):
        assert valid in combined, f"missing valid shell {valid!r} in error: {combined!r}"


def test_install_completion_auto_detects_shell(monkeypatch, tmp_path) -> None:
    """``parbaked --install-completion`` with ``$SHELL=/bin/zsh``
    installs the zsh completion script into a discoverable
    rc-file-adjacent location and exits 0 (#392). Uses a tmp ``$HOME``
    so the test doesn't touch the developer's real dotfiles.

    The exact file path is typer's concern — we just assert
    (a) something got written under ``$HOME``, and (b) the success
    banner identifies the shell, so a future typer refactor that
    moves the install location doesn't false-fail this test."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SHELL", "/bin/zsh")
    result = runner.invoke(cli_app, ["--install-completion"])
    assert result.exit_code == 0, result.output
    assert "zsh" in result.output
    # ``installed in`` is the human-readable confirmation typer emits
    # — pinning the substring guards against silent regressions to
    # ``Shell None is not supported`` (the #392 bug).
    assert "installed in" in result.output
    # At least one file under the tmp HOME — exact path is typer's
    # decision but ``--install-completion`` MUST actually write
    # somewhere, otherwise the success banner is a lie.
    written = list(tmp_path.rglob("*"))
    assert written, f"--install-completion didn't write anything under {tmp_path}"


def test_install_completion_unset_shell_prints_friendly_error(monkeypatch) -> None:
    """``parbaked --install-completion`` with ``$SHELL`` unset exits
    1 with the same friendly error as ``--show-completion`` — both
    flags must fail equivalently, otherwise users hit the #392 bug
    from a different angle."""
    monkeypatch.delenv("SHELL", raising=False)
    result = runner.invoke(cli_app, ["--install-completion"])
    assert result.exit_code == 1, result.output
    combined = result.output + (result.stderr if result.stderr_bytes else "")
    assert "None" not in combined, combined
    assert "parbaked completions" in combined


# -------------------- --quiet / --verbose (#318 partial) --------------------
#
# ``--quiet`` / ``-q`` and ``--verbose`` / ``-v`` are the de-facto Unix
# convention for log-level control on every dev CLI a vibe-coder reaches
# for (git, docker, fly, uv). Pre-#318 ``parbaked dev`` always printed
# the boot banner and there was no knob to bump uvicorn's log level
# without editing env vars. These tests pin the flag surface; the
# behavioural wiring lives in ``parbaked.cli._console.set_verbosity``.


@pytest.mark.parametrize("flag", ["--quiet", "-q"])
def test_version_subcommand_with_quiet_suppresses_human_output(flag: str) -> None:
    result = runner.invoke(cli_app, [flag, "version"])
    assert result.exit_code == 0, result.output
    assert result.output == ""


def test_eager_version_flag_with_quiet_still_emits_version() -> None:
    """The eager root version flag is separate from the subcommand."""
    from parbaked import __version__

    result = runner.invoke(cli_app, ["--quiet", "--version"])
    assert result.exit_code == 0, result.output
    assert result.stdout == f"parbaked {__version__}\n"


def test_verbose_dev_help_works() -> None:
    """``parbaked -v dev --help`` is a sanity check that ``-v`` doesn't
    break unrelated subcommand parsing (#318 partial). ``--help`` is
    inert so we just check exit 0 + the dev tagline.
    """
    result = runner.invoke(cli_app, ["-v", "dev", "--help"])
    assert result.exit_code == 0, result.output
    assert "Run the app locally with uvicorn" in _flatten(result.output)


def test_quiet_and_verbose_are_mutually_exclusive() -> None:
    """``parbaked -q -v anything`` is a usage error: typer exits 2 and
    the error message mentions both flags (#318 partial). Convention
    every dev CLI that ships both honours (git, docker, fly, uv) — the
    operator can't simultaneously want less and more output.
    """
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["-q", "-v", "version"])
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    flat = _flatten(result.stderr)
    # Error wording mentions both flag pairs so the operator sees what
    # they passed and what's blocked. Substring matches are
    # spelling-tolerant — a future re-word that still names both flags
    # passes.
    assert "--quiet" in flat or "-q" in flat
    assert "--verbose" in flat or "-v" in flat


# -------------------- --quiet / --verbose mutex on eager-callback paths (#401) --------------------
#
# Pre-#401 (the second iteration of #393 part 1), the mutex check lived
# only inside the root callback body — and ``--version`` /
# ``--install-completion`` / ``--show-completion`` are wired with
# ``is_eager=True``, so typer/click fires their callbacks and exits
# *before* the root callback body runs. Net effect: ``parbaked --quiet
# --verbose --version`` printed the version with both flags accepted,
# directly contradicting the help text's "mutually exclusive" claim.
#
# The fix moves the check into a pre-``app()`` argv scan in
# ``cli_entry`` so any eager flag inherits the constraint for free.
# These tests pin both the helper's behaviour in isolation (monkeypatched
# ``sys.argv``, called directly) and the end-to-end path through
# ``cli_entry``.


def test_argv_mutex_helper_exits_2_on_both_flags(monkeypatch, capsys) -> None:
    """``_argv_check_verbosity_mutex`` exits 2 with a mutual-exclusion
    message on stderr when both ``--quiet`` and ``--verbose`` are in
    ``sys.argv`` (#401). Exercises the helper directly with
    monkeypatched argv so the test doesn't depend on the typer dispatch
    layer (which would short-circuit on ``--version`` before the
    callback-body mutex check ever ran — that's the bug).
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(_sys, "argv", ["parbaked", "--quiet", "--verbose", "--version"])
    with pytest.raises(SystemExit) as excinfo:
        cli_main._argv_check_verbosity_mutex()
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "--quiet" in err or "-q" in err
    assert "--verbose" in err or "-v" in err
    assert "mutually exclusive" in err


def test_argv_mutex_helper_exits_2_on_short_flags(monkeypatch, capsys) -> None:
    """Short-flag combo ``-q -v`` is detected too (#401)."""
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(_sys, "argv", ["parbaked", "-q", "-v", "--version"])
    with pytest.raises(SystemExit) as excinfo:
        cli_main._argv_check_verbosity_mutex()
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "mutually exclusive" in err


def test_argv_mutex_helper_passes_when_only_quiet(monkeypatch) -> None:
    """Only ``--quiet`` (no ``--verbose``) — helper is a no-op (#401)."""
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(_sys, "argv", ["parbaked", "--quiet", "--version"])
    cli_main._argv_check_verbosity_mutex()  # no exception expected
    monkeypatch.setattr(_sys, "argv", ["parbaked", "-q", "version"])
    cli_main._argv_check_verbosity_mutex()  # no exception expected


def test_argv_mutex_helper_passes_when_only_verbose(monkeypatch) -> None:
    """Only ``--verbose`` (no ``--quiet``) — helper is a no-op (#401)."""
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(_sys, "argv", ["parbaked", "--verbose", "--version"])
    cli_main._argv_check_verbosity_mutex()  # no exception expected
    monkeypatch.setattr(_sys, "argv", ["parbaked", "-v", "version"])
    cli_main._argv_check_verbosity_mutex()  # no exception expected


def test_argv_mutex_helper_catches_combined_short_flags(monkeypatch, capsys) -> None:
    """Combined short flags (``-qv``, ``-vq``, ``-qvh``) trigger the mutex
    (Devin caught — #401 review). Click parses a single argv token
    ``-qv`` as ``-q -v``, so the equality-check scan over argv tokens
    misses it. The helper now scans the character set of any short-flag
    cluster.
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    for combined in ("-qv", "-vq", "-qvh", "-hqv"):
        monkeypatch.setattr(_sys, "argv", ["parbaked", combined, "--version"])
        with pytest.raises(SystemExit) as exc:
            cli_main._argv_check_verbosity_mutex()
        assert exc.value.code == 2, combined
        err = capsys.readouterr().err
        assert "mutually exclusive" in err, (combined, err)

    # ``-qh`` (only quiet + help) → no exception.
    monkeypatch.setattr(_sys, "argv", ["parbaked", "-qh"])
    cli_main._argv_check_verbosity_mutex()


def test_argv_mutex_helper_honours_double_dash_separator(monkeypatch) -> None:
    """Tokens after the POSIX ``--`` separator are positional values,
    not options, so the helper must not scan them (#401). Without this
    carve-out, a future ``parbaked some-cmd -- --quiet --verbose``
    (passing the literal strings as positional args to some subcommand)
    would falsely trigger the mutex error.
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(_sys, "argv", ["parbaked", "some-cmd", "--", "--quiet", "--verbose"])
    cli_main._argv_check_verbosity_mutex()  # no exception expected


def test_argv_mutex_caught_through_cli_entry_with_version_flag(monkeypatch, capsys) -> None:
    """End-to-end: ``parbaked --quiet --verbose --version`` through
    ``cli_entry`` exits 2, never prints the version (#401). Pre-#401
    the eager ``--version`` callback fired first and printed the
    version with both flags accepted — exit 0 — directly contradicting
    the help text.

    Uses ``cli_entry`` (the actual console-script entry point) rather
    than ``CliRunner.invoke(cli_app, ...)``: the bug is between argv
    and ``app()``, so the test must exercise that boundary.
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(_sys, "argv", ["parbaked", "--quiet", "--verbose", "--version"])
    with pytest.raises(SystemExit) as excinfo:
        cli_main.cli_entry()
    assert excinfo.value.code == 2
    out_err = capsys.readouterr()
    # Version string must NOT appear — the whole point of the fix is to
    # block the eager callback from firing.
    from parbaked import __version__

    assert __version__ not in out_err.out
    assert "mutually exclusive" in out_err.err


def test_argv_mutex_caught_through_cli_entry_with_install_completion(monkeypatch, capsys) -> None:
    """``parbaked --quiet --verbose --install-completion`` exits 2
    too — every eager-callback path inherits the mutex from the
    pre-``app()`` argv scan (#401). This case was silently accepted
    pre-#401 the same way ``--version`` was; the fix catches all
    eager flags at once because it lives above typer's dispatch.
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(_sys, "argv", ["parbaked", "--quiet", "--verbose", "--install-completion"])
    with pytest.raises(SystemExit) as excinfo:
        cli_main.cli_entry()
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "mutually exclusive" in err


@pytest.mark.parametrize("columns", ["80", "10"])
def test_version_subcommand_without_verbosity_flags_unchanged(
    columns: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``parbaked version`` (no flag) is byte-identical to its pre-#318
    output — the default verbosity branch must not alter behaviour for
    existing scripts / tutorials.
    """
    from parbaked import __version__

    monkeypatch.setenv("COLUMNS", columns)
    result = runner.invoke(cli_app, ["version"])
    assert result.exit_code == 0, result.output
    assert result.stdout == f"parbaked {__version__}\n"


def test_quiet_and_verbose_flags_listed_in_root_help() -> None:
    """``parbaked --help`` advertises ``--quiet`` / ``-q`` and
    ``--verbose`` / ``-v`` so agents and humans scanning ``--help``
    discover the verbosity knob (#318 partial).
    """
    result = runner.invoke(cli_app, ["--help"])
    assert result.exit_code == 0, result.output
    flat = _flatten(result.output)
    assert "--quiet" in flat
    assert "-q" in flat
    assert "--verbose" in flat
    assert "-v" in flat


def test_quiet_suppresses_info_helper_output() -> None:
    """The ``--quiet`` flag flips the module-level verbosity sentinel
    so ``info(...)`` from ``parbaked.cli._console`` produces no output
    (#318 partial). Cross-checks the wiring directly so a future refactor
    that breaks the ``set_verbosity`` -> ``info`` linkage fails here
    rather than only in an end-to-end command test.
    """
    import io

    from rich.console import Console

    from parbaked.cli import _console as _cons

    # Swap the module's console for a captured one, then run a normal
    # ``info`` + a quiet ``info`` and compare. Restore the singleton
    # in a try/finally so a test failure can't poison other tests.
    real_console = _cons.console
    real_verbosity = _cons.get_verbosity()
    try:
        capture = io.StringIO()
        _cons.console = Console(file=capture, force_terminal=False, no_color=True)

        _cons.set_verbosity("normal")
        _cons.info("hello-normal")
        normal_text = capture.getvalue()

        capture.truncate(0)
        capture.seek(0)
        _cons.set_verbosity("quiet")
        _cons.info("hello-quiet")
        quiet_text = capture.getvalue()

        assert "hello-normal" in normal_text
        assert quiet_text == ""
    finally:
        _cons.console = real_console
        _cons.set_verbosity(real_verbosity)


# -------------------- .parbaked/dev_port port detection (#333) --------------------
#
# Bug: ``parbaked dev --port 8765`` set uvicorn's bind port but
# ``parbaked admin signin`` in another shell still pointed at
# ``http://localhost:8000/...`` (the ``config.app_url`` default).
# Fix: ``parbaked dev`` writes its bound port to ``.parbaked/dev_port``;
# URL-minting CLI commands (``admin signin``, ``users issue-reset``,
# ``users approve``) read it and substitute the actual port into the
# localhost URL. Explicit user-set ``app_url`` still wins.
#
# Liveness check (#508 fix of the a7 attempt at #491): a recorded port
# is trusted only if something is currently listening on it. The
# pre-#508 implementation checked a recorded pid via
# ``os.kill(pid, 0)``, but the pid was the outer typer command's —
# which exits and re-parents uvicorn to launchd under ``parbaked dev &``
# / ``nohup`` / supervisord / docker entrypoints, so the pid liveness
# check mis-fired and the welcome email URL fell back to :8000.


def _project_with_secrets(tmp_path: Path) -> None:
    """Minimal project layout the URL-minting commands need: a
    parbaked.toml so cwd is recognised as a project, and a .parbaked.json
    holding the JWT secret so ``create_admin_signin_token`` doesn't bail.
    """
    (tmp_path / "parbaked.toml").write_text('app_name = "demo"\n')
    (tmp_path / ".parbaked.json").write_text(
        json.dumps(
            {
                "jwt_secret": "x" * 32,
                "approval_token_secret": "x" * 32,
            }
        )
    )


def _seed_dev_port_file(
    tmp_path: Path,
    port: int,
    *,
    legacy_pid: int | None = None,
) -> None:
    """Write ``.parbaked/dev_port`` as the running ``parbaked dev`` would.

    New (#508) format is single-line ``<port>\\n``. Pass ``legacy_pid``
    to write the pre-#508 two-line ``<pid>\\n<port>\\n`` format — the
    back-compat test exercises the upgrade path where an operator
    started ``parbaked dev`` on a7 (which wrote two lines), then
    upgraded the CLI without restarting.

    Note: this helper only writes the file. The read-side now does a
    port-liveness probe via :func:`parbaked._net.port_in_use`, so tests
    that want the entry to be treated as "live" must ALSO bind a socket
    on the same port (see :func:`_bind_loopback_port`), or
    monkeypatch ``parbaked.cli.ops._port_in_use``.
    """
    (tmp_path / ".parbaked").mkdir(exist_ok=True)
    if legacy_pid is not None:
        (tmp_path / ".parbaked" / "dev_port").write_text(f"{legacy_pid}\n{port}\n")
    else:
        (tmp_path / ".parbaked" / "dev_port").write_text(f"{port}\n")


def _bind_loopback_port(monkeypatch, port: int) -> None:
    """Make ``parbaked.cli.ops._port_in_use`` report ``port`` as live (#508).

    The real port-liveness probe (``parbaked._net.port_in_use``) opens
    a TCP socket to ``127.0.0.1:<port>`` and asks "is anyone
    listening?" — we'd otherwise need to actually bind a free socket
    in the test, which (a) races other tests for the same port, (b)
    fails on locked-down CI hosts where loopback binds are
    restricted, and (c) leaks an FD if the test dies mid-bind. Patching
    the helper in-place at the import site keeps every other code path
    intact and makes the "this port should look alive" intent explicit
    at the test site.
    """
    real = __import__("parbaked.cli.ops", fromlist=["_port_in_use"])._port_in_use

    def _fake_port_in_use(host: str, p: int) -> bool:
        if p == port:
            return True
        return real(host, p)

    monkeypatch.setattr("parbaked.cli.ops._port_in_use", _fake_port_in_use)


def test_admin_signin_uses_dev_port_file_when_set(tmp_path: Path, monkeypatch) -> None:
    """`parbaked dev --port 8765` + `parbaked admin signin` (other shell)
    must produce a URL at ``:8765``, not the ``:8000`` default — #333.
    """
    import os

    monkeypatch.chdir(tmp_path)
    # Clean env so no PARBAKED_APP_URL leaks in from the test runner.
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    _project_with_secrets(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)

    # Boot a Parbaked instance just to materialise the DB schema —
    # ``create_admin_signin_token`` reads the per-admin nonce row.
    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    _seed_dev_port_file(tmp_path, 8765)
    _bind_loopback_port(monkeypatch, 8765)

    result = runner.invoke(cli_app, ["admin", "signin"])
    assert result.exit_code == 0, result.output
    # The URL must carry the dev-server's actual port, not 8000.
    assert ":8765/" in result.output, (
        f"admin signin URL missed dev_port file (#333):\n{result.output}"
    )
    assert ":8000/" not in result.output


def test_admin_signin_explicit_app_url_beats_dev_port_file(tmp_path: Path, monkeypatch) -> None:
    """An explicit ``PARBAKED_APP_URL`` (env / .env / parbaked.toml)
    always wins — the dev_port file is only a fallback when the user
    didn't say which URL to use.
    """
    import os

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    _project_with_secrets(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    # User has explicitly set app_url — never override.
    monkeypatch.setenv("PARBAKED_APP_URL", "https://prod.example.com")

    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    _seed_dev_port_file(tmp_path, 8765)
    _bind_loopback_port(monkeypatch, 8765)

    result = runner.invoke(cli_app, ["admin", "signin"])
    assert result.exit_code == 0, result.output
    assert "https://prod.example.com/auth/admin/signin/" in result.output
    assert ":8765/" not in result.output


def test_admin_signin_falls_back_to_app_url_when_dev_port_file_absent(
    tmp_path: Path, monkeypatch
) -> None:
    """No dev_port file (no `parbaked dev` running) → URL uses
    ``config.app_url`` — the pre-#333 behaviour stays intact when the
    user hasn't started a dev server.
    """
    import os

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    _project_with_secrets(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)

    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    assert not (tmp_path / ".parbaked" / "dev_port").exists()

    result = runner.invoke(cli_app, ["admin", "signin"])
    assert result.exit_code == 0, result.output
    # ``config.app_url`` defaults to ``http://localhost:8000`` when not
    # set anywhere.
    assert "http://localhost:8000/auth/admin/signin/" in result.output


def test_admin_signin_ignores_stale_dev_port_file_when_port_closed(
    tmp_path: Path, monkeypatch
) -> None:
    """A ``.parbaked/dev_port`` whose port has no listener (SIGKILL'd
    dev, crashed reload, or post-#508 a truly-dead process layout)
    must be ignored. Otherwise the user gets a URL targeting a port
    no server is listening on.

    #508 replaced the pid-liveness check with a port-liveness check —
    we don't write a pid anymore. This test exercises the new
    contract: file present, no listener on the recorded port, expect
    fall-back to ``config.app_url``.
    """
    import os

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    _project_with_secrets(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)

    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    # Pick a port at random in the 49152-65535 ephemeral range that's
    # extremely unlikely to be in use on the test host. Do NOT bind a
    # listener — the port-liveness probe will return False and the
    # dev_port entry will be ignored.
    _seed_dev_port_file(tmp_path, 59765)
    # Belt-and-braces: explicitly assert nothing's listening at the
    # moment the test runs.
    from parbaked._net import port_in_use as _real_probe

    assert not _real_probe("127.0.0.1", 59765), (
        "test precondition: port 59765 must be free on the test host"
    )

    result = runner.invoke(cli_app, ["admin", "signin"])
    assert result.exit_code == 0, result.output
    # Stale dev_port file is ignored — fall back to config.app_url.
    assert ":59765/" not in result.output
    assert "http://localhost:8000/auth/admin/signin/" in result.output


def test_admin_signin_ignores_stale_dev_port_file_legacy_two_line_format(
    tmp_path: Path, monkeypatch
) -> None:
    """Back-compat (#508): a leftover a7-format file (``<pid>\\n<port>``)
    on disk is parsed correctly — port comes from line 2, line 1
    (pid) is discarded — and still gets ignored when nothing listens
    on the port. Pins the upgrade path: an operator who started
    ``parbaked dev`` on a7 then upgraded the CLI without restarting
    sees the right behaviour from the older file too.
    """
    import os

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    _project_with_secrets(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)

    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    # Two-line a7 format on disk, no listener: still falls back.
    _seed_dev_port_file(tmp_path, 59765, legacy_pid=2**31 - 1)
    from parbaked._net import port_in_use as _real_probe

    assert not _real_probe("127.0.0.1", 59765)

    result = runner.invoke(cli_app, ["admin", "signin"])
    assert result.exit_code == 0, result.output
    assert ":59765/" not in result.output
    assert "http://localhost:8000/auth/admin/signin/" in result.output


def test_users_issue_reset_uses_dev_port_file_when_set(tmp_path: Path, monkeypatch) -> None:
    """``parbaked users issue-reset`` mirrors ``admin signin``: it must
    target the running dev server's port when known (#333).
    """
    import os

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    _project_with_secrets(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    # ``create_password_reset_token`` reads the approval-token secret.
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    app = FastAPI()
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    # Seed a user via the public signup flow.
    client = TestClient(app)
    client.post(
        "/auth/signup",
        json={
            "email": "carol@example.com",
            "name": "Carol",
            "password": "longenoughpassword",
        },
    )
    del pb  # silence unused-var; we only needed the side-effect

    _seed_dev_port_file(tmp_path, 8765)
    _bind_loopback_port(monkeypatch, 8765)

    result = runner.invoke(cli_app, ["users", "issue-reset", "carol@example.com"])
    assert result.exit_code == 0, result.output
    assert ":8765/auth/reset/" in result.output, (
        f"users issue-reset URL missed dev_port file (#333):\n{result.output}"
    )
    # The pre-#333 warning ("set PARBAKED_APP_URL=...") shouldn't appear
    # when we've successfully auto-detected the dev port — the operator
    # has nothing to do.
    combined = result.output + (getattr(result, "stderr", "") or "")
    assert "PARBAKED_APP_URL" not in combined


def _seed_pending_verified_user(tmp_path: Path, email: str) -> None:
    """Plant a ``pending+verified`` user directly via the DB so the
    test doesn't have to drive the signup → verify URL extraction
    (which depends on the test's email mode and is brittle when the
    test fiddles with ``PARBAKED_APP_URL`` / ``PARBAKED_ADMIN_EMAIL``).
    Approve-from-CLI only needs a row in the right state.
    """
    from datetime import UTC, datetime

    from sqlalchemy import create_engine
    from sqlmodel import Session

    from parbaked.auth.models import User, UserStatus

    # Boot a Parbaked instance once so the schema exists; we then
    # write the row directly and let the CLI flip it.
    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    engine = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with Session(engine) as s:
        u = User(
            email=email,
            name="X",
            password_hash="hashed",
            status=UserStatus.pending,
            email_verified_at=datetime.now(UTC),
        )
        s.add(u)
        s.commit()


def test_users_approve_welcome_email_uses_dev_port_file(tmp_path: Path, monkeypatch) -> None:
    """``parbaked users approve`` from the CLI must respect the
    running ``parbaked dev`` port (#491). Pre-fix, the welcome
    email's "sign in" link was minted from ``config.app_url`` —
    which defaults to ``http://localhost:8000`` — even when a
    sibling ``parbaked dev`` was bound to a different port (8907 in
    the tester's repro). Approving from the CLI then mailed a link
    that hit connection-refused.

    In-process emails get this right because the FastAPI route
    handler threads ``request.base_url`` into the template; the CLI
    runs outside any request, so we read ``.parbaked/dev_port``
    (same file ``parbaked tunnel`` and ``parbaked users
    issue-reset`` already consult) and substitute its port into the
    rendered URL.
    """
    import os

    monkeypatch.chdir(tmp_path)
    # Strip any inherited PARBAKED_APP_URL so the resolution chain
    # actually exercises the dev-port branch — an explicit env var
    # wins per the resolved_localhost_base_url precedence.
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    _project_with_secrets(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    _seed_pending_verified_user(tmp_path, "foo@example.com")

    # The running dev server is on 8907 in the tester's repro.
    _seed_dev_port_file(tmp_path, 8907)
    _bind_loopback_port(monkeypatch, 8907)

    # Monkeypatch the email transport on the CLI side so we can
    # capture the rendered welcome message. ``make_email_transport``
    # is the boundary the CLI's ``approve`` command crosses to get
    # the transport — replacing it here lets us assert on the
    # message body without standing up Resend.
    captured: list = []

    class _Capture:
        def send(self, message) -> None:
            captured.append(message)

    import parbaked.cli.users as users_mod

    monkeypatch.setattr(users_mod, "make_email_transport", lambda config: _Capture())

    result = runner.invoke(cli_app, ["users", "approve", "foo@example.com"])
    assert result.exit_code == 0, result.output
    assert "approved foo@example.com" in result.output
    assert len(captured) == 1, f"expected one welcome email, got {captured!r}"

    # The captured message must reference the dev port, NOT the
    # default :8000. The template builds a "sign in" anchor using
    # ``config.app_url`` + ``config.login_path``; both the HTML and
    # text parts carry the URL.
    message = captured[0]
    body = (message.body or "") + (message.html or "")
    assert "localhost:8907" in body, f"welcome email URL missed dev_port file (#491):\n{body}"
    assert "localhost:8000" not in body, (
        f"welcome email still pointing at default :8000 — #491 regressed:\n{body}"
    )


def test_users_approve_welcome_email_falls_back_to_config_app_url(
    tmp_path: Path, monkeypatch
) -> None:
    """No ``.parbaked/dev_port`` file (no sibling ``parbaked dev``
    running) → the welcome email URL falls back to
    ``config.app_url`` as the pre-#491 behaviour. The fix must not
    regress the dashboard-only / production paths that legitimately
    rely on the configured ``app_url``.
    """
    import os

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    _project_with_secrets(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    # Explicit app_url — wins over any dev-port detection per the
    # documented precedence chain.
    monkeypatch.setenv("PARBAKED_APP_URL", "https://prod.example.com")

    _seed_pending_verified_user(tmp_path, "bar@example.com")
    assert not (tmp_path / ".parbaked" / "dev_port").exists()

    captured: list = []

    class _Capture:
        def send(self, message) -> None:
            captured.append(message)

    import parbaked.cli.users as users_mod

    monkeypatch.setattr(users_mod, "make_email_transport", lambda config: _Capture())

    result = runner.invoke(cli_app, ["users", "approve", "bar@example.com"])
    assert result.exit_code == 0, result.output
    assert len(captured) == 1

    message = captured[0]
    body = (message.body or "") + (message.html or "")
    # Explicit env var beats any auto-detection — see
    # ``resolved_localhost_base_url`` precedence rule 1.
    assert "prod.example.com" in body, f"welcome email lost the configured app_url:\n{body}"


def test_users_approve_welcome_email_with_real_listening_socket(
    tmp_path: Path, monkeypatch
) -> None:
    """End-to-end #508 reproducer (load-bearing — pins the regression
    against any future revival of pid-liveness on dev_port).

    The a7 fix for #491 silently regressed under ``parbaked dev &`` /
    nohup / supervisord / docker entrypoints: the outer typer command's
    pid was recorded into ``.parbaked/dev_port`` alongside the bound
    port, but that pid exited as soon as the typer launcher handed
    control off and uvicorn re-parented to launchd / PID 1. By the
    time ``parbaked users approve`` ran in a sibling shell,
    ``os.kill(pid, 0)`` raised ``ProcessLookupError`` and the resolver
    fell back to ``http://localhost:8000`` — putting a dead link in
    the welcome email.

    This test mechanically scripts the same shape:

    1. ``monkeypatch.chdir(tmp_path)`` — a clean fake project tree.
    2. Bind a REAL TCP socket on a kernel-assigned loopback port
       (the live dev server's stand-in). Port 0 → kernel picks
       free; we recover via ``getsockname``.
    3. Write the new (#508) single-line dev_port file pointing at
       that port. NO pid recorded — this is the contract the fix
       enforces.
    4. Invoke ``parbaked users approve`` with a captured email
       transport.
    5. Assert the welcome message body references
       ``http://localhost:<port>`` (the live socket's port) and NOT
       ``http://localhost:8000`` (the broken fallback the a7 bug
       produced).

    Pre-#508, this test would have failed in two ways:
    (a) the file would be in two-line format with an os.getpid()
        that's still alive (typer.testing keeps the test runner pid
        alive), so the port-bind half wouldn't be exercised; OR
    (b) on a backgrounded layout where pid liveness fails, the
        fallback to :8000 fires.

    Post-#508, the only thing keeping the file trusted is the live
    socket. Kill the socket bind in the test setup and watch this
    test fail — that's exactly the regression we're pinning.
    """
    import os
    import socket as _socket

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    _project_with_secrets(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    _seed_pending_verified_user(tmp_path, "scripted@example.com")

    # Bind a REAL loopback socket on a kernel-picked port. ``listen(1)``
    # is required for ``connect_ex`` (the probe ``port_in_use`` uses)
    # to report "listener present" — bare ``bind`` alone leaves the
    # port in a state where ``connect_ex`` returns ``ECONNREFUSED``.
    sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        live_port = sock.getsockname()[1]

        # New (#508) single-line format. Crucially: NO pid.
        (tmp_path / ".parbaked").mkdir(exist_ok=True)
        (tmp_path / ".parbaked" / "dev_port").write_text(f"{live_port}\n")

        captured: list = []

        class _Capture:
            def send(self, message) -> None:
                captured.append(message)

        import parbaked.cli.users as users_mod

        monkeypatch.setattr(users_mod, "make_email_transport", lambda config: _Capture())

        result = runner.invoke(cli_app, ["users", "approve", "scripted@example.com"])
        assert result.exit_code == 0, result.output
        assert len(captured) == 1, f"expected one welcome email, got {captured!r}"

        message = captured[0]
        body = (message.body or "") + (message.html or "")
        assert f"localhost:{live_port}" in body, (
            "#508 regression: welcome email did not reference the live "
            f"dev port {live_port} — body:\n{body}"
        )
        assert "localhost:8000" not in body, (
            f"#508 regression: welcome email still falls back to :8000 "
            f"despite live socket on :{live_port} — body:\n{body}"
        )
    finally:
        sock.close()


def test_dev_writes_and_removes_dev_port_file(tmp_path: Path, monkeypatch) -> None:
    """``parbaked dev`` writes ``.parbaked/dev_port`` before exec'ing
    uvicorn and removes it on exit. The file content is the single
    ``<port>\\n`` line — pid is intentionally not recorded (#508).

    The pre-#508 file format included the typer parent process's pid
    ahead of the port so the read side could check pid liveness via
    ``os.kill(pid, 0)``. That broke under ``parbaked dev &`` / nohup /
    supervisord / docker entrypoints — the typer launcher exits and
    uvicorn re-parents to launchd, so the recorded pid is dead by the
    time a sibling shell reads it and ``_read_dev_port`` falsely
    reports "no live dev". Port-liveness via
    ``parbaked._net.port_in_use`` is the load-bearing check now;
    recording a pid is pointless and we'd just confuse a future
    operator reading the file.
    """
    from unittest.mock import patch as _patch

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "demo"\n')
    (tmp_path / "routes").mkdir()

    port_file = tmp_path / ".parbaked" / "dev_port"
    seen_content: dict[str, str] = {}

    class _FreePortSocket:
        """Mirror ``test_cli_ops._fake_socket(1)`` — claim the bind port is
        free so the dev pre-flight check doesn't trip the lsof code path on
        a machine where port 8765 is actually held."""

        def __init__(self, *a, **k) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            pass

        def settimeout(self, _t) -> None:
            pass

        def connect_ex(self, _addr) -> int:
            return 1

        def setsockopt(self, *_args) -> None:
            pass

        def bind(self, _addr) -> None:
            # #876 bind-tightening pre-flight: `_port_bindable` does a real
            # bind to close the concurrent-dev race window. The "free" stub
            # must succeed so the bind probe agrees with the connect probe
            # and we don't false-positive on the pre-flight.
            return None

    def fake_run(cmd, *args, **kwargs):
        # While uvicorn is "running", the port file must exist with the
        # bound port (single-line). The post-exit cleanup happens in
        # the finally block after this returns.
        if port_file.exists():
            seen_content["content"] = port_file.read_text()

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        _patch("parbaked.cli.ops.socket.socket", _FreePortSocket),
        _patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        _patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(cli_app, ["dev", "--port", "8765"])
    assert result.exit_code == 0, result.output

    # The file was present during the run with the bound port only.
    assert "content" in seen_content, ".parbaked/dev_port not present while uvicorn was running"
    lines = [ln for ln in seen_content["content"].splitlines() if ln.strip()]
    assert lines == ["8765"], (
        f"unexpected dev_port file content (#508 expects single-line "
        f"port): {seen_content['content']!r}"
    )
    # And it was cleaned up after exit.
    assert not port_file.exists(), ".parbaked/dev_port leaked past dev exit"


# -------------------- `parbaked completions <shell>` (#318 partial) --------------------
#
# A named subcommand that prints the shell completion script to stdout,
# mirroring ``docker completion`` / ``gh completion`` / ``fly completion``.
# Typer already generates the script under ``--show-completion``; the
# subcommand exists because that's the discoverable surface every Unix
# CLI ships, and an install-guide line like ``parbaked completions zsh
# > ~/.zsh/completions/_parbaked`` is muscle memory.


def test_completions_bash_prints_bash_script() -> None:
    """``parbaked completions bash`` exits 0 and emits the bash
    completion script (the ``_PARBAKED_COMPLETE`` env-var dispatch is
    the load-bearing token in typer's bash template)."""
    result = runner.invoke(cli_app, ["completions", "bash"])
    assert result.exit_code == 0, result.output
    assert "_PARBAKED_COMPLETE" in result.output
    assert "_parbaked_completion" in result.output
    assert "complete -o default -F _parbaked_completion parbaked" in result.output


def test_completions_zsh_prints_zsh_script() -> None:
    """``parbaked completions zsh`` exits 0 and emits the zsh script
    (``#compdef`` + ``compdef`` are zsh-specific markers)."""
    result = runner.invoke(cli_app, ["completions", "zsh"])
    assert result.exit_code == 0, result.output
    assert "#compdef parbaked" in result.output
    assert "compdef _parbaked_completion parbaked" in result.output


def test_completions_fish_prints_fish_script() -> None:
    """``parbaked completions fish`` exits 0 and emits the fish script."""
    result = runner.invoke(cli_app, ["completions", "fish"])
    assert result.exit_code == 0, result.output
    # ``complete --no-files`` + the ``_PARBAKED_COMPLETE`` env var are
    # the fish-specific markers in typer's template.
    assert "_PARBAKED_COMPLETE" in result.output
    assert "complete" in result.output


def test_completions_powershell_prints_powershell_script() -> None:
    """``parbaked completions powershell`` exits 0 and emits the
    powershell script."""
    result = runner.invoke(cli_app, ["completions", "powershell"])
    assert result.exit_code == 0, result.output
    assert "_PARBAKED_COMPLETE" in result.output


def test_completions_invalid_shell_exits_one_with_friendly_error() -> None:
    """An unknown shell exits 1 (parbaked's post-parse domain-error
    convention) with a message listing the valid choices.

    #933 reverses #752: the shell name parses fine as a string — the
    rejection is on the explicit allow-list check, semantically
    equivalent to "no such user" (RC=1) rather than the argv-shape
    failures (RC=2, ``typer.BadParameter``) that motivated the #752
    bump."""
    result = runner.invoke(cli_app, ["completions", "tcsh"])
    assert result.exit_code == 1, result.output
    # The error names the bad input AND lists every valid shell, so the
    # user can fix the typo without re-reading the manpage.
    combined = result.output + (result.stderr if result.stderr_bytes else "")
    assert "tcsh" in combined
    for valid in ("bash", "zsh", "fish", "powershell"):
        assert valid in combined, f"missing valid shell {valid!r} in error: {combined!r}"


def test_completions_matches_typer_engine_output() -> None:
    """``parbaked completions <shell>`` wraps typer's own
    ``get_completion_script`` rather than emitting a hand-rolled
    template. Without this assertion the subcommand could silently
    drift into a second generator (and #318 explicitly asks us not to:
    "confirm we're not building a separate script generator").

    The ``--show-completion`` root flag added in #376 also delegates to
    the same engine, so this check transitively pins parity between the
    two surfaces.
    """
    from typer.completion import get_completion_script

    for shell in ("bash", "zsh", "fish", "powershell"):
        sub_result = runner.invoke(cli_app, ["completions", shell])
        assert sub_result.exit_code == 0, (shell, sub_result.output)
        expected = get_completion_script(
            prog_name="parbaked",
            complete_var="_PARBAKED_COMPLETE",
            shell=shell,
        )
        # ``in`` rather than ``==`` so a trailing newline from
        # ``typer.echo`` doesn't make the comparison brittle — what
        # matters is that the subcommand's output IS the engine's
        # output verbatim, not that it adds/strips whitespace.
        assert expected.strip() in sub_result.output, (
            shell,
            sub_result.output,
            expected,
        )


def test_completions_listed_in_root_help() -> None:
    """``parbaked --help`` lists the new ``completions`` subcommand so
    users grepping help discover it. Regression-guard against a future
    refactor that drops the registration."""
    result = runner.invoke(cli_app, ["--help"])
    assert result.exit_code == 0, result.output
    assert "completions" in _flatten(result.output)


# -------------------- parbaked jobs retry / cancel / purge (#446) --------------------


def _seed_job(project_dir: Path, **kwargs) -> int:
    """Helper: insert a JobRecord into the test project's DB and
    return its id. Callers override the defaults (status, last_error,
    completed_at, …) via kwargs."""
    from sqlmodel import Session, create_engine

    from parbaked.queue import JobRecord

    eng = create_engine(f"sqlite:///{project_dir / 'parbaked.db'}")
    defaults = dict(function_ref="m.fn", args_json="{}", status="pending")
    defaults.update(kwargs)
    with Session(eng) as session:
        row = JobRecord(**defaults)
        session.add(row)
        session.commit()
        session.refresh(row)
        return row.id


# -------------------- jobs * — outside-project guard (#467) --------------------


def test_jobs_list_outside_project_errors_friendly(tmp_path: Path, monkeypatch) -> None:
    """1.4.0a3 regression: `parbaked jobs list` outside a parbaked
    project errored with "_parbaked_jobs table not initialized — run
    `parbaked dev` once to apply migrations" — wrong diagnosis (the
    user isn't in a project at all) and wrong remediation (running
    `parbaked dev` from /tmp would either error or scaffold artifacts
    into /tmp). Now it should report the standard "No parbaked.toml
    found" error like every other project-scoped command (#467), and
    name the actual command in the remediation hint (#499)."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, ["jobs", "list"])
    assert result.exit_code == 1, result.output
    assert "No parbaked.toml found" in result.output
    # #499: remediation hint names the command the user typed, not a
    # generic "parbaked status."
    assert "parbaked jobs list" in result.output
    assert "table not initialized" not in result.output  # the OLD wrong message
    assert "Traceback" not in result.output


def test_jobs_list_outside_project_json_envelope(tmp_path: Path, monkeypatch) -> None:
    """Same #467 guard via the --json envelope. The remediation names
    the command the user typed (#499)."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, ["jobs", "list", "--json"])
    assert result.exit_code == 1
    last_line = result.output.strip().split("\n")[-1]
    payload = json.loads(last_line)
    assert payload == {
        "ok": False,
        "error": "No parbaked.toml found. Run `parbaked jobs list` at your project root.",
    }


@pytest.mark.parametrize(
    "argv",
    [
        ["admin", "migrate"],
        ["email", "setup", "--key", "re_fake"],
        ["email", "test", "foo@example.com", "--key", "re_fake"],
        ["tunnel"],
    ],
)
def test_other_project_commands_outside_project_errors_friendly(
    tmp_path: Path,
    monkeypatch,
    argv: list[str],
) -> None:
    """The same in-project guard applies to `admin migrate`,
    `email setup`, `email test`, and `tunnel` — running them outside a
    parbaked project produces the standard friendly error rather than
    silently creating a `parbaked.db` (admin migrate), writing .env in
    cwd (email setup), trying to send a test email against an unknown
    project (email test), or starting a cloudflared tunnel against the
    wrong port (tunnel). Tester filed as #485 + #488."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, argv)
    assert result.exit_code == 1, result.output
    assert "No parbaked.toml found" in result.output
    assert "Traceback" not in result.output
    # And the destructive side-effects didn't happen:
    assert not (tmp_path / "parbaked.db").exists(), (
        "admin migrate should not have created a DB outside a project"
    )
    assert not (tmp_path / ".env").exists(), (
        "email setup should not have written .env outside a project"
    )


def test_admin_group_help_does_not_promise_invite_command(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Pre-1.4 the `admin` group help said "Manage the admin password,
    invite admins, run pending DB migrations" — but `admin invite`
    doesn't exist. Either implement it or drop the claim. Dropped (#486)."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, ["admin", "--help"])
    assert "invite admins" not in result.output


@pytest.mark.parametrize(
    "status_value",
    ["pending", "running", "done", "failed", "cancelled"],
)
def test_jobs_list_status_filter_narrows(
    project_dir: Path,
    status_value: str,
) -> None:
    """`parbaked jobs list --status <s>` was promised in the a4
    CHANGELOG but never wired (only --json + --help were on the
    command). Now the filter actually narrows. Tester filed as #487."""
    # The fixture's seeded DB has no jobs by default; just exercise the
    # flag wiring + verify it doesn't crash. Detailed row-filtering
    # behaviour is exercised in the queue suite.
    result = runner.invoke(cli_app, ["jobs", "list", "--status", status_value])
    assert result.exit_code == 0, result.output


def test_jobs_list_rejects_unknown_status(project_dir: Path) -> None:
    """`--status garbage` is rejected with a clear message naming the
    allowed values — not a silent empty filter. Wording matches the
    MCP ``tool_jobs_list`` envelope for parity (#516)."""
    result = runner.invoke(cli_app, ["jobs", "list", "--status", "garbage"])
    assert result.exit_code == 1
    assert "unknown status" in result.output  # #516 alignment with MCP
    assert "pending" in result.output
    assert "cancelled" in result.output


@pytest.mark.parametrize("subcommand", ["retry", "cancel", "purge"])
def test_jobs_mutators_outside_project_errors_friendly(
    tmp_path: Path,
    monkeypatch,
    subcommand: str,
) -> None:
    """The `jobs retry/cancel/purge` mutators added in a4 inherit the
    same `_require_in_project` guard — running them outside a parbaked
    project produces the standard friendly error, never a DB-layer
    traceback. The retry/cancel subcommands require an id argument so
    we pass a dummy `1` that never gets used."""
    monkeypatch.chdir(tmp_path)
    argv = ["jobs", subcommand]
    if subcommand in ("retry", "cancel"):
        argv.append("1")
    result = runner.invoke(cli_app, argv)
    assert result.exit_code == 1, result.output
    assert "No parbaked.toml found" in result.output
    assert "Traceback" not in result.output


def test_jobs_retry_flips_failed_row_to_pending(project_dir: Path) -> None:
    """End-to-end: ``parbaked jobs retry <id>`` resets a failed row."""
    job_id = _seed_job(
        project_dir,
        status="failed",
        attempts=3,
        last_error="boom",
    )
    result = runner.invoke(cli_app, ["jobs", "retry", str(job_id)])
    assert result.exit_code == 0, result.output
    assert "retried job" in result.output

    # Verify the DB state actually changed — not just a stdout claim.
    from sqlmodel import Session, create_engine

    from parbaked.queue import JobRecord

    eng = create_engine(f"sqlite:///{project_dir / 'parbaked.db'}")
    with Session(eng) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "pending"
        assert row.attempts == 0
        assert row.last_error is None


def test_jobs_retry_running_row_exits_nonzero(project_dir: Path) -> None:
    """Retrying a running row exits non-zero with the clear error."""
    job_id = _seed_job(project_dir, status="running")
    result = runner.invoke(cli_app, ["jobs", "retry", str(job_id)])
    assert result.exit_code == 1
    assert "running" in result.output


def test_jobs_retry_json_envelope(project_dir: Path) -> None:
    """``--json`` mirrors the MCP envelope shape byte-for-byte."""
    job_id = _seed_job(project_dir, status="failed", attempts=3)
    result = runner.invoke(cli_app, ["jobs", "retry", str(job_id), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["id"] == job_id
    assert payload["status"] == "pending"
    assert payload["previous_status"] == "failed"


def test_jobs_cancel_flips_pending_row(project_dir: Path) -> None:
    """Happy path: pending → cancelled."""
    job_id = _seed_job(project_dir, status="pending")
    result = runner.invoke(cli_app, ["jobs", "cancel", str(job_id)])
    assert result.exit_code == 0, result.output
    assert "cancelled job" in result.output

    from sqlmodel import Session, create_engine

    from parbaked.queue import JobRecord

    eng = create_engine(f"sqlite:///{project_dir / 'parbaked.db'}")
    with Session(eng) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "cancelled"


def test_jobs_cancel_done_row_exits_nonzero(project_dir: Path) -> None:
    """A done row can't be cancelled — exit non-zero with explanation."""
    job_id = _seed_job(project_dir, status="done")
    result = runner.invoke(cli_app, ["jobs", "cancel", str(job_id)])
    assert result.exit_code == 1
    assert "pending" in result.output  # error mentions the required state


def test_jobs_purge_sweeps_terminal_rows(project_dir: Path) -> None:
    """Default purge removes done+failed > 7 days old."""
    from datetime import UTC, datetime, timedelta

    old = datetime.now(UTC) - timedelta(days=30)
    _seed_job(project_dir, status="done", completed_at=old)
    _seed_job(project_dir, status="failed", completed_at=old)
    _seed_job(project_dir, status="pending")  # untouched

    result = runner.invoke(cli_app, ["jobs", "purge"])
    assert result.exit_code == 0, result.output
    assert "purged 2 row(s)" in result.output


def test_jobs_purge_explicit_older_than(project_dir: Path) -> None:
    """``--older-than 1h`` overrides the 7-day default."""
    from datetime import UTC, datetime, timedelta

    just_old = datetime.now(UTC) - timedelta(hours=2)
    fresh = datetime.now(UTC) - timedelta(minutes=10)
    _seed_job(project_dir, status="done", completed_at=just_old)
    _seed_job(project_dir, status="done", completed_at=fresh)

    result = runner.invoke(cli_app, ["jobs", "purge", "--older-than", "1h"])
    assert result.exit_code == 0, result.output
    assert "purged 1 row(s)" in result.output


def test_jobs_purge_rejects_bad_older_than(project_dir: Path) -> None:
    """An invalid ``--older-than`` value exits non-zero before touching the DB."""
    result = runner.invoke(cli_app, ["jobs", "purge", "--older-than", "7min"])
    assert result.exit_code == 1
    assert "suffix" in result.output


def test_jobs_purge_status_explicit_cancelled(project_dir: Path) -> None:
    """``--status cancelled`` opts in to sweeping the audit trail."""
    from datetime import UTC, datetime, timedelta

    _seed_job(
        project_dir,
        status="cancelled",
        completed_at=datetime.now(UTC) - timedelta(days=30),
    )
    # Default would NOT sweep cancelled — confirm:
    result_default = runner.invoke(cli_app, ["jobs", "purge"])
    assert "purged 0 row(s)" in result_default.output
    # Now opt in.
    result_explicit = runner.invoke(cli_app, ["jobs", "purge", "--status", "cancelled"])
    assert result_explicit.exit_code == 0
    assert "purged 1 row(s)" in result_explicit.output


def test_jobs_cancel_json_envelope(project_dir: Path) -> None:
    """``--json`` on cancel returns the same envelope MCP does."""
    job_id = _seed_job(project_dir, status="pending")
    result = runner.invoke(cli_app, ["jobs", "cancel", str(job_id), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["status"] == "cancelled"


def test_jobs_purge_json_envelope(project_dir: Path) -> None:
    """``--json`` on purge returns ``{"ok": true, "deleted": N, ...}``."""
    result = runner.invoke(cli_app, ["jobs", "purge", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["deleted"] == 0
    assert "cutoff" in payload
    assert "statuses" in payload


# -------------------- #643: jobs --json error envelopes go to stderr --------------------
#
# Same stdout-discipline contract #627 established for `users` — under
# `--json`, success envelopes land on stdout and error envelopes on
# stderr so a shell pipeline (`parbaked jobs retry 999 --json | jq`)
# doesn't choke on error output that jq would otherwise try to parse.


def _split_runner() -> CliRunner:
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        # click 8.2+ removed ``mix_stderr`` — stderr is always separate.
        return CliRunner()


@pytest.mark.parametrize(
    "argv",
    [
        ["jobs", "retry", "999999", "--json"],
        ["jobs", "cancel", "999999", "--json"],
    ],
    ids=["retry", "cancel"],
)
def test_jobs_mutator_json_error_envelope_lands_on_stderr(
    project_dir: Path,
    argv: list[str],
) -> None:
    """#643: an unknown-id retry/cancel under --json emits the error
    envelope on stderr (not stdout), so `parbaked jobs retry 999 --json
    | jq` sees pure JSON or nothing on stdout. Exit 1."""
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, argv)
    assert result.exit_code == 1, result.output
    # Stdout is empty (or pure JSON) — never error prose mid-pipe.
    assert result.stdout.strip() == "", (
        f"expected empty stdout under --json error, got {result.stdout!r}"
    )
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert "error" in payload


def test_jobs_purge_json_error_envelope_lands_on_stderr(
    project_dir: Path,
) -> None:
    """#643: a `--older-than` parse failure under --json emits the
    error envelope on stderr, never on stdout. Exit 1."""
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["jobs", "purge", "--older-than", "7min", "--json"])
    assert result.exit_code == 1, result.output
    assert result.stdout.strip() == "", (
        f"expected empty stdout under --json error, got {result.stdout!r}"
    )
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert "error" in payload


# -------------------- #718: jobs CLI huge-int overflow envelope --------------------
#
# A `<huge-int>` job id (or `--older-than <huge>m`) used to leak a raw
# OverflowError traceback out of SQLite's INTEGER binding (or
# ``timedelta(seconds=...)``). Surface the standard envelope instead —
# same family as #662 / #643.


@pytest.mark.parametrize(
    "argv",
    [
        ["jobs", "retry", "99999999999999999999", "--json"],
        ["jobs", "cancel", "99999999999999999999", "--json"],
    ],
    ids=["retry", "cancel"],
)
def test_jobs_mutator_huge_id_json_envelope(
    project_dir: Path,
    argv: list[str],
) -> None:
    """#718: a huge-int id under --json emits the standard envelope on
    stderr (stdout empty) and exits 1 — never leaks the raw
    OverflowError traceback from SQLite's INTEGER binding."""
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, argv)
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout.strip() == "", (
        f"expected empty stdout under --json error, got {result.stdout!r}"
    )
    assert "Traceback" not in result.stderr, result.stderr
    assert "OverflowError" not in result.stderr, result.stderr
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert "error" in payload


def test_jobs_purge_huge_older_than_json_envelope(project_dir: Path) -> None:
    """#718: a huge ``--older-than <N>m`` under --json emits the
    standard envelope on stderr (stdout empty), exits 1 — never leaks
    the raw OverflowError traceback from ``timedelta(seconds=...)``."""
    split_runner = _split_runner()
    result = split_runner.invoke(
        cli_app,
        ["jobs", "purge", "--older-than", "99999999999999999999m", "--json"],
    )
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout.strip() == "", (
        f"expected empty stdout under --json error, got {result.stdout!r}"
    )
    assert "Traceback" not in result.stderr, result.stderr
    assert "OverflowError" not in result.stderr, result.stderr
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert "error" in payload


@pytest.mark.parametrize(
    "argv",
    [
        ["jobs", "retry", "99999999999999999999"],
        ["jobs", "cancel", "99999999999999999999"],
        ["jobs", "purge", "--older-than", "99999999999999999999m"],
    ],
    ids=["retry", "cancel", "purge"],
)
def test_jobs_huge_int_plain_output_no_traceback(
    project_dir: Path,
    argv: list[str],
) -> None:
    """#718 (non-JSON path): a huge int yields a clean error line and
    exit 1, no raw traceback."""
    result = runner.invoke(cli_app, argv)
    assert result.exit_code == 1, result.output
    assert "Traceback" not in result.output, result.output
    assert "OverflowError" not in result.output, result.output


# -------------------- #896: row-deserialisation corruption envelope --------------------
#
# Pre-fix, raw-sqlite tampering of ``_parbaked_jobs`` (off the in-band
# write path — what a hand-edit or recovery script would do) leaked the
# underlying ``ValueError`` / ``ValidationError`` / ``InvalidRequestError``
# traceback from SQLAlchemy's row decoder out to stderr. Now every
# ``parbaked jobs <verb>`` surface routes the failure through the
# shared friendly-envelope helper. Same family as #12 / a31's
# ``_current_version`` widening; same family-collapse discipline as
# the OperationalError "no such table" path.
#
# C5 (timestamp corruption) is the headline reproducer from TESTER's
# Phase 2F sweep on v1.4.1a3. C6/C7/C8 are companion shapes the issue
# named explicitly; empirically only C5 currently leaks under the a3
# row-decoder behaviour (the others are silently accepted by sqlite
# type-affinity), but the catch widening covers them defensively in
# case a future sqlalchemy/pydantic version starts validating those
# columns on row materialisation.


def _seed_corrupt_job(project_dir: Path, sql: str, params: tuple = ()) -> None:
    """Helper: directly INSERT a corrupt row via raw sqlite3, bypassing
    SQLModel's validation. Mirrors the TESTER C5/C6/C7/C8 reproducer
    shape — the same trick a hand-edited DB would represent."""
    import sqlite3

    con = sqlite3.connect(str(project_dir / "parbaked.db"))
    con.execute(sql, params)
    con.commit()
    con.close()


def test_jobs_list_corrupt_timestamp_friendly_envelope(project_dir: Path) -> None:
    """#896 C5: a garbage ``enqueued_at`` value used to leak a raw
    ``ValueError: Invalid isoformat string`` traceback from
    sqlalchemy's row decoder. Now: friendly envelope, exit 1, no
    traceback."""
    _seed_corrupt_job(
        project_dir,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'NOT-A-TIMESTAMP', 0, 'pending')",
    )
    result = runner.invoke(cli_app, ["jobs", "list"])
    assert result.exit_code == 1, result.output
    assert "Traceback" not in result.output, result.output
    assert "failed to deserialise" in result.output
    # The recovery hint names the right command shape so an operator
    # has a path forward.
    assert "sqlite3" in result.output


def test_jobs_list_json_corrupt_timestamp_envelope_on_stderr(
    project_dir: Path,
) -> None:
    """#896 C5 + #643 stream-discipline: under --json the error envelope
    lands on stderr (not stdout), exit 1, pure JSON, no traceback."""
    _seed_corrupt_job(
        project_dir,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'BAD', 0, 'pending')",
    )
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["jobs", "list", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout.strip() == "", result.stdout
    assert "Traceback" not in result.stderr, result.stderr
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert "failed to deserialise" in payload["error"]


def test_jobs_retry_corrupt_timestamp_friendly_envelope(project_dir: Path) -> None:
    """#896 sibling: ``jobs retry`` against a row whose own ``enqueued_at``
    is corrupt used to leak the same ``ValueError`` traceback from
    ``session.get(JobRecord, id)``. Now: friendly envelope, exit 1."""
    _seed_corrupt_job(
        project_dir,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'BAD', 0, 'failed')",
    )
    # Look up the id we just inserted.
    import sqlite3

    con = sqlite3.connect(str(project_dir / "parbaked.db"))
    job_id = con.execute("SELECT id FROM _parbaked_jobs").fetchone()[0]
    con.close()
    result = runner.invoke(cli_app, ["jobs", "retry", str(job_id)])
    assert result.exit_code == 1, result.output
    assert "Traceback" not in result.output, result.output
    assert "failed to deserialise" in result.output


def test_jobs_cancel_corrupt_timestamp_friendly_envelope(project_dir: Path) -> None:
    """#896 sibling: ``jobs cancel`` mirrors ``jobs retry`` for the
    row-deserialise leak."""
    _seed_corrupt_job(
        project_dir,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'BAD', 0, 'pending')",
    )
    import sqlite3

    con = sqlite3.connect(str(project_dir / "parbaked.db"))
    job_id = con.execute("SELECT id FROM _parbaked_jobs").fetchone()[0]
    con.close()
    result = runner.invoke(cli_app, ["jobs", "cancel", str(job_id)])
    assert result.exit_code == 1, result.output
    assert "Traceback" not in result.output, result.output
    assert "failed to deserialise" in result.output


def test_jobs_purge_corrupt_enqueued_at_is_swept_by_id(project_dir: Path) -> None:
    """#896 + #968: pre-#968 ``jobs purge`` ORM-materialised every
    candidate row, which tripped ``_CORRUPT_ROW_EXC`` on a row whose
    ``enqueued_at`` failed to deserialise (RC=1 friendly envelope —
    no traceback). The #968 rewrite walks candidates via raw SQL so
    ``enqueued_at`` never loads — the row's ``completed_at`` parses
    fine, it lands past the cutoff, and the purge sweeps it by id.
    Net result: an operator who couldn't previously purge this row
    can now. No traceback either way; the regression check is
    "no traceback, RC=0, row gone"."""
    _seed_corrupt_job(
        project_dir,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status, completed_at) "
        "VALUES ('m.fn', '{}', 'BAD', 0, 'done', '2020-01-01T00:00:00+00:00')",
    )
    result = runner.invoke(cli_app, ["jobs", "purge", "--older-than", "1d"])
    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output, result.output
    assert "purged 1 row(s)" in result.output
    # Confirm the row is actually gone.
    import sqlite3

    con = sqlite3.connect(str(project_dir / "parbaked.db"))
    remaining = con.execute("SELECT COUNT(*) FROM _parbaked_jobs").fetchone()[0]
    con.close()
    assert remaining == 0


# -------------------- #968: purge handles corrupt completed_at -------------
#
# Pre-#968, the cutoff comparison was SQL string-vs-datetime. A non-ISO
# ``completed_at`` value (raw-sqlite hand-edit) never matched, so the
# row was silently skipped — RC=0 "purged 0 row(s)" with no signal that
# anything was off. Sibling-family of #913 / #952 on the PURGE path.


def test_jobs_purge_corrupt_completed_at_surfaces_skipped_count(
    project_dir: Path,
) -> None:
    """#968: a terminal row whose ``completed_at`` is a non-ISO value
    is surfaced as ``corrupt_skipped`` in the envelope, not silently
    dropped. Default behaviour leaves the row in place (operator
    must opt in to deletion via ``--include-corrupt``)."""
    _seed_corrupt_job(
        project_dir,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status, completed_at) "
        "VALUES ('m.fn', '{}', '2020-01-01T00:00:00+00:00', 0, 'done', 'also-bad')",
    )
    result = runner.invoke(cli_app, ["jobs", "purge", "--older-than", "1s", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["deleted"] == 0
    assert payload["corrupt_skipped"] == 1
    assert payload["corrupt_deleted"] == 0
    # Row survives — operator must opt in.
    import sqlite3

    con = sqlite3.connect(str(project_dir / "parbaked.db"))
    remaining = con.execute("SELECT COUNT(*) FROM _parbaked_jobs").fetchone()[0]
    con.close()
    assert remaining == 1


def test_jobs_purge_corrupt_completed_at_human_output_mentions_skip(
    project_dir: Path,
) -> None:
    """#968: the human (non-JSON) ``parbaked jobs purge`` output also
    surfaces the corrupt-skipped count so an operator who doesn't
    pipe through jq still sees the situation."""
    _seed_corrupt_job(
        project_dir,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status, completed_at) "
        "VALUES ('m.fn', '{}', '2020-01-01T00:00:00+00:00', 0, 'done', 'also-bad')",
    )
    result = runner.invoke(cli_app, ["jobs", "purge", "--older-than", "1s"])
    assert result.exit_code == 0, result.output
    assert "purged 0 row(s)" in result.output
    assert "corrupt-timestamp" in result.output
    assert "--include-corrupt" in result.output


def test_jobs_purge_include_corrupt_deletes_corrupt_rows(
    project_dir: Path,
) -> None:
    """#968 escape hatch: ``--include-corrupt`` opts the operator in
    to deleting corrupt-timestamp rows. The row is removed; the
    envelope reports ``corrupt_deleted``."""
    _seed_corrupt_job(
        project_dir,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status, completed_at) "
        "VALUES ('m.fn', '{}', '2020-01-01T00:00:00+00:00', 0, 'done', 'also-bad')",
    )
    result = runner.invoke(
        cli_app,
        ["jobs", "purge", "--older-than", "1s", "--include-corrupt", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["deleted"] == 1
    assert payload["corrupt_skipped"] == 0
    assert payload["corrupt_deleted"] == 1
    import sqlite3

    con = sqlite3.connect(str(project_dir / "parbaked.db"))
    remaining = con.execute("SELECT COUNT(*) FROM _parbaked_jobs").fetchone()[0]
    con.close()
    assert remaining == 0


# -------------------- eject --json (#551) --------------------


def test_eject_json_success_envelope(project_dir: Path, monkeypatch) -> None:
    """``parbaked eject --json`` emits the same envelope ``tool_eject``
    returns on success: ``{"ok": true, "target": "...", "files": [...]}``
    — same keys, same value types, byte-for-byte interchangeable with
    the MCP surface (#551). ANSI styling is suppressed."""
    out = project_dir / "myexport"
    result = runner.invoke(cli_app, ["eject", "--output", str(out), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert "target" in payload
    assert "files" in payload
    assert isinstance(payload["files"], list)
    # The MANIFEST sentinel is always written — every export carries it.
    assert "MANIFEST.md" in payload["files"]
    # On-disk side-effects matched the envelope's promise.
    assert (out / "MANIFEST.md").exists()


def test_eject_json_outside_project_envelope_on_stderr(tmp_path: Path, monkeypatch) -> None:
    """``parbaked eject --json`` outside a project must emit the
    ``{"ok": false, "error": "..."}`` envelope on STDERR (stdout
    empty), exit 1 — same contract every other ``--json`` outside-
    project path follows (#551 + #550)."""
    monkeypatch.chdir(tmp_path)
    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()
    result = split_runner.invoke(cli_app, ["eject", "--output", str(tmp_path / "out"), "--json"])
    assert result.exit_code == 1
    assert result.stdout == ""
    payload = json.loads(result.stderr.strip())
    assert payload["ok"] is False
    # Canonical wording per #550 — same string MCP ``tool_eject``
    # returns for the same condition.
    assert "No parbaked.toml found" in payload["error"]
    assert "parbaked eject" in payload["error"]


def test_eject_json_refused_overwrite_envelope_on_stderr(
    project_dir: Path,
) -> None:
    """``parbaked eject --json`` against a non-empty non-export
    directory writes the same refused-overwrite error envelope the
    MCP ``tool_eject`` returns — to STDERR, exit 1, stdout empty."""
    target = project_dir / "out"
    target.mkdir()
    (target / "user-file.txt").write_text("hands off")

    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()
    result = split_runner.invoke(cli_app, ["eject", "--output", str(target), "--json"])
    assert result.exit_code == 1
    assert result.stdout == ""
    payload = json.loads(result.stderr.strip())
    assert payload["ok"] is False
    # The user-file is preserved; the envelope cites the refusal.
    assert (target / "user-file.txt").exists()


# -------------------- admin signin --json (#555) --------------------


def test_admin_signin_json_outside_project_envelope_on_stderr(tmp_path: Path, monkeypatch) -> None:
    """``parbaked admin signin --json`` outside a project emits the
    canonical outside-project envelope on STDERR, exit 1, stdout
    empty (#555 + #550). Same contract every other ``--json``
    outside-project path follows."""
    import os

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()
    result = split_runner.invoke(cli_app, ["admin", "signin", "--json"])
    assert result.exit_code == 1
    assert result.stdout == ""
    payload = json.loads(result.stderr.strip())
    assert payload["ok"] is False
    assert "No parbaked.toml found" in payload["error"]
    assert "parbaked admin signin" in payload["error"]


# -------------------- canonical outside-project text (#550) --------------------


@pytest.mark.parametrize(
    "argv,cmd_name",
    [
        (["status", "--json"], "status"),
        (["users", "list", "--json"], "users list"),
        (["users", "show", "alice@example.com", "--json"], "users show"),
        (["jobs", "list", "--json"], "jobs list"),
        (["eject", "--json"], "eject"),
        (["admin", "signin", "--json"], "admin signin"),
        (["email", "status", "--json"], "email status"),
        (["deploy", "status", "--json"], "deploy status"),
    ],
)
def test_outside_project_json_envelope_canonical_text(
    tmp_path: Path,
    monkeypatch,
    argv: list[str],
    cmd_name: str,
) -> None:
    """All ``--json`` outside-project envelopes use the same canonical
    text (#550): ``"No parbaked.toml found. Run `parbaked <cmd>` at
    your project root."``. Pre-#550 ``status --json`` /
    ``deploy status --json`` / ``email status --json`` emitted the
    MCP-shape ``"not in a parbaked project (no parbaked.toml)"``
    while ``users list --json`` / ``jobs list --json`` emitted the
    CLI-shape — two strings for the same condition, depending on
    which subcommand the agent ran. Lock the parity here."""
    import os

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()
    result = split_runner.invoke(cli_app, argv)
    assert result.exit_code == 1, result.stderr or result.output
    # stdout stays empty so ``| jq`` doesn't see the error envelope.
    assert result.stdout == "", f"expected empty stdout for {argv!r}, got: {result.stdout!r}"
    payload = json.loads(result.stderr.strip().split("\n")[-1])
    assert payload == {
        "ok": False,
        "error": f"No parbaked.toml found. Run `parbaked {cmd_name}` at your project root.",
    }


# -------------------- users show missing-email JSON quoting (#556) -----------


def test_users_show_missing_email_json_wraps_email_in_quotes(
    project_dir: Path,
) -> None:
    """``users show NOBODY --json`` wraps the email in single quotes
    in the error envelope — matches every sibling ``users``
    subcommand's wording (``approve`` / ``reject`` /
    ``issue-reset`` all went through ``_find_user`` which quoted via
    ``{email!r}``). Pre-#556 ``show`` was the lone outlier emitting
    the bare address. Agents matching the error substring across
    subcommands now see the same shape."""
    try:
        split_runner = CliRunner(mix_stderr=False)
    except TypeError:
        split_runner = CliRunner()
    result = split_runner.invoke(cli_app, ["users", "show", "nobody@example.com", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.stderr.strip())
    assert payload == {
        "ok": False,
        "error": "no user with email 'nobody@example.com'",
    }


# -------------------- typo subcommand single suggestion (#557) ---------------


def test_typo_top_level_subcommand_emits_one_suggestion_line(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """``parbaked usrers list`` prints ONE "Did you mean X?" line, not
    two (#557). Pre-fix the rendered error contained both
    ``Did you mean 'users', 'secrets'?`` (typer) AND
    ``(Did you mean one of: 'secrets', 'users'?)`` (click) — same
    suggestion, two phrasings, zero added information. Lock the
    deduplication so a future typer/click upgrade can't silently
    reintroduce the doubling."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, ["usrers", "list"])
    assert result.exit_code == 2  # click usage-error exit code
    text = _ANSI_RE.sub("", result.output)
    # Typer's phrasing must still appear (it's the one we keep).
    assert "Did you mean" in text
    # Click's parenthesised duplicate must NOT.
    assert "Did you mean one of" not in text
    # Count of "Did you mean" occurrences must be exactly one.
    assert text.count("Did you mean") == 1, text


def test_typo_subgroup_subcommand_emits_one_suggestion_line(
    project_dir: Path,
) -> None:
    """Same single-suggestion contract at the subgroup level: e.g.
    ``parbaked users lst`` → exactly one ``Did you mean 'list'?``
    line, no parenthesised duplicate (#557). Pre-fix every
    subcommand-group typo also doubled the suggestion because the
    custom ``TyperGroup`` lived only on the root app — the sub-
    Typers stayed on the stock class."""
    result = runner.invoke(cli_app, ["users", "lst"])
    assert result.exit_code == 2
    text = _ANSI_RE.sub("", result.output)
    assert "Did you mean" in text
    assert "Did you mean one of" not in text
    assert text.count("Did you mean") == 1, text


# -------------------- #678 ParbakedConfigError envelope-discipline --------------------
#
# Pre-fix: a misconfigured ``parbaked.toml`` (e.g. empty ``jwt_secret``
# in production) caused every CLI verb that constructs
# ``ParbakedConfig()`` lazily to dump a Rich-formatted traceback to
# stderr. ``cli_entry`` now wraps ``app()`` in a top-level
# ``ParbakedConfigError`` catch: clean error + exit 1, or the
# ``{"ok": false, "error": "..."}`` envelope on stderr under ``--json``.
# Same envelope-discipline family as #538 / #662.


@pytest.fixture
def bad_config_project(tmp_path: Path, monkeypatch) -> Path:
    """A tmp project root whose ``parbaked.toml`` forces a
    ``ParbakedConfigError`` at config load (empty ``jwt_secret`` in
    production, per #538's gate).
    """
    import os

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or "JWT_SECRET" in k:
            monkeypatch.delenv(k, raising=False)
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "demo"\nenv = "production"\njwt_secret = ""\n'
    )
    return tmp_path


def _rich_artefacts_absent(text: str) -> None:
    """Assert ``text`` doesn't contain a Rich traceback / table fragment.

    Rich renders tracebacks with ``╭`` / ``╰`` box-drawing chars and
    ``❱`` arrows; the bare ``Traceback`` token and ``raise`` keyword
    leak through too if the catch is missing. Assert all four are
    absent so a future regression to *any* of them trips this test.
    """
    forbidden = ["Traceback", "╭", "╰", "❱"]
    for marker in forbidden:
        assert marker not in text, f"unexpected Rich-traceback artefact {marker!r} in: {text!r}"


def _run_cli_entry(argv_tail: list[str], capsys) -> tuple[int, str, str]:
    """Drive ``cli_entry`` end-to-end the way ``parbaked …`` does.

    The bug fixed in #678 lives between argv and ``app()``: the
    top-level ``ParbakedConfigError`` catch is in ``cli_entry`` itself,
    not on the typer ``app`` object. ``CliRunner.invoke(cli_app, …)``
    bypasses ``cli_entry`` and so wouldn't exercise the catch — see the
    matching pattern in the #401 verbosity-mutex tests above which uses
    ``monkeypatch.setattr(sys, "argv", …)`` + ``cli_entry()``.
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    saved_argv = _sys.argv
    try:
        _sys.argv = ["parbaked", *argv_tail]
        with pytest.raises(SystemExit) as excinfo:
            cli_main.cli_entry()
    finally:
        _sys.argv = saved_argv
    captured = capsys.readouterr()
    code = excinfo.value.code
    if code is None:
        code = 0
    return code, captured.out, captured.err


def test_status_bad_config_clean_error_no_traceback(
    bad_config_project: Path, capsys, monkeypatch
) -> None:
    """#678: ``parbaked status`` against a parbaked.toml with empty
    ``jwt_secret`` in production must surface a clean error line on
    stderr + exit 1 — NOT a Rich-formatted traceback.
    """
    code, out, err = _run_cli_entry(["status"], capsys)
    assert code == 1, (out, err)
    _rich_artefacts_absent(err)
    _rich_artefacts_absent(out)
    # The error message must mention what's wrong so the operator can act.
    assert "jwt_secret" in err
    assert "production" in err.lower()


def test_status_json_bad_config_envelope_on_stderr(bad_config_project: Path, capsys) -> None:
    """#678: ``parbaked status --json`` against a bad config must emit
    the standard ``{"ok": false, "error": "..."}`` envelope on stderr,
    leaving stdout empty / JSON-parseable; exit 1. No Rich traceback.
    """
    code, out, err = _run_cli_entry(["status", "--json"], capsys)
    assert code == 1, (out, err)
    _rich_artefacts_absent(err)
    _rich_artefacts_absent(out)
    assert out == "", f"stdout must stay empty under --json on failure; got {out!r}"
    payload = json.loads(err.strip().splitlines()[-1])
    assert payload["ok"] is False
    assert "jwt_secret" in payload["error"]


def test_users_list_bad_config_clean_error_no_traceback(bad_config_project: Path, capsys) -> None:
    """#678: ``parbaked users list`` against a bad config must surface
    the same clean envelope — every CLI verb that lazily constructs
    ``ParbakedConfig()`` is covered by the dispatch-level catch.
    """
    code, out, err = _run_cli_entry(["users", "list"], capsys)
    assert code == 1, (out, err)
    _rich_artefacts_absent(err)
    _rich_artefacts_absent(out)
    assert "jwt_secret" in err


def test_users_list_json_bad_config_envelope_on_stderr(bad_config_project: Path, capsys) -> None:
    """#678: ``--json`` envelope discipline holds for ``users list``
    too — same shape as ``status --json`` on bad config.
    """
    code, out, err = _run_cli_entry(["users", "list", "--json"], capsys)
    assert code == 1, (out, err)
    _rich_artefacts_absent(err)
    _rich_artefacts_absent(out)
    assert out == "", f"stdout must stay empty under --json on failure; got {out!r}"
    payload = json.loads(err.strip().splitlines()[-1])
    assert payload["ok"] is False
    assert "jwt_secret" in payload["error"]


# -------------------- #11: --json CLI RC parity sweep (Sam 2026-05-25) --------------------
#
# Invariant: every CLI command invoked with ``--json`` MUST exit 0 on
# ``{"ok": true, ...}`` and exit 1 on ``{"ok": false, "error": "..."}``.
# TESTER's a29 Phase 2F filed #11 against ``jobs cancel/retry --json``
# claiming RC=0 on the error envelope; Sam's directive (per
# [[feedback-sibling-sites-checklist]]) is to sweep every ``--json``-
# emitting CLI command and pin the contract with tests for both arms
# (success → RC=0, error → RC=1). The fixed list mirrors the grep of
# ``"--json"`` in ``src/parbaked/cli/`` — kept in sync as new ``--json``
# verbs land.


def test_jobs_cancel_json_missing_id_returns_rc1(project_dir: Path) -> None:
    """#11: ``parbaked jobs cancel --json <nonexistent-id>`` MUST exit 1
    with the ``{"ok": false, "error": "..."}`` envelope on stderr.
    Without this an agent branching on ``$?`` after the command silently
    treats the failure as success — the failure mode #11 names.
    """
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["jobs", "cancel", "999999", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout.strip() == "", (
        f"stdout must stay empty under --json on failure; got {result.stdout!r}"
    )
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert "no job with id" in payload["error"]


def test_jobs_retry_json_missing_id_returns_rc1(project_dir: Path) -> None:
    """#11: ``parbaked jobs retry --json <nonexistent-id>`` MUST exit 1
    with the ``{"ok": false, "error": "..."}`` envelope on stderr.
    """
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["jobs", "retry", "999999", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout.strip() == "", (
        f"stdout must stay empty under --json on failure; got {result.stdout!r}"
    )
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert "no job with id" in payload["error"]


def test_jobs_cancel_json_done_row_returns_rc1(project_dir: Path) -> None:
    """#11 sibling: a wrong-state cancel (``done`` row) is also an
    ``{"ok": false}`` envelope and MUST exit 1.
    """
    job_id = _seed_job(project_dir, status="done")
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["jobs", "cancel", str(job_id), "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert "pending" in payload["error"]


def test_jobs_retry_json_running_row_returns_rc1(project_dir: Path) -> None:
    """#11 sibling: a wrong-state retry (``running`` row) is also an
    ``{"ok": false}`` envelope and MUST exit 1.
    """
    job_id = _seed_job(project_dir, status="running")
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["jobs", "retry", str(job_id), "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert "running" in payload["error"]


def test_jobs_purge_json_invalid_status_returns_rc1(project_dir: Path) -> None:
    """#11 sibling: ``jobs purge --json --status <non-terminal>`` MUST
    exit 1 — the queue layer returns ``{"ok": false}`` and we must
    surface that as the documented RC=1.
    """
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["jobs", "purge", "--status", "pending", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr)
    assert payload["ok"] is False


def test_jobs_cancel_json_success_returns_rc0(project_dir: Path) -> None:
    """#11 regression: success path under ``--json`` must still exit 0.
    Without this assertion a future fix that turns every envelope into
    RC=1 by mistake would pass the error-path tests but break agents
    that rely on RC=0 meaning "did the thing.".
    """
    job_id = _seed_job(project_dir, status="pending")
    result = runner.invoke(cli_app, ["jobs", "cancel", str(job_id), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True


def test_jobs_retry_json_success_returns_rc0(project_dir: Path) -> None:
    """#11 regression: retry success path must still exit 0."""
    job_id = _seed_job(project_dir, status="failed")
    result = runner.invoke(cli_app, ["jobs", "retry", str(job_id), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True


def test_jobs_list_json_invalid_status_returns_rc1(project_dir: Path) -> None:
    """#11 sibling: ``jobs list --json --status garbage`` is the other
    error path on this verb — MUST exit 1 with the envelope on stderr.
    """
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["jobs", "list", "--status", "garbage", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr)
    assert payload["ok"] is False


def test_jobs_list_json_success_returns_rc0(project_dir: Path) -> None:
    """#11 regression: jobs list --json success path stays RC=0."""
    result = runner.invoke(cli_app, ["jobs", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True


def test_users_show_json_missing_returns_rc1(project_dir: Path) -> None:
    """#11 sibling sweep: ``users show --json <unknown>`` already
    enforces RC=1 (#380). Pin it explicitly under the #11 contract.
    """
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["users", "show", "nobody@example.com", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr)
    assert payload["ok"] is False


def test_users_list_json_success_returns_rc0(project_dir: Path) -> None:
    """#11 regression: users list --json success stays RC=0."""
    result = runner.invoke(cli_app, ["users", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True


def test_users_approve_json_missing_returns_rc1(project_dir: Path) -> None:
    """#11 sibling: users approve --json on a missing user → RC=1."""
    split_runner = _split_runner()
    result = split_runner.invoke(
        cli_app,
        ["users", "approve", "nobody@example.com", "--json", "--no-email"],
    )
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr)
    assert payload["ok"] is False


def test_users_reject_json_missing_returns_rc1(project_dir: Path) -> None:
    """#11 sibling: users reject --json on a missing user → RC=1."""
    split_runner = _split_runner()
    result = split_runner.invoke(
        cli_app,
        ["users", "reject", "nobody@example.com", "--json", "--no-email"],
    )
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr)
    assert payload["ok"] is False


def test_users_issue_reset_json_missing_returns_rc1(project_dir: Path) -> None:
    """#11 sibling: users issue-reset --json on a missing user → RC=1."""
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["users", "issue-reset", "nobody@example.com", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr)
    assert payload["ok"] is False


def test_status_json_outside_project_returns_rc1(tmp_path: Path, monkeypatch) -> None:
    """#11 sibling: parbaked status --json outside a project → RC=1.
    Already enforced (#383); pinning under the #11 sweep so a future
    refactor can't silently drop the contract on this verb.
    """
    monkeypatch.chdir(tmp_path)
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["status", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr.strip().splitlines()[-1])
    assert payload["ok"] is False


def test_deploy_status_json_outside_project_returns_rc1(tmp_path: Path, monkeypatch) -> None:
    """#11 sibling: parbaked deploy status --json outside a project → RC=1."""
    monkeypatch.chdir(tmp_path)
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["deploy", "status", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr.strip().splitlines()[-1])
    assert payload["ok"] is False


def test_email_status_json_outside_project_returns_rc1(tmp_path: Path, monkeypatch) -> None:
    """#11 sibling: parbaked email status --json outside a project → RC=1."""
    monkeypatch.chdir(tmp_path)
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["email", "status", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr.strip().splitlines()[-1])
    assert payload["ok"] is False


def test_admin_signin_json_outside_project_returns_rc1(tmp_path: Path, monkeypatch) -> None:
    """#11 sibling: parbaked admin signin --json outside a project → RC=1."""
    monkeypatch.chdir(tmp_path)
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["admin", "signin", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr.strip().splitlines()[-1])
    assert payload["ok"] is False


def test_admin_migrate_json_outside_project_returns_rc1(tmp_path: Path, monkeypatch) -> None:
    """#11 sibling: parbaked admin migrate --json outside a project → RC=1.
    Reference implementation per the bug report (admin migrate already
    honoured the contract; #11 calls for parity across the sweep).
    """
    monkeypatch.chdir(tmp_path)
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["admin", "migrate", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr.strip().splitlines()[-1])
    assert payload["ok"] is False


def test_admin_reset_password_json_outside_project_returns_rc1(tmp_path: Path, monkeypatch) -> None:
    """#11 sibling: parbaked admin reset-password --json outside a project → RC=1."""
    monkeypatch.chdir(tmp_path)
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["admin", "reset-password", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr.strip().splitlines()[-1])
    assert payload["ok"] is False


def test_eject_json_outside_project_returns_rc1(tmp_path: Path, monkeypatch) -> None:
    """#11 sibling: parbaked eject --json outside a project → RC=1."""
    monkeypatch.chdir(tmp_path)
    split_runner = _split_runner()
    result = split_runner.invoke(cli_app, ["eject", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = json.loads(result.stderr.strip().splitlines()[-1])
    assert payload["ok"] is False


def test_version_json_returns_rc0(tmp_path: Path, monkeypatch) -> None:
    """#11 regression: parbaked version --json has no error envelope by
    design (returns ok:true unconditionally). Pin RC=0 so a future
    refactor can't introduce a non-zero exit on the only emit path.
    """
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, ["version", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert "parbaked_version" in payload
