"""Tiny networking helpers shared across surfaces (#428).

Lives outside ``cli/`` and ``mcp/`` because both surfaces probe ports
for the same reason — "is something already listening before I hand
control to uvicorn?" — and the original duplication (#184, #315)
caused parallel bugs when one side was fixed and the other wasn't.

Internal. No public re-export.
"""

from __future__ import annotations

import socket


def port_in_use(host: str, port: int) -> bool:
    """Return ``True`` if something is already listening on ``host:port`` (#315).

    Pre-flight check before we hand control to uvicorn. We use
    ``connect_ex`` rather than ``bind`` because ``bind`` on a non-loopback
    interface (e.g. ``0.0.0.0``) can succeed for a fleeting moment on
    macOS even when another process already holds the port via SO_REUSEPORT
    games, and we'd then race uvicorn to the same error. ``connect_ex``
    asks "is there a listener?" directly and is the same probe industry
    tools (Vite, Streamlit) use.

    ``host=0.0.0.0`` means "all interfaces", which isn't a valid connect
    target — substitute the loopback so the probe asks "is anyone
    listening on the local box at this port?". That's the right
    question: uvicorn's bind on 0.0.0.0 would conflict with a listener
    on 127.0.0.1 just as much as with one on 0.0.0.0.
    """
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            return sock.connect_ex((probe_host, port)) == 0
    except OSError:
        # IPv6 hosts (``::``, ``::1``) raise ``socket.gaierror`` against
        # an ``AF_INET`` socket — also any other "we can't probe this
        # safely" error. Returning False means "we couldn't determine
        # the port was in use" which lets uvicorn handle its own
        # binding errors as a fallback rather than blocking a valid
        # config (#315 Devin).
        return False
