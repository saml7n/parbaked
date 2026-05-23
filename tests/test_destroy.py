"""``parbaked destroy`` (#83, v1.3).

The last lifecycle command. Pins:
- type-the-name confirmation gates the destroy
- target resolves from .parbaked/deploy.json → parbaked.toml → --app flag
- successful destroy clears .parbaked/deploy.json
- bad confirmation refuses + leaves things untouched
- missing fly CLI surfaces the install hint
- empty project + no --app errors cleanly
- (#193) onboarding-state precondition when no ``--app`` flag is passed
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from parbaked.cli.main import app as cli_app


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)


def _capture_run(captured: dict):
    def fake_run(cmd, *args, **kwargs):
        captured.setdefault("cmds", []).append(cmd)
        class _R:
            returncode = 0
        return _R()
    return fake_run


def _onboard(tmp_path: Path, fly_app_name: str = "onboarded-app") -> None:
    """Seed ``.parbaked/deploy.json`` so ``already_onboarded()`` returns True.

    #193 added an onboarding-state precondition to ``parbaked destroy``
    (when no ``--app`` flag is passed). Tests for the existing happy
    paths / confirmation gate / fly-failure behaviour seed the state
    file so the precondition doesn't short-circuit them.
    """
    (tmp_path / ".parbaked").mkdir(exist_ok=True)
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        json.dumps({"fly_app_name": fly_app_name})
    )


# -------------------- happy paths --------------------


def test_destroy_reads_app_name_from_deploy_state(tmp_path: Path) -> None:
    """The wizard's cache wins over parbaked.toml — that's the most
    recent ground truth (the user might've changed app_name since)."""
    (tmp_path / "parbaked.toml").write_text('app_name = "from-toml"\n')
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        json.dumps({"fly_app_name": "from-state"})
    )
    captured: dict = {}
    runner = CliRunner()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)):
        result = runner.invoke(cli_app, ["destroy"], input="from-state\n")
    assert result.exit_code == 0, result.output
    destroy_cmd = next(c for c in captured["cmds"] if c[:3] == ["fly", "apps", "destroy"])
    assert destroy_cmd == ["fly", "apps", "destroy", "from-state", "--yes"]


def test_destroy_falls_back_to_parbaked_toml(tmp_path: Path) -> None:
    """Deploy state present (onboarded) but missing the ``fly_app_name``
    key → fall back to parbaked.toml's ``app_name``.

    The onboarding precondition (#193) is independent of the app-name
    resolution fallback chain: an onboarded project may have a state
    file that doesn't (yet) carry ``fly_app_name`` (e.g. partial wizard
    state); in that edge case ``destroy`` should still fall back to
    parbaked.toml. We patch ``already_onboarded`` to True so the
    precondition passes — that's the only way to exercise the
    toml-fallback branch when ``fly_app_name`` isn't in deploy.json.
    """
    (tmp_path / "parbaked.toml").write_text('app_name = "from-toml"\n')
    captured: dict = {}
    runner = CliRunner()
    with patch(
        "parbaked.cli.deploy_wizard.already_onboarded", return_value=True
    ), patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)):
        result = runner.invoke(cli_app, ["destroy"], input="from-toml\n")
    assert result.exit_code == 0, result.output
    destroy_cmd = next(c for c in captured["cmds"] if c[:3] == ["fly", "apps", "destroy"])
    assert "from-toml" in destroy_cmd


def test_destroy_honours_app_flag_over_project_files(tmp_path: Path) -> None:
    """`--app NAME` is the escape hatch for orphan cleanup. It must win
    over any project-file source so the user can clean up a fly app
    whose project folder is long gone. The onboarding precondition (#193)
    is intentionally skipped here too — the explicit flag IS the
    override."""
    (tmp_path / "parbaked.toml").write_text('app_name = "project-app"\n')
    captured: dict = {}
    runner = CliRunner()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)):
        result = runner.invoke(
            cli_app,
            ["destroy", "--app", "orphan-app"],
            input="orphan-app\n",
        )
    assert result.exit_code == 0, result.output
    destroy_cmd = next(c for c in captured["cmds"] if c[:3] == ["fly", "apps", "destroy"])
    assert "orphan-app" in destroy_cmd


def test_destroy_cleans_wizard_state_on_success(tmp_path: Path) -> None:
    """After a successful destroy, the wizard's cache must be cleared
    so the next ``parbaked deploy`` re-runs the wizard (otherwise it'd
    point at the now-gone app)."""
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    (tmp_path / ".parbaked").mkdir()
    state = tmp_path / ".parbaked" / "deploy.json"
    state.write_text(json.dumps({"fly_app_name": "x"}))
    captured: dict = {}
    runner = CliRunner()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)):
        result = runner.invoke(cli_app, ["destroy"], input="x\n")
    assert result.exit_code == 0, result.output
    assert not state.exists(), "wizard state should be cleared after destroy"


# -------------------- confirmation gate --------------------


def test_destroy_refuses_when_confirmation_doesnt_match(tmp_path: Path) -> None:
    """Wrong name typed → no fly call at all, exit 1."""
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    _onboard(tmp_path, fly_app_name="myapp")
    captured: dict = {}
    runner = CliRunner()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)):
        result = runner.invoke(cli_app, ["destroy"], input="wrong-name\n")
    assert result.exit_code == 1
    # No destroy command issued
    assert not any(c[:3] == ["fly", "apps", "destroy"] for c in captured.get("cmds", []))


def test_destroy_refuses_blank_confirmation(tmp_path: Path) -> None:
    """Just pressing enter without typing → refuse."""
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    _onboard(tmp_path, fly_app_name="myapp")
    captured: dict = {}
    runner = CliRunner()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)):
        runner.invoke(cli_app, ["destroy"], input="\n")
    # Empty input causes typer to re-prompt or fail; either way no destroy
    assert not any(
        c[:3] == ["fly", "apps", "destroy"] for c in captured.get("cmds", [])
    )


# -------------------- error paths --------------------


def test_destroy_errors_without_fly_cli(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    runner = CliRunner()
    with patch("parbaked.cli.ops.shutil.which", return_value=None):
        result = runner.invoke(cli_app, ["destroy"])
    assert result.exit_code == 1
    assert "fly" in result.output and "install" in result.output.lower()


def test_destroy_errors_when_no_app_name_resolvable(tmp_path: Path) -> None:
    """No parbaked.toml, no deploy.json, no --app → clean error.

    Post-#677, the outside-project guard fires first and surfaces the
    canonical ``No parbaked.toml found`` envelope — also a clean error
    (still exit 1)."""
    runner = CliRunner()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"):
        result = runner.invoke(cli_app, ["destroy"])
    assert result.exit_code == 1
    # Any of the friendly-error shapes ``destroy`` has surfaced for this
    # condition over its lifetime: pre-#193 the resolver said "pass --app",
    # #193 added the onboarding pointer, #677 canonicalised the
    # outside-project text to "No parbaked.toml found".
    assert (
        "--app" in result.output
        or "parbaked project" in result.output
        or "parbaked init" in result.output
        or "No parbaked.toml found" in result.output
    )


def test_destroy_errors_without_onboarding(tmp_path: Path) -> None:
    """#193: ``parbaked destroy`` without ``--app`` on a not-yet-onboarded
    project must surface the friendly "run ``parbaked init`` first"
    pointer instead of letting fly error with a cryptic "could not find
    app". Must NOT shell out to fly."""
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    captured: dict = {}
    runner = CliRunner()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)):
        result = runner.invoke(cli_app, ["destroy"])
    assert result.exit_code == 1
    assert "parbaked init" in result.output
    # No fly invocation — the precondition fires before any subprocess.
    assert not any(c[:1] == ["fly"] for c in captured.get("cmds", []))


def test_destroy_propagates_fly_failure(tmp_path: Path) -> None:
    """If fly itself fails, surface its exit code."""
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    _onboard(tmp_path, fly_app_name="x")

    def fake_run(cmd, *args, **kwargs):
        class _R:
            returncode = 2
        return _R()

    runner = CliRunner()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run):
        result = runner.invoke(cli_app, ["destroy"], input="x\n")
    assert result.exit_code == 2


def test_destroy_handles_corrupt_deploy_state(tmp_path: Path) -> None:
    """Corrupt deploy.json → fall through to parbaked.toml, don't crash.

    Note: a corrupt deploy.json reads as ``{}``, which means
    ``already_onboarded()`` returns False and the #193 precondition fires
    first. We patch around the precondition to keep this test focused on
    the toml-fallback behaviour it was originally written for."""
    (tmp_path / "parbaked.toml").write_text('app_name = "from-toml"\n')
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text("not json")
    captured: dict = {}
    runner = CliRunner()
    with patch(
        "parbaked.cli.deploy_wizard.already_onboarded", return_value=True
    ), patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)):
        result = runner.invoke(cli_app, ["destroy"], input="from-toml\n")
    assert result.exit_code == 0, result.output
    destroy_cmd = next(c for c in captured["cmds"] if c[:3] == ["fly", "apps", "destroy"])
    assert "from-toml" in destroy_cmd
