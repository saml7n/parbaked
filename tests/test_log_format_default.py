"""``effective_log_format()`` picks the right default for the env (#89).

Production deploys almost always sit behind a log shipper expecting
structured input. Defaulting to ``json`` in production saves operators
the "why aren't my logs parsing?" round-trip.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from parbaked import ParbakedConfig


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)


def test_dev_defaults_to_text() -> None:
    cfg = ParbakedConfig()
    assert cfg.env == "development"
    assert cfg.effective_log_format() == "text"


_PROD_SECRET = "x" * 32
"""Prod-valid jwt_secret. The #538 gate refuses empty jwt_secret in
``env=production``; tests that only care about log-format resolution
pass a valid secret so the validator passes."""


def test_prod_defaults_to_json() -> None:
    cfg = ParbakedConfig(env="production", jwt_secret=_PROD_SECRET)
    assert cfg.effective_log_format() == "json"


def test_explicit_value_wins_in_prod() -> None:
    """Setting ``log_format=text`` in production must NOT be overridden."""
    cfg = ParbakedConfig(env="production", jwt_secret=_PROD_SECRET, log_format="text")
    assert cfg.effective_log_format() == "text"


def test_explicit_value_wins_in_dev() -> None:
    cfg = ParbakedConfig(log_format="json")
    assert cfg.effective_log_format() == "json"


def test_env_var_explicit_value_wins(monkeypatch) -> None:
    """``PARBAKED_LOG_FORMAT=text`` overrides the prod auto-default."""
    monkeypatch.setenv("PARBAKED_ENV", "production")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", _PROD_SECRET)
    monkeypatch.setenv("PARBAKED_LOG_FORMAT", "text")
    cfg = ParbakedConfig()
    assert cfg.effective_log_format() == "text"


def test_unset_log_format_stored_as_empty() -> None:
    """The model field itself stays empty when unset — the resolution
    happens via ``effective_log_format()``. Pins that we're using the
    sentinel-empty pattern, not a model_validator that would overwrite
    the field."""
    cfg = ParbakedConfig(env="production", jwt_secret=_PROD_SECRET)
    assert cfg.log_format == ""
