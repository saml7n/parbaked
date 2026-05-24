"""Single source of truth for path/identifier-arg validation (#755 Lift 1).

Every CLI verb and MCP tool that accepts a path or identifier string —
``parbaked new <name> --parent <dir>``, ``parbaked eject --output <dir>``,
``tool_scaffold(name, parent)``, ``tool_eject(target_dir)``,
``tool_add_route(path)``, ``tool_add_model(name)`` — routes through
:func:`validate_path_arg` so the rejection rules can't drift between
sites.

Pre-#755 the rules were duplicated across 4 CLI sites + 4 MCP sites with
slight drift between them. #765 was the empirical surface drift:
``parbaked eject --output`` in text mode applied a subset of the guards
``--json`` mode (via ``tool_eject``) applied. Lifting the validator
collapses every site onto one implementation.

The function is pure — it returns ``None`` if the value is clean,
otherwise a human-readable rejection message prefixed with ``field``.
The caller decides how to surface the rejection: the friendly ``✗`` line
on the CLI, the ``{"ok": false, "error": "..."}`` envelope on the MCP
surface, or a raise.

Family lineage:
- #683 (NUL byte + ASCII control chars)
- #693 (``tool_scaffold`` control-char + long-path guards)
- #714 (surrogate codepoints U+D800–U+DFFF)
- #715 (Unicode Cf / Cc category — RLO, ZWSP, BOM, BEL, ...)
- #641 / #648 (per-segment + total-length caps for route paths)
- #736 (``parbaked new --parent`` CLI extension)
- #744 (``parbaked eject --output`` CLI + JSON parity)
- #765 (eject text/JSON drift, closed by the lift itself)
"""

from __future__ import annotations

import unicodedata


def validate_path_arg(
    value: str | None,
    field: str,
    *,
    max_segment_len: int | None = None,
    max_total_len: int | None = None,
) -> str | None:
    """Validate a path / identifier argument against the shared rule set.

    Rejects:

    - ``None`` is treated as "nothing to check" and returns ``None``
      (the caller is responsible for distinguishing "absent" from
      "empty" — empty strings ARE validated and rejected with a
      field-name message).
    - ASCII NUL byte / control characters (``ord(c) < 0x20``) and DEL
      (``0x7F``). These silently truncate at NUL on POSIX argv (#736
      trigger) and produce unreadable directory names for non-NUL
      control bytes (BEL ``\\x07``, ESC ``\\x1b``, etc.).
    - Surrogate codepoints (U+D800–U+DFFF). Valid Python str but
      invalid UTF-8; the filesystem write raises raw
      ``UnicodeEncodeError`` past the friendly-error envelope (#714).
    - Unicode Cf / Cc category characters. Bidi overrides (U+202E
      right-to-left override), zero-width spaces (U+200B), BOM
      (U+FEFF), and other invisible-but-present codepoints that
      produce spoofable directory names on disk. ``Cc`` overlaps the
      ASCII check above for codepoints < 0x80; the explicit category
      check catches the non-ASCII range plus every ``Cf`` codepoint.
      Normal Unicode (e.g. ``café``) stays accepted — only the
      format / control categories are rejected (#715).
    - Optional per-segment length (``max_segment_len``): each
      ``/``-separated segment must fit. Skipped when ``None`` (CLI
      ``--parent`` / ``--output`` / name args don't have a route-style
      segment shape).
    - Optional total length (``max_total_len``): the whole string must
      fit. Skipped when ``None``.

    Empty string is rejected with ``"<field> must not be empty"`` so
    ``tool_eject(target_dir="")`` and ``parbaked eject --output ""``
    fail clean rather than degenerating into a "write into cwd"
    surprise.

    :param value: The value to validate, or ``None`` (passes through).
    :param field: The field name to prefix every rejection message
        with — e.g. ``"--parent"``, ``"name"``, ``"path"``, ``"--output"``.
    :param max_segment_len: Optional per-segment length cap. Opt-in;
        only the MCP route-path site (``tool_add_route``) passes this.
    :param max_total_len: Optional total length cap. Opt-in.
    :return: ``None`` if the value is clean; otherwise a rejection
        message string the caller can surface verbatim.
    """
    if value is None:
        return None
    if value == "":
        return f"{field} must not be empty"
    # ASCII NUL / control / DEL — these silently truncate at NUL on
    # POSIX argv (the #736 trigger) and produce unreadable directory
    # names on disk for non-NUL control bytes (BEL, ESC, etc.).
    if any(ord(c) < 0x20 or c == "\x7f" for c in value):
        return (
            f"{field} must not contain NUL bytes or other ASCII "
            "control characters"
        )
    # Surrogate codepoints (U+D800–U+DFFF) — valid Python str but
    # invalid UTF-8, so the filesystem write raises raw
    # ``UnicodeEncodeError`` past the friendly-error envelope.
    if any(0xD800 <= ord(c) <= 0xDFFF for c in value):
        return f"{field} contains surrogate codepoints (not valid UTF-8)"
    # Unicode format / control category (Cf / Cc) — bidi overrides,
    # zero-width spaces, BOM — invisible-but-present codepoints that
    # produce spoofable directory names. Cc overlaps the ASCII check
    # above for codepoints < 0x80; the explicit category check covers
    # the non-ASCII range (U+0080+) plus every Cf codepoint.
    for ch in value:
        if unicodedata.category(ch) in {"Cf", "Cc"}:
            return (
                f"{field} must not contain Unicode format or control "
                "characters (e.g. U+202E right-to-left override, "
                "U+200B zero-width space) — they produce spoofable "
                f"directory names. Got codepoint U+{ord(ch):04X}."
            )
    # Total-length cap (opt-in). Per-segment alone leaves
    # many-short-segments bypass open (#648). Mirrors the legacy
    # ``tool_add_route`` total-length check.
    if max_total_len is not None and len(value) > max_total_len:
        return f"{field} too long: {len(value)} chars (max {max_total_len})"
    # Per-segment cap (opt-in). Mirrors the legacy ``tool_add_route``
    # per-segment check (#641). Segments are split on ``/`` and empty
    # leading/trailing components (from a leading or trailing slash)
    # are dropped before measuring — same shape ``tool_add_route``
    # uses to derive its segments.
    if max_segment_len is not None:
        for segment in (s for s in value.split("/") if s):
            if len(segment) > max_segment_len:
                return (
                    f"{field} segment too long: {len(segment)} chars "
                    f"(max {max_segment_len})"
                )
    return None
