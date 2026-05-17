"""parbaked owns ./parbaked.db separately from the user's DB (#47).

Tests pin the URL resolution stack:

  explicit kwarg
  > database_url (TOML / PARBAKED_DATABASE_URL)
  > legacy DATABASE_URL  (v0.7/v0.8 compat — to be dropped in v1.0)
  > default sqlite:///./parbaked.db
"""

from __future__ import annotations

import os
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI

from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch):
    """Clear PARBAKED_* and DATABASE_URL so each test starts from zero."""
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)


def _build(tmp_path: Path, **kwargs) -> Parbaked:
    return Parbaked(
        FastAPI(),
        secrets_file=tmp_path / ".parbaked.json",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
        **kwargs,
    )


# -------------------- default --------------------


def test_default_uses_local_parbaked_db(tmp_path: Path, monkeypatch) -> None:
    """No config, no env vars → ./parbaked.db (relative to cwd)."""
    monkeypatch.chdir(tmp_path)
    pb = _build(tmp_path)
    assert pb.database_url.endswith("parbaked.db")
    assert (tmp_path / "parbaked.db").exists()


# -------------------- explicit kwarg wins --------------------


def test_explicit_database_url_kwarg_wins(tmp_path: Path) -> None:
    custom = f"sqlite:///{tmp_path / 'custom.db'}"
    pb = _build(tmp_path, database_url=custom)
    assert pb.database_url == custom
    assert (tmp_path / "custom.db").exists()
    assert not (tmp_path / "parbaked.db").exists()


# -------------------- PARBAKED_DATABASE_URL env var --------------------


def test_database_url_env_var(tmp_path: Path, monkeypatch) -> None:
    target = f"sqlite:///{tmp_path / 'from-env.db'}"
    monkeypatch.setenv("PARBAKED_DATABASE_URL", target)
    pb = _build(tmp_path)
    assert pb.database_url == target


def test_database_url_via_toml(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    target = f"sqlite:///{tmp_path / 'from-toml.db'}"
    (tmp_path / "parbaked.toml").write_text(
        f'database_url = "{target}"\n'
    )
    pb = _build(tmp_path)
    assert pb.database_url == target


# -------------------- DATABASE_URL is no longer parbaked's business -------


def test_legacy_database_url_env_var_is_ignored(
    tmp_path: Path, monkeypatch
) -> None:
    """parbaked v1.0 doesn't read the unprefixed ``DATABASE_URL``. The user's
    app may use it for their own data; parbaked has nothing to say about it.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@host/users_app")
    pb = _build(tmp_path)
    # parbaked falls through to its own default — not the user's URL
    assert "users_app" not in pb.database_url
    assert pb.database_url == "sqlite:///./parbaked.db"


# -------------------- isolation from the user's app DB --------------------


def test_parbaked_users_table_lives_in_parbaked_db_not_caller_db(
    tmp_path: Path, monkeypatch
) -> None:
    """The point of #47: a user with their own ``app.db`` doesn't get
    parbaked tables mixed into it. parbaked uses ``./parbaked.db`` by
    default; the user's own ``DATABASE_URL`` doesn't drag parbaked tables
    into their schema.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(
        "PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'parbaked.db'}"
    )
    _build(tmp_path)
    # parbaked file got created; user's hypothetical app DB did not
    assert (tmp_path / "parbaked.db").exists()
    assert not (tmp_path / "app.db").exists()


# -------------------- precedence sanity --------------------


def test_kwarg_beats_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'env.db'}")
    pb = _build(tmp_path, database_url=f"sqlite:///{tmp_path / 'kwarg.db'}")
    assert pb.database_url.endswith("kwarg.db")


def test_env_beats_toml(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        f'database_url = "sqlite:///{tmp_path / "toml.db"}"\n'
    )
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'env.db'}")
    pb = _build(tmp_path)
    assert pb.database_url.endswith("env.db")


def test_toml_beats_legacy_database_url(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        f'database_url = "sqlite:///{tmp_path / "toml.db"}"\n'
    )
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'legacy.db'}")
    pb = _build(tmp_path)
    assert pb.database_url.endswith("toml.db")
