"""Tests for #751: ``ParbakedConfig.app_url`` validates as a URL.

Pre-fix, ``PARBAKED_APP_URL='not a url'`` (or any junk string —
``'whitespace only'``, ``''``, missing scheme) flowed through to
``config.app_url`` verbatim. Two downstream symptoms made this LOW
but worth fixing pre-stable:

1. ``parbaked status --json`` echoed ``"app_url": "not a url"`` — a
   parseable JSON envelope carrying an unparseable URL, which the MCP
   side then handed to consumer code that ``urlparse``'d it and
   silently produced wrong results.
2. Magic-link emails (signup verify, password reset, admin approval)
   render ``{app_url}/auth/...`` into the email body's ``href``.
   Junk substituted into the ``href`` produced links that looked
   right but didn't resolve — silently corrupted sign-in / approval
   flows that looked like a parbaked bug.

Post-fix, ``app_url`` is gated by a ``pydantic.AnyHttpUrl`` validator
that rejects empty / junk / missing-scheme values at config-load
time. Bad values surface via the #734 envelope (``{"ok": false,
"error": "..."}`` on ``--json``, friendly red ``✗ ...`` line on
non-json). Valid HTTP / HTTPS URLs — including ``http://localhost``
which strict ``HttpUrl`` would reject — pass through unchanged.

Sanity tests cover the dev + prod happy paths so the validator can't
regress into rejecting URLs the rest of the codebase depends on.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from parbaked.config import ParbakedConfig


# ---------- isolation fixture ----------


@pytest.fixture(autouse=True)
def _isolate_env_and_cwd(tmp_path, monkeypatch):
    """Run every test in an empty tmp_path with a clean env namespace.

    Without this, a stray ``PARBAKED_APP_URL`` in the developer's
    shell (or a sibling ``parbaked.toml`` in cwd) leaks into the
    config-load path and the test asserts against the wrong value.
    Mirrors the env-snapshot pattern in ``test_cli_dev.py``.
    """
    monkeypatch.chdir(tmp_path)
    # Strip any PARBAKED_* from the env so the test's monkeypatch.setenv
    # is the sole source. Keep non-parbaked env vars (PATH, HOME, etc.)
    # so pydantic-settings' own machinery still works.
    import os as _os
    for key in list(_os.environ.keys()):
        if key.startswith("PARBAKED_"):
            monkeypatch.delenv(key, raising=False)
    yield


# ---------- rejection tests (the #751 fix) ----------


def test_app_url_rejects_not_a_url(monkeypatch) -> None:
    """``PARBAKED_APP_URL='not a url'`` is rejected at config load.

    The triggering case from the #751 brief: a free-form string
    with spaces but no scheme. ``urlparse('not a url')`` returns
    ``scheme=''`` + ``path='not a url'`` — no error, just wrong —
    which is exactly what made the silent-corruption case so
    pernicious before the validator landed."""
    monkeypatch.setenv("PARBAKED_APP_URL", "not a url")
    with pytest.raises(ValidationError) as excinfo:
        ParbakedConfig()
    # The error names the field and surfaces the bad value so the
    # operator can correlate the rejection back to their env var /
    # toml line.
    msg = str(excinfo.value)
    assert "app_url" in msg
    # Pydantic's url validator phrases this as "not a valid URL"
    # via our own wrapper — match the wrapper's text.
    assert "not a valid URL" in msg or "Input should be a valid URL" in msg


def test_app_url_rejects_empty_explicit(monkeypatch) -> None:
    """``PARBAKED_APP_URL=''`` (explicit empty) is rejected.

    The default is ``http://localhost:8000``; explicit empty means
    the operator typed ``PARBAKED_APP_URL=`` or ``app_url = ""`` and
    that's a typo, not a "use the default" signal. Empty would
    render as ``{base}/auth/...`` → ``"/auth/..."`` in magic-link
    emails — a relative URL inside an email body, which most clients
    don't resolve at all."""
    monkeypatch.setenv("PARBAKED_APP_URL", "")
    with pytest.raises(ValidationError) as excinfo:
        ParbakedConfig()
    msg = str(excinfo.value)
    assert "app_url" in msg
    assert "empty" in msg.lower()


# ---------- sanity tests (happy paths must still work) ----------


def test_app_url_accepts_valid_https(monkeypatch) -> None:
    """The canonical prod value — ``https://example.com`` — still
    accepted. The validator must not over-reject HTTPS URLs."""
    monkeypatch.setenv("PARBAKED_APP_URL", "https://example.com")
    cfg = ParbakedConfig()
    # Round-trip: the operator's literal value lands in the field.
    # ``str(cfg.app_url)`` (or the field itself) must equal what
    # we set — no trailing slash injection, no scheme normalisation.
    assert cfg.app_url == "https://example.com"


def test_app_url_accepts_valid_http_localhost(monkeypatch) -> None:
    """``http://localhost:8000`` — the dev default and the most
    common value across the parbaked test suite — must pass.

    Strict ``HttpUrl`` rejects ``localhost`` for lacking a TLD;
    ``AnyHttpUrl`` (the primitive the validator uses) accepts it.
    This sanity test pins that choice — switching to ``HttpUrl``
    would break every ``parbaked dev`` invocation on the planet."""
    monkeypatch.setenv("PARBAKED_APP_URL", "http://localhost:8000")
    cfg = ParbakedConfig()
    assert cfg.app_url == "http://localhost:8000"


def test_app_url_default_is_localhost() -> None:
    """Sanity: with no env / toml override, the default value
    (``http://localhost:8000``) is itself a valid URL and the
    validator lets it through. The default lives on the Field
    definition — if it ever stops passing its own validator,
    every fresh parbaked install fails at boot."""
    cfg = ParbakedConfig()
    assert cfg.app_url == "http://localhost:8000"


def test_app_url_round_trips_through_config(monkeypatch) -> None:
    """Round-trip: ``http://example.com:8080/some/path`` survives
    config load. Confirms the validator returns the operator's
    literal value (not pydantic's normalised form), so downstream
    ``app_url.rstrip("/")`` / ``app_url.startswith("http://")``
    checks across the codebase keep working as documented."""
    monkeypatch.setenv("PARBAKED_APP_URL", "http://example.com:8080/some/path")
    cfg = ParbakedConfig()
    assert cfg.app_url == "http://example.com:8080/some/path"
