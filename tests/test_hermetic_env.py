"""Focused tests for the shared ``hermetic_parbaked_env`` pytest fixture."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from parbaked.config import ParbakedConfig
from tests.conftest import clear_parbaked_env


def test_hermetic_parbaked_env_strips_ambient_vars_and_sets_utf8(
    hermetic_parbaked_env: None,
) -> None:
    """Fixture clears PARBAKED_* / RESEND_* and enables UTF-8 for subprocesses."""
    leaked = [key for key in os.environ if key.casefold().startswith(("parbaked_", "resend_"))]
    assert leaked == []
    assert os.environ.get("PYTHONUTF8") == "1"
    assert os.environ.get("PYTHONIOENCODING") == "utf-8"


def test_clear_parbaked_env_is_case_insensitive_and_preserves_unrelated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case-insensitive clearing removes mixed-case PARBAKED_* and RESEND_* vars only."""
    monkeypatch.setenv("PARBAKED_ENV", "production")
    monkeypatch.setenv("parbaked_admin_email", "leak@example.com")
    monkeypatch.setenv("Parbaked_Jwt_Secret", "x" * 32)
    monkeypatch.setenv("RESEND_API_KEY", "re_synthetic_123")
    monkeypatch.setenv("resend_from", "noreply@example.com")
    monkeypatch.setenv("UNRELATED_APP_SETTING", "keep-me")
    monkeypatch.setenv("PYTHONUTF8", "0")

    clear_parbaked_env(monkeypatch)

    for key in (
        "PARBAKED_ENV",
        "parbaked_admin_email",
        "Parbaked_Jwt_Secret",
        "RESEND_API_KEY",
        "resend_from",
    ):
        assert key not in os.environ
    assert os.environ["UNRELATED_APP_SETTING"] == "keep-me"
    assert os.environ["PYTHONUTF8"] == "1"
    assert os.environ["PYTHONIOENCODING"] == "utf-8"


def test_parbaked_config_defaults_to_development_under_adversarial_outer_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even when pytest starts with PARBAKED_ENV=production, default config stays development."""
    monkeypatch.chdir(tmp_path)
    cfg = ParbakedConfig()
    assert cfg.env == "development"
    assert cfg.resend_key == ""


def test_subprocess_inherits_utf8_even_under_c_locale() -> None:
    """Child Python processes run in UTF-8 mode regardless of outer LC_ALL=C."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            r"import sys; assert sys.flags.utf8_mode == 1; print('caf\u00e9 \u2014 \u2713')",
        ],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "café — ✓" in proc.stdout
