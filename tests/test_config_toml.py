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
from pydantic import ValidationError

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
    # ``env = "production"`` requires a valid jwt_secret under #538 — provide
    # one so this test stays focused on the TOML-precedence behaviour.
    _write_toml(
        tmp_path,
        '\n'.join([
            'app_name = "MyToml"',
            'env = "production"',
            'jwt_secret = "' + ("x" * 32) + '"',
        ]),
    )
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


def test_malformed_toml_raises_parbaked_config_error(tmp_path: Path) -> None:
    """Regression for #335: a broken ``parbaked.toml`` previously dumped a raw
    ``tomllib`` stack trace (four frames deep into the stdlib parser),
    making it look like a parbaked bug rather than a config typo. The
    loader now catches ``tomllib.TOMLDecodeError`` and surfaces the same
    shape as the existing hooks.py / models.py autoload errors: name the
    file, include the underlying error type, AND explain why the loud-
    fail is what the operator wants.
    """
    import tomllib

    from parbaked.exceptions import ParbakedConfigError

    _write_toml(tmp_path, "not valid toml [[[[\n")
    with pytest.raises(ParbakedConfigError) as exc_info:
        ParbakedConfig()
    msg = str(exc_info.value)
    # Names the file so the operator knows which config failed.
    assert "parbaked.toml" in msg
    # Carries the underlying tomllib message so the operator can find the
    # typo's line / column without re-running with verbose mode.
    assert "TOMLDecodeError" in msg
    # Same "why loud fail" pedagogy as the hooks.py / models.py errors —
    # tells the operator WHY parbaked refused to boot with default config.
    assert "Fix the TOML syntax" in msg
    # ``ParbakedConfigError`` subclasses ``ValueError`` so existing
    # ``except ValueError`` clauses in the CLI + MCP server (which
    # caught malformed TOML before this fix because TOMLDecodeError is
    # itself a ValueError subclass) keep working.
    assert isinstance(exc_info.value, ValueError)
    # The underlying ``tomllib.TOMLDecodeError`` is preserved as
    # ``__cause__`` so callers that want the original frame still have it.
    assert isinstance(exc_info.value.__cause__, tomllib.TOMLDecodeError)


# NOTE: an end-to-end CLI test for #335 was intentionally dropped — the
# direct-construction test ``test_malformed_toml_raises_parbaked_config_error``
# above already pins the loader's behaviour (named file + ``TOMLDecodeError``
# message + ``Fix the TOML syntax`` pedagogy + ``__cause__`` chain), and every
# in-process CLI / MCP caller goes through that same loader. A CLI-level
# test added a layer of brittleness (different subcommands pre-flight for
# different external binaries — ``deploy`` needs ``flyctl`` on PATH, which
# isn't installed on CI runners) without testing anything the loader test
# doesn't already cover.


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


# -------------------- #578: production jwt_secret entropy floor --------------------


def test_prod_refuses_short_jwt_secret(tmp_path: Path) -> None:
    """#578: ``PARBAKED_ENV=production`` + explicit ``jwt_secret`` < 32 chars
    raises ``ParbakedConfigError``. Auto-generated dev secrets use 43 chars
    of base64url so they clear the floor; the trip-wire only catches
    operators copy-pasting placeholders like ``"secret"`` or ``" "`` into
    prod TOML / fly secrets.
    """
    from parbaked.exceptions import ParbakedConfigError

    with pytest.raises(ParbakedConfigError) as exc:
        ParbakedConfig(env="production", jwt_secret="x")
    msg = str(exc.value)
    assert "jwt_secret" in msg
    assert "32" in msg
    assert "production" in msg.lower()


def test_prod_refuses_single_space_jwt_secret(tmp_path: Path) -> None:
    """The motivating case from #578: a single-space jwt_secret in prod.
    Originally tripped the length floor; under #538 trips the empty/
    whitespace-only gate first (``" ".strip() == ""``) — either path
    is a refusal, which is the contract.
    """
    from parbaked.exceptions import ParbakedConfigError

    with pytest.raises(ParbakedConfigError):
        ParbakedConfig(env="production", jwt_secret=" ")


def test_prod_accepts_32_char_jwt_secret(tmp_path: Path) -> None:
    """Boundary: exactly 32 chars passes — matches ``secrets.token_urlsafe(32)``
    output length.
    """
    config = ParbakedConfig(env="production", jwt_secret="x" * 32)
    assert config.jwt_secret == "x" * 32


def test_dev_allows_short_jwt_secret(tmp_path: Path) -> None:
    """Gate is production-only. Dev mode (the default) must still accept
    short or empty secrets — historical auto-gen path + existing test
    fixtures depend on it.
    """
    config = ParbakedConfig(env="development", jwt_secret="short")
    assert config.jwt_secret == "short"


def test_prod_refuses_empty_jwt_secret(tmp_path: Path) -> None:
    """#538: empty ``jwt_secret`` in prod silently fell back to the
    per-process ephemeral secret in :func:`parbaked.auth.jwt._resolve_secret`,
    breaking multi-process deploys (each worker gets a different key)
    AND invalidating sessions on every restart. The validator now
    rejects empty BEFORE the ephemeral-fallback path runs. The previous
    ``_enforce_production_safety`` defense in ``Parbaked`` is now
    subsumed for the jwt_secret case — empty fails earlier at
    ``ParbakedConfig`` construction.
    """
    from parbaked.exceptions import ParbakedConfigError

    with pytest.raises(ParbakedConfigError) as exc:
        ParbakedConfig(env="production", jwt_secret="")
    msg = str(exc.value)
    assert "jwt_secret" in msg
    assert "production" in msg.lower()
    assert "empty" in msg.lower()


# -------------------- #902 / #948: production approval_token_secret entropy floor --------------------
#
# v1.4.1a4 (#909) introduced a hard-raise on <48-char
# ``approval_token_secret`` in production mode. The shim in v1.4.1a5+
# (#948) demotes that to a WARN-only deprecation banner — the raise
# returns in v1.5.0. These tests pin both the back-compat boot path and
# the deprecation log shape so the v1.5.0 cleanup PR has a single
# unambiguous flip-point.


def test_prod_warns_on_short_approval_token_secret(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#948: a short explicit ``approval_token_secret`` in production
    mode now WARNs (instead of raising) so existing deployments with
    previously-accepted secrets boot cleanly. fairshare2's 43-char
    secret is the canonical incident shape.
    """
    import logging

    with caplog.at_level(logging.WARNING, logger="parbaked.config"):
        config = ParbakedConfig(
            env="production",
            jwt_secret="x" * 32,
            approval_token_secret="a" * 43,  # fairshare2 prod incident shape
        )

    # Boot succeeded — no exception raised, config object is usable.
    assert config.approval_token_secret == "a" * 43

    warns = [
        rec
        for rec in caplog.records
        if rec.name == "parbaked.config" and rec.levelname == "WARNING"
    ]
    assert warns, "expected a deprecation warning for the short secret"
    msg = warns[-1].getMessage()
    assert "approval_token_secret" in msg
    assert "43" in msg
    # The deprecation banner must name v1.5.0 explicitly so operators
    # can plan the rotation against a known deadline.
    assert "v1.5.0" in msg


def test_prod_accepts_empty_approval_token_secret(tmp_path: Path) -> None:
    """Empty ``approval_token_secret`` is the documented fallback path
    — :meth:`effective_approval_secret` returns ``jwt_secret`` when
    the dedicated field is unset. Regression-pin: the back-compat shim
    must not change this contract.
    """
    config = ParbakedConfig(
        env="production",
        jwt_secret="x" * 32,
        approval_token_secret="",
    )
    assert config.approval_token_secret == ""
    assert config.effective_approval_secret() == "x" * 32


def test_prod_accepts_48_char_approval_token_secret(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Boundary: exactly 48 chars passes silently — no deprecation
    warning. Matches the documented ``openssl rand -hex 24`` output
    (24 bytes hex = 48 chars).
    """
    import logging

    with caplog.at_level(logging.WARNING, logger="parbaked.config"):
        config = ParbakedConfig(
            env="production",
            jwt_secret="x" * 32,
            approval_token_secret="y" * 48,
        )
    assert config.approval_token_secret == "y" * 48
    # No deprecation warning at or above the floor.
    assert not [
        rec
        for rec in caplog.records
        if rec.name == "parbaked.config"
        and rec.levelname == "WARNING"
        and "approval_token_secret" in rec.getMessage()
    ]


def test_prod_warns_on_47_char_approval_token_secret(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Boundary: 47 chars is below the floor — WARN, do not raise."""
    import logging

    with caplog.at_level(logging.WARNING, logger="parbaked.config"):
        config = ParbakedConfig(
            env="production",
            jwt_secret="x" * 32,
            approval_token_secret="y" * 47,
        )
    assert config.approval_token_secret == "y" * 47
    warns = [
        rec
        for rec in caplog.records
        if rec.name == "parbaked.config"
        and rec.levelname == "WARNING"
        and "approval_token_secret" in rec.getMessage()
    ]
    assert warns and "47" in warns[-1].getMessage()


def test_prod_warns_on_whitespace_padded_approval_token_secret(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Whitespace padding does not count — ``" " * 50`` has 0 chars of
    non-whitespace and still WARNs (does not raise).
    """
    import logging

    with caplog.at_level(logging.WARNING, logger="parbaked.config"):
        ParbakedConfig(
            env="production",
            jwt_secret="x" * 32,
            approval_token_secret=" " * 50,
        )
    warns = [
        rec
        for rec in caplog.records
        if rec.name == "parbaked.config"
        and rec.levelname == "WARNING"
        and "approval_token_secret" in rec.getMessage()
    ]
    assert warns, "expected a deprecation warning for the whitespace-only secret"
    # Length reported is the stripped length (0), not the raw 50.
    assert " 0 " in warns[-1].getMessage() or "0 non-whitespace" in warns[-1].getMessage()


def test_dev_allows_short_approval_token_secret(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Gate is production-only — matches the ``jwt_secret`` pattern.
    Dev fixtures historically pass short values to keep tests
    readable; neither the raise nor the WARN should fire in dev.
    """
    import logging

    with caplog.at_level(logging.WARNING, logger="parbaked.config"):
        config = ParbakedConfig(
            env="development",
            approval_token_secret="short",
        )
    assert config.approval_token_secret == "short"
    assert not [
        rec
        for rec in caplog.records
        if rec.name == "parbaked.config"
        and rec.levelname == "WARNING"
        and "approval_token_secret" in rec.getMessage()
    ]


# -------------------- #582: jwt_expiry_days bounds --------------------


def test_jwt_expiry_zero_rejected(tmp_path: Path) -> None:
    """#582: ``jwt_expiry_days=0`` issues already-expired tokens; refused
    at config load.
    """
    with pytest.raises(Exception) as exc:
        ParbakedConfig(jwt_expiry_days=0)
    # Pydantic v2 ValidationError mentions the field name.
    assert "jwt_expiry_days" in str(exc.value)


def test_jwt_expiry_negative_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        ParbakedConfig(jwt_expiry_days=-1)


def test_jwt_expiry_one_accepted(tmp_path: Path) -> None:
    """Lower bound is inclusive — 1 day is the shortest sensible session."""
    config = ParbakedConfig(jwt_expiry_days=1)
    assert config.jwt_expiry_days == 1


def test_jwt_expiry_3650_accepted(tmp_path: Path) -> None:
    """Upper bound is inclusive — ~10 years is the documented ceiling."""
    config = ParbakedConfig(jwt_expiry_days=3650)
    assert config.jwt_expiry_days == 3650


def test_jwt_expiry_above_ceiling_rejected(tmp_path: Path) -> None:
    """4000 days > 3650 → refused. Catches the "huge value" arm of #582."""
    with pytest.raises(Exception) as exc:
        ParbakedConfig(jwt_expiry_days=4000)
    assert "jwt_expiry_days" in str(exc.value)


# -------------------- #583: app_name shape --------------------


def test_app_name_empty_rejected(tmp_path: Path) -> None:
    """#583: empty ``app_name`` produces ``" <addr@example.com>"`` which
    some providers' anti-spam pipelines silently drop.
    """
    with pytest.raises(Exception) as exc:
        ParbakedConfig(app_name="")
    assert "app_name" in str(exc.value)


def test_app_name_whitespace_only_rejected(tmp_path: Path) -> None:
    with pytest.raises(Exception) as exc:
        ParbakedConfig(app_name="   ")
    assert "app_name" in str(exc.value)


def test_app_name_with_newline_rejected(tmp_path: Path) -> None:
    """CRLF in a header field is a textbook header-injection vector."""
    with pytest.raises(Exception) as exc:
        ParbakedConfig(app_name="x\nspoof")
    assert "app_name" in str(exc.value)


def test_app_name_with_cr_rejected(tmp_path: Path) -> None:
    with pytest.raises(Exception) as exc:
        ParbakedConfig(app_name="x\rspoof")
    assert "app_name" in str(exc.value)


def test_app_name_with_angle_bracket_rejected(tmp_path: Path) -> None:
    """``<`` / ``>`` delimit the address inside the From: header. Embedding
    one in the display name produces a malformed header AND was the
    historical admin-dashboard XSS vector (#583 + the test_xss_regression
    suite's old defence-in-depth case).
    """
    with pytest.raises(ValidationError) as exc:
        ParbakedConfig(app_name="hello<world")
    assert "app_name" in str(exc.value)
    with pytest.raises(ValidationError):
        ParbakedConfig(app_name="hello>world")


def test_app_name_too_long_rejected(tmp_path: Path) -> None:
    """80-char cap via ``Field(max_length=80)`` — longer values risk
    wrapping into a multi-line header on some transports.
    """
    with pytest.raises(Exception) as exc:
        ParbakedConfig(app_name="x" * 81)
    assert "app_name" in str(exc.value)


def test_app_name_valid_single_char_accepted(tmp_path: Path) -> None:
    """One non-whitespace char is the minimum; mirrors test fixtures
    across the suite (e.g. ``app_name="x"`` in test_frontend.py).
    """
    config = ParbakedConfig(app_name="x")
    assert config.app_name == "x"


def test_app_name_with_ampersand_still_accepted(tmp_path: Path) -> None:
    """``&`` is legitimate punctuation ("Foo & Bar Inc.") — HTML-escaped
    at render time. Reject only the characters that break the email
    header, not every special character.
    """
    config = ParbakedConfig(app_name="Foo & Bar")
    assert config.app_name == "Foo & Bar"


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


# -------------------- #600: prod jwt_secret strip-aware floor --------------------


def test_prod_refuses_whitespace_only_32_char_jwt_secret(tmp_path: Path) -> None:
    """#600: ``" " * 32`` passed the pure-length check from #578 (``len`` is
    32) but has zero entropy. The strip-aware floor catches it.
    """
    from parbaked.exceptions import ParbakedConfigError

    with pytest.raises(ParbakedConfigError) as exc:
        ParbakedConfig(env="production", jwt_secret=" " * 32)
    msg = str(exc.value)
    assert "jwt_secret" in msg
    assert "production" in msg.lower()


def test_prod_refuses_tab_only_32_char_jwt_secret(tmp_path: Path) -> None:
    """Same vector with ``\\t`` instead of space — ``.strip()`` removes
    both, so both must trip the floor.
    """
    from parbaked.exceptions import ParbakedConfigError

    with pytest.raises(ParbakedConfigError):
        ParbakedConfig(env="production", jwt_secret="\t" * 32)


def test_prod_refuses_mixed_whitespace_32_char_jwt_secret(tmp_path: Path) -> None:
    """Mixed whitespace strips to empty just the same."""
    from parbaked.exceptions import ParbakedConfigError

    with pytest.raises(ParbakedConfigError):
        ParbakedConfig(env="production", jwt_secret="  \t " * 8)


def test_prod_accepts_padded_secret_that_strips_to_32_plus(tmp_path: Path) -> None:
    """Surrounding whitespace on an otherwise-strong secret should NOT
    trip the gate — operator copy-paste from a password manager
    frequently grabs a trailing space. ``"x"*32 + " "`` has 32 real
    chars after strip and must pass.
    """
    secret = ("x" * 32) + "  "
    config = ParbakedConfig(env="production", jwt_secret=secret)
    assert config.jwt_secret == secret


# -------------------- #538: prod jwt_secret empty/whitespace gate --------------------


def test_dev_allows_empty_jwt_secret(tmp_path: Path) -> None:
    """#538 regression pin: dev mode must still accept empty jwt_secret.
    The ephemeral-fallback path in :func:`parbaked.auth.jwt._resolve_secret`
    is intentional for dev ergonomics; the #538 gate is production-only.
    """
    config = ParbakedConfig(env="development", jwt_secret="")
    assert config.jwt_secret == ""


def test_dev_allows_whitespace_jwt_secret(tmp_path: Path) -> None:
    """Dev-mode latitude extends to whitespace too — only prod gates
    empty/whitespace-only values."""
    config = ParbakedConfig(env="development", jwt_secret="   ")
    assert config.jwt_secret == "   "


# -------------------- #604: app_name Unicode format / control rejection --------------------


def test_app_name_with_rtl_override_rejected(tmp_path: Path) -> None:
    """U+202E ``RIGHT-TO-LEFT OVERRIDE`` is the classic display-spoofing
    char — flips visual rendering so ``"safe\\u202etxt.exe"`` displays
    as ``"safeexe.txt"``. Category ``Cf`` (format).
    """
    with pytest.raises(ValidationError) as exc:
        ParbakedConfig(app_name="hello‮world")
    assert "app_name" in str(exc.value)


def test_app_name_with_ltr_override_rejected(tmp_path: Path) -> None:
    """U+202D ``LEFT-TO-RIGHT OVERRIDE`` — mirror of U+202E. Also ``Cf``."""
    with pytest.raises(ValidationError):
        ParbakedConfig(app_name="hello‭world")


def test_app_name_with_zero_width_space_rejected(tmp_path: Path) -> None:
    """U+200B ``ZERO WIDTH SPACE`` — invisible char that defeats
    string-equal checks downstream. Category ``Cf``.
    """
    with pytest.raises(ValidationError) as exc:
        ParbakedConfig(app_name="hello​world")
    assert "app_name" in str(exc.value)


def test_app_name_with_zero_width_joiner_rejected(tmp_path: Path) -> None:
    """U+200D ``ZERO WIDTH JOINER`` — same family. ``Cf``."""
    with pytest.raises(ValidationError):
        ParbakedConfig(app_name="hello‍world")


def test_app_name_with_zero_width_non_joiner_rejected(tmp_path: Path) -> None:
    """U+200C ``ZERO WIDTH NON-JOINER`` — ``Cf``."""
    with pytest.raises(ValidationError):
        ParbakedConfig(app_name="hello‌world")


def test_app_name_with_bom_rejected(tmp_path: Path) -> None:
    """U+FEFF ``ZERO WIDTH NO-BREAK SPACE`` (BOM). Category ``Cf``."""
    with pytest.raises(ValidationError):
        ParbakedConfig(app_name="hello﻿world")


def test_app_name_with_null_byte_rejected(tmp_path: Path) -> None:
    """U+0000 ``NULL`` — category ``Cc`` (control). Not previously
    covered by the CRLF check.
    """
    with pytest.raises(ValidationError):
        ParbakedConfig(app_name="hello\x00world")


def test_app_name_with_bell_rejected(tmp_path: Path) -> None:
    """U+0007 ``BELL`` — category ``Cc``. CRLF check missed every
    sub-``\\x20`` control char except ``\\r``/``\\n``; #604 closes that.
    """
    with pytest.raises(ValidationError):
        ParbakedConfig(app_name="hello\x07world")


def test_app_name_accents_still_accepted(tmp_path: Path) -> None:
    """Category ``Cf``/``Cc`` is precisely the wrong set to reject for
    accent-bearing names — ``é`` is ``Ll`` (lowercase letter), the
    combining accent is ``Mn`` (non-spacing mark). Neither bucket
    intersects the rejection set.
    """
    config = ParbakedConfig(app_name="Café Münster")
    assert config.app_name == "Café Münster"


def test_app_name_emoji_still_accepted(tmp_path: Path) -> None:
    """Emoji live in ``So`` (other symbol). #604's category set
    deliberately excludes symbols so consumer apps can pick playful
    names.
    """
    config = ParbakedConfig(app_name="My App \U0001f680")
    assert config.app_name == "My App \U0001f680"


def test_app_name_punctuation_still_accepted(tmp_path: Path) -> None:
    """Curly quotes / em dashes etc. live in ``Pi``/``Pf``/``Pd``,
    not ``Cf``/``Cc``.
    """
    config = ParbakedConfig(app_name="Bob’s Diner — NYC")
    assert config.app_name == "Bob’s Diner — NYC"


# -------------------- #605: email-field cross-reference docstrings --------------------


def test_signup_response_email_sent_docstring_points_to_email_delivered() -> None:
    """#605: ``SignupResponse.email_sent`` description must explicitly
    name the honest counterpart so a developer reading either field's
    OpenAPI metadata sees the asymmetry one click away.
    """
    from parbaked.auth.router import SignupResponse

    field = SignupResponse.model_fields["email_sent"]
    desc = field.description or ""
    assert "email_delivered" in desc
    assert "anti-enum" in desc.lower() or "anti-enumeration" in desc.lower()


def test_change_email_response_email_delivered_docstring_points_to_email_sent() -> None:
    """#605: ``ChangeEmailResponse.email_delivered`` description must
    explicitly name the deliberately-opaque counterpart on the
    unauthenticated signup path.
    """
    from parbaked.auth.router import ChangeEmailResponse

    field = ChangeEmailResponse.model_fields["email_delivered"]
    desc = field.description or ""
    assert "email_sent" in desc
    # Either word is acceptable — both convey the design intent.
    assert "authenticated" in desc.lower() or "anti-enum" in desc.lower()


# -------------------- #622: ratelimit_* format validator --------------------

_RATELIMIT_FIELDS = (
    "ratelimit_signup",
    "ratelimit_login",
    "ratelimit_password_reset",
    "ratelimit_reset_token",
    "ratelimit_admin_login",
    "ratelimit_admin_reset",
    "ratelimit_global",
)


@pytest.mark.parametrize("field", _RATELIMIT_FIELDS)
@pytest.mark.parametrize(
    "bad_value",
    [
        "5/min",          # missing "ute" — the canonical near-miss
        "5 / minute",     # interior spaces
        "abc/minute",     # non-numeric count
        "5/fortnight",    # period not in slowapi's whitelist
        "5/",             # empty period
        "/minute",        # empty count
        "5",              # no slash at all
        "",               # empty string
    ],
)
def test_ratelimit_field_rejects_malformed_value(
    tmp_path: Path, field: str, bad_value: str
) -> None:
    """#622: slowapi parses rate-limit strings at call time, so a typo
    like ``"5/min"`` silently disables brute-force protection on the
    route. Boot-time validation catches every near-miss across every
    rate-limit knob in :class:`ParbakedConfig`.
    """
    with pytest.raises(ValidationError) as exc:
        ParbakedConfig(**{field: bad_value})
    msg = str(exc.value)
    assert field in msg
    assert "<count>/<period>" in msg


@pytest.mark.parametrize("field", _RATELIMIT_FIELDS)
@pytest.mark.parametrize(
    "good_value,expected",
    [
        ("5/minute", "5/minute"),
        ("100/hour", "100/hour"),
        ("1/second", "1/second"),
        ("365/days", "365/days"),
        ("5/MINUTE", "5/minute"),       # case-insensitive period
        ("5/minute ", "5/minute"),      # trailing space stripped
        (" 5/minute", "5/minute"),      # leading space stripped
        ("5/Minute\t", "5/minute"),     # mixed-case + tab edge
    ],
)
def test_ratelimit_field_accepts_well_formed_value(
    tmp_path: Path, field: str, good_value: str, expected: str
) -> None:
    """The validator normalises edge whitespace + case to the canonical
    slowapi form. Anything matching the strict
    ``<count>/(second|seconds|minute|minutes|hour|hours|day|days)``
    regex after that normalisation is accepted.
    """
    config = ParbakedConfig(**{field: good_value})
    assert getattr(config, field) == expected


def test_ratelimit_defaults_pass_the_validator(tmp_path: Path) -> None:
    """Every field's own default must itself satisfy the regex —
    otherwise CI breaks on a no-config-file boot.
    """
    config = ParbakedConfig()
    for field in _RATELIMIT_FIELDS:
        value = getattr(config, field)
        # No exception means the validator ran on the default and
        # accepted it. Cross-check the shape explicitly so a future
        # default-value drift trips this test instead of silently
        # passing.
        assert "/" in value, f"{field} default {value!r} missing '/'"
        count, _, period = value.partition("/")
        assert count.isdigit(), f"{field} default count not numeric: {value!r}"
        assert period in {
            "second", "seconds", "minute", "minutes",
            "hour", "hours", "day", "days",
        }, f"{field} default period invalid: {value!r}"


def test_ratelimit_via_env_var_also_validated(
    tmp_path: Path, monkeypatch
) -> None:
    """Operators most often hit this via ``PARBAKED_RATELIMIT_LOGIN``
    in fly.toml / Docker env — confirm the validator fires there too,
    not just on the kwarg path.
    """
    monkeypatch.setenv("PARBAKED_RATELIMIT_LOGIN", "5/min")
    with pytest.raises(ValidationError) as exc:
        ParbakedConfig()
    assert "ratelimit_login" in str(exc.value)


def test_ratelimit_via_toml_also_validated(tmp_path: Path) -> None:
    """And the TOML loader path — the worst case in the issue brief is
    a typo pasted into ``parbaked.toml`` that boots cleanly with brute-
    force protection silently off.
    """
    _write_toml(tmp_path, 'ratelimit_signup = "5/min"\n')
    with pytest.raises(ValidationError) as exc:
        ParbakedConfig()
    assert "ratelimit_signup" in str(exc.value)
