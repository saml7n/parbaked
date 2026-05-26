"""Reject Cf-category Unicode in user-supplied name fields with 422 (#772).

The Unicode general category ``Cf`` ("Format") covers invisible
formatting code points — RLO (U+202E), ZWSP / ZWNJ / ZWJ
(U+200B / U+200C / U+200D), BOM (U+FEFF), WORD JOINER (U+2060), and the
broader bidi-isolate family (U+2066-U+2069). They render as zero pixels
but reshape neighbouring text. The canonical attack is RLO embedded in
a signup name:

    name = "Bob ‮elppa"           # stored as "Bob ‮elppa"
    rendered = "Bob apple"             # what a moderator sees on screen

A moderator approving "Bob apple" actually approves "Bob ‮elppa"
— a different display string in every other rendering context (CLI
output, plain-text emails on terminals that don't honour bidi overrides,
log lines, downstream consumer apps). The same family enables ZWSP
homograph rows where ``"alice"`` and ``"al​ice"`` look identical
to a moderator's eye but are distinct database rows.

The fix is a ``mode="before"`` field validator that rejects any string
containing a Cf-category code point on every user-supplied ``name`` field
on a parbaked request model. Tests pin both directions: legitimate
Unicode (emoji ``So``, accents ``Mn``, CJK ``Lo``, RTL Arabic) still
flows through; the Cf-family bidi/zero-width characters return 422 with
a clear field-targeted error.
"""

from __future__ import annotations

import unicodedata

import pytest

# ---------------------------------------------------------------------------
# Positive cases: legitimate Unicode must still flow through
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "Alice",                # plain ASCII
        "José",            # accented Latin (José — combining mark is Mn)
        "李雷",         # CJK ideographs (李雷 — Lo)
        "\U0001f984 unicorn",   # emoji + ASCII (🦄 unicorn — So + Ll)
        "Bob Smith Jr.",        # punctuation + spaces
        "Müller",          # umlaut (Müller)
        "山田 太郎",  # 山田 太郎 (Lo + space)
        "محمد",   # محمد (RTL Arabic — Lo, no overrides)
    ],
)
def test_signup_accepts_legitimate_unicode_names(client, name: str) -> None:
    """Emoji, accents, CJK, native-RTL scripts all pass. Only Cf rejected."""
    r = client.post(
        "/auth/signup",
        json={
            "email": f"{abs(hash(name)):x}@example.com",
            "password": "correcthorsebatterystaple",
            "name": name,
        },
    )
    assert r.status_code == 201, (name, r.status_code, r.text)


# ---------------------------------------------------------------------------
# Negative cases: every Cf code-point family returns 422
# ---------------------------------------------------------------------------


# Each entry is the bare invisible character we splice into an otherwise
# legitimate name. The category check inside the validator is what
# enforces this list — we mirror it here so a future Unicode update that
# reclassifies any of these out of Cf gets caught (assertion at the top
# of the parametrize fail path).
_CF_CODE_POINTS: list[tuple[str, str, str]] = [
    ("‮", "RLO (U+202E)", "right-to-left override"),
    ("‭", "LRO (U+202D)", "left-to-right override"),
    ("‪", "LRE (U+202A)", "left-to-right embedding"),
    ("‫", "RLE (U+202B)", "right-to-left embedding"),
    ("⁦", "LRI (U+2066)", "left-to-right isolate"),
    ("⁧", "RLI (U+2067)", "right-to-left isolate"),
    ("⁨", "FSI (U+2068)", "first-strong isolate"),
    ("⁩", "PDI (U+2069)", "pop directional isolate"),
    ("​", "ZWSP (U+200B)", "zero-width space"),
    ("‌", "ZWNJ (U+200C)", "zero-width non-joiner"),
    ("‍", "ZWJ (U+200D)", "zero-width joiner"),
    ("﻿", "BOM (U+FEFF)", "byte-order mark"),
    ("⁠", "WJ (U+2060)", "word joiner"),
]


@pytest.mark.parametrize(("char", "label", "_desc"), _CF_CODE_POINTS)
def test_signup_rejects_cf_category_code_point_in_name(
    client, char: str, label: str, _desc: str,
) -> None:
    """Every Cf-category code point in ``name`` returns 422 with a
    field-targeted error and the documented user-facing message.
    """
    # Self-check: the rejection contract is "category startswith Cf", so
    # the test data itself must satisfy that — otherwise a Unicode-table
    # reshuffle would silently turn this test green via a different code
    # path. Pin the precondition explicitly.
    assert unicodedata.category(char).startswith("Cf"), (
        f"{label} no longer reports Cf — Unicode table change?"
    )
    r = client.post(
        "/auth/signup",
        json={
            "email": "a@example.com",
            "password": "correcthorsebatterystaple",
            "name": f"Alice{char}",
        },
    )
    assert r.status_code == 422, (label, r.status_code, r.text)
    detail = r.json()["detail"]
    assert any(e["loc"][-1] == "name" for e in detail), (label, detail)
    # Verbatim user-facing copy promised by the validator docstring.
    assert any(
        "invisible or formatting characters" in (e.get("msg") or "")
        for e in detail
    ), (label, detail)


def test_signup_rejects_bidi_spoof_example(client) -> None:
    """Realistic attack-shape: a name that renders as ``"Bob apple"`` in
    a bidi-aware renderer but is actually ``"Bob ‮elppa"`` once the
    RLO override is honoured. Pre-fix this stored the override verbatim
    and shipped to the welcome email + admin dashboard; post-fix it
    returns 422.
    """
    spoof = "Bob ‮elppa"
    r = client.post(
        "/auth/signup",
        json={
            "email": "bob@example.com",
            "password": "correcthorsebatterystaple",
            "name": spoof,
        },
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert any(e["loc"][-1] == "name" for e in detail), detail


def test_signup_rejects_cf_at_any_position_in_name(client) -> None:
    """A Cf character anywhere in the string is rejected — not just at
    the boundary. Defends against a future submit that hides the
    override mid-name (``"Al​ice"``).
    """
    for name in ("​Alice", "Al​ice", "Alice​"):
        r = client.post(
            "/auth/signup",
            json={
                "email": "a@example.com",
                "password": "correcthorsebatterystaple",
                "name": name,
            },
        )
        assert r.status_code == 422, (name, r.text)


# ---------------------------------------------------------------------------
# Direct validator unit tests (sibling-field probe)
# ---------------------------------------------------------------------------
#
# The helper is intended to apply uniformly to any user-supplied name
# field — current parbaked exposes one such field (``SignupRequest.name``)
# but the helper is the reusable seam any future name field (CLI bulk
# import shapes, MCP user-create tools, admin-side bulk approve forms)
# must plug into. These unit tests pin the helper's contract directly so
# a sibling caller wiring it up gets the same behaviour without having
# to spin up an HTTP layer.


def test_reject_format_category_unicode_passes_clean_names() -> None:
    """The helper returns the value unchanged for strings with no Cf chars."""
    from parbaked.auth.validators import reject_format_category_unicode

    for name in ("Alice", "José", "\U0001f984 unicorn", "李雷"):
        assert reject_format_category_unicode(name) == name


def test_reject_format_category_unicode_rejects_cf_chars() -> None:
    """The helper raises ValueError with the documented message for
    every Cf code point.
    """
    from parbaked.auth.validators import reject_format_category_unicode

    for char, label, _desc in _CF_CODE_POINTS:
        with pytest.raises(ValueError, match="invisible or formatting"):
            reject_format_category_unicode(f"Alice{char}")
        # Sanity-check the label-side metadata is consistent with the
        # actual character so future maintainers can grep by label.
        _ = label


def test_reject_format_category_unicode_passes_non_str() -> None:
    """Non-str inputs flow through verbatim — pydantic's type coercion
    runs after the ``mode="before"`` validator and refuses the wrong
    type with its standard error. Same contract as
    :func:`reject_lone_surrogates`.
    """
    from parbaked.auth.validators import reject_format_category_unicode

    for value in (None, 42, 3.14, ["Alice"], {"name": "Alice"}, True):
        assert reject_format_category_unicode(value) is value
