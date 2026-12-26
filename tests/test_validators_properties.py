"""Hypothesis property-based tests for input-sensitive validators (#827).

Exercises the highest-risk parsing and validation boundaries against
arbitrary Unicode, control characters, surrogates, and adversarial shapes
with a 1s per-example deadline budget.
"""

from __future__ import annotations

import ast
import ipaddress
import unicodedata

import pytest
import typer
from hypothesis import given, settings
from hypothesis import strategies as st

from parbaked.auth.jwt import InvalidTokenError, decode_jwt
from parbaked.auth.tokens import _is_valid_email_shape
from parbaked.cli._hosts import validate_host
from parbaked.cli._paths import validate_path_arg
from parbaked.cli.cmd_new import _validate_app_name as validate_project_name
from parbaked.config import ParbakedConfig
from parbaked.exceptions import ParbakedConfigError
from parbaked.mcp.tools.add_model import (
    _is_safe_annotation,
    _top_level_unsupported_annotation,
)

_DEADLINE_MS = 1000
_LDH_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-.")
_ALL_UNICODE_TEXT = st.text(alphabet=st.characters(blacklist_categories=()))


def _has_ascii_control(text: str) -> bool:
    return any(ord(c) < 0x20 or c == "\x7f" for c in text)


def _has_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(c) <= 0xDFFF for c in text)


def _has_cf_or_cc(text: str) -> bool:
    return any(unicodedata.category(c) in {"Cf", "Cc"} for c in text)


# 1. validate_host -----------------------------------------------------------


@settings(deadline=_DEADLINE_MS, derandomize=False)
@given(value=st.text())
def test_validate_host_properties(value: str) -> None:
    result = validate_host(value)
    assert result is None or (isinstance(result, str) and len(result) > 0)

    if not value or value != value.strip() or _has_ascii_control(value):
        assert result is not None
        return

    if result is None:
        try:
            ipaddress.ip_address(value)
        except ValueError:
            assert not any(c.isspace() for c in value)
            assert len(value) <= 253
            assert all(c in _LDH_CHARS for c in value)
            labels = value.split(".")
            assert all(
                1 <= len(label) <= 63 and not label.startswith("-") and not label.endswith("-")
                for label in labels
            )


@settings(deadline=_DEADLINE_MS, derandomize=False)
@given(addr=st.ip_addresses().map(str))
def test_validate_host_accepts_valid_ips(addr: str) -> None:
    assert validate_host(addr) is None


# 2. validate_path_arg -------------------------------------------------------


@settings(deadline=_DEADLINE_MS, derandomize=False)
@given(value=_ALL_UNICODE_TEXT, field=st.text(min_size=1, max_size=20))
def test_validate_path_arg_properties(value: str, field: str) -> None:
    result = validate_path_arg(value, field)
    assert result is None or (isinstance(result, str) and result.startswith(field))

    if value == "" or _has_ascii_control(value) or _has_surrogate(value) or _has_cf_or_cc(value):
        assert result is not None


@settings(deadline=_DEADLINE_MS, derandomize=False)
@given(
    value=_ALL_UNICODE_TEXT.filter(bool),
    max_total=st.integers(min_value=1, max_value=32),
    max_seg=st.integers(min_value=1, max_value=16),
)
def test_validate_path_arg_length_caps(value: str, max_total: int, max_seg: int) -> None:
    result = validate_path_arg(
        value,
        "path",
        max_total_len=max_total,
        max_segment_len=max_seg,
    )
    if len(value) > max_total:
        assert result is not None
    if any(len(seg) > max_seg for seg in value.split("/") if seg):
        assert result is not None


# 3. _validate_app_name (config + CLI scaffold) ------------------------------


@settings(deadline=_DEADLINE_MS, derandomize=False)
@given(value=st.text())
def test_config_validate_app_name_properties(value: str) -> None:
    try:
        out = ParbakedConfig._validate_app_name(value)
    except ValueError:
        return

    assert out == value
    assert value.strip() != ""
    assert "\r" not in value and "\n" not in value
    assert "<" not in value and ">" not in value
    assert not _has_cf_or_cc(value)


@settings(deadline=_DEADLINE_MS, derandomize=False)
@given(name=st.text())
def test_cli_validate_app_name_properties(name: str) -> None:
    try:
        validate_project_name(name)
    except typer.BadParameter:
        return

    assert len(name) >= 2
    assert name.isascii()
    assert name == name.lower()
    assert name[0].isalpha()
    assert not name.endswith("-")
    assert not _has_cf_or_cc(name)


# 4. decode_jwt --------------------------------------------------------------


@settings(deadline=_DEADLINE_MS, derandomize=False)
@given(token=st.text())
def test_decode_jwt_arbitrary_text_never_crashes(token: str) -> None:
    config = ParbakedConfig(
        jwt_secret="hypothesis-test-secret-0123456789abcdef",
        app_name="hyp-app",
    )
    try:
        payload = decode_jwt(token, config)
    except InvalidTokenError:
        return
    assert isinstance(payload, dict)


# 5. tool_add_model annotation parser ---------------------------------------


@settings(deadline=_DEADLINE_MS, derandomize=False)
@given(annotation=st.text())
def test_add_model_annotation_validators_never_crash(annotation: str) -> None:
    safe = _is_safe_annotation(annotation)
    assert isinstance(safe, bool)

    unsupported = _top_level_unsupported_annotation(annotation)
    assert unsupported is None or isinstance(unsupported, str)

    if safe:
        tree = ast.parse(f"x: {annotation}")
        assert not any(isinstance(node, ast.Call) for node in ast.walk(tree))


# 6. _is_valid_email_shape ---------------------------------------------------


@settings(deadline=_DEADLINE_MS, derandomize=False)
@given(email=st.text())
def test_email_shape_validator_properties(email: str) -> None:
    valid = _is_valid_email_shape(email)
    assert isinstance(valid, bool)

    if not valid:
        return

    stripped = email.strip()
    assert stripped.count("@") == 1
    assert not any(c.isspace() for c in stripped)
    assert not _has_ascii_control(stripped)
    local, domain = stripped.split("@")
    assert len(local) >= 1 and len(domain) >= 1


@settings(deadline=_DEADLINE_MS, derandomize=False)
@given(
    local=st.from_regex(r"[A-Za-z0-9]{1,24}", fullmatch=True),
    name=st.from_regex(r"[A-Za-z ]{0,24}", fullmatch=True),
)
def test_mail_sender_rejects_address_wrapped_in_angle_brackets(local: str, name: str) -> None:
    bare = f"{local}@example.com"
    assert ParbakedConfig._validate_mail_sender(bare) == bare
    with pytest.raises(ParbakedConfigError, match="bare email address"):
        ParbakedConfig._validate_mail_sender(f"{name} <{bare}>")


@pytest.mark.usefixtures("hermetic_parbaked_env")
@settings(deadline=_DEADLINE_MS, derandomize=False)
@given(
    local=st.from_regex(r"[A-Za-z0-9]{1,24}", fullmatch=True),
    domain=st.one_of(
        st.from_regex(r"[A-Za-z0-9]{1,24}", fullmatch=True).map(lambda host: f"{host}.local"),
        st.ip_addresses(v=4).map(lambda address: f"[{address}]"),
    ),
)
def test_private_mail_sender_can_override_invalid_fallback(local: str, domain: str) -> None:
    bare = f"{local}@{domain}"
    config = ParbakedConfig(mail_from=bare, from_email="Wrong <sender@example.com>")
    assert config.effective_mail_from() == bare
