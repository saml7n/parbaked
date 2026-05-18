"""``parbaked.toml`` loader (#44).

Precedence to verify (highest wins):
1. explicit kwargs
2. PARBAKED_* env vars
3. .env file
4. parbaked.toml
5. field defaults
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from parbaked import ParbakedConfig


def _write_toml(tmp_path: Path, body: str) -> None:
    (tmp_path / "parbaked.toml").write_text(body)


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path: Path, monkeypatch):
    """Each test gets a clean cwd so the loader doesn't pick up a sibling project's
    parbaked.toml. Also clear PARBAKED_* env vars so the env layer is empty
    unless the test sets it explicitly."""
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)


# -------------------- defaults --------------------


def test_no_toml_file_uses_defaults(tmp_path: Path) -> None:
    config = ParbakedConfig()
    # Field defaults still apply
    assert config.app_name == "My App"
    assert config.env == "development"


# -------------------- parbaked.toml --------------------


def test_toml_file_overrides_defaults(tmp_path: Path) -> None:
    _write_toml(tmp_path, 'app_name = "MyToml"\nenv = "production"\n')
    config = ParbakedConfig()
    assert config.app_name == "MyToml"
    assert config.env == "production"


def test_toml_supports_nested_keys(tmp_path: Path) -> None:
    """Flat key/value only — no nested sections per the design.

    But scalars across every category should load: strings, ints, bools.
    """
    _write_toml(
        tmp_path,
        '\n'.join([
            'app_name = "Flat"',
            'jwt_expiry_days = 30',
            'trust_proxy_headers = false',
            'ratelimit_signup = "1/minute"',
        ]),
    )
    config = ParbakedConfig()
    assert config.app_name == "Flat"
    assert config.jwt_expiry_days == 30
    assert config.trust_proxy_headers is False
    assert config.ratelimit_signup == "1/minute"


# -------------------- env vars override TOML --------------------


def test_env_var_overrides_toml(tmp_path: Path, monkeypatch) -> None:
    _write_toml(tmp_path, 'app_name = "FromToml"\n')
    monkeypatch.setenv("PARBAKED_APP_NAME", "FromEnv")
    config = ParbakedConfig()
    assert config.app_name == "FromEnv"


def test_env_var_overrides_toml_for_secrets(tmp_path: Path, monkeypatch) -> None:
    """Secrets in env should win over secrets accidentally committed to TOML."""
    _write_toml(tmp_path, 'jwt_secret = "from-toml"\n')
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "from-env-secret-32-bytes-long-ok")
    config = ParbakedConfig()
    assert config.jwt_secret == "from-env-secret-32-bytes-long-ok"


# -------------------- explicit kwargs win over everything --------------------


def test_kwarg_overrides_env_var(tmp_path: Path, monkeypatch) -> None:
    _write_toml(tmp_path, 'app_name = "FromToml"\n')
    monkeypatch.setenv("PARBAKED_APP_NAME", "FromEnv")
    config = ParbakedConfig(app_name="FromKwarg")
    assert config.app_name == "FromKwarg"


def test_kwarg_overrides_toml(tmp_path: Path) -> None:
    _write_toml(tmp_path, 'app_name = "FromToml"\n')
    config = ParbakedConfig(app_name="FromKwarg")
    assert config.app_name == "FromKwarg"


# -------------------- malformed TOML --------------------


def test_malformed_toml_produces_clean_error(tmp_path: Path) -> None:
    """A typo in parbaked.toml shouldn't drop the user into a stack trace
    deep inside pydantic — pydantic-settings surfaces TOMLDecodeError with
    a useful message."""
    _write_toml(tmp_path, "app_name = unquoted-string-syntax-error\n")
    with pytest.raises(Exception) as exc_info:
        ParbakedConfig()
    # The exception should mention TOML somewhere in its repr so the operator
    # knows which file failed.
    blob = repr(exc_info.value) + repr(exc_info.value.__cause__)
    assert "toml" in blob.lower() or "TOML" in blob


# -------------------- backwards compat: v0.7 projects without parbaked.toml --------------------


def test_v07_project_with_only_env_vars_still_works(tmp_path: Path, monkeypatch) -> None:
    """No parbaked.toml on disk. Existing PARBAKED_* env vars must continue
    to drive everything, exactly as in v0.8 and earlier."""
    monkeypatch.setenv("PARBAKED_APP_NAME", "LegacyApp")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    config = ParbakedConfig()
    assert config.app_name == "LegacyApp"
    assert config.jwt_secret == "x" * 32


def test_v07_project_with_only_dotenv_still_works(tmp_path: Path) -> None:
    """A `.env` file (the v0.7 way) keeps working — TOML is additive."""
    (tmp_path / ".env").write_text("PARBAKED_APP_NAME=DotenvApp\n")
    config = ParbakedConfig()
    assert config.app_name == "DotenvApp"


def test_dotenv_overrides_toml(tmp_path: Path) -> None:
    """``.env`` is between env vars and parbaked.toml — it overrides TOML."""
    _write_toml(tmp_path, 'app_name = "FromToml"\n')
    (tmp_path / ".env").write_text("PARBAKED_APP_NAME=FromDotenv\n")
    config = ParbakedConfig()
    assert config.app_name == "FromDotenv"


# -------------------- #191: TOML typos refuse to boot --------------------


def test_unknown_toml_key_raises(tmp_path: Path) -> None:
    """An unknown top-level key in parbaked.toml fails fast at config
    construction. Silently ignoring typos like ``app_nmae`` means the user's
    setting never takes effect and they have no signal — flip the failure mode
    to loud."""
    _write_toml(tmp_path, 'app_nmae = "Bad"\n')
    with pytest.raises(Exception) as exc_info:
        ParbakedConfig()
    msg = str(exc_info.value)
    assert "app_nmae" in msg
    # Surface a hint to the closest valid field so the fix is obvious.
    assert "app_name" in msg


def test_unknown_toml_key_alongside_valid_keys_still_raises(tmp_path: Path) -> None:
    """An otherwise-fine TOML with one typo still refuses to boot — we don't
    want the legitimate settings to mask the unknown key."""
    _write_toml(
        tmp_path,
        'app_name = "Good"\nnot_a_real_setting = "ignored"\n',
    )
    with pytest.raises(Exception) as exc_info:
        ParbakedConfig()
    assert "not_a_real_setting" in str(exc_info.value)


def test_unknown_env_var_is_still_ignored(tmp_path: Path, monkeypatch) -> None:
    """Env vars share the parbaked namespace with fly/Docker/CI tooling, so
    forbid-extras must NOT apply to them — only to the TOML source. A stray
    ``PARBAKED_DEPLOY_BUILD_ID`` mustn't crash boot."""
    monkeypatch.setenv("PARBAKED_DEPLOY_BUILD_ID", "abc123")
    config = ParbakedConfig()
    assert config.app_name == "My App"  # untouched default


def test_nested_toml_blocks_still_load(tmp_path: Path) -> None:
    """Strict mode must not reject the legitimate nested blocks
    (``[email]``, ``[frontend]``) — these are top-level keys in the model
    and the data should pass straight through."""
    _write_toml(
        tmp_path,
        '\n'.join([
            'app_name = "Nested"',
            '[email.subjects]',
            'user_verify = "Welcome to {app_name}"',
            '[frontend]',
            'source_dir = "web"',
        ]),
    )
    config = ParbakedConfig()
    assert config.app_name == "Nested"
    assert config.email.subjects.user_verify == "Welcome to {app_name}"
    assert config.frontend is not None and config.frontend.source_dir == "web"
