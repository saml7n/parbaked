"""Tests for #734: ``load_config()`` envelope-discipline on invalid ``PARBAKED_*`` env vars.

Pre-fix, a typo like ``PARBAKED_ENV=prod`` (instead of ``production``)
dumped a 50-line Rich + pydantic ``ValidationError`` panel on EVERY CLI
verb that called ``load_config()``. This file parametrises the seven
known bad-value cases against the standard envelope contract:

- ``--json`` mode: ``{"ok": false, "error": "..."}`` on stdout, exit 1.
- non-json mode: friendly red ``✗ PARBAKED_<FIELD>='<value>': <reason>``
  line on stderr, exit 1.
- Sanity: a valid config still loads (no false-positives from the new
  wrapping).

Same family as #635 / #640 / #641 / #642 / #661 / #662 / #693 / #714 /
#718 / #725 / #727 but at the config-load boundary one layer up.
"""

from __future__ import annotations

import json
import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from typer.testing import CliRunner

from parbaked.app import Parbaked
from parbaked.cli.main import app as cli_app
from parbaked.email import ConsoleEmail

runner = CliRunner()


# (env_var_name, bad_value, expected_substring_in_error)
# expected_substring_in_error matches case-insensitively against the
# rendered error message — we check the env var name (so an operator
# scanning the line sees "PARBAKED_ENV") AND a hint about what's wrong
# (a pydantic clue word). Closes #734.
_BAD_ENV_CASES = [
    ("PARBAKED_ENV", "prod", ["PARBAKED_ENV", "production"]),
    ("PARBAKED_AUTO_MIGRATE", "maybe", ["PARBAKED_AUTO_MIGRATE", "bool"]),
    (
        "PARBAKED_DATABASE_URL",
        "not://valid",
        # NoSuchModuleError mentions sqlalchemy.dialects + the scheme.
        ["PARBAKED_DATABASE_URL"],
    ),
    ("PARBAKED_JWT_EXPIRY_DAYS", "notanint", ["PARBAKED_JWT_EXPIRY_DAYS"]),
    ("PARBAKED_FLY_MAX_MACHINES", "foo", ["PARBAKED_FLY_MAX_MACHINES"]),
    ("PARBAKED_MAX_BODY_KB", "foo", ["PARBAKED_MAX_BODY_KB"]),
    ("PARBAKED_ADMIN_EMAIL", "not-an-email", ["PARBAKED_ADMIN_EMAIL"]),
]


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _strip_ansi(text: str) -> str:
    """Strip ANSI SGR codes so substring assertions don't trip on colour."""
    return _ANSI_RE.sub("", text)


@pytest.fixture
def project_root(tmp_path: Path, monkeypatch):
    """A minimal parbaked project root: ``parbaked.toml`` + cwd swap.

    Tests don't need real users / DB — they only exercise the
    ``load_config()`` boundary. Just a ``parbaked.toml`` marker file and
    a clean env so the env-var-precedence tests start from a known state.
    """
    monkeypatch.chdir(tmp_path)
    # Marker file so ``require_in_project`` doesn't fail first with a
    # different ``no parbaked.toml`` error before we ever exercise the
    # env-var path.
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')
    # Clear every ``PARBAKED_*`` env var the test process might have
    # inherited from the user's shell so a stray ``PARBAKED_DATABASE_URL``
    # outside doesn't perturb the baseline.
    for key in list(__import__("os").environ):
        if key.startswith("PARBAKED_"):
            monkeypatch.delenv(key, raising=False)
    return tmp_path


@pytest.mark.parametrize("env_var,bad_value,expected_substrings", _BAD_ENV_CASES)
def test_load_config_envelope_json_mode(
    project_root: Path,
    monkeypatch,
    env_var: str,
    bad_value: str,
    expected_substrings: list[str],
) -> None:
    """``parbaked users list --json`` surfaces the standard envelope on bad env vars.

    Pre-#734 this leaked a 50-line Rich + pydantic ValidationError panel.
    Post-fix: ``{"ok": false, "error": "..."}`` on stdout, exit 1, NO
    Rich traceback anywhere in the output.
    """
    monkeypatch.setenv(env_var, bad_value)

    result = runner.invoke(cli_app, ["users", "list", "--json"])

    # Exit code 1, never swallowed.
    assert result.exit_code == 1, (
        f"expected exit 1, got {result.exit_code}\n"
        f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
    )

    output = _strip_ansi(result.stdout)
    # No Rich Traceback leaked.
    assert "Traceback" not in output, (
        f"Rich/python traceback leaked into --json output:\n{output}"
    )
    assert "ValidationError" not in output, (
        f"pydantic ValidationError leaked into --json output:\n{output}"
    )

    # Stdout is valid JSON with ``{"ok": false}``.
    # The CliRunner can wrap output across stdout/stderr depending on
    # how rich routes — try stdout first, then mixed.
    payload = json.loads(output.strip().splitlines()[-1])
    assert payload["ok"] is False
    assert "error" in payload

    error_str = payload["error"]
    for substr in expected_substrings:
        assert substr.lower() in error_str.lower(), (
            f"expected {substr!r} in error message, got {error_str!r}"
        )


@pytest.mark.parametrize("env_var,bad_value,expected_substrings", _BAD_ENV_CASES)
def test_load_config_envelope_human_mode(
    project_root: Path,
    monkeypatch,
    env_var: str,
    bad_value: str,
    expected_substrings: list[str],
) -> None:
    """Non-json CLI: friendly ``✗ PARBAKED_<FIELD>=...`` on stderr, exit 1.

    Pre-#734 this leaked the same 50-line Rich + pydantic panel. Post-
    fix: a single ``✗`` line naming the offending env var, NO Traceback.
    """
    monkeypatch.setenv(env_var, bad_value)

    # The ``✗`` line goes to stderr per the existing CLI convention
    # (#221 / _console.error). Newer ``click`` (the typer dep) merges
    # stderr into ``result.output``/``result.stdout`` by default, which
    # is fine — we don't need to pin which stream as long as the line
    # surfaces somewhere the operator sees.
    result = runner.invoke(cli_app, ["users", "list"])

    assert result.exit_code == 1, (
        f"expected exit 1, got {result.exit_code}\n"
        f"output={result.output!r}"
    )

    combined = _strip_ansi(result.output)
    # No Rich Traceback leaked.
    assert "Traceback" not in combined, (
        f"traceback leaked into non-json output:\n{combined}"
    )
    assert "ValidationError" not in combined, (
        f"pydantic ValidationError leaked into non-json output:\n{combined}"
    )

    # The friendly ``✗`` glyph and the env-var name show up in the
    # surfaced output. (We don't pin to stdout vs stderr in case CliRunner
    # joins them — what matters is the operator sees the friendly line,
    # not a traceback.)
    for substr in expected_substrings:
        assert substr.lower() in combined.lower(), (
            f"expected {substr!r} in CLI output, got:\n{combined}"
        )


def test_valid_config_still_loads(project_root: Path, monkeypatch) -> None:
    """Sanity: a valid ``PARBAKED_*`` env var doesn't trip the new wrapping.

    Without this, a regression in the try/except would false-positive on
    every well-formed env var and break every CLI verb. ``users list``
    against a fresh project should succeed (no users, but no error).
    """
    # No bad env vars set. ``project_root`` already cleared the inherited
    # ones.
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")

    # Boot a parbaked instance so the schema exists — the ``users list``
    # verb needs a real DB to enumerate against.
    db_path = project_root / "parbaked.db"
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{db_path}")
    app = FastAPI()
    Parbaked(
        app,
        secrets_file=project_root / ".parbaked.json",
        database_url=f"sqlite:///{db_path}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    result = runner.invoke(cli_app, ["users", "list", "--json"])

    assert result.exit_code == 0, (
        f"valid config should load cleanly; got exit "
        f"{result.exit_code}\nstdout={result.stdout!r}\n"
        f"stderr={result.stderr!r}"
    )
    payload = json.loads(_strip_ansi(result.stdout).strip())
    assert payload["ok"] is True
    assert "users" in payload


def test_load_config_default_raises_parbaked_config_error(
    project_root: Path, monkeypatch
) -> None:
    """Default (in-process / MCP) mode raises ``ParbakedConfigError``, no exit.

    The three-mode contract on ``load_config(as_json=None|True|False)``:
    ``None`` is the MCP / in-process path — translate the pydantic error
    into a typed parbaked error so the MCP server can catch it and
    surface its own envelope rather than letting a ``typer.Exit``
    propagate through the transport.
    """
    from parbaked.cli._db import load_config
    from parbaked.exceptions import ParbakedConfigError

    monkeypatch.setenv("PARBAKED_ENV", "prod")

    with pytest.raises(ParbakedConfigError) as excinfo:
        load_config()  # default as_json=None

    assert "PARBAKED_ENV" in str(excinfo.value)


def test_load_config_no_such_module_translates(
    project_root: Path, monkeypatch
) -> None:
    """``PARBAKED_DATABASE_URL`` with an unknown scheme surfaces a clean
    envelope instead of sqlalchemy's raw ``NoSuchModuleError``.

    Pydantic doesn't validate the URL — sqlalchemy does, lazily, at
    config-construction time or in ``create_engine``. Either way the
    translated message names the env var.
    """
    monkeypatch.setenv("PARBAKED_DATABASE_URL", "not://valid")

    result = runner.invoke(cli_app, ["users", "list", "--json"])
    assert result.exit_code == 1

    output = _strip_ansi(result.stdout)
    assert "Traceback" not in output
    payload = json.loads(output.strip().splitlines()[-1])
    assert payload["ok"] is False
    assert "PARBAKED_DATABASE_URL" in payload["error"]
