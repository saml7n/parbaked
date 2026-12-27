"""MCP server exposing parbaked's tools to AI agents (#81).

Tools mirror the CLI surface plus a few derived ones that LLMs find
easier to chain. Every tool returns structured data — never bare exit
codes — so the model can reason about the result.

Read-only tools (safe to call freely): ``users_list``,
``email_setup_status``, ``deploy_status``.

Mutating tools (do real work): ``scaffold``, ``add_route``,
``add_model``, ``dev``, ``users_approve``, ``deploy``.

Out of scope deliberately:
- No ``--force`` toggles exposed — destructive ops require the user.
- No OAuth-style flows (Resend / fly login) — those stay in the CLI.
- No streaming progress — synchronous from the tool's perspective.
- No multi-project orchestration — one server, one project, one cwd.

#760 layout note — what used to be one 3K-LOC file is now this thin
registration shell. Each tool family lives in its own module under
:mod:`parbaked.mcp.tools` (scaffold/eject in ``tools/scaffold.py``,
add_route in ``tools/add_route.py``, …); this file imports each
``tool_*`` and re-exports it so ``from parbaked.mcp.server import
tool_X`` keeps working for every existing caller (tests, the CLI's
inline ``tool_X`` chains, third-party agents).

The helpers + module-level state below ALSO live here intentionally:
the test suite monkeypatches names off ``parbaked.mcp.server`` (e.g.
``monkeypatch.setattr(mcp.subprocess, "Popen", ...)``,
``monkeypatch.setattr(mcp, "_port_in_use", ...)``), and the per-tool
files in :mod:`parbaked.mcp.tools` resolve those names through
:mod:`parbaked.mcp.server` at call time so every monkeypatch lands on
the binding the tool actually reads. Test-touched constants
(``_RESERVED_MODEL_NAMES``, ``_PYDANTIC_RESERVED_FIELD_NAMES``,
``_SQLALCHEMY_RESERVED_FIELD_NAMES``) are re-exported from
:mod:`parbaked.mcp.tools.add_model` for the same reason — the test
surface attaches to the legacy ``mcp.X`` path.
"""

from __future__ import annotations

import contextlib
import importlib.util
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from parbaked._net import port_in_use as _shared_port_in_use


def _have_mcp() -> bool:
    return importlib.util.find_spec("mcp") is not None


def _in_parbaked_project() -> bool:
    return Path("parbaked.toml").exists()


def _outside_project(cmd_name: str, *, mcp_only: bool = False) -> dict[str, Any]:
    """Build the canonical outside-project error envelope (#550).

    Single chokepoint so the MCP tool surface and the CLI ``--json``
    surface emit byte-identical strings for the same ``cmd_name``.

    For MCP-only tools that have no corresponding CLI subcommand
    (``add_route``, ``add_model``, ``admin_bearer``),
    pass ``mcp_only=True`` so the remediation hint references the MCP
    tool name rather than a nonexistent ``parbaked <cmd>`` CLI command.
    """
    if mcp_only:
        return {
            "ok": False,
            "error": (
                f"No parbaked.toml found. Run the `{cmd_name}` MCP tool "
                "from your parbaked project root."
            ),
        }
    from parbaked.cli._project import outside_project_envelope

    return outside_project_envelope(cmd_name)


def _port_in_use(port: int) -> bool:
    """Return True iff something is already accepting connections on ``port``.

    Used by :func:`tool_dev` to short-circuit when an agent calls the tool
    twice in a row — without this, the second Popen succeeds but uvicorn
    inside it crashes with "address already in use", leaving the agent with
    a zombie pid and no usable signal (#184).

    Thin wrapper around the shared :func:`parbaked._net.port_in_use`
    (#428) so the CLI and MCP surfaces share one probe implementation.
    The MCP tool only ever launches uvicorn against ``127.0.0.1`` (see
    :func:`tool_dev`), so the host is pinned here — the public signature
    stays single-arg for back-compat with existing test monkeypatches.
    """
    return _shared_port_in_use("127.0.0.1", port)


def _coerce_port(port: Any) -> tuple[int | None, dict[str, Any] | None]:
    """Coerce ``port`` to ``int``. Returns ``(value, None)`` on success or
    ``(None, envelope)`` describing the friendly rejection.

    The MCP SDK happily passes through whatever JSON value the agent sent
    — including strings like ``"abc"`` — so a raw ``TypeError`` from the
    downstream ``socket.connect_ex`` (or the formatted ``str(port)`` in
    the uvicorn argv) leaks as an opaque crash rather than a structured
    envelope (#579).

    ``bool`` and ``float`` are rejected explicitly (#601): ``int(True)``
    is ``1`` and ``int(80.5)`` is ``80``, both of which would silently
    bypass the agent's intent. JSON has distinct ``true``/``false`` and
    ``80.5`` literals — if the agent meant a port, they'd pass an int.
    """
    if isinstance(port, bool):
        return None, {
            "ok": False,
            "error": f"port must be an integer, got bool ({port!r})",
        }
    if isinstance(port, float):
        return None, {
            "ok": False,
            "error": f"port must be an integer, got float ({port!r})",
        }
    if not isinstance(port, int):
        try:
            return int(port), None  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None, {
                "ok": False,
                "error": f"port must be an integer (got {port!r})",
            }
    return port, None


def _port_bindable(port: int) -> bool:
    """Return True iff the current process can bind ``127.0.0.1:port``.

    Probes with a short-lived non-blocking socket so the MCP transport
    isn't held up by any kernel-level retry. ``PermissionError`` on
    privileged ports (typically < 1024 on Linux/macOS without
    ``CAP_NET_BIND_SERVICE`` / root) surfaces as ``False`` so
    :func:`tool_dev` can return the friendly envelope instead of
    spawning a doomed uvicorn (#559).

    The probe address matches what ``tool_dev`` actually launches
    uvicorn against (``--host 127.0.0.1``) so a successful probe
    really does predict a successful uvicorn bind. Probing on
    ``0.0.0.0`` (the pre-codeql-triage default) would also trip
    ``py/bind-socket-all-network-interfaces`` (#940) without giving
    a more accurate signal, since uvicorn never asks for the
    wildcard interface from this code path.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        sock.bind(("127.0.0.1", port))
    except PermissionError:
        return False
    except OSError:
        # "Address already in use" / any other bind failure isn't a
        # privilege problem — let the caller's idempotency / spawn path
        # decide what to do. Treat as bindable so we don't double-reject.
        return True
    finally:
        sock.close()
    return True


# #755 Lift 2: ``_with_config_error_envelope`` and ``_mcp_load_config``
# are re-exported from ``parbaked.mcp._shared`` so the #760 per-tool
# split has a stable, server-module-free import landing point. Existing
# call sites that decorate with ``@_with_config_error_envelope`` keep
# working byte-identically — only the source of truth moves. Same family
# as #734 / #745 / #746. ``_mcp_load_config`` is re-exported under its
# spec name (the alias makes the lift's intent explicit even though most
# call sites still use ``parbaked.cli._db.load_config``).
from parbaked.mcp._shared import load_config as _mcp_load_config  # noqa: E402,F401

# Back-compat re-export of the pre-#760 ``_no_such_table_response``
# helper name. Lifted to :mod:`parbaked.mcp._shared` (under the public
# name ``no_such_table_response``) so the per-tool files can import it
# without circling back through this module; the leading-underscore
# alias here preserves the legacy import path any existing caller
# relied on.
from parbaked.mcp._shared import (  # noqa: E402
    no_such_table_response as _no_such_table_response,  # noqa: F401
)
from parbaked.mcp._shared import (  # noqa: E402
    with_config_error_envelope as _with_config_error_envelope,  # noqa: F401
)

# --------------------------------------------------------------------- tools
#
# #760: each ``tool_*`` lives in its own per-family file under
# ``parbaked.mcp.tools``. We re-export them here so the legacy
# ``from parbaked.mcp.server import tool_X`` import path keeps working
# byte-identically. The per-tool files reach back into this module
# (``from parbaked.mcp import server as _srv``) at CALL TIME to resolve
# ``_in_parbaked_project`` / ``_outside_project`` / ``subprocess`` /
# ``shutil`` / ``socket`` / ``_port_in_use`` / ``_port_bindable``, which
# keeps test monkeypatches (``monkeypatch.setattr(mcp.subprocess, ...)``,
# etc.) landing on the binding the tool actually reads.
# Re-exports of the constants tests touch via the legacy ``mcp.X`` path
# (``_RESERVED_MODEL_NAMES``, ``_PYDANTIC_RESERVED_FIELD_NAMES``,
# ``_SQLALCHEMY_RESERVED_FIELD_NAMES``) — plus every other module-level
# helper / regex / frozenset that lived in pre-#760 ``server.py`` so
# any external code reaching into the private surface keeps working.
# Each line carries ``noqa: F401`` because the names are re-exported,
# not consumed here.
from parbaked.mcp.tools.add_model import (  # noqa: E402
    _AUTO_IMPORTABLE_BUILTIN_TYPES,  # noqa: F401
    _AUTO_IMPORTABLE_STDLIB_TYPES,  # noqa: F401
    _AUTO_IMPORTABLE_TYPES,  # noqa: F401
    _DUNDER_FIELD_NAME_RE,  # noqa: F401
    _FRAMEWORK_RESERVED_MODEL_NAMES,  # noqa: F401
    _PRIVATE_FIELD_NAME_RE,  # noqa: F401
    _PYDANTIC_RESERVED_FIELD_NAMES,  # noqa: F401
    _RESERVED_AUTO_FIELD_NAMES_GLOBAL,  # noqa: F401
    _RESERVED_AUTO_FIELD_NAMES_PER_USER,  # noqa: F401
    _RESERVED_FIELD_NAMES,  # noqa: F401
    _RESERVED_MODEL_NAMES,  # noqa: F401
    _SAFE_ANNOTATION_NODES,  # noqa: F401
    _SQLALCHEMY_RESERVED_FIELD_NAMES,  # noqa: F401
    _collect_annotation_root_names,  # noqa: F401
    _collect_imported_names,  # noqa: F401
    _collect_top_level_class_names,  # noqa: F401
    _import_insertion_lineno,  # noqa: F401
    _insert_imports,  # noqa: F401
    _is_safe_annotation,  # noqa: F401
    _is_safe_optional_binop,  # noqa: F401
    _reserved_collision,  # noqa: F401
    _top_level_unsupported_annotation,  # noqa: F401
    tool_add_model,
)
from parbaked.mcp.tools.add_route import (  # noqa: E402
    _FASTAPI_OWNED_EXACT,  # noqa: F401
    _reserved_path_collision,  # noqa: F401
    tool_add_route,
)
from parbaked.mcp.tools.admin import tool_admin_signin  # noqa: E402
from parbaked.mcp.tools.deploy import tool_deploy, tool_deploy_status  # noqa: E402
from parbaked.mcp.tools.dev import tool_dev  # noqa: E402
from parbaked.mcp.tools.doctor import tool_doctor  # noqa: E402, F401
from parbaked.mcp.tools.jobs import (  # noqa: E402
    _VALID_JOBS_LIST_STATUSES,  # noqa: F401
    tool_jobs_cancel,
    tool_jobs_list,
    tool_jobs_pause,
    tool_jobs_purge,
    tool_jobs_recurring,
    tool_jobs_resume,
    tool_jobs_retry,
)
from parbaked.mcp.tools.scaffold import tool_eject, tool_scaffold  # noqa: E402
from parbaked.mcp.tools.seed import tool_seed  # noqa: E402
from parbaked.mcp.tools.status import (  # noqa: E402
    tool_admin_bearer,
    tool_email_setup_status,
    tool_status,
)
from parbaked.mcp.tools.users import (  # noqa: E402
    _email_preview_from_buffer,  # noqa: F401
    _mcp_safe_email_transport,  # noqa: F401
    tool_users_approve,
    tool_users_issue_reset,
    tool_users_list,
    tool_users_reject,
    tool_users_show,
)

# --------------------------------------------------------------------- server


def build_server():
    """Construct a FastMCP server registering every tool.

    Lazy-imports the ``mcp`` package so the parbaked kernel install
    stays slim. Raises ``ImportError`` with a clean install hint if the
    optional extra isn't present.
    """
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise ImportError(
            "parbaked MCP server requires the optional ``mcp`` extra. "
            "Install with: pip install 'parbaked[mcp]'"
        ) from exc

    from parbaked import __version__

    # FastMCP itself doesn't take ``version`` as a kwarg in current mcp
    # SDKs — but the low-level Server it wraps (``_mcp_server``) does.
    # Without this, clients see the mcp SDK's own version on Initialize
    # responses, not parbaked's. Set it via the wrapped Server so the
    # protocol surfaces the parbaked release the user installed.
    try:
        server = FastMCP("parbaked", version=__version__)  # type: ignore[call-arg]
    except TypeError:
        # Current mcp SDK: FastMCP signature doesn't accept ``version``.
        # Construct normally, then patch the underlying Server.
        server = FastMCP("parbaked")
        inner = getattr(server, "_mcp_server", None)
        if inner is not None:
            with contextlib.suppress(AttributeError):
                inner.version = __version__

    for name, (description, fn) in TOOLS.items():
        server.tool(name=name, description=description)(fn)

    return server


def _ensure_utf8_stdio() -> None:
    """Reconfigure stdio streams to UTF-8 for standalone ``parbaked-mcp`` under ASCII locales."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower()
        if encoding.replace("-", "") in {"utf8", ""}:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(OSError, ValueError):
            reconfigure(encoding="utf-8", errors="replace")


def _parse_cli_args(argv: list[str] | None = None) -> None:
    """Parse CLI arguments for standalone ``parbaked-mcp`` to match ``parbaked mcp``."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="parbaked-mcp",
        description=(
            "Run the parbaked MCP server (AI tool surface) over stdio. "
            "Equivalent to `parbaked mcp`."
        ),
        allow_abbrev=False,
    )
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return
    if args in (["-h"], ["--help"]):
        parser.print_help()
        raise SystemExit(0)
    parser.error(f"unrecognized arguments: {' '.join(args)}")


def run(argv: list[str] | None = None) -> None:
    """Entry point for ``parbaked-mcp`` and ``parbaked mcp``. Blocks on stdio."""
    _parse_cli_args(argv)
    _ensure_utf8_stdio()
    server = build_server()
    server.run()


# Single source of truth for the MCP tool surface (#263). ``build_server``
# iterates this dict; tests import it to assert the registered set matches.
# Adding a new tool means editing one place — no parallel ``registrations``
# list to keep in sync.
TOOLS: dict[str, tuple[str, Callable[..., dict[str, Any]]]] = {
    "scaffold": ("Scaffold a new parbaked project", tool_scaffold),
    "add_route": ("Generate a routes/*.py file with an empty handler", tool_add_route),
    "add_model": (
        "Append a SQLModel table to models.py. By default (``per_user=True``) "
        "the table is keyed on users.id (per-user side-table convention). "
        "Pass ``per_user=False`` for a global table (#279).",
        tool_add_model,
    ),
    "dev": ("Start the local dev server in the background; returns the URL", tool_dev),
    "status": (
        "Single-screen project state — app config, email mode, deploy "
        "status, migration version, and the NAMES of secrets in "
        ".parbaked.json (never values). Mirrors `parbaked status` (#279).",
        tool_status,
    ),
    "doctor": (
        "Run preflight health checks — SQLite integrity, model-vs-DB "
        "schema drift, disk headroom, secrets, pending migrations, "
        "email config, and Fly readiness. Mirrors `parbaked doctor --json` (#1026).",
        tool_doctor,
    ),
    "seed": (
        "Run the project's idempotent fixture hook. Mirrors `parbaked seed --json`.",
        tool_seed,
    ),
    "users_list": ("Every parbaked user as structured JSON", tool_users_list),
    "users_show": (
        "Look up a single user by email — same fields users_list returns "
        "for that row, plus approved_at / revoked_at lifecycle timestamps "
        "(#279).",
        tool_users_show,
    ),
    "users_approve": ("Approve a pending user by email", tool_users_approve),
    "users_reject": (
        "Reject a user by email — symmetric to users_approve. Idempotent; "
        "returns changed=False if the user is already rejected (#279).",
        tool_users_reject,
    ),
    "users_issue_reset": (
        "Mint a one-shot password-reset URL for a user (mirrors "
        "`parbaked users issue-reset`). The URL carries the reset "
        "token by design — hand it to the user over a trusted "
        "channel. Bound to the user's current password_hash, so any "
        "successful reset invalidates outstanding links (#280).",
        tool_users_issue_reset,
    ),
    "admin_signin": (
        "Mint a one-shot admin sign-in URL — break-glass recovery "
        "(mirrors `parbaked admin signin`). Uses the local JWT "
        "secret + the DB-backed admin nonce (#205) so the link is "
        "genuinely one-shot — first verify burns the nonce, peer "
        "URLs minted off the same prior nonce stop working (#280).",
        tool_admin_signin,
    ),
    "admin_bearer": (
        "Mint an admin Bearer token for `/admin/api/*` — the "
        "canonical programmatic-admin handshake (#562). Returns "
        "the same admin-session JWT the cookie carries; drop it "
        "straight into `Authorization: Bearer <token>` against the "
        "JSON admin API. No HTML CSRF dance, no cookie scraping. "
        "Default TTL 12h; pass `ttl_hours` to shorten. Revoked by "
        "`POST /auth/admin/logout` like any cookie-flow session.",
        tool_admin_bearer,
    ),
    "eject": (
        "Run `parbaked eject` — produce a self-contained "
        "off-boarding export (schema.sql + CSVs + Dockerfile + "
        "fly.toml + .env.example + MANIFEST.md). target_dir "
        "defaults to ./parbaked-export and must stay inside cwd. "
        "Refuses to overwrite a non-empty directory unless it's a "
        "prior parbaked-export or force=True is passed; eject "
        "never rmtrees the target (#290). Returns the artifact "
        "list so the agent can read MANIFEST.md or the CSVs "
        "directly (#280). Use standalone=True for an independent FastAPI runtime.",
        tool_eject,
    ),
    "email_setup_status": ("Report current email transport mode", tool_email_setup_status),
    "deploy_status": ("Whether the project has been deployed to fly.io", tool_deploy_status),
    "deploy": ("Redeploy to fly.io (requires prior `parbaked init`)", tool_deploy),
    "jobs_list": (
        "Every row of the durable job queue (`_parbaked_jobs`) as structured "
        "JSON — id, function_ref, args_json, status, attempts, last_error, "
        "enqueued_at / started_at / completed_at / run_after timestamps. "
        "Mirrors `parbaked jobs list --json` (#308 part 1 / #445). "
        "Companion verbs (#446 / a4): jobs_retry, jobs_cancel, jobs_purge.",
        tool_jobs_list,
    ),
    "jobs_retry": (
        "Reset a terminal-status job back to `pending` with a fresh attempt "
        "budget — for done/failed/cancelled rows. A running row is rejected "
        "(the worker is holding it); a pending row is an idempotent no-op "
        "(returns changed=false). Mirrors `parbaked jobs retry` (#446).",
        tool_jobs_retry,
    ),
    "jobs_cancel": (
        "Mark a `pending` job as `cancelled` so the worker skips it. Only "
        "pending rows are cancellable — anything else is rejected. Cancelled "
        "is a terminal status; the row stays visible in `jobs_list` for "
        "audit. Mirrors `parbaked jobs cancel` (#446).",
        tool_jobs_cancel,
    ),
    "jobs_purge": (
        "Delete terminal-status rows whose `completed_at` is older than "
        "the cutoff. `status` is a comma-separated list of terminal "
        "statuses (default: 'done,failed' — `cancelled` is excluded "
        "unless explicitly named so the audit trail isn't silently "
        "wiped). `older_than` accepts 'Nd' or 'Nh' (default: '7d'). "
        "Returns the deleted-row count. Mirrors `parbaked jobs purge` (#446).",
        tool_jobs_purge,
    ),
    "jobs_recurring": (
        "List recurring job schedules, pause state, and next/last run times (UTC).",
        tool_jobs_recurring,
    ),
    "jobs_pause": (
        "Pause a recurring schedule by key and cancel its pending run; running jobs finish.",
        tool_jobs_pause,
    ),
    "jobs_resume": (
        "Resume a recurring schedule by key at its next future run.",
        tool_jobs_resume,
    ),
}


# Quiet a bunch of unused-import linters that look at the module surface.
# ``contextlib`` is only used inside ``build_server``; ``shutil`` /
# ``socket`` / ``subprocess`` are referenced by the per-tool files via
# ``parbaked.mcp.server`` so test monkeypatches land on the right
# binding (see module docstring).
_ = (contextlib, shutil, socket, subprocess)
