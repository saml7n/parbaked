"""Shared MCP helpers: config-error envelope translator + decorator (#755 Lift 2).

This module is the MCP-side equivalent of :mod:`parbaked.cli._db`'s
``_load_config_or_envelope`` — a single source of truth for "load
``ParbakedConfig`` or translate the failure into the standard MCP envelope
``{"ok": false, "error": "..."}``" that every tool can import without
pulling in the rest of ``parbaked.mcp.server``.

Architectural purpose
---------------------
Originally (per #746) the envelope translation lived as a private
``_with_config_error_envelope`` decorator inside ``parbaked.mcp.server`` —
fine while every tool sat in the same module. But #760 splits the MCP
server into per-tool files (``parbaked.mcp.tools.scaffold``,
``parbaked.mcp.tools.deploy``, ...), and each of those files needs the
SAME envelope translator without circular-importing ``server.py``. Lifting
the helpers into this neutral ``_shared`` module gives the split a stable
import landing point — every per-tool file becomes::

    from parbaked.mcp._shared import load_config, with_config_error_envelope

with no risk of pulling the whole tool surface back through ``server``.

Same family as #734 (CLI envelope), #745 (parent pre-flight), #746
(decorator), #767 (argv-pre-typer bypass fix). The #755 lift drains all
of them through one CLI helper (``_load_config_or_envelope``) and one
MCP helper (this module's :func:`load_config`).
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

from parbaked.config import ParbakedConfig
from parbaked.exceptions import ParbakedConfigError


def no_such_table_response(exc: Exception) -> dict[str, Any] | None:
    """If ``exc`` is the SQLAlchemy "no such table" we'd see in a
    fresh-project-before-migrate state, return a friendly MCP error
    envelope; otherwise return ``None`` so the caller re-raises.

    Mirrors the CLI's ``cli/users.py::_translate_no_such_table`` so an
    agent that just ran ``tool_scaffold`` and immediately tries to
    ``users_approve`` / ``users_reject`` / ``users_issue_reset`` /
    ``admin_signin`` gets the same one-line "run `parbaked dev` once"
    hint instead of a raw 60-line SQLAlchemy traceback (#526).

    Lifted into this neutral module by the #760 per-tool split so the
    users + admin tool files don't have to either duplicate the helper
    or pull it via ``parbaked.mcp.server`` (which would re-introduce
    the cross-tool import coupling the split is breaking). Same family
    as :func:`load_config` and :func:`with_config_error_envelope`
    above — single source of truth for an MCP-side translation that
    multiple tool files need.

    Keeping the helper MCP-local rather than reusing the CLI's
    ``_translate_no_such_table`` because the CLI helper raises
    ``typer.Exit`` and prints — neither is appropriate over the MCP
    JSON-RPC channel.
    """
    if "no such table" not in str(exc).lower():
        return None
    return {
        "ok": False,
        "error": (
            "required parbaked table not initialized — run `parbaked dev` "
            "once to apply migrations."
        ),
    }


def load_config() -> ParbakedConfig:
    """Load ``ParbakedConfig`` for an MCP tool call.

    Delegates to :func:`parbaked.cli._db.load_config` with ``as_json=None``
    — the "raise typed exception" mode. MCP tools that need an envelope
    on failure should wrap the call with :func:`with_config_error_envelope`
    (or use the legacy ``_with_config_error_envelope`` decorator from
    ``parbaked.mcp.server``, which re-exports this helper for back-compat).

    Why a thin wrapper rather than re-exporting ``cli._db.load_config``
    directly: per-tool files in the #760 split will import from THIS
    module by convention so the MCP surface has its own load-config
    entry point that doesn't depend on the CLI package layout. If we
    ever move the CLI helper or rename the underlying primitive, this
    wrapper stays stable.
    """
    from parbaked.cli._db import load_config as _cli_load_config

    return _cli_load_config(as_json=None)


def with_config_error_envelope(
    fn: Callable[..., dict[str, Any]],
) -> Callable[..., dict[str, Any]]:
    """Decorator: translate ``ParbakedConfigError`` into the MCP envelope (#746 / #755).

    Lifted from ``parbaked.mcp.server._with_config_error_envelope`` so the
    per-tool files in the #760 split can decorate without importing the
    full ``server`` module. The 14 MCP tools that call ``load_config()``
    (directly, or via ``open_engine()`` / ``open_session()``) used to let
    ``ParbakedConfigError`` propagate when a ``PARBAKED_*`` env var was
    malformed (e.g. ``PARBAKED_ENV=prod``). The MCP framework then
    wrapped that as a generic ``ToolError``, breaking the standard
    envelope contract ``{"ok": false, "error": "..."}`` every other
    failure path surfaces.

    #734 closed the same gap for the CLI verbs by wrapping ``app()`` in a
    top-level catch in ``cli_entry()``. This decorator is the MCP-side
    equivalent — applied to each affected tool so a bad env var surfaces
    as a structured envelope instead of a ``ToolError`` leak.

    ``ParbakedConfigError`` already formats the friendly
    ``PARBAKED_<UPPER>='value': reason`` message (see #734 /
    ``ParbakedConfig`` field validators) — we just unwrap and return.

    Uses :func:`functools.wraps` so the wrapper preserves the original
    function's name, docstring, and (via ``__wrapped__``) signature.
    FastMCP introspects the signature when registering the tool, so the
    decorated function must look indistinguishable from the raw one to
    the schema generator.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return fn(*args, **kwargs)
        except ParbakedConfigError as exc:
            return {"ok": False, "error": str(exc)}

    return wrapper
