"""Tests for the cross-platform ops commands (parbaked dev / tunnel / deploy / logs / secrets).

These commands shell out — we patch ``shutil.which`` and ``subprocess.run`` to
keep tests hermetic. The focus is: correct argv built, friendly errors when a
binary is missing, ``--env-file`` plumbed through to ``fly secrets import``.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from parbaked.cli.main import app

# Typer/Rich injects ANSI styling that can split short tokens like "--port"
# (the two hyphens get coloured separately, putting an escape in the middle).
# Strip it before substring-asserting against help text.
_ANSI = re.compile(r"\x1b\[[0-9;]*[mK]")


def _plain(text: str) -> str:
    return _ANSI.sub("", text)


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


# -------------------- top-level wiring --------------------


def test_top_level_help_lists_new_commands(runner) -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    out = _plain(result.stdout)
    for cmd in ("dev", "tunnel", "deploy", "logs", "secrets"):
        assert cmd in out


def test_dev_help_documents_flags(runner) -> None:
    result = runner.invoke(app, ["dev", "--help"])
    assert result.exit_code == 0
    out = _plain(result.stdout)
    assert "--port" in out
    assert "--host" in out
    assert "--app" in out


# -------------------- dev --------------------


def test_dev_builds_uvicorn_argv(runner) -> None:
    captured: dict = {}

    def fake_which(name: str) -> str | None:
        return "/usr/bin/uvicorn" if name == "uvicorn" else None

    def fake_run(cmd, env=None, check=False, stdin=None):
        captured["cmd"] = cmd
        class _R:
            returncode = 0
        return _R()

    with patch("parbaked.cli.ops.shutil.which", side_effect=fake_which), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["dev", "--port", "9000", "--host", "0.0.0.0"])
    assert result.exit_code == 0
    assert captured["cmd"][:5] == ["uvicorn", "main:app", "--port", "9000", "--host"]
    assert "0.0.0.0" in captured["cmd"]
    assert "--reload" in captured["cmd"]


def test_dev_disables_reload_when_no_reload_passed(runner) -> None:
    captured: dict = {}

    def fake_run(cmd, env=None, check=False, stdin=None):
        captured["cmd"] = cmd
        class _R:
            returncode = 0
        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["dev", "--no-reload"])
    assert result.exit_code == 0
    assert "--reload" not in captured["cmd"]


def test_dev_falls_back_to_uv_run_when_uvicorn_not_on_path(runner) -> None:
    captured: dict = {}

    def fake_which(name: str) -> str | None:
        # uvicorn missing, uv present
        return "/usr/bin/uv" if name == "uv" else None

    def fake_run(cmd, env=None, check=False, stdin=None):
        captured["cmd"] = cmd
        class _R:
            returncode = 0
        return _R()

    with patch("parbaked.cli.ops.shutil.which", side_effect=fake_which), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0
    assert captured["cmd"][:3] == ["uv", "run", "uvicorn"]


# -------------------- tunnel --------------------


def test_tunnel_invokes_cloudflared_with_default_port(runner) -> None:
    captured: dict = {}

    def fake_run(cmd, env=None, check=False, stdin=None):
        captured["cmd"] = cmd
        class _R:
            returncode = 0
        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/cloudflared"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["tunnel"])
    assert result.exit_code == 0
    assert captured["cmd"] == [
        "cloudflared", "tunnel", "--url", "http://localhost:8000"
    ]


def test_tunnel_honours_custom_port(runner) -> None:
    captured: dict = {}

    def fake_run(cmd, env=None, check=False, stdin=None):
        captured["cmd"] = cmd
        class _R:
            returncode = 0
        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/cloudflared"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["tunnel", "--port", "4242"])
    assert result.exit_code == 0
    assert captured["cmd"][-1] == "http://localhost:4242"


def test_tunnel_errors_friendly_when_cloudflared_missing(runner) -> None:
    with patch("parbaked.cli.ops.shutil.which", return_value=None):
        result = runner.invoke(app, ["tunnel"])
    assert result.exit_code == 1
    assert "cloudflared not found" in result.output
    assert "Install cloudflared" in result.output
    assert "winget" in result.output  # Windows hint


# -------------------- deploy --------------------


def test_deploy_invokes_fly_deploy(runner) -> None:
    captured: dict = {}

    def fake_run(cmd, env=None, check=False, stdin=None):
        captured["cmd"] = cmd
        class _R:
            returncode = 0
        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/usr/local/bin/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["deploy"])
    assert result.exit_code == 0
    assert captured["cmd"] == ["fly", "deploy"]


def test_deploy_errors_when_fly_missing(runner) -> None:
    with patch("parbaked.cli.ops.shutil.which", return_value=None):
        result = runner.invoke(app, ["deploy"])
    assert result.exit_code == 1
    assert "fly not found" in result.output
    assert "fly.io/docs/flyctl/install" in result.output


# -------------------- logs --------------------


def test_logs_invokes_fly_logs(runner) -> None:
    captured: dict = {}

    def fake_run(cmd, env=None, check=False, stdin=None):
        captured["cmd"] = cmd
        class _R:
            returncode = 0
        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["logs"])
    assert result.exit_code == 0
    assert captured["cmd"] == ["fly", "logs"]


# -------------------- secrets --------------------


def test_secrets_errors_when_env_file_missing(runner, tmp_path: Path) -> None:
    nope = tmp_path / "no.env"
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"):
        result = runner.invoke(app, ["secrets", "--env-file", str(nope)])
    assert result.exit_code == 1
    assert "not found" in result.output


def test_secrets_pipes_env_file_to_fly_secrets_import(runner, tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("PARBAKED_RESEND_KEY=re_xxx\nPARBAKED_ADMIN_PASSWORD=secret\n")
    captured: dict = {}

    def fake_run(cmd, env=None, check=False, stdin=None):
        captured["cmd"] = cmd
        captured["stdin_bytes"] = stdin.read() if stdin else None
        class _R:
            returncode = 0
        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["secrets", "--env-file", str(env)])
    assert result.exit_code == 0
    assert captured["cmd"] == ["fly", "secrets", "import"]
    assert b"PARBAKED_RESEND_KEY=re_xxx" in captured["stdin_bytes"]
    assert b"PARBAKED_ADMIN_PASSWORD=secret" in captured["stdin_bytes"]


def test_secrets_errors_when_fly_missing(runner, tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("X=1\n")
    with patch("parbaked.cli.ops.shutil.which", return_value=None):
        result = runner.invoke(app, ["secrets", "--env-file", str(env)])
    assert result.exit_code == 1
    assert "fly not found" in result.output
