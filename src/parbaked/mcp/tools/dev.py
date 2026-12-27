"""``tool_dev`` — start ``parbaked dev`` in the background (#760 split).

Pre-#760 this lived inside ``parbaked.mcp.server``; the split moves the
definition here. ``server.py`` re-exports the function so
``from parbaked.mcp.server import tool_dev`` still resolves.

The tool body resolves ``subprocess``, ``shutil``, ``_port_in_use``,
``_port_bindable``, ``_in_parbaked_project``, ``_outside_project``, and
``_coerce_port`` through ``parbaked.mcp.server`` at call time. Tests
monkeypatch those names ON THE SERVER MODULE
(``monkeypatch.setattr(mcp.subprocess, "Popen", ...)``,
``monkeypatch.setattr(mcp, "_port_in_use", ...)``); resolving the names
through the server module keeps every monkeypatch landing on the
binding the tool actually reads.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from parbaked.mcp._shared import load_config, with_config_error_envelope


@with_config_error_envelope
def tool_dev(port: Annotated[int, Field(strict=True)] = 8000) -> dict[str, Any]:
    """Start ``parbaked dev`` in the background. Returns the local URL.

    The dev server is left running; the agent should expect the user to
    interact with the running app and call ``deploy`` when ready.
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project("dev")
    # #966: surface a broken ``parbaked.toml`` BEFORE spawning uvicorn.
    # Pre-fix, ``tool_dev(port)`` against a malformed parbaked.toml
    # returned ``ok: True`` with a pid + URL — but the spawned uvicorn
    # immediately died on the ``ParbakedConfigError`` raised by the
    # FastAPI app factory, and the operator only found out by tailing
    # ``.parbaked/dev.log``. Sibling-gap of #924 which added the same
    # gate to ``tool_add_route`` + ``tool_add_model``: every OTHER MCP
    # tool surfaces the TOML parse error via
    # :func:`parbaked.mcp._shared.load_config` (the ``ParbakedConfig``
    # constructor's ``_read_file`` translates ``tomllib.TOMLDecodeError``
    # into ``ParbakedConfigError``, and the ``@with_config_error_envelope``
    # decorator wraps it as the standard MCP envelope). Mirror the same
    # precheck here so the broken-toml gate is byte-identical across the
    # tool surface — and crucially, runs BEFORE ``Popen`` so the agent
    # gets a structured rejection envelope instead of a doomed-to-die
    # subprocess pid. The result is intentionally discarded — we only
    # need the parse to fire.
    load_config()
    # Coerce non-int ``port`` to int up front (#579). Pre-fix,
    # ``tool_dev(port="abc")`` let the raw ``TypeError`` from the
    # downstream ``int(port)`` / ``socket.connect_ex`` escape the tool
    # boundary, leaving the MCP transport with an opaque crash instead
    # of a structured ``{ok: False, error: ...}`` envelope.
    port, error = _srv._coerce_port(port)
    if error is not None:
        return error
    # Validate port range BEFORE the socket probe (#520). The CLI's
    # ``parbaked dev --port`` validator catches this up-front; the MCP
    # path used to skip straight to ``_port_in_use`` which let
    # ``socket.connect_ex`` raise ``OverflowError: connect_ex(): port
    # must be 0-65535`` — leaked as the raw Python implementation
    # detail in the MCP error string. Surface the friendly form the
    # CLI uses instead.
    if not (1 <= port <= 65535):
        return {
            "ok": False,
            "error": f"port must be between 1 and 65535 (got {port})",
        }
    # Try-bind probe (#559): pre-fix, ``tool_dev(port=80)`` returned
    # ``ok: true`` with a pid because the bind only happens inside the
    # detached uvicorn — which then dies with ``PermissionError`` on
    # the privileged-port bind, leaving the agent with a zombie pid
    # and no usable signal. Probe the bind here so the rejection comes
    # back as a structured envelope BEFORE Popen.
    if not _srv._port_bindable(port):
        return {
            "ok": False,
            "error": (
                f"port {port} requires elevated privileges (privileged port; try a port >= 1024)"
            ),
        }
    # Idempotency guard (#184): if something's already listening on this
    # port, assume it's a previous ``tool_dev`` call's uvicorn and return
    # the same URLs without spawning a doomed second process.
    if _srv._port_in_use(port):
        return {
            "ok": True,
            "url": f"http://localhost:{port}",
            "admin_url": f"http://localhost:{port}/auth/admin",
            "note": "dev server already running on this port; not respawning",
        }
    # Use Popen + DEVNULL so the MCP transport isn't blocked by stdout.
    log_path = Path(".parbaked/dev.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = log_path.open("a")
    cmd = [
        "uvicorn",
        "parbaked.runtime:create_app",
        "--factory",
        "--port",
        str(port),
        "--host",
        "127.0.0.1",
        "--reload",
        "--timeout-graceful-shutdown",
        "5",
    ]
    # Mirror `parbaked dev` (cli/ops.py): prefer `uv run uvicorn` so we
    # pin to the project pyproject + auto-recover from "no .venv yet"
    # rather than launching whatever ``uvicorn`` happens to be first on
    # $PATH.
    if _srv.shutil.which("uv") is not None:
        cmd = ["uv", "run", *cmd]
    proc = _srv.subprocess.Popen(
        cmd,
        stdout=log_file,
        stderr=_srv.subprocess.STDOUT,
        env={**os.environ, "PARBAKED_APP_URL": f"http://localhost:{port}"},
    )
    return {
        "ok": True,
        "pid": proc.pid,
        "url": f"http://localhost:{port}",
        "admin_url": f"http://localhost:{port}/auth/admin",
        "log": str(log_path),
    }
