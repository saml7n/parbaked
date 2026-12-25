"""Tests for #749 — ``parbaked admin reset-password --json``.

Pre-#749, the verb rejected ``--json`` with the cryptic
``Error: No such option '--json'`` (typer's default behaviour for an
unknown option) — every other config-touching ``admin``/``users``/
``jobs``/``email`` subcommand had ``--json``, so agents trying to
script around ``admin reset-password`` got a JSONDecodeError instead
of the envelope.

The fix mirrors ``admin signin --json`` (#555) / ``admin migrate
--json`` (#734): emit ``{"ok": true, "secrets_file": "<path>"}`` on
success, ``{"ok": false, "error": "..."}`` on outside-project or
corrupt-secrets-file failure. The password value is **intentionally
never** included in either text or JSON output — the same #337
contract the human path already honours: agents read it back from
``.parbaked.json`` via ``jq -r .admin_password`` exactly the way a
human operator would.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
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


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch):
    """Spin up a tmp project with a parbaked DB + secrets file.

    Mirrors the ``project_dir`` fixture in ``test_cli.py`` so the
    admin-reset-password assertions are run against the same shape of
    project state — the JSON-mode tests need the same outside-project
    guard, secrets-file handling, and post-write state contract as the
    text-mode tests do.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'parbaked.db'}")
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    # Boot a Parbaked instance so the secrets file + DB exist in their
    # post-init shape — ``reset-password`` reads + rewrites the
    # secrets file, so we need it to exist with a seeded password.
    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'parbaked.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    # Touch the TestClient so the DB schema is materialised even
    # though we don't issue real requests here.
    TestClient(app)
    yield tmp_path


# ANSI escape stripper — rich/typer injects SGR codes for colour even
# when stdout isn't a TTY (#221 CI gotcha). Define once at module
# scope so the password-leak assertion can scan the cleaned output.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub("", s)


# -------------------- #749 part 1: success envelope --------------------


def test_admin_reset_password_json_envelope(project_dir: Path) -> None:
    """``parbaked admin reset-password --json`` exits 0 and emits a
    ``{"ok": true, "secrets_file": "..."}`` envelope on stdout (#749).

    Mirrors the ``admin signin --json`` / ``admin migrate --json``
    envelope shape — same keys, same value types — so consumers can
    branch on ``payload["ok"]`` against any admin verb without
    surface-specific casing.
    """
    secrets_file = project_dir / ".parbaked.json"
    old = json.loads(secrets_file.read_text()).get("admin_password")

    result = runner.invoke(cli_app, ["admin", "reset-password", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    # The path key must point at the actual file we wrote, resolved to
    # an absolute path (same shape ``success(f"... {secrets_file.resolve()}")``
    # produces in text mode).
    assert payload["secrets_file"] == str(secrets_file.resolve())

    # And the side effect actually happened: the password rotated.
    new = json.loads(secrets_file.read_text())["admin_password"]
    assert new and new != old


def test_admin_reset_password_json_envelope_password_not_leaked(
    project_dir: Path,
) -> None:
    """The new password must NOT appear anywhere in the JSON envelope —
    same #337 contract the human banner already honours (#749).

    Printing it would leak the credential to terminal scrollback,
    tmux/screen capture buffers, asciinema/script recordings, and
    pair-programming screenshots. The JSON envelope is no different —
    if anything, it's a stronger leak vector because agents auto-log
    JSON output for replay. The envelope returns the *path*; the
    consumer reads the value back from the secrets file.
    """
    secrets_file = project_dir / ".parbaked.json"

    result = runner.invoke(cli_app, ["admin", "reset-password", "--json"])
    assert result.exit_code == 0, result.output

    new_password = json.loads(secrets_file.read_text())["admin_password"]
    assert new_password, "fixture sanity: a password was actually written"

    # Strip ANSI just in case rich snuck a code through (it shouldn't,
    # JSON mode suppresses styling, but belt-and-braces here because a
    # password leaking under SGR escape codes is still a leak).
    clean_output = _strip_ansi(result.output)
    clean_stderr = _strip_ansi(result.stderr if hasattr(result, "stderr") else "")
    assert new_password not in clean_output, (
        "admin reset-password --json leaked the new password into the "
        "JSON envelope — this is the #337 regression in JSON form. The "
        "password must only land in .parbaked.json, never in command "
        f"output. Got: {result.output!r}"
    )
    assert new_password not in clean_stderr, (
        "admin reset-password --json leaked the new password to stderr "
        f"(#337). Got stderr: {clean_stderr!r}"
    )

    # The envelope must still tell the consumer WHERE to read the
    # password from — otherwise the contract isn't usable.
    payload = json.loads(result.output)
    assert ".parbaked.json" in payload["secrets_file"]


def test_admin_reset_password_non_json_still_works(project_dir: Path) -> None:
    """Sanity: the pre-#749 text-mode path is unchanged. ``admin
    reset-password`` without ``--json`` still emits the human banner
    + still rotates the password.
    """
    secrets_file = project_dir / ".parbaked.json"
    old = json.loads(secrets_file.read_text()).get("admin_password")

    result = runner.invoke(cli_app, ["admin", "reset-password"])

    assert result.exit_code == 0, result.output
    # Human banner — NOT a JSON envelope.
    assert ".parbaked.json" in result.output
    assert "jq" in result.output
    with pytest.raises(json.JSONDecodeError):
        json.loads(result.output.strip())

    new = json.loads(secrets_file.read_text())["admin_password"]
    assert new and new != old


# -------------------- #749 part 2: error envelope --------------------


def test_admin_reset_password_json_error_envelope(tmp_path: Path, monkeypatch) -> None:
    """``admin reset-password --json`` outside a parbaked project emits
    the standard ``{"ok": false, "error": "..."}`` envelope to stderr
    with exit 1 — same shape every other ``--json``-bearing verb
    produces on the outside-project condition (#550 / #749).

    Pre-#749 the verb didn't accept ``--json`` at all (exit 2,
    ``No such option``); post-fix it must round-trip the
    outside-project condition through the canonical envelope so
    agents don't have to special-case ``admin reset-password``.
    """
    monkeypatch.chdir(tmp_path)
    assert not (tmp_path / "parbaked.toml").exists(), (
        "fixture sanity: this test runs in a dir with NO parbaked.toml"
    )

    result = runner.invoke(cli_app, ["admin", "reset-password", "--json"], catch_exceptions=False)

    assert result.exit_code == 1, result.output

    # The envelope goes to stderr per the documented contract (so a
    # downstream ``| jq`` on stdout doesn't accidentally parse an
    # error envelope as if it were the success envelope). CliRunner
    # mixes streams unless ``mix_stderr=False``, so accept either.
    body = result.output
    if hasattr(result, "stderr") and result.stderr:
        body = result.stderr
    # Find the JSON envelope in the output.
    payload = json.loads(_strip_ansi(body).strip())
    assert payload["ok"] is False
    assert "parbaked.toml" in payload["error"]
    # And the destructive side-effect the original #390 bug was about
    # must STILL be guarded — no ``.parbaked.json`` should materialise
    # in the non-project cwd.
    assert not (tmp_path / ".parbaked.json").exists(), (
        "admin reset-password --json leaked a .parbaked.json into a "
        "non-project directory — the #390 guard regressed in JSON mode."
    )


# -------------------- #808 part 1: concurrent migrate lock --------------------


def test_admin_migrate_json_concurrent_lock_returns_envelope(
    project_dir: Path, monkeypatch
) -> None:
    """``parbaked admin migrate --json`` returns the standard envelope
    on SQLite lock contention (#808).

    Pre-fix, a second concurrent invocation hit
    ``OperationalError: database is locked`` and ``str(exc)`` leaked
    the raw SQLAlchemy ``(sqlite3.OperationalError) ... [SQL: ...]``
    text past the ``--json`` contract — agents parsing the envelope
    blew up on the embedded SQL fragment.

    Post-fix, both ``OperationalError`` and ``IntegrityError`` get
    translated into a friendly ``{"ok": false, "error": "..."}``
    envelope on stderr with exit 1.
    """
    from sqlalchemy.exc import OperationalError

    def _raise_locked(_engine):
        raise OperationalError(
            "(sqlite3.OperationalError) database is locked",
            params=None,
            orig=Exception("database is locked"),
        )

    monkeypatch.setattr("parbaked.migrations.apply_migrations", _raise_locked)

    result = runner.invoke(cli_app, ["admin", "migrate", "--json"], catch_exceptions=False)

    assert result.exit_code == 1, result.output

    # The envelope goes to stderr per the documented contract.
    body = result.output
    if hasattr(result, "stderr") and result.stderr:
        body = result.stderr
    payload = json.loads(_strip_ansi(body).strip())
    assert payload["ok"] is False
    # Friendly text, not raw SQLAlchemy goo. Must NOT contain the
    # raw ``[SQL: ...]`` / ``(sqlite3.OperationalError)`` framing.
    assert "[SQL:" not in payload["error"], (
        "admin migrate --json leaked the raw SQLAlchemy ``[SQL: ...]`` "
        f"fragment past the --json envelope (#808): {payload['error']!r}"
    )
    assert "sqlite3.OperationalError" not in payload["error"], (
        "admin migrate --json leaked the raw sqlite3 exception class "
        f"name past the --json envelope (#808): {payload['error']!r}"
    )
    # Should hint at concurrency / lock contention so the operator
    # knows what to do.
    assert "lock" in payload["error"].lower() or "running" in payload["error"].lower()


def test_admin_migrate_json_integrity_error_returns_envelope(
    project_dir: Path, monkeypatch
) -> None:
    """``IntegrityError`` from a schema-version UPSERT race also
    translates to the friendly envelope (#808).

    If the second concurrent migrate beats the first to the
    ``_set_version`` UPSERT after the writer lock releases, sqlalchemy
    raises ``IntegrityError`` instead of ``OperationalError`` — both
    are forms of the same race and both need the same envelope shape.
    """
    from sqlalchemy.exc import IntegrityError

    def _raise_integrity(_engine):
        raise IntegrityError(
            "(sqlite3.IntegrityError) UNIQUE constraint failed",
            params=None,
            orig=Exception("UNIQUE constraint failed"),
        )

    monkeypatch.setattr("parbaked.migrations.apply_migrations", _raise_integrity)

    result = runner.invoke(cli_app, ["admin", "migrate", "--json"], catch_exceptions=False)

    assert result.exit_code == 1, result.output
    body = result.output
    if hasattr(result, "stderr") and result.stderr:
        body = result.stderr
    payload = json.loads(_strip_ansi(body).strip())
    assert payload["ok"] is False
    assert "[SQL:" not in payload["error"]
    assert "sqlite3.IntegrityError" not in payload["error"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_reset_password_creates_custom_secrets_file_0600(
    project_dir: Path, monkeypatch, hermetic_parbaked_env: None
) -> None:
    target = project_dir / "custom-secrets.json"
    # Disable chmod so only the creation mode can satisfy the assertion.
    monkeypatch.setattr(os, "chmod", lambda *_a, **_kw: None)
    previous_umask = os.umask(0o022)
    try:
        result = runner.invoke(cli_app, ["admin", "reset-password", "--secrets-file", str(target)])
    finally:
        os.umask(previous_umask)
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_reset_password_tightens_existing_secrets_file(
    project_dir: Path, hermetic_parbaked_env: None
) -> None:
    target = project_dir / "custom-secrets.json"
    target.write_text(json.dumps({"jwt_secret": "keep", "padding": "x" * 200}))
    target.chmod(0o644)
    result = runner.invoke(cli_app, ["admin", "reset-password", "--secrets-file", str(target)])
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    data = json.loads(target.read_text())
    assert data["jwt_secret"] == "keep"
    assert data["admin_password"]
