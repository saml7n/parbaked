"""Tests for Fly.io pricing honesty note in first-run deploy wizard (#493)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
import typer

from parbaked.cli._console import set_verbosity
from parbaked.cli.deploy_wizard import run_wizard


def test_wizard_surfaces_fly_pricing_note(tmp_path: Path, monkeypatch, capsys) -> None:
    set_verbosity("normal")
    monkeypatch.chdir(tmp_path)
    with (
        patch("parbaked.cli.deploy_wizard._step_install_flyctl"),
        patch("parbaked.cli.deploy_wizard._step_login"),
        patch("parbaked.cli.deploy_wizard._step_launch", return_value=True),
        patch("parbaked.cli.deploy_wizard._step_push_secrets"),
        patch("parbaked.cli.deploy_wizard._confirm_deploy", return_value=False),
        pytest.raises(typer.Exit) as exc_info,
    ):
        run_wizard("demo-app-12345", yes=False)

    assert exc_info.value.exit_code == 0
    out = capsys.readouterr().out
    assert "~$3-5/mo" in out
    assert "https://fly.io/docs/about/pricing/" in out
