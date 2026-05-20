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
