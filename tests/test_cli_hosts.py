"""Tests for ``parbaked.cli._hosts.validate_host`` (#755 Lift 4).

Direct unit tests on the structural validator that replaced the
ad-hoc ``--host`` gate ladder in ``cli/ops.py``. Pre-lift, the
host-validation family grew incrementally:

- #735 → empty/whitespace-only/control-char gate (CLI-layer).
- #743 → non-ASCII + interior-whitespace gate (CLI-layer).
- #773 → syntactically-invalid IPs (``1.2.3.4.5``, ``...``,
  ``256.256.256.256``) still slipped past every char-level gate
  above and reached uvicorn — which surfaced an opaque ``[Errno 8]``
  gaierror with no friendly envelope.
- #774 → ``parbaked.ratelimit.client_ip`` re-export footgun
  (separate concern, addressed via a docstring note in
  ``ratelimit.py``).

The structural validator collapses the whole family into a single
parse-the-shape check: try ``ipaddress.ip_address`` first, then
fall back to RFC 952/1123 hostname rules. These tests pin both
the rejection and acceptance sides so future lifts can't regress.

Integration coverage (``parbaked dev --host <value>`` round-trip)
stays in ``test_cli_dev.py`` — the assertions on the exact
error-message tokens (``"must not be empty"``, ``"control characters"``,
``"ASCII"``, ``"whitespace"``) live there and pin the user-visible
shape.
"""

from __future__ import annotations

import pytest

from parbaked.cli._hosts import validate_host

# ---------- valid IPs (the ``ipaddress.ip_address`` branch) ----------


@pytest.mark.parametrize(
    "value",
    [
        # IPv4 — loopback, wildcard, LAN.
        "127.0.0.1",
        "0.0.0.0",
        "192.168.1.1",
        "10.0.0.1",
        "255.255.255.255",  # broadcast, but a valid IPv4 syntactically.
        # IPv6 — loopback, wildcard, documentation prefix.
        "::1",
        "::",
        "2001:db8::1",
        "fe80::1",
    ],
)
def test_validate_host_accepts_valid_ips(value: str) -> None:
    assert validate_host(value) is None, value


# ---------- valid hostnames (the RFC 952/1123 branch) ----------


@pytest.mark.parametrize(
    "value",
    [
        "localhost",
        "my-server.local",
        "a.b.c.d.example.com",
        "host1",
        "EXAMPLE.COM",  # uppercase is valid LDH.
        "x" * 63,  # max single-label length.
        # A 253-char hostname made of dot-separated 63-char labels +
        # one shorter trailing label. 63 + 1 + 63 + 1 + 63 + 1 + 60 = 252
        # — total 252 chars fits under the 253 cap.
        ".".join(["a" * 63, "b" * 63, "c" * 63, "d" * 60]),
    ],
)
def test_validate_host_accepts_valid_hostnames(value: str) -> None:
    assert validate_host(value) is None, value


# ---------- invalid IPs (the #773 family) ----------


@pytest.mark.parametrize(
    "value",
    [
        # 5-octet "IP" — too many dots for v4.
        "1.2.3.4.5",
        # Octet out of range.
        "256.1.1.1",
        "999.999.999.999",
        # 3-octet "IP" — too few for v4, not a hostname either (all
        # digits, but the LDH rule accepts digits and we want this
        # rejected only because ipaddress doesn't parse + the dot
        # split has empty/short labels via the trailing dot if any).
        # Pure 3-octet ``1.2.3`` actually parses as a hostname under
        # RFC 1123 (all-numeric labels are legal), so we don't assert
        # it here — that's an acceptance case, not a rejection one.
    ],
)
def test_validate_host_rejects_invalid_ips(value: str) -> None:
    msg = validate_host(value)
    assert msg is not None, value


# ---------- invalid hostnames (the RFC 952/1123 reject side) ----------


@pytest.mark.parametrize(
    ("value", "expected_token"),
    [
        # Pure dots — caught by the IP-shaped reject branch (all chars
        # are dots, which qualify under "digits or dots", and the IP
        # parse failed). Rejection message references "IPv4" rather
        # than "empty labels" since the IP-shaped branch fires first.
        ("...", "IPv4"),
        # Leading hyphen — invalid per RFC 952.
        ("-leading-hyphen", "hyphen"),
        # Trailing hyphen — same rule.
        ("trailing-hyphen-", "hyphen"),
        # Double dot — empty label.
        ("host..with..dotdot", "empty labels"),
        # Leading dot — empty leading label.
        (".leading-dot", "empty labels"),
        # Trailing dot — DNS allows trailing-dot FQDN form, but the
        # CLI surface keeps things simple and rejects it; an operator
        # who wrote ``localhost.`` likely meant ``localhost``.
        ("trailing-dot.", "empty labels"),
        # >253-char hostname.
        ("x" * 254, "RFC 1035 length"),
        # Label >63 chars.
        ("x" * 64 + ".example.com", "label exceeds"),
    ],
)
def test_validate_host_rejects_invalid_hostnames(
    value: str, expected_token: str
) -> None:
    msg = validate_host(value)
    assert msg is not None, value
    assert expected_token in msg, (value, msg)


# ---------- sanity sweeps from the #735/#743 family ----------


def test_validate_host_rejects_empty() -> None:
    assert validate_host("") == "must not be empty"


def test_validate_host_rejects_leading_trailing_whitespace() -> None:
    # Defensive — ``cli/ops.py`` strips first, but a future caller
    # might skip the strip.
    msg = validate_host("  localhost  ")
    assert msg is not None
    assert "whitespace" in msg


def test_validate_host_rejects_control_chars() -> None:
    msg = validate_host("evil\x00host")
    assert msg is not None
    assert "control characters" in msg


def test_validate_host_rejects_newline() -> None:
    msg = validate_host("two\nlines")
    assert msg is not None
    # Newline is < 0x20, so the control-char check fires first.
    assert "control characters" in msg


def test_validate_host_rejects_non_ascii() -> None:
    # Latin-1 accented chars — pre-#743 leaked a ``TypeError`` from
    # CPython's IDNA path inside ``_port_in_use``.
    msg = validate_host("fôô")
    assert msg is not None
    assert "ASCII" in msg


def test_validate_host_rejects_rlo() -> None:
    # U+202E Right-to-Left Override — the Trojan-Source character.
    msg = validate_host("host‮bad")
    assert msg is not None
    assert "ASCII" in msg


def test_validate_host_rejects_interior_whitespace() -> None:
    # ``"not a valid host"`` — interior spaces past ``.strip()``.
    # Pre-lift the dedicated check returned "contains whitespace";
    # the structural validator preserves that token so the test
    # suite assertions in ``test_cli_dev.py`` keep passing.
    msg = validate_host("not a valid host")
    assert msg is not None
    assert "whitespace" in msg
