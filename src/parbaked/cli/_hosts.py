"""Structural ``--host`` validator (#755 Lift 4).

Architectural lift extracted from ``cli/ops.py`` after the
#735 → #743 → #773 → #774 host-validation family. Pre-lift,
``cli/ops.py`` grew an ad-hoc ladder of host gates:

- #735 added empty/whitespace-only/control-char rejection.
- #743 extended for non-ASCII + interior whitespace.
- #773 surfaced that syntactically-invalid IPs (``1.2.3.4.5``,
  ``...``, ``256.256.256.256``) still passed every char-level
  gate above and reached uvicorn — which surfaced an opaque
  ``[Errno 8]`` gaierror.

Each fix landed as another ``if any(...): error(...)`` block
right next to its siblings, growing the validator into a
hard-to-reason-about ladder. This lift replaces the ladder
with a single structural check:

1. Try ``ipaddress.ip_address(value)`` — if it parses, the
   value is a valid IPv4 OR IPv6 address (rejects
   ``1.2.3.4.5``, ``256.256.256.256``, ``...``).
2. Otherwise validate as a RFC 952/1123 hostname:
   ASCII letters/digits/hyphens/dots only, total length
   ≤ 253, each dot-separated label 1-63 chars, no leading
   or trailing hyphen per label.

The function returns ``None`` on accept and a human-readable
rejection message on reject — the caller (``cli/ops.py::dev``)
wraps that into the project's ``✗ --host '<value>': <msg>``
shape + ``typer.Exit(2)`` (Typer's usage-error code).

Internal. No public re-export.
"""

from __future__ import annotations

import ipaddress

# RFC 1035 §2.3.4 — fully-qualified domain names are at most 255 octets
# on the wire, which corresponds to 253 ASCII chars (the wire form has
# length-prefix bytes per label + a trailing root NUL). 253 is the
# value every spec / DNS library settled on.
_MAX_HOSTNAME_LENGTH = 253
# RFC 1035 §2.3.1 — each label is 1-63 octets.
_MAX_LABEL_LENGTH = 63
# RFC 952 / 1123 LDH (letters, digits, hyphens). Dots separate labels.
_ALLOWED_HOSTNAME_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    "-."
)


def validate_host(value: str) -> str | None:
    """Validate ``value`` as a valid IPv4/IPv6 address or RFC 1123 hostname.

    Returns ``None`` if the value is acceptable, else a human-readable
    rejection message that the caller wraps in its own error envelope.

    The validator is structural (parse-the-shape) rather than
    char-level: pre-lift, ``cli/ops.py`` accreted multiple
    ``if any(ord(c) > X)`` blocks that each caught one shape from the
    #735/#743/#773 family but couldn't reject e.g. ``1.2.3.4.5``
    (every char is ASCII LDH-ish, no control chars, no whitespace —
    char gates pass, but the value is still not a valid IP). By trying
    ``ipaddress.ip_address`` first and falling back to RFC 1123 rules,
    we collapse the whole family into one check.

    Empty / whitespace-only inputs are pre-filtered upstream
    (``cli/ops.py::dev`` runs ``.strip()`` first) but we still reject
    them defensively so this helper is correct in isolation — a future
    caller that forgets the strip() shouldn't get a misleading
    "accepted" result.
    """
    if not value:
        return "must not be empty"
    if value != value.strip():
        return "must not have leading or trailing whitespace"
    # Control chars + DEL — these would have been caught by the #735
    # gate too, but keeping the check here makes the helper standalone.
    if any(ord(c) < 0x20 or c == "\x7f" for c in value):
        return "must not contain control characters"

    # Try as IP first — catches the happy IP paths (IPv4
    # ``127.0.0.1``, IPv6 ``::1``, ``2001:db8::1``) and lets them
    # bypass the hostname rules below (IPv6 has ``:`` which isn't
    # in the LDH charset).
    try:
        ipaddress.ip_address(value)
        return None
    except ValueError:
        pass

    # IP-shaped reject: if the value looks like an IPv4 attempt
    # (digits + dots only, with at least one dot) but failed the
    # parse above, it's a malformed IP — NOT a fallback-acceptable
    # hostname. Pre-lift, ``256.1.1.1`` / ``1.2.3.4.5`` / ``...``
    # slipped through the char-level LDH gate (digits + dots are
    # both legal hostname chars) and reached uvicorn, which surfaced
    # an opaque ``[Errno 8]`` gaierror. This branch is the #773 fix:
    # we WANT these rejected at the CLI layer, not promoted to
    # "all-numeric hostname" (which RFC 1123 technically allows but
    # which is never what an operator types into ``--host``).
    if "." in value and all(c.isdigit() or c == "." for c in value):
        return (
            "looks like an IPv4 address but is not a valid one "
            "(check octet count and 0-255 range)"
        )

    # Not an IP — validate as RFC 1123 hostname.
    if len(value) > _MAX_HOSTNAME_LENGTH:
        return (
            f"hostname exceeds RFC 1035 length cap "
            f"({len(value)} chars > {_MAX_HOSTNAME_LENGTH})"
        )

    # Interior whitespace gets its own message — pre-lift the #743 path
    # had a dedicated "contains whitespace" gate for inputs like
    # ``"not a valid host"`` and the test suite asserts on that token.
    # (Leading/trailing whitespace is caught above; this catches the
    # interior case after ``.strip()`` already ran upstream.)
    if any(c.isspace() for c in value):
        return "contains whitespace"

    # Reject non-LDH chars (covers non-ASCII per #743 and any other
    # punctuation that DNS doesn't accept). ASCII letters/digits/
    # hyphens/dots only — RFC 952 / 1123 LDH.
    if any(c not in _ALLOWED_HOSTNAME_CHARS for c in value):
        return (
            "must be a valid IPv4/IPv6 address or RFC 1123 hostname "
            "(ASCII letters, digits, hyphens, dots only)"
        )

    # Empty labels (``host..with..dotdot``, ``.leading-dot``,
    # ``trailing-dot.``) — the split below produces empty strings
    # for adjacent / leading / trailing dots, which trip the label
    # check below. The dedicated message is friendlier than the
    # generic "label" error.
    labels = value.split(".")
    for label in labels:
        if not label:
            return (
                "must not contain empty labels "
                "(consecutive dots or leading/trailing dot)"
            )
        if len(label) > _MAX_LABEL_LENGTH:
            return (
                f"hostname label exceeds RFC 1035 length cap "
                f"({len(label)} chars > {_MAX_LABEL_LENGTH})"
            )
        # RFC 952 / 1123: labels cannot begin or end with a hyphen.
        if label.startswith("-") or label.endswith("-"):
            return (
                "hostname labels must not start or end with a hyphen"
            )

    return None
