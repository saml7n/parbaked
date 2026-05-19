"""Direct unit tests for :mod:`parbaked.operations.email_status` (#338).

The CLI ``parbaked email status`` command and the MCP
``tool_email_setup_status`` tool both wrap :func:`get_email_status` /
:func:`email_status_dict`. Pre-#338 the MCP server had the logic
inline and the CLI had no equivalent at all.

These tests exercise the operation directly with synthetic
``ParbakedConfig`` instances — no typer, no MCP, no FastAPI — so the
contract holds independent of the surface that calls it.
"""

from __future__ import annotations

import os

import pytest

from parbaked.config import ParbakedConfig
from parbaked.operations.email_status import (
    SANDBOX_SENDER,
    email_status_dict,
    get_email_status,
)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch) -> None:
    """Strip ``PARBAKED_*`` env vars so each test fully controls the
    config it builds — otherwise the developer's local ``.env`` leaks
    into the unit tests.
    """
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)


def _config(**overrides) -> ParbakedConfig:
    """Build a minimum-viable :class:`ParbakedConfig` for these tests.

    JWT/approval secrets must be at least 32 chars; the tests don't
    exercise those paths but pydantic-settings still validates them at
    construction.
    """
    base = dict(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    base.update(overrides)
    return ParbakedConfig(**base)


def test_disabled_when_no_resend_key_and_no_admin_email() -> None:
    """Dashboard-only mode (#74): no resend_key, no admin_email."""
    status = get_email_status(_config())
    assert status.enabled is False
    assert status.mode == "disabled"
    assert status.transport == "Disabled"
    assert status.sender is None
    assert status.sandbox_sender is False
    assert status.key_configured is False


def test_console_when_admin_email_set_but_no_resend_key() -> None:
    """admin_email present → console transport (emails printed to stdout)."""
    status = get_email_status(_config(admin_email="ops@example.com"))
    assert status.enabled is True
    assert status.mode == "console"
    assert status.transport == "Console"
    # Console mode still surfaces *which* sender would be used — the
    # default sandbox address — so the operator isn't surprised when
    # they later turn on Resend.
    assert status.sender == SANDBOX_SENDER
    assert status.sandbox_sender is True
    assert status.key_configured is False
    assert status.admin_email == "ops@example.com"


def test_resend_when_key_set_and_default_sender_is_sandbox() -> None:
    """resend_key set + default mail_from → Resend + sandbox flag on."""
    status = get_email_status(_config(resend_key="re_test_key"))
    assert status.enabled is True
    assert status.mode == "resend"
    assert status.transport == "Resend"
    assert status.sender == SANDBOX_SENDER
    assert status.sandbox_sender is True
    assert status.key_configured is True


def test_resend_with_custom_mail_from_clears_sandbox_flag() -> None:
    """Once the operator sets PARBAKED_MAIL_FROM to a real address,
    ``sandbox_sender`` flips off — surfaces use this to decide whether
    to print the "only delivers to account owner" warning.
    """
    status = get_email_status(
        _config(resend_key="re_test_key", mail_from="hello@mydomain.com")
    )
    assert status.sender == "hello@mydomain.com"
    assert status.sandbox_sender is False
    assert status.key_configured is True


def test_dict_shape_preserves_legacy_mcp_keys_for_disabled() -> None:
    """The MCP ``tool_email_setup_status`` pre-#338 contract was
    ``{ok, mode, detail}`` for disabled mode. Keep those keys intact.
    """
    payload = email_status_dict(_config())
    assert payload["ok"] is True
    assert payload["mode"] == "disabled"
    assert "detail" in payload
    # No fake sender for disabled mode — the CLI human output skips
    # that row entirely.
    assert "from" not in payload


def test_dict_shape_preserves_legacy_mcp_keys_for_resend() -> None:
    """Pre-#338 resend mode returned ``{ok, mode, from, admin_email}``.
    The new descriptive fields are *added*, not substituted.
    """
    payload = email_status_dict(
        _config(
            resend_key="re_test_key",
            mail_from="hello@mydomain.com",
            admin_email="ops@example.com",
        )
    )
    assert payload["ok"] is True
    assert payload["mode"] == "resend"
    assert payload["from"] == "hello@mydomain.com"
    assert payload["admin_email"] == "ops@example.com"
    # New fields the CLI relies on.
    assert payload["transport"] == "Resend"
    assert payload["sandbox_sender"] is False
    assert payload["key_configured"] is True


def test_dict_never_includes_raw_resend_key() -> None:
    """The key value itself must NEVER appear in the dict — only the
    ``key_configured`` boolean. Surfaces print the dict verbatim
    (CLI ``--json``, MCP tool response) so a leak here is a real leak.
    """
    payload = email_status_dict(_config(resend_key="re_supersecret_value_1234"))
    serialised = repr(payload)
    assert "supersecret_value" not in serialised
    assert "re_supersecret" not in serialised
    assert payload["key_configured"] is True
