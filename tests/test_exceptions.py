"""Pin the public exception hierarchy contract (#221, item 4).

Consumers of parbaked-as-a-library catch ``ParbakedError`` to handle
any parbaked-business-logic failure uniformly. The narrower subclasses
(``ParbakedConfigError`` / ``ParbakedDeployError``) let consumers
disambiguate when they care. These tests pin:

1. The three classes are importable from the top-level ``parbaked``
   package (public API).
2. ``ParbakedConfigError`` and ``ParbakedDeployError`` both inherit
   from ``ParbakedError`` (the "catch any" contract).
3. They also subclass ``ValueError`` so historical
   ``except ValueError`` clauses still catch them — this is the
   back-compat bridge for #121/#193 callers.
4. The real raise sites (``ParbakedConfig`` on unknown TOML keys,
   ``ResendEmail`` with no key, the deploy-gen frontend-path guard)
   raise the typed exceptions, not bare ``ValueError``.
"""

from __future__ import annotations

import pytest

from parbaked import ParbakedConfigError, ParbakedDeployError, ParbakedError


def test_subclass_relationships() -> None:
    """All three classes form the documented hierarchy."""
    assert issubclass(ParbakedConfigError, ParbakedError)
    assert issubclass(ParbakedDeployError, ParbakedError)
    # Back-compat bridge — every ``except ValueError`` clause from
    # before #221 keeps catching these.
    assert issubclass(ParbakedConfigError, ValueError)
    assert issubclass(ParbakedDeployError, ValueError)
    assert issubclass(ParbakedError, Exception)


def test_catch_parbaked_error_catches_both_subclasses() -> None:
    """``except ParbakedError`` catches every parbaked-typed failure."""
    with pytest.raises(ParbakedError):
        raise ParbakedConfigError("config bad")
    with pytest.raises(ParbakedError):
        raise ParbakedDeployError("deploy bad")


def test_legacy_except_value_error_still_catches() -> None:
    """Historical ``except ValueError`` callers stay green (#221)."""
    with pytest.raises(ValueError):
        raise ParbakedConfigError("config bad")
    with pytest.raises(ValueError):
        raise ParbakedDeployError("deploy bad")


def test_config_unknown_keys_raises_typed_error(tmp_path, monkeypatch) -> None:
    """``ParbakedConfig`` with an unknown TOML key raises the typed
    config error (used to be a bare ``ValueError``)."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "demo"\napp_nmae = "typo"\n'
    )
    from parbaked.config import ParbakedConfig

    with pytest.raises(ParbakedConfigError) as exc_info:
        ParbakedConfig()
    # The user-facing message body is unchanged — only the type moved.
    assert "unknown key" in str(exc_info.value)


def test_resend_email_missing_key_raises_typed_error(monkeypatch) -> None:
    """``ResendEmail()`` without a configured key raises the typed
    config error (was a bare ``ValueError``)."""
    monkeypatch.delenv("PARBAKED_RESEND_KEY", raising=False)
    from parbaked.config import ParbakedConfig
    from parbaked.email.resend import ResendEmail

    config = ParbakedConfig()
    assert not config.resend_key
    with pytest.raises(ParbakedConfigError) as exc_info:
        ResendEmail(config)
    assert "PARBAKED_RESEND_KEY" in str(exc_info.value)


def test_deploy_gen_frontend_escapes_root_raises_typed_error(
    tmp_path, monkeypatch
) -> None:
    """The ``frontend.source_dir`` escape-from-project-root guard
    (#121) historically raised :class:`ParbakedDeployError` at deploy-
    generation time. Post-#603 the same shape is rejected one layer up
    at TOML-load: a ``../web`` value in ``parbaked.toml`` fails
    ``ParbakedConfig()`` itself. The deploy-time guard stays as belt-
    and-braces but never runs because the config never constructs.

    Pin the new failure surface: ``ParbakedConfig()`` raises a
    ``ValueError``-based error (Pydantic's ``ValidationError``) whose
    message names the ``..``/containment violation."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "demo"\n\n[frontend]\nsource_dir = "../web"\n'
    )
    from parbaked.config import ParbakedConfig

    with pytest.raises(ValueError) as exc_info:
        ParbakedConfig()
    # ``..`` segment surfaced in the validator's error
    assert "../web" in str(exc_info.value) or ".." in str(exc_info.value)
