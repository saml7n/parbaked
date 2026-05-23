"""Direct tests for ``parbaked._net`` (#428 review).

The consolidation in #428 deleted duplicate ``_port_in_use`` bodies in
``cli/ops.py`` and ``mcp/server.py``. Until this file, the new helper
was only exercised transitively through CLI/MCP call-site tests —
which couldn't observe two specific branches the helper documents:
the ``0.0.0.0`` → loopback rewrite, and the IPv6 ``OSError`` swallow.
"""

from __future__ import annotations

import socket
from contextlib import closing

import pytest

from parbaked._net import port_in_use


def _free_port() -> int:
    """Bind ephemeral port, close, return number. Race-prone in theory
    but we only need a port number we can re-bind in the same test."""
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_port_in_use_true_for_active_listener() -> None:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        _, port = listener.getsockname()
        assert port_in_use("127.0.0.1", port) is True


def test_port_in_use_false_for_unused_port() -> None:
    assert port_in_use("127.0.0.1", _free_port()) is False


@pytest.mark.parametrize("wildcard", ["0.0.0.0", ""])
def test_zero_host_rewrites_to_loopback(wildcard: str) -> None:
    """``0.0.0.0`` isn't a valid connect target — the helper substitutes
    loopback. With a real listener on 127.0.0.1, the wildcard probe
    must see it. This is the only branch a call-site test cannot
    exhibit without observing the socket directly."""
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        _, port = listener.getsockname()
        assert port_in_use(wildcard, port) is True


def test_ipv6_host_returns_false_via_oserror_swallow() -> None:
    """IPv6 hosts raise ``socket.gaierror`` against an ``AF_INET`` socket.
    The helper documents this as a deliberate swallow: returning False
    lets uvicorn handle its own binding errors as a fallback rather
    than the probe blocking a valid IPv6 config (#315 Devin)."""
    assert port_in_use("::1", _free_port()) is False


# ---------- #743 belt-and-braces: widened except clause ----------
#
# The primary #743 fix is at the CLI layer in ``cli/ops.py`` — reject
# non-ASCII / interior-whitespace hosts before they reach this helper.
# The except clause here was widened from ``OSError`` to
# ``(OSError, UnicodeError, TypeError, socket.gaierror)`` as a defence-
# in-depth: if a future caller (a new CLI flag, an MCP path, an
# integration test) bypasses the validator and feeds the helper a
# non-ASCII host, CPython's IDNA path raises ``TypeError`` (NOT
# ``OSError``) and we should still return ``False`` (= "couldn't
# probe") rather than dumping a Rich traceback.


def test_port_in_use_handles_unicode_error_gracefully(monkeypatch) -> None:
    """If ``connect_ex`` raises ``UnicodeError`` (the documented IDNA
    failure shape for some non-ASCII labels), the helper must swallow
    it and return False. Pre-#743 the except only caught ``OSError`` —
    a future validator gap would have dumped a Rich traceback."""

    class _FakeSocket:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            pass

        def settimeout(self, _t) -> None:
            pass

        def connect_ex(self, _addr) -> int:
            raise UnicodeError("simulated IDNA failure")

    monkeypatch.setattr(socket, "socket", _FakeSocket)
    assert port_in_use("any-host", 12345) is False


def test_port_in_use_handles_typeerror_gracefully(monkeypatch) -> None:
    """CPython's actual non-ASCII shape is
    ``TypeError: encoding of hostname failed`` (not ``OSError``,
    not ``UnicodeError``). Make sure the widened except clause catches
    the precise shape that motivated the belt-and-braces — a future
    validator gap should degrade to "couldn't probe → let uvicorn
    decide" rather than crashing the CLI."""

    class _FakeSocket:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            pass

        def settimeout(self, _t) -> None:
            pass

        def connect_ex(self, _addr) -> int:
            raise TypeError("encoding of hostname failed")

    monkeypatch.setattr(socket, "socket", _FakeSocket)
    assert port_in_use("fôô", 12345) is False
