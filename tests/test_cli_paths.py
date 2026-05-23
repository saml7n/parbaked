"""Direct tests for the shared ``validate_path_arg`` helper (#755 Lift 1).

The helper is the single source of truth every CLI verb + MCP tool
routes through for path / identifier arg validation. Site-level tests
in ``test_mcp_server.py``, ``test_cli_new.py``, and ``test_eject.py``
exercise the helper indirectly via each call site — these tests pin the
helper's contract directly so:

* a future refactor that changes the helper's semantics flips a test
  here before flipping a test there;
* an agent reading the helper can see the rule set as parametrised
  inputs, not a wall of prose;
* and the per-segment / total-length caps (which only the route-path
  site exercises end-to-end) get a covered surface here without
  requiring a full MCP scaffold per case.
"""

from __future__ import annotations

import pytest

from parbaked.cli._paths import validate_path_arg


# --- rejection cases ---------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "\x00",            # NUL byte (#683 trigger)
        "before\x00after",
        "\x01",            # SOH
        "\x07",            # BEL (#693)
        "\x1b",            # ESC
        "\x1f",            # US (last control before space)
        "\x7f",            # DEL
    ],
)
def test_rejects_ascii_control_chars(bad: str) -> None:
    """ASCII NUL + control + DEL must reject with a NUL/control message."""
    result = validate_path_arg(bad, "field")
    assert result is not None
    assert "NUL" in result or "control" in result
    assert "field" in result


@pytest.mark.parametrize(
    "bad",
    [
        "\ud800",          # low surrogate boundary
        "\udfff",          # high surrogate boundary
        "prefix\udcff",
        "\udc00trailing",
    ],
)
def test_rejects_surrogate_codepoints(bad: str) -> None:
    """U+D800–U+DFFF surrogates are valid Python str but invalid UTF-8 (#714)."""
    result = validate_path_arg(bad, "field")
    assert result is not None
    assert "surrogate" in result
    assert "field" in result


@pytest.mark.parametrize(
    "bad",
    [
        "‮",          # RIGHT-TO-LEFT OVERRIDE (Cf — bidi)
        "​",          # ZERO WIDTH SPACE (Cf)
        "﻿",          # BOM (Cf)
        "‍",          # ZERO WIDTH JOINER (Cf)
        "evil‮path",
        "spoofed​name",
    ],
)
def test_rejects_unicode_format_category(bad: str) -> None:
    """Cf / Cc category chars (RLO, ZWSP, BOM, etc.) are invisible-but-present
    codepoints — reject so they can't produce spoofable directory names
    (#715)."""
    result = validate_path_arg(bad, "field")
    assert result is not None
    assert "format" in result or "control" in result
    assert "field" in result
    # Surface the codepoint so the operator can locate the offending char
    # by hex (#715's rejection message guarantees this — the lift must
    # preserve it).
    assert "U+" in result


def test_rejects_empty_string() -> None:
    """Empty string rejects with a field-name message — the validator's
    contract distinguishes ``None`` (passes) from ``""`` (rejects)."""
    result = validate_path_arg("", "--output")
    assert result is not None
    assert "--output" in result
    assert "empty" in result


# --- length caps (opt-in) ----------------------------------------------------


def test_rejects_over_total_length() -> None:
    """The opt-in ``max_total_len`` kwarg caps the whole-string length
    (#648 family). Used by ``tool_scaffold`` (``parent``), ``tool_eject``
    (``target_dir``), and ``tool_add_route`` (``path``)."""
    long_value = "a" * 300
    result = validate_path_arg(long_value, "path", max_total_len=240)
    assert result is not None
    assert "too long" in result
    assert "300" in result
    assert "240" in result


def test_accepts_under_total_length() -> None:
    """Sanity: a 240-char value passes when the cap is 240 (cap is
    inclusive at the limit)."""
    value = "a" * 240
    result = validate_path_arg(value, "path", max_total_len=240)
    assert result is None


def test_rejects_over_segment_length() -> None:
    """The opt-in ``max_segment_len`` kwarg caps each ``/``-separated
    segment (#641). Used by ``tool_add_route``."""
    # One 150-char segment, but the total length stays under 240 (only
    # 156 chars all-in) — so this exercises the per-segment cap in
    # isolation, not the total-length cap.
    value = "/api/" + "x" * 150
    result = validate_path_arg(
        value, "path", max_segment_len=100, max_total_len=240,
    )
    assert result is not None
    assert "too long" in result
    assert "150" in result
    assert "100" in result


def test_accepts_under_segment_length() -> None:
    """Sanity: ordinary route-style paths pass both caps."""
    result = validate_path_arg(
        "/api/users", "path", max_segment_len=100, max_total_len=240,
    )
    assert result is None


def test_segment_length_ignores_empty_components() -> None:
    """``/foo/`` (trailing slash) → segments ['foo'], NOT ['foo', ''].
    Empty components from leading / trailing / consecutive slashes are
    dropped before measuring so a trailing slash doesn't trip the cap."""
    result = validate_path_arg(
        "/foo/", "path", max_segment_len=100, max_total_len=240,
    )
    assert result is None


# --- happy path -------------------------------------------------------------


@pytest.mark.parametrize(
    "good",
    [
        "myapp",                 # ASCII alphanumerics
        "my-app",
        "MyApp",
        "a",                     # single char (length-wise; CLI app-name
                                 # validation runs separately)
        "café",                  # accented Latin (Letter category)
        "日本",                   # CJK (Letter category)
        "ünïcödé",               # multiple combining-style accents
        "/api/users",            # route-style path
        "/foo/bar/baz",
        ".",                     # cwd
        "./subdir",
        "..",                    # parent-traversal; the validator
                                 # itself doesn't ban this — the site's
                                 # containment check does.
    ],
)
def test_accepts_clean_values(good: str) -> None:
    """Sanity: normal Unicode + ASCII path strings pass."""
    result = validate_path_arg(good, "field")
    assert result is None, f"expected clean for {good!r}, got: {result}"


# --- None vs empty contract --------------------------------------------------


def test_none_passes_through() -> None:
    """``None`` returns ``None`` (the validator treats it as "nothing to
    check"). Sites that need a default value supply it before calling;
    sites where the arg is optional can call with ``None`` and skip the
    branch on a clean return.

    The contract here is deliberately different from empty-string: an
    explicit empty value is a user-supplied bad input and rejects; a
    ``None`` is "not provided" and passes through."""
    assert validate_path_arg(None, "field") is None


# --- field-name plumbing -----------------------------------------------------


def test_field_name_propagates_into_message() -> None:
    """Every rejection message starts with the supplied ``field`` name
    so callers can render ``✗ <field> ...`` directly. Pin the contract:
    the same bad value should produce different messages depending on
    ``field`` only in the prefix."""
    bad = "evil\x00name"
    msg_name = validate_path_arg(bad, "name")
    msg_parent = validate_path_arg(bad, "--parent")
    assert msg_name is not None
    assert msg_parent is not None
    assert msg_name.startswith("name ")
    assert msg_parent.startswith("--parent ")
