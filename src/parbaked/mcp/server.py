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
"""

from __future__ import annotations

import ast
import contextlib
import functools
import importlib.util
import json
import keyword
import os
import re
import shutil
import socket
import subprocess
import textwrap
import unicodedata
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from parbaked._net import port_in_use as _shared_port_in_use
from parbaked.exceptions import ParbakedConfigError


def _have_mcp() -> bool:
    return importlib.util.find_spec("mcp") is not None


def _in_parbaked_project() -> bool:
    return Path("parbaked.toml").exists()


def _outside_project(cmd_name: str) -> dict[str, Any]:
    """Build the canonical outside-project error envelope (#550).

    Single chokepoint so the MCP tool surface and the CLI ``--json``
    surface emit byte-identical strings for the same ``cmd_name``.
    Pre-#550 every MCP tool inlined ``"not in a parbaked project (no
    parbaked.toml)"`` while the CLI helper said ``"No parbaked.toml
    found. Run `parbaked X` at your project root."`` — same condition,
    two strings, depending on which surface the agent ran. Now both
    surfaces route through :func:`parbaked.cli._project.outside_project_envelope`
    so the wording is drift-free by construction.

    The MCP-only tools (``tool_add_route`` / ``tool_add_model``) use
    a tool-name remediation hint (the rendered string reads
    ``Run `parbaked add_route` at your project root``) — even though
    that's not a literal CLI command, the format conveys the same
    "be in a parbaked project root" signal as every other surface.
    """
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
    """Return True iff the current process can bind ``0.0.0.0:port``.

    Probes with a short-lived non-blocking socket so the MCP transport
    isn't held up by any kernel-level retry. ``PermissionError`` on
    privileged ports (typically < 1024 on Linux/macOS without
    ``CAP_NET_BIND_SERVICE`` / root) surfaces as ``False`` so
    :func:`tool_dev` can return the friendly envelope instead of
    spawning a doomed uvicorn (#559).
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        sock.bind(("0.0.0.0", port))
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


def _with_config_error_envelope(
    fn: Callable[..., dict[str, Any]],
) -> Callable[..., dict[str, Any]]:
    """Decorator: translate ``ParbakedConfigError`` into the MCP envelope (#746).

    The 14 MCP tools that call ``load_config()`` (directly, or via
    ``open_engine()`` / ``open_session()``) used to let
    ``ParbakedConfigError`` propagate when a ``PARBAKED_*`` env var was
    malformed (e.g. ``PARBAKED_ENV=prod`` — only ``"dev"`` / ``"prod"``
    are valid, ``"prod"`` is the typo). The MCP framework then wrapped
    that as a generic ``ToolError``, breaking the standard envelope
    contract ``{"ok": false, "error": "..."}`` every other failure path
    surfaces.

    #734 closed the same gap for the CLI verbs by wrapping ``app()`` in
    a top-level ``ParbakedConfigError`` catch in ``cli_entry()``. This
    decorator is the MCP-side equivalent — applied to each of the 14
    affected tools so a bad env var surfaces as a structured envelope
    instead of a ``ToolError`` leak.

    ``ParbakedConfigError`` already formats the friendly
    ``PARBAKED_<UPPER>='value': reason`` message (see #678 /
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


# --------------------------------------------------------------------- tools


def tool_scaffold(name: str, parent: str = ".") -> dict[str, Any]:
    """``parbaked new`` over RPC. Creates a kernel-style project tree.

    Reuses ``_validate_app_name`` (#155) so agent-driven scaffolds get
    the same conservative-safe-everywhere subset as the CLI: lowercase,
    leading letter, letters/digits/hyphens only, no trailing hyphen.
    Returns a structured ``{"ok": False, "error": ...}`` on a bad
    name rather than raising — agents handle JSON, not Python
    exceptions.
    """
    import typer as _typer

    from parbaked.cli.main import _validate_app_name
    from parbaked.operations.scaffold import scaffold_project

    # #661: type-guard ``name`` up front. Pre-fix, ``tool_scaffold(None)``
    # / ``tool_scaffold(42)`` leaked raw ``TypeError`` from ``len(name)``
    # instead of the standard envelope (same #642 family).
    if not isinstance(name, str):
        return {
            "ok": False,
            "error": f"name must be a str, got {type(name).__name__}",
        }
    if not isinstance(parent, str):
        return {
            "ok": False,
            "error": f"parent must be a str, got {type(parent).__name__}",
        }
    # #693: control-char + long-path guards on ``parent`` BEFORE any
    # filesystem write. Same family as #683 (NUL byte / control chars)
    # and #641 / #648 (path-length). Pre-fix, ``tool_scaffold(parent=
    # "dir\\x00bad")`` succeeded and materialised a literal NUL-byte
    # directory on disk; ``parent="a"*300`` leaked raw ``OSError`` from
    # the OS-level filename limit. Mirror the ``tool_eject`` (#683)
    # control-char guard and the ``tool_add_route`` (#641 / #648)
    # length cap.
    if any(ord(c) < 0x20 or c == "\x7f" for c in parent):
        return {
            "ok": False,
            "error": (
                "parent must not contain NUL bytes or other ASCII "
                "control characters"
            ),
        }
    # #714: surrogate-codepoint guard. A surrogate (U+D800–U+DFFF) is a
    # valid Python str but invalid UTF-8 — encoding to bytes for the
    # filesystem write raises raw ``UnicodeEncodeError`` past the MCP
    # envelope contract. Same family as #683 (NUL byte) / #693 (control
    # chars).
    if any(0xD800 <= ord(c) <= 0xDFFF for c in parent):
        return {
            "ok": False,
            "error": "parent contains surrogate codepoints (not valid UTF-8)",
        }
    # #715: reject Unicode format / control chars (categories Cf / Cc).
    # Same family as #604 (app_name): bidi overrides (U+202E), zero-
    # width spaces (U+200B), BOM (U+FEFF) are invisible-but-present
    # codepoints that produce spoofable directory names on disk. ``Cc``
    # overlaps the ASCII control-char check above for codepoints < 0x80;
    # the explicit category check catches the non-ASCII range (U+0080+)
    # plus every ``Cf`` codepoint. Normal Unicode (e.g. ``café``) stays
    # accepted on filesystem args — only format / control categories are
    # rejected.
    for ch in parent:
        if unicodedata.category(ch) in {"Cf", "Cc"}:
            return {
                "ok": False,
                "error": (
                    "parent must not contain Unicode format or control "
                    "characters (e.g. U+202E right-to-left override, "
                    "U+200B zero-width space) — they produce spoofable "
                    f"directory names. Got codepoint U+{ord(ch):04X}."
                ),
            }
    if len(parent) > 240:
        return {
            "ok": False,
            "error": f"parent too long: {len(parent)} chars (max 240)",
        }
    # #714: same surrogate guard on ``name`` — the project name is also
    # used in filesystem writes (the target directory + template renders).
    if any(0xD800 <= ord(c) <= 0xDFFF for c in name):
        return {
            "ok": False,
            "error": "name contains surrogate codepoints (not valid UTF-8)",
        }
    # Cap project name length up front (#580). Pre-fix, a 200-char name
    # passed every regex check and produced a directory tree no one
    # would want to maintain; matches the conservative PyPI/uv
    # package-name limit (64 chars).
    if len(name) > 64:
        return {
            "ok": False,
            "error": (
                f"project name must be <= 64 characters (got {len(name)})"
            ),
            "name": name,
        }
    try:
        _validate_app_name(name)
    except _typer.BadParameter as exc:
        return {"ok": False, "error": str(exc), "name": name}
    parent_path = Path(parent).expanduser().resolve()
    cwd = Path.cwd().resolve()
    if not (parent_path == cwd or parent_path.is_relative_to(cwd)):
        return {
            "ok": False,
            "error": "scaffold parent must be inside the current working directory",
        }
    target = parent_path / name
    if target.exists():
        return {
            "ok": False,
            "error": f"directory {target} already exists",
            "path": str(target),
        }

    target.mkdir(parents=True)
    # Shared with the CLI ``new`` command (#188 item 3, #228) — one
    # implementation of the rename map / .tpl stripping / template render
    # lives in ``parbaked.operations.scaffold.scaffold_project``.
    scaffold_project(target, name)

    return {
        "ok": True,
        "path": str(target),
        "next": [
            f"cd {target}",
            "parbaked dev",
            "open http://localhost:8000/auth/admin (login: admin, password in terminal)",
        ],
    }


#: Path prefixes parbaked (or FastAPI under parbaked's control) owns —
#: ``tool_add_route`` refuses any consumer path that overlaps. Mirrors
#: ``runtime._collides_with_parbaked`` PLUS the FastAPI-owned ``/docs``,
#: ``/redoc``, ``/openapi.json`` triple (which the runtime's collision
#: check picks up dynamically from ``app.routes`` — same set, but
#: hand-pinned here so the MCP tool doesn't need a live FastAPI
#: instance to know what's reserved). Same source-of-truth shape as
#: ``_RESERVED_MODEL_NAMES`` (#484/#507).
#:
#: Two reservation shapes:
#:   * ``_RESERVED_EXACT`` — exact-match paths. ``/health``, ``/docs``,
#:     etc. — the consumer can't claim these exact strings.
#:   * ``_RESERVED_PREFIXES`` — subtree-reserved paths. Anything under
#:     ``/auth/`` (including the bare ``/auth``) belongs to parbaked;
#:     same for ``/admin/`` (HTML admin) and ``/admin/api/``.
#:
#: Closes #521 (``/auth/*`` + ``/health``) and #530 (``/docs`` /
#: ``/redoc``) — both bugs were the MCP tool's reserved-set drifting
#: narrower than the runtime's.
_RESERVED_EXACT = frozenset({
    "/auth",
    "/admin",
    "/admin/api",
    "/health",
    "/docs",
    "/redoc",
    "/openapi.json",
})
_RESERVED_PREFIXES = ("/auth/", "/admin/", "/admin/api/")


def _reserved_path_collision(path: str) -> str | None:
    """Return a reservation label if ``path`` collides with one parbaked
    (or FastAPI under parbaked) owns, else ``None``.

    Exact-match paths return themselves (``"/health"``). Subtree
    matches return the prefix glob (``"/auth/*"``) so the error message
    can name the rule, not just one offending leaf.

    Case-fold the candidate before comparing (#602): URL routing is
    case-sensitive at the HTTP layer, but the consumer-route case
    collision lesson from #584 applies here too — an agent that writes
    ``/Auth`` or ``/Health`` is almost certainly trying to shadow the
    parbaked-owned subtree, and on case-insensitive filesystems the
    generated file collides with parbaked's own routes/auth/* on disk.
    Reserved names are ASCII-only, so ``casefold()`` and ``lower()``
    are equivalent — pick ``casefold()`` to mirror the #584 pattern.
    """
    candidate = path.casefold()
    if candidate in _RESERVED_EXACT:
        return candidate
    for prefix in _RESERVED_PREFIXES:
        if candidate.startswith(prefix):
            return prefix.rstrip("/") + "/*"
    return None


def tool_add_route(
    path: str,
    requires_auth: bool = False,
    http_method: str = "get",
) -> dict[str, Any]:
    """Create a routes/*.py file from ``path``. The handler body is a
    placeholder the agent fills in by editing the file.

    Supported methods: GET, POST, PUT, PATCH, DELETE (OPTIONS / HEAD are
    derived automatically by FastAPI).
    """
    if not _in_parbaked_project():
        return _outside_project('add_route')
    # #661: type-guard ``path`` up front. Pre-fix, ``tool_add_route(None)``
    # / ``tool_add_route(42)`` / ``tool_add_route([])`` leaked raw
    # ``AttributeError`` from ``path.startswith("/")`` instead of the
    # standard envelope (same #642 family).
    if not isinstance(path, str):
        return {
            "ok": False,
            "error": f"path must be a str, got {type(path).__name__}",
        }
    if not isinstance(http_method, str):
        return {
            "ok": False,
            "error": (
                f"http_method must be a str, got {type(http_method).__name__}"
            ),
        }
    # #695: type-guard ``requires_auth`` BEFORE the filesystem write below.
    # Pre-fix, ``tool_add_route("/x", requires_auth=None)`` (and 42 / "true"
    # / []) was silently truthy-coerced — the route file materialised with
    # the wrong auth body (anonymous handler when the agent meant
    # ``Depends(current_user)``, or vice versa) and the bug only surfaced
    # at request time. Same #601 family as ``_coerce_port`` — reject
    # non-bool inputs explicitly rather than ride Python's truthiness.
    if not isinstance(requires_auth, bool):
        return {
            "ok": False,
            "error": (
                f"requires_auth must be a bool, got "
                f"{type(requires_auth).__name__}"
            ),
        }
    if not path.startswith("/"):
        return {"ok": False, "error": "path must start with /"}
    # Reject consecutive-slash runs (#581). Pre-fix, ``/foo//bar`` was
    # silently collapsed by ``strip("/").split("/")`` filtering empties
    # — the file landed at ``routes/foo/bar.py`` alongside any existing
    # ``/foo`` leaf, with a ``mounted_at`` the operator didn't ask for.
    # Explicit rejection beats silent collapse; the operator picks a
    # path they meant.
    if re.search(r"//", path):
        return {
            "ok": False,
            "error": (
                f"path {path!r} contains consecutive slashes; "
                "use a single '/' between segments"
            ),
        }
    method = http_method.lower()
    if method not in {"get", "post", "put", "patch", "delete"}:
        return {"ok": False, "error": f"unsupported http_method {http_method!r}"}

    # /foo/bar → routes/foo/bar.py
    parts = [p for p in path.strip("/").split("/") if p]
    if any(p == ".." for p in parts):
        return {
            "ok": False,
            "error": "route path must stay inside routes/ (no '..' components)",
        }

    # Refuse parbaked/FastAPI-reserved paths up front (#521, #530). The
    # runtime's collision check would catch these too — but only at
    # next ``parbaked dev`` boot, by which point the file's been written
    # and the agent's already moved on. Same write-then-fail UX shape
    # ``_reserved_collision`` closes for ``add_model`` (#484/#507).
    #
    # Check against the NORMALISED form (``/`` + ``/``-joined parts) so
    # trailing-slash variants don't bypass the reserved set. Pre-fix
    # Devin caught: ``/docs/`` slipped through because the raw input
    # didn't match ``"/docs"`` in ``_RESERVED_EXACT`` (trailing-slash
    # mismatch) and didn't start with any ``_RESERVED_PREFIXES``
    # (which are ``/auth/``, ``/admin/``, ``/admin/api/``). After
    # normalisation it's ``["docs"]`` → mounts at ``/docs`` and
    # collides with FastAPI's Swagger UI. Normalise first so the
    # reservation check sees the same shape the file system will.
    normalised_path = "/" + "/".join(parts) if parts else "/"
    offender = _reserved_path_collision(normalised_path)
    if offender is not None:
        return {
            "ok": False,
            "error": (
                f"path {path!r} is reserved by parbaked (or FastAPI); "
                f"pick a different path (collides with {offender!r})"
            ),
        }

    # Leading-underscore segments map to filenames the runtime's route
    # discovery skips (``runtime.py:189`` — ``if
    # file_path.name.startswith("_"): continue``). The runtime skips
    # files based on the LEAF filename only — intermediate directory
    # names with a leading underscore are perfectly fine. Pre-fix
    # Devin caught: ``/_hidden/foo`` was being rejected by the tool
    # even though ``routes/_hidden/foo.py`` (leaf ``foo.py``, no
    # underscore prefix) would actually mount cleanly. Only the LAST
    # segment (which becomes the filename) triggers the rejection
    # (#525, #534).
    if parts and parts[-1].startswith("_"):
        return {
            "ok": False,
            "error": (
                "leading-underscore route filenames are reserved "
                f"(route file {parts[-1]!r}.py would be skipped by the "
                "runtime's autoloader); pick a non-underscore final "
                "path segment"
            ),
        }
    # Root path has no slot in the autoloader's filename convention
    # (#416): ``routes/index.py`` mounts at prefix ``""`` and the
    # generated ``@router.get("")`` then trips FastAPI's "Prefix and
    # path cannot be both empty" guard on the next ``parbaked dev``
    # boot. The SPA fallback (``web/index.html``) already covers ``/``
    # — point the agent there instead of writing a file that crashes
    # boot. Also catches ``//`` / ``///`` and anything else that
    # ``strip("/").split("/")`` collapses to no segments.
    if not parts:
        return {
            "ok": False,
            "error": (
                "Cannot add a route at '/'. The SPA fallback "
                "(web/index.html) already serves '/'. Edit "
                "web/index.html for the homepage, or pick a path "
                "like '/api/foo'."
            ),
        }
    # ``/index`` (and ``/api/index``, etc.) would write a file the
    # autoloader's ``_path_to_prefix`` strips ``index`` from to derive
    # the URL prefix — so a path like ``/index`` ends up mounted at
    # ``/`` (the same crash the root-path rejection above is preventing),
    # and ``/api/index`` ends up mounted at ``/api`` (the response's
    # ``mounted_at`` field would lie). Reject any trailing ``index``
    # segment up front so the operator picks a leaf name that produces
    # an accurate mount (Devin caught this — #416 review).
    if parts[-1] == "index":
        mounted_at = "/" if len(parts) == 1 else "/" + "/".join(parts[:-1])
        return {
            "ok": False,
            "error": (
                f"Cannot add a route ending in '/index' (got '{path}'). "
                "The autoloader strips trailing 'index' from filenames, "
                f"so the file would mount at '{mounted_at}', not the "
                "path you typed. Pick a different leaf name (e.g. "
                "'home', 'main') or write the route file by hand."
            ),
        }
    # #641: cap segment length BEFORE the filesystem write. Pre-fix, a
    # segment ≥255 chars tripped the OS-level filename limit and the
    # tool raised raw ``OSError`` instead of returning the standard
    # ``{ok: False, error: ...}`` envelope. 100 is generous (the OS
    # limit is 255) but route names that long are pathological.
    for segment in parts:
        if len(segment) > 100:
            return {
                "ok": False,
                "error": (
                    f"path segment too long: {len(segment)} chars "
                    "(max 100)"
                ),
            }
    # Total path length cap (#648). Per-segment cap alone leaves
    # many-short-segments bypass open (e.g. 50 × 80-char segments
    # individually pass but jointly bust PATH_MAX on disk write).
    total_len = sum(len(s) for s in parts) + len(parts)
    if total_len > 240:
        return {
            "ok": False,
            "error": (
                f"path too long: {total_len} chars (max 240)"
            ),
        }

    # Each segment must be a valid Python module name — the autoloader
    # imports route files via ``importlib`` and derives module names
    # from path segments. Reject ``/?bad``, ``/foo bar``, ``/foo.bar``
    # etc. up front so an agent typo doesn't leave a file on disk that
    # ``parbaked dev`` then refuses to import (#416).
    for segment in parts:
        if not segment.isidentifier() or keyword.iskeyword(segment):
            # #644: a path-param segment (``/board/{user_id}``) fails
            # ``isidentifier`` on the curly braces. The bare "not a
            # valid Python identifier" reply leaves an agent stuck —
            # the typo-style remediation doesn't apply. Surface the
            # actual remediation: edit the generated route file by
            # hand. Stay narrow — only fire when the rejected segment
            # actually carries curly braces; everything else keeps the
            # original wording.
            if "{" in segment or "}" in segment:
                return {
                    "ok": False,
                    "error": (
                        f"route path segment {segment!r} is not a valid "
                        "Python identifier. Path parameters are not "
                        "supported by tool_add_route — add them manually "
                        "to the generated route file (e.g. edit "
                        "routes/board.py and change @router.get('/board') "
                        "to @router.get('/board/{user_id}'), then add a "
                        "user_id parameter to the handler)."
                    ),
                }
            return {
                "ok": False,
                "error": (
                    f"route path segment {segment!r} is not a valid "
                    "Python identifier — the autoloader derives "
                    "module names from path segments. Use letters, "
                    "digits, and underscores; no leading digit; not "
                    "a reserved keyword."
                ),
            }
    routes_dir = Path("routes").resolve()
    rel = Path("routes") / Path(*parts[:-1]) / f"{parts[-1]}.py"

    # Defence-in-depth: resolve and confirm the target stays inside routes/.
    # Catches absolute paths, symlinks, and any traversal we missed above.
    target_abs = (routes_dir.parent / rel).resolve()
    if not (target_abs == routes_dir or target_abs.is_relative_to(routes_dir)):
        return {
            "ok": False,
            "error": "route path must stay inside routes/",
        }

    # Case-insensitive collision check (#584). macOS's default HFS+ /
    # APFS-case-insensitive filesystem silently overwrites a file when
    # the new name only differs in case, hiding the collision until
    # Linux CI (case-sensitive ext4) cheerfully writes both files and
    # the autoloader registers two modules at colliding URL prefixes.
    # Enumerate the existing routes leaf directory case-insensitively
    # rather than guessing the FS sensitivity. Runs BEFORE the
    # ``rel.exists()`` check so the case-collision error fires even on
    # case-insensitive filesystems where ``exists()`` already returns
    # True for the differently-cased neighbour.
    leaf_name = f"{parts[-1]}.py".casefold()
    leaf_dir = rel.parent
    if leaf_dir.exists():
        for existing in os.listdir(leaf_dir):
            if existing.casefold() == leaf_name and existing != rel.name:
                return {
                    "ok": False,
                    "error": (
                        f"a route file already exists at "
                        f"{leaf_dir / existing!s} that matches "
                        f"{rel.name!r} case-insensitively; "
                        "pick a different name to stay portable "
                        "across case-sensitive filesystems"
                    ),
                }

    if rel.exists():
        return {"ok": False, "error": f"a route already exists at {path!r}"}

    rel.parent.mkdir(parents=True, exist_ok=True)

    if requires_auth:
        body = textwrap.dedent(f'''\
            """Generated by parbaked MCP server."""

            from fastapi import APIRouter, Depends
            from parbaked import current_user

            router = APIRouter()


            @router.{method}("")
            def handler(user = Depends(current_user)):
                # TODO: fill in the handler body
                return {{"email": user.email}}
            ''')
    else:
        body = textwrap.dedent(f'''\
            """Generated by parbaked MCP server."""

            from fastapi import APIRouter

            router = APIRouter()


            @router.{method}("")
            def handler():
                # TODO: fill in the handler body
                return {{"ok": True}}
            ''')

    rel.write_text(body)
    # Compute ``mounted_at`` from the parsed segments — mirrors
    # ``runtime._path_to_prefix`` — instead of echoing ``path``. Pre-fix
    # the response echoed the input verbatim, so an agent typing
    # ``/api//foo`` got back ``mounted_at: "/api//foo"`` even though the
    # runtime actually mounts it at ``/api/foo`` (the double slash is
    # collapsed by ``strip("/").split("/")`` filtering empties).
    # Likewise ``"/foo/"`` would echo with the trailing slash while the
    # runtime mounts at ``/foo``. See #525 sub-bug B — same drift the
    # ``/index`` rejection above closes for the leading-segment case.
    mounted_at = "/" + "/".join(parts)
    return {
        "ok": True,
        "file": str(rel),
        "mounted_at": mounted_at,
        "method": method.upper(),
        "requires_auth": requires_auth,
    }


_SAFE_ANNOTATION_NODES: tuple[type[ast.AST], ...] = (
    ast.Name,
    ast.Subscript,
    ast.Attribute,
    ast.Constant,
    ast.BinOp,
    ast.BitOr,  # the operator inside `X | Y`
    ast.Tuple,
    ast.Load,
)


def _is_safe_annotation(value: str) -> bool:
    """Return True iff ``value`` parses as a pure type annotation.

    Anything that could execute code at import time — function calls,
    imports, decorators, multi-statement payloads — is rejected. This
    is the gate that blocks #149's RCE (a field value of ``"str; import
    os; os.system('...')"`` would otherwise be written verbatim into
    ``models.py`` and run on next boot).
    """
    try:
        tree = ast.parse(f"x: {value}", mode="exec")
    except SyntaxError:
        return False
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.AnnAssign):
        return False
    annotation = tree.body[0].annotation
    return all(
        isinstance(node, _SAFE_ANNOTATION_NODES) for node in ast.walk(annotation)
    )


# Field names ``tool_add_model`` auto-generates on every per-user class:
# ``id`` is the primary key for both per_user=True and per_user=False
# tables; ``user_id`` is the foreign-key column added on per_user=True
# only. A consumer-supplied field with the same name slips past the
# isidentifier check, gets written verbatim into ``models.py``, and
# Python's class-body "last definition wins" silently overrides the
# auto-generated primary-key / foreign-key column (#522). Same family
# as the #484 reserved-class-name guard — except this fires on the
# *column* axis.
_RESERVED_AUTO_FIELD_NAMES_PER_USER = frozenset({"id", "user_id"})
_RESERVED_AUTO_FIELD_NAMES_GLOBAL = frozenset({"id"})


# Names Pydantic v2 / SQLModel reserve on the BaseModel surface. Using
# any of these as a SQLModel column name makes ``import models`` crash
# at the class-construction step with ``PydanticUserError`` — the
# isidentifier check let them through pre-#523. Stay narrow: only the
# ``model_*`` attributes Pydantic v2 ships on every BaseModel subclass.
# A consumer who wants a literal ``config`` column is fine — only the
# specific ``model_config`` / ``model_fields`` / etc. set collides.
# Derived dynamically from ``dir(BaseModel)`` so the set auto-tracks
# future Pydantic releases that add new ``model_*`` attributes (#558).
_PYDANTIC_RESERVED_FIELD_NAMES = frozenset(
    name for name in dir(BaseModel) if name.startswith("model_")
)

# #599: SQLAlchemy / SQLModel reserve their own class-level attributes
# on every ``DeclarativeBase`` subclass — ``metadata`` is the registry
# the ORM walks to discover tables; ``__tablename__`` / ``__table__`` /
# ``__mapper__`` / ``__table_args__`` are the SQLAlchemy mapping hooks;
# ``registry`` is the central type registry. A consumer-supplied field
# with any of these names shadows the class-level attribute and crashes
# ``import models`` with ``sqlalchemy.exc.InvalidRequestError`` (or
# silently breaks the mapper). Same family as the #523/#558
# Pydantic-reserved guard — except the source of the collision is the
# *SQLAlchemy* half of SQLModel's parentage rather than the Pydantic
# half. Hand-pinned because these attributes are stable across SQLModel
# / SQLAlchemy minor versions, unlike Pydantic's ``model_*`` prefix.
_SQLALCHEMY_RESERVED_FIELD_NAMES = frozenset({
    "metadata",
    "registry",
    "__tablename__",
    "__table__",
    "__mapper__",
    "__table_args__",
    "__abstract__",
    # #612: SQLAlchemy private state names that the metaclass silently
    # swallows at class construction. Worse than #599's crash: the field
    # vanishes from the class body, ``CREATE TABLE`` runs without the
    # column, and any consumer write to ``obj._sa_instance_state`` then
    # corrupts the ORM's session-tracking machinery.
    "_sa_instance_state",
    "_sa_class_manager",
    "_sa_registry",
})

# #612: Python dunder names (``__init__`` / ``__init_subclass__`` /
# ``__class_getitem__`` / ``__set_name__`` / etc.) are class-protocol
# hooks the metaclass silently absorbs at class construction — they
# never become columns. Reject the whole ``__*__`` pattern with a regex
# so any future dunder is caught without enumerating each one.
_DUNDER_FIELD_NAME_RE = re.compile(r"^__\w+__$")

# #617: single-leading-underscore names (``_internal`` / ``_cache`` /
# ``_state`` / etc.) are the conventional Python "private" idiom and
# Pydantic v2 treats them as ``PrivateAttr`` — the metaclass silently
# swallows them at class construction so they never become SQLModel
# columns. Same byte-identical failure mode as #612's dunder case but
# with a broader trigger surface (single-underscore is the more common
# Python idiom). Trailing-underscore (``foo_`` / ``class_`` / ``type_``)
# is a legitimate idiom for sidestepping keyword/builtin collisions and
# stays accepted — this regex only matches a LEADING single underscore.
_PRIVATE_FIELD_NAME_RE = re.compile(r"^_[^_]")

# Combined reserved set used by ``tool_add_model``'s field-name check.
_RESERVED_FIELD_NAMES = (
    _PYDANTIC_RESERVED_FIELD_NAMES | _SQLALCHEMY_RESERVED_FIELD_NAMES
)


# Names ``tool_add_model`` is willing to write into a field annotation
# without crashing the resulting ``models.py`` on import. Two sources:
#
#   1. Python built-ins that don't need an import.
#   2. Names the per-class template already pulls in (``UUID`` from
#      ``uuid``, ``datetime`` from ``datetime`` — the latter added on
#      demand when a field references it).
#
# Anything outside this set is rejected by #524 with a structured error
# pointing the agent at the supported set. The trade-off is documented
# in the rejection message itself: it's stricter than ideal (a real
# project will eventually want ``Decimal`` / ``date`` / a custom enum),
# but the alternative is writing a class body that crashes on the next
# ``parbaked dev`` reload with ``NameError``. Hand-editing ``models.py``
# is the documented escape hatch.
_AUTO_IMPORTABLE_BUILTIN_TYPES = frozenset({
    "str",
    "int",
    "float",
    "bool",
    "bytes",
    # #623: ``list`` / ``dict`` / ``tuple`` / ``set`` (and their generics)
    # are deliberately omitted. SQLAlchemy's column-type inference has no
    # mapping for raw Python containers and the next ``parbaked dev``
    # boot crashes with ``ValueError: <class 'list'> has no matching
    # SQLAlchemy type`` — same write-then-fail family as #524 / #522 /
    # #617. Hand-editing ``models.py`` with a ``sa_column=Column(JSON)``
    # is the documented escape hatch.
})
_AUTO_IMPORTABLE_STDLIB_TYPES: dict[str, str] = {
    "UUID": "from uuid import UUID",
    "datetime": "from datetime import datetime",
}
_AUTO_IMPORTABLE_TYPES = (
    _AUTO_IMPORTABLE_BUILTIN_TYPES | _AUTO_IMPORTABLE_STDLIB_TYPES.keys()
)


def _collect_annotation_root_names(value: str) -> set[str]:
    """Return the set of root identifier names referenced by ``value``.

    Walks the annotation AST and returns the leftmost ``ast.Name`` of
    every name / attribute chain — ``datetime.datetime`` → ``datetime``,
    ``dict[str, int]`` → ``{dict, str, int}``, ``int | None`` →
    ``{int}`` (``None`` is an ``ast.Constant``, not a Name). Callers
    diff this against ``_AUTO_IMPORTABLE_TYPES`` to decide whether the
    rendered ``models.py`` will have every name it references at module
    scope. Assumes the annotation already passed
    :func:`_is_safe_annotation` — a malformed input returns the empty
    set.
    """
    try:
        tree = ast.parse(f"x: {value}", mode="exec")
    except SyntaxError:
        return set()
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.AnnAssign):
        return set()
    names: set[str] = set()
    for node in ast.walk(tree.body[0].annotation):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            # Walk down to the leftmost Name in chains like
            # ``datetime.datetime`` or ``a.b.c`` — that's the only one
            # that needs a module-scope import.
            inner: ast.AST = node
            while isinstance(inner, ast.Attribute):
                inner = inner.value
            if isinstance(inner, ast.Name):
                names.add(inner.id)
    return names


def _top_level_unsupported_annotation(value: str) -> str | None:
    """Detect top-level annotation shapes that slip past the root-name walker.

    #635: ``_collect_annotation_root_names`` resolves dotted chains
    (``datetime.datetime``, ``str.__class__``) to their leftmost
    ``ast.Name`` — so both pass the auto-import allow-list. They still
    crash the next boot: ``from datetime import datetime`` shadows the
    module, so ``datetime.datetime`` becomes a ``type`` object that has
    no SQLAlchemy mapping; ``str.__class__`` resolves to ``type`` too.
    Top-level ``ast.Tuple`` (``"(str, int)"``) lands in ``models.py``
    as a literal tuple annotation, which SQLModel rejects at class
    construction.

    #640: same enumeration discipline, wider. ``ast.Constant`` at the
    top level (``"42"``, ``'"hello"'``) yields zero ``ast.Name`` nodes,
    so the root-name walker returns an empty set and the validator
    passes; the literal constant lands in ``models.py`` and the next
    boot crashes with SQLAlchemy's "no matching SQLAlchemy type" /
    invalid-annotation error. ``ast.Subscript`` at the top level is
    also rejected outright: since #623 dropped ``list`` / ``dict`` /
    ``tuple`` / ``set`` from the auto-import set, no remaining
    auto-importable type (``str``, ``int``, ``UUID``, ``datetime``…)
    is meaningfully subscriptable — ``int[str]`` and friends are
    pathological and crash the next boot.

    #660: multi-type ``ast.BinOp`` unions (``"str|int"``,
    ``"str|int|None"``) are the PEP 604 union-syntax form. The root-
    name walker resolves each side to its leftmost ``ast.Name`` — both
    ``str`` and ``int`` are in the auto-import set — so the validator
    passed and the literal union landed in ``models.py``. SQLModel has
    no column-type inference for a bare ``X | Y`` multi-type union at
    class construction, so the next ``parbaked dev`` boot crashed with
    the same write-then-fail shape as #635 / #640. The single-Name +
    ``None`` form (``"int | None"``) is the supported nullable-column
    idiom and is allowed through — only multi-Name unions are rejected.

    None of these node shapes are auto-importable in the sense
    parbaked promises, so return the offending source so the caller
    can surface it in the same "not in auto-imported set" envelope
    used by #524 / #623 / #635.
    """
    try:
        tree = ast.parse(f"x: {value}", mode="exec")
    except SyntaxError:
        return None
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.AnnAssign):
        return None
    annotation = tree.body[0].annotation
    if isinstance(
        annotation,
        (ast.Attribute, ast.Tuple, ast.Constant, ast.Subscript),
    ):
        return ast.unparse(annotation)
    if isinstance(annotation, ast.BinOp) and not _is_safe_optional_binop(
        annotation
    ):
        return ast.unparse(annotation)
    return None


def _is_safe_optional_binop(node: ast.BinOp) -> bool:
    """Return True iff ``node`` is the supported ``X | None`` nullable
    idiom — a single ``ast.Name`` on one side and ``Constant(None)`` on
    the other. Anything else (``str | int``, ``str | int | None``, …)
    is a multi-type union that SQLModel can't infer a column type for
    and #660 rejects.
    """
    if not isinstance(node.op, ast.BitOr):
        return False
    left, right = node.left, node.right
    name_side: ast.AST
    none_side: ast.AST
    # Either side may carry the ``None`` constant.
    if isinstance(right, ast.Constant) and right.value is None:
        name_side, none_side = left, right
    elif isinstance(left, ast.Constant) and left.value is None:
        name_side, none_side = right, left
    else:
        return False
    # Reject the chained form ``X | Y | None`` — the non-None side must
    # be a bare ``ast.Name`` (a nested BinOp here means a multi-type
    # union dressed as Optional).
    return isinstance(name_side, ast.Name) and isinstance(none_side, ast.Constant)


def _collect_top_level_class_names(source: str) -> set[str]:
    """Return the set of top-level class names defined in ``source``.

    Used by :func:`tool_add_model` to refuse appending a second
    ``class Note(SQLModel, ...):`` when ``models.py`` already defines a
    ``Note`` — calling ``add_model`` twice with the same name used to
    silently produce two class blocks, and the next ``parbaked dev``
    boot crashed with SQLAlchemy's class-registry collision error
    (#415). Mirrors the AST-walk precedent set by #301 for import
    deduplication: a string-match check would false-positive on a
    commented example block.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    return {node.name for node in tree.body if isinstance(node, ast.ClassDef)}


# SQLModel classes parbaked owns. ``tool_add_model`` refuses to write a
# class named anything in this set — case-insensitive, because SQLModel
# derives ``__tablename__`` from the class name lowered, and a consumer
# ``class user(SQLModel, ...)`` collides with the kernel's ``User`` at
# ``__tablename__ = 'user'`` against the kernel's ``'users'`` row of the
# same SQLAlchemy registry. The "consumer name lower-cases to kernel
# table" footgun #484 documents (``User.query()`` resolves to whichever
# class imported first) shows up even when the table names don't
# overlap: the SQLModel **class registry** is keyed on the unqualified
# class name, and a duplicate there silently shadows.
#
# Membership covers every parbaked-owned SQLModel that's currently in
# the kernel's metadata at boot:
#   - ``User`` / ``UserStatus`` — ``parbaked.auth.models`` (UserStatus
#     is the StrEnum, not a table, but its lowered name still collides
#     in the registry).
#   - ``SchemaVersion`` — migration bookkeeping.
#   - ``AdminSigninNonce`` / ``AdminRevocation`` — admin-magic-link +
#     JWT-revocation tables (``parbaked.auth.models``).
#   - ``JobRecord`` — background-job queue (``parbaked.queue``).
#
# Tests pin the full set so a future kernel-owned SQLModel can't slip
# past this guard.
_RESERVED_MODEL_NAMES = frozenset({
    "User",
    "UserStatus",
    "SchemaVersion",
    "AdminSigninNonce",
    "AdminRevocation",
    "JobRecord",
})


def _reserved_collision(name: str) -> str | None:
    """Return the reserved class name ``name`` collides with, or ``None``.

    Match is case-insensitive: ``user``, ``USER``, ``uSer`` all collide
    with ``User`` because SQLModel lowercases the class name to derive
    ``__tablename__`` and the SQLAlchemy registry keys on the bare
    class name. See ``_RESERVED_MODEL_NAMES`` for the rationale.
    """
    lowered = name.lower()
    for reserved in _RESERVED_MODEL_NAMES:
        if reserved.lower() == lowered:
            return reserved
    return None


def _collect_imported_names(source: str) -> set[str]:
    """Return the set of names brought into module scope by top-level imports.

    Walks the AST instead of grepping the source — a commented example
    block (``# from sqlmodel import Field, SQLModel``) used to fool the
    string-based check in ``tool_add_model``, leaving the freshly
    written ``class Note(SQLModel, ...)`` with no real import for
    ``SQLModel`` / ``Field`` / ``UUID`` and crashing the dev server on
    reload (#301).

    Imports inside ``if TYPE_CHECKING:`` blocks or function bodies are
    ignored — those don't satisfy runtime references. A malformed file
    (un-parseable Python) returns an empty set, so the caller treats
    every needed name as missing and prepends fresh imports.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.asname or alias.name)
    return names


def _import_insertion_lineno(source: str) -> int:
    """Return the 1-based line *after* which new imports should be inserted.

    The convention is "below the module docstring and any existing
    top-level imports, above the first real statement". Returns 0 if
    nothing in the file precedes the first non-import statement, which
    callers interpret as "prepend at top of file".
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return 0
    anchor = 0
    for node in tree.body:
        is_string_expr = (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
        if is_string_expr or isinstance(node, (ast.Import, ast.ImportFrom)):
            anchor = node.end_lineno or anchor
        else:
            break
    return anchor


def _insert_imports(source: str, imports: list[str]) -> str:
    """Insert ``imports`` (one per line, already deduped + alphabetised)
    after the module docstring and any existing top-level imports.

    Idempotent against being called twice with the same set — but the
    caller is expected to dedupe against :func:`_collect_imported_names`
    first so we only ever insert the missing names.
    """
    if not imports:
        return source
    block = "\n".join(imports) + "\n"
    anchor = _import_insertion_lineno(source)
    if anchor == 0:
        # No docstring, no existing imports — prepend at top of file.
        # Add a trailing blank line so the next statement isn't glued
        # straight onto the new import.
        return block + "\n" + source if source else block
    lines = source.splitlines(keepends=True)
    head = "".join(lines[:anchor])
    tail = "".join(lines[anchor:])
    if not head.endswith("\n"):
        head += "\n"
    # PEP-8: blank line between the module docstring and the first
    # import. If ``head`` is exactly the docstring (no existing
    # imports), seed that separator before our new import block. We
    # peek at the AST again rather than string-sniffing to stay
    # consistent with the rest of the parsing in this module.
    try:
        head_tree = ast.parse(head)
    except SyntaxError:
        head_tree = None
    head_is_docstring_only = (
        head_tree is not None
        and len(head_tree.body) == 1
        and isinstance(head_tree.body[0], ast.Expr)
        and isinstance(head_tree.body[0].value, ast.Constant)
        and isinstance(head_tree.body[0].value.value, str)
    )
    if head_is_docstring_only:
        block = "\n" + block
    # Tail may start with a blank line or jump straight to the next
    # statement. Normalise to "imports, then blank line, then tail" so
    # ruff / black don't immediately want to rewrap the result.
    if tail and not tail.startswith("\n"):
        block += "\n"
    return head + block + tail


def tool_add_model(
    name: str,
    fields: dict[str, str] | None = None,
    *,
    per_user: bool = True,
) -> dict[str, Any]:
    """Append a SQLModel class to models.py.

    ``fields`` is a mapping of column name → Python type annotation,
    e.g. ``{"body": "str", "score": "int | None"}``. ``id`` is always
    added automatically.

    When ``per_user=True`` (default), a ``user_id`` column keyed to
    parbaked's ``users.id`` foreign key is also added — the per-user
    side-table convention from AGENTS.md (Note, Setting, etc.). When
    ``per_user=False``, only ``id`` is auto-added; the caller supplies
    any other columns via ``fields`` (#279). Use the False mode for
    global tables (feature_flags, app_settings, webhook_event_log).
    """
    if not _in_parbaked_project():
        return _outside_project('add_model')
    # #690: type-guard ``name`` up front. Pre-fix, a non-str argument
    # (int/bool/float/None) leaked raw ``AttributeError`` from
    # ``name.isidentifier()`` / ``name.lower()`` instead of the standard
    # envelope (same #661 family).
    if not isinstance(name, str):
        return {
            "ok": False,
            "error": f"name must be a str, got {type(name).__name__}",
        }
    # #716: reject non-ASCII identifiers. Python's ``str.isidentifier()``
    # accepts a wide range of Unicode identifier characters (UAX #31),
    # which lets NFC/NFD-collision and homoglyph-paired class names slip
    # through — ``tool_add_model("Userˌ")`` (extra dotted-modifier mark)
    # vs ``tool_add_model("User")`` produces two distinct Python classes
    # that look identical in source review and editor windows. ASCII-only
    # is more restrictive than the standard identifier rule but is the
    # safer floor for SQLModel class names: international consumers can
    # still pick an ASCII transliteration. Same homoglyph-protection
    # family as #604's app_name Cf/Cc rejection, applied to the model
    # name axis.
    if not name.isascii():
        return {
            "ok": False,
            "error": (
                "name must contain only ASCII characters (homoglyph "
                "protection). Non-ASCII identifiers permit NFC/NFD-"
                "collision and visually-identical-but-distinct class "
                "names; pick an ASCII transliteration."
            ),
        }
    # #642 (DoS-priority): None-guard + type-guard on ``fields``. Pre-fix,
    # ``tool_add_model("X", fields=None)`` crashed with raw ``TypeError``
    # at the first ``fields.items()`` / ``fields.values()`` call, and the
    # MCP server surfaced the traceback instead of the standard envelope.
    if fields is None:
        return {"ok": False, "error": "fields must be a dict, got None"}
    if not isinstance(fields, dict):
        return {
            "ok": False,
            "error": (
                f"fields must be a dict, got {type(fields).__name__}"
            ),
        }
    # #682: non-string keys leaked ``AttributeError`` from the downstream
    # ``.isidentifier()`` / ``.startswith()`` validators (same #642 family).
    for k in fields:
        if not isinstance(k, str):
            return {
                "ok": False,
                "error": (
                    f"every field name must be a str, got "
                    f"{type(k).__name__}"
                ),
            }
    # #695: type-guard ``per_user`` BEFORE the models.py write below.
    # Pre-fix, ``tool_add_model("X", {}, per_user=None)`` (and 42 / "true"
    # / []) was silently truthy-coerced — the model class materialised
    # with the wrong shape (a ``user_id`` FK column when the agent meant
    # a global table, or vice versa). Same #601 family as ``_coerce_port``.
    if not isinstance(per_user, bool):
        return {
            "ok": False,
            "error": (
                f"per_user must be a bool, got {type(per_user).__name__}"
            ),
        }
    if not name:
        return {
            "ok": False,
            "error": (
                "model name must be a valid Python identifier starting "
                "with an uppercase letter, and not a reserved keyword"
            ),
        }
    # Reservation check runs BEFORE the case validator (#507). Pre-fix
    # the case validator rejected lowercase ``user`` with "must start
    # with uppercase" — the operator titlecased to ``User``, got
    # rejected again with the reservation error, and an agent driving
    # the MCP burned two round-trips for one underlying conflict.
    # Since the reservation set is checked case-insensitively, running
    # it first surfaces the right error on iteration #1. The case
    # validator still fires afterwards for genuinely invalid
    # identifiers (``"123foo"``, ``"foo bar"``, reserved keywords).
    collision = _reserved_collision(name)
    if collision is not None:
        return {
            "ok": False,
            "error": (
                f"name {name!r} is reserved by parbaked "
                f"(clashes with parbaked-owned SQLModel "
                f"{collision!r}, case-insensitive). "
                f"Pick a different name (e.g. {collision}Profile) "
                f"and key on the kernel's primary table where needed."
            ),
        }
    if (
        not name.isidentifier()
        or not name[0].isupper()
        or keyword.iskeyword(name)
    ):
        return {
            "ok": False,
            "error": (
                "model name must be a valid Python identifier starting "
                "with an uppercase letter, and not a reserved keyword"
            ),
        }
    if any(not k.isidentifier() for k in fields):
        return {"ok": False, "error": "every field name must be a valid Python identifier"}

    # #522: reject field names that collide with the auto-generated
    # ``id`` / ``user_id`` columns the template lays down. Pre-fix,
    # ``add_model(name="Thing", fields={"id": "str"})`` wrote a class
    # body with ``id`` declared twice — Python's "last definition wins"
    # silently overrode the primary-key column with the consumer's
    # ``id: str``, leaving the table without the intended PK. Same
    # family as the #484 reserved-class-name guard, except this fires
    # on the column axis. We check per_user separately because
    # ``user_id`` is only generated on per_user=True tables — rejecting
    # ``user_id`` on a global table would be a false positive.
    auto_field_set = (
        _RESERVED_AUTO_FIELD_NAMES_PER_USER
        if per_user
        else _RESERVED_AUTO_FIELD_NAMES_GLOBAL
    )
    for field_name in fields:
        if field_name in auto_field_set:
            return {
                "ok": False,
                "error": (
                    f"field name {field_name!r} is reserved "
                    "(auto-generated by parbaked); remove it from your "
                    "fields dict"
                ),
            }

    # #523/#558: Pydantic v2 reserves ``model_config`` / ``model_fields``
    # / ``model_validate`` / etc. on every BaseModel subclass — SQLModel
    # inherits from BaseModel, so a column named ``model_config``
    # collides at class-construction time with ``PydanticUserError``.
    # #599: SQLAlchemy / SQLModel reserve ``metadata`` / ``__tablename__``
    # / ``__table__`` / etc. on every DeclarativeBase subclass — same
    # crash mode (``InvalidRequestError`` at class construction), same
    # carry-over gap (isidentifier let them through). Reject both sets
    # explicitly so the agent gets a structured error rather than a
    # write-then-fail on ``import models``.
    for field_name in fields:
        if field_name in _PYDANTIC_RESERVED_FIELD_NAMES:
            return {
                "ok": False,
                "error": (
                    f"field name {field_name!r} conflicts with a "
                    "Pydantic-reserved name; pick a different field name"
                ),
            }
        if field_name in _SQLALCHEMY_RESERVED_FIELD_NAMES:
            return {
                "ok": False,
                "error": (
                    f"field name {field_name!r} conflicts with a "
                    "SQLAlchemy-reserved name; pick a different field "
                    "name"
                ),
            }

    # #612: dunder names (``__*__``) are Python class-protocol hooks the
    # metaclass silently absorbs at class construction — they never
    # become SQLModel columns. Runs AFTER the SQLAlchemy-reserved check
    # so the explicit reserved dunders (``__tablename__`` etc.) still
    # get the SQLAlchemy-flavoured error; this catch-all then rejects
    # every other ``__*__`` pattern with a dunder-flavoured error.
    # #617: single-leading-underscore names (``_internal`` / ``_cache``)
    # are Pydantic v2 PrivateAttr — same silent-swallow failure mode,
    # broader trigger. Runs AFTER the dunder check so ``__init__`` keeps
    # the dunder-flavoured error rather than getting recategorised.
    for field_name in fields:
        if _DUNDER_FIELD_NAME_RE.match(field_name):
            return {
                "ok": False,
                "error": (
                    f"field name {field_name!r} is a Python dunder; "
                    "dunder names are absorbed by the metaclass and "
                    "never become columns — pick a different field name"
                ),
            }
        if _PRIVATE_FIELD_NAME_RE.match(field_name):
            return {
                "ok": False,
                "error": (
                    f"field name {field_name!r} starts with a single "
                    "underscore; Pydantic v2 treats single-underscore "
                    "names as PrivateAttr and never creates a column "
                    "for them — pick a different field name (trailing "
                    "underscore like 'foo_' is fine)"
                ),
            }

    # #642 (DoS-priority): cap annotation length BEFORE ``ast.parse``.
    # Pre-fix, a multi-MB nested annotation (e.g. ``"list[" * 100000 +
    # "int" + "]" * 100000``) blew Python's recursion limit inside
    # ``_is_safe_annotation`` → raw ``RecursionError`` crashed the MCP
    # server. 1024 chars is generous — legitimate annotations are short
    # (``"str"``, ``"int | None"``, ``"datetime"``) — and the cap fires
    # before any parsing so the pathological-depth payload never reaches
    # the AST walker.
    MAX_ANNOTATION_LEN = 1024
    for field_name, annotation in fields.items():
        if not isinstance(annotation, str):
            return {
                "ok": False,
                "error": (
                    f"annotation for {field_name!r} must be a string, "
                    f"got {type(annotation).__name__}"
                ),
            }
        if len(annotation) > MAX_ANNOTATION_LEN:
            return {
                "ok": False,
                "error": (
                    f"annotation for {field_name!r} too long: "
                    f"{len(annotation)} chars (max {MAX_ANNOTATION_LEN})"
                ),
            }

    if any(not _is_safe_annotation(v) for v in fields.values()):
        return {"ok": False, "error": "invalid field annotation"}

    # #524: the rendered class body references each annotation by name
    # at import time. Pre-fix, ``add_model(fields={"when": "datetime"})``
    # wrote ``when: datetime`` into ``models.py`` but never added the
    # ``from datetime import datetime`` import — the next reload
    # crashed with ``NameError: name 'datetime' is not defined``. We
    # restrict annotations to the closed set of names parbaked knows
    # how to auto-import (Python built-ins + the per-class template's
    # ``UUID`` / ``datetime``). This is stricter than ideal — a real
    # project will eventually want ``Decimal`` / ``date`` / a custom
    # enum — but the alternative is writing a class body that crashes
    # on import. Hand-editing ``models.py`` is the documented escape
    # hatch and the rejection message points there.
    for annotation in fields.values():
        # #635/#640: reject dotted (``datetime.datetime``,
        # ``str.__class__``), top-level tuple (``"(str, int)"``),
        # bare ``ast.Constant`` (``"42"``, ``'"hello"'``) and
        # ``ast.Subscript`` (``"int[str]"``, ``"list[list[int]]"``)
        # annotations before the root-name allow-list — each slips past
        # ``_collect_annotation_root_names`` (resolving to a leftmost
        # ``ast.Name`` that IS in the auto-import set, or to no Name at
        # all) and crashes the next ``parbaked dev`` boot because the
        # resolved type has no SQLAlchemy mapping. Same write-then-fail
        # family as #524 / #623.
        offending = _top_level_unsupported_annotation(annotation)
        if offending is None:
            unsupported = sorted(
                n for n in _collect_annotation_root_names(annotation)
                if n not in _AUTO_IMPORTABLE_TYPES
            )
            if unsupported:
                offending = unsupported[0]
        if offending is not None:
            supported_list = ", ".join(sorted(_AUTO_IMPORTABLE_TYPES))
            return {
                "ok": False,
                "error": (
                    f"type {offending!r} is not in parbaked's "
                    f"auto-imported set ({{{supported_list}}}); use one "
                    f"of those or extend models.py by hand"
                ),
            }

    models_py = Path("models.py")

    # Refuse to append a second ``class <name>(SQLModel, ...)`` when one
    # already exists — the duplicate sneaks past the previous write logic
    # and the next ``parbaked dev`` boot crashes with SQLAlchemy's
    # class-registry collision error (#415). Mirrors the AST-walk
    # precedent set by #301 for import deduplication; a string-match
    # check would false-positive on a commented example block.
    #
    # #531: compare case-insensitively. SQLModel derives
    # ``__tablename__`` from the class name lowercased — ``Thing`` and
    # ``THING`` resolve to the same table ``thing`` and SQLAlchemy's
    # MetaData rejects the second registration with
    # ``InvalidRequestError: Table 'thing' is already defined``. The
    # earlier #415 fix did an exact-case set membership check; an
    # agent CAPITALIZING a class name (a plausible vibe-coding move
    # when emphasizing an enum-ish entity) slipped through.
    existing_source = models_py.read_text() if models_py.exists() else ""
    existing_classes = _collect_top_level_class_names(existing_source)
    lowered_target = name.lower()
    for existing in existing_classes:
        if existing.lower() == lowered_target:
            if existing == name:
                return {
                    "ok": False,
                    "error": (
                        f"models.py already defines a class named "
                        f"{name!r}. Edit the existing definition or "
                        "pick a different name."
                    ),
                }
            return {
                "ok": False,
                "error": (
                    f"name {name!r} would clash case-insensitively "
                    f"with existing model {existing!r} in models.py — "
                    "SQLite stores table names case-folded; pick a "
                    "different name"
                ),
            }

    field_lines = "\n".join(f"    {k}: {v}" for k, v in fields.items())
    if per_user:
        block = textwrap.dedent(f'''

            class {name}(SQLModel, table=True):
                id: int | None = Field(default=None, primary_key=True)
                user_id: UUID = Field(foreign_key="users.id")
            ''')
    else:
        # Global table — no user_id foreign key. Caller adds whatever
        # columns make sense via ``fields``.
        block = textwrap.dedent(f'''

            class {name}(SQLModel, table=True):
                id: int | None = Field(default=None, primary_key=True)
            ''')
    if field_lines:
        block += field_lines + "\n"

    # Names the freshly-rendered class block references at runtime. We
    # diff this against the imports actually present in the file (via
    # ``_collect_imported_names``) and prepend whichever are missing —
    # alphabetised, no duplicates, and only the ones this class needs.
    # ``UUID`` is intentionally absent for global tables: the rendered
    # body doesn't mention it, so dragging the import in would leave an
    # unused-import lint failure in user code.
    required_imports: dict[str, str] = {
        "Field": "from sqlmodel import Field, SQLModel",
        "SQLModel": "from sqlmodel import Field, SQLModel",
    }
    if per_user:
        required_imports["UUID"] = "from uuid import UUID"

    # #524: also pull in imports for stdlib type names the consumer
    # referenced in their annotations. ``_AUTO_IMPORTABLE_STDLIB_TYPES``
    # maps each name → its ``from X import Y`` statement; we only add
    # the ones actually used by this class, so a global table that
    # never mentions ``UUID`` / ``datetime`` doesn't accumulate an
    # unused-import lint failure.
    referenced_names: set[str] = set()
    for annotation in fields.values():
        referenced_names |= _collect_annotation_root_names(annotation)
    for stdlib_name, stdlib_import in _AUTO_IMPORTABLE_STDLIB_TYPES.items():
        if stdlib_name in referenced_names:
            required_imports[stdlib_name] = stdlib_import

    have = _collect_imported_names(existing_source)
    missing_statements = sorted({
        stmt for name_, stmt in required_imports.items() if name_ not in have
    })

    new_source = _insert_imports(existing_source, missing_statements) + block

    # Compile-check before persisting — if the result isn't parseable
    # Python we surface a structured error rather than writing broken
    # source (#301 acceptance: "agent learns it didn't work rather than
    # getting a 'success' lie"). We never roll back a previously-good
    # file because we haven't written yet.
    try:
        ast.parse(new_source)
    except SyntaxError as exc:
        return {
            "ok": False,
            "error": f"generated models.py would not parse: {exc.msg} (line {exc.lineno})",
        }

    models_py.write_text(new_source)

    auto_fields = ["id", "user_id"] if per_user else ["id"]
    return {
        "ok": True,
        "file": str(models_py),
        "model": name,
        "fields": list(fields.keys()) + auto_fields,
        "per_user": per_user,
    }


@_with_config_error_envelope
def tool_users_list() -> dict[str, Any]:
    """Return every user as structured JSON. Wraps ``parbaked users list``
    but skips the formatted text — returns the same data raw.

    Shares the underlying query with the CLI surface via
    :func:`parbaked.operations.users.list_users` (#228). This tool's
    job is JSON-formatting + translating the "no users table yet"
    ``OperationalError`` into a friendly hint; the actual query lives
    in the operations layer.
    """
    if not _in_parbaked_project():
        return _outside_project('users list')
    from sqlalchemy.exc import OperationalError

    from parbaked.cli._db import open_session
    from parbaked.operations.users import list_users

    session = next(open_session())
    try:
        rows = list_users(session)
    except OperationalError as exc:
        # Fresh project that's never been booted has no schema yet —
        # surface a friendly hint instead of a raw SQLAlchemy traceback.
        if "no such table" in str(exc).lower():
            return {
                "ok": False,
                "error": (
                    "users table not initialized — run `parbaked dev` once "
                    "to apply migrations"
                ),
            }
        raise
    return {
        "ok": True,
        "users": [
            {
                "id": str(u.id),
                "email": u.email,
                "name": u.name,
                "status": u.status.value,
                "email_verified": u.email_verified_at is not None,
                "created_at": u.created_at.isoformat(),
            }
            for u in rows
        ],
    }


@_with_config_error_envelope
def tool_users_show(email: str) -> dict[str, Any]:
    """Look up one user by email. Mirrors ``parbaked users show``.

    Returns the same per-row fields ``tool_users_list`` does — id,
    email, name, status, email_verified, created_at, plus the
    ``approved_at`` / ``revoked_at`` lifecycle timestamps callers
    inspecting a single user typically care about (#279). On miss
    returns ``{"ok": False, "error": "no user with email ..."}``.

    Saves the round trip of ``users_list`` + client-side filter when
    the agent already knows the address.
    """
    if not _in_parbaked_project():
        return _outside_project('users show')
    # #661: type-guard ``email`` up front. Pre-fix, a non-str argument
    # leaked raw ``AttributeError`` from ``email.lower()`` instead of
    # the standard envelope (same #642 family).
    if not isinstance(email, str):
        return {
            "ok": False,
            "error": f"email must be a str, got {type(email).__name__}",
        }
    # #714: surrogate-codepoint guard. A surrogate (U+D800–U+DFFF) is a
    # valid Python str but invalid UTF-8 — the downstream SQLAlchemy /
    # JSON encode path raises raw ``UnicodeEncodeError`` past the MCP
    # envelope contract. Same family as #683 (NUL byte) / #693 (control
    # chars).
    if any(0xD800 <= ord(c) <= 0xDFFF for c in email):
        return {
            "ok": False,
            "error": "email contains surrogate codepoints (not valid UTF-8)",
        }
    from sqlalchemy.exc import OperationalError
    from sqlmodel import select

    from parbaked.auth.models import User
    from parbaked.cli._db import open_session

    session = next(open_session())
    try:
        # Emails are stored lower-cased at signup (#164); lower-case
        # the caller's argument so case variants resolve to the same
        # row — same discipline as tool_users_approve.
        user = session.exec(select(User).where(User.email == email.lower())).first()
    except OperationalError as exc:
        # Same friendly-hint translation as tool_users_list — a fresh
        # project that's never been booted has no users table yet.
        if "no such table" in str(exc).lower():
            return {
                "ok": False,
                "error": (
                    "users table not initialized — run `parbaked dev` once "
                    "to apply migrations"
                ),
            }
        raise
    if user is None:
        return {"ok": False, "error": f"no user with email {email!r}"}
    return {
        "ok": True,
        "user": {
            "id": str(user.id),
            "email": user.email,
            "name": user.name,
            "status": user.status.value,
            "email_verified": user.email_verified_at is not None,
            "email_verified_at": (
                user.email_verified_at.isoformat()
                if user.email_verified_at is not None
                else None
            ),
            "created_at": user.created_at.isoformat(),
            "approved_at": (
                user.approved_at.isoformat() if user.approved_at is not None else None
            ),
            "revoked_at": (
                user.revoked_at.isoformat() if user.revoked_at is not None else None
            ),
        },
    }


_VALID_JOBS_LIST_STATUSES = frozenset({
    "pending", "running", "done", "failed", "cancelled",
})


@_with_config_error_envelope
def tool_jobs_list(status: str | None = None) -> dict[str, Any]:
    """Return every row of ``_parbaked_jobs`` as structured JSON (#445).

    Mirrors ``parbaked jobs list --json`` — same ``{"ok": True,
    "jobs": [...]}`` envelope, same per-row fields. The CLI and MCP
    surfaces share :func:`parbaked.queue._record_to_dict` so a future
    column addition lands in both surfaces in lockstep.

    ``status`` narrows the result to a single lifecycle bucket
    (``pending`` / ``running`` / ``done`` / ``failed`` / ``cancelled``).
    ``None`` (the default) returns every row. The filter mirrors the
    CLI ``--status`` flag added in #487 — pre-#497 the MCP surface
    silently lacked the option even though the CLI advertised
    "byte-for-byte interchangeable" in its own help text. An unknown
    status returns the same error-envelope shape every other
    validation failure uses.
    """
    if not _in_parbaked_project():
        return _outside_project('jobs list')
    # #676: type-guard ``status`` up front. Pre-fix, ``tool_jobs_list(42)``
    # leaked a raw SQLAlchemy ``InvalidRequestError`` from the
    # ``JobRecord.status == status`` filter (same #661 family, different
    # exception type — #661 excluded the jobs tools because their leak
    # shape was ``InvalidRequestError``, not ``TypeError`` / ``AttributeError``).
    if status is not None and not isinstance(status, str):
        return {
            "ok": False,
            "error": f"status must be a str, got {type(status).__name__}",
        }
    if status is not None and status not in _VALID_JOBS_LIST_STATUSES:
        return {
            "ok": False,
            "error": (
                f"unknown status {status!r}. Allowed: "
                "pending, running, done, failed, cancelled."
            ),
        }
    from sqlalchemy.exc import InvalidRequestError, OperationalError
    from sqlmodel import select

    from parbaked.cli._db import open_session
    from parbaked.queue import JobRecord, _record_to_dict

    session = next(open_session())
    try:
        query = select(JobRecord)
        if status is not None:
            query = query.where(JobRecord.status == status)
        rows = session.exec(query.order_by(JobRecord.enqueued_at)).all()
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return {
                "ok": False,
                "error": (
                    "_parbaked_jobs table not initialized — run `parbaked dev` "
                    "once to apply migrations"
                ),
            }
        raise
    except (InvalidRequestError, TypeError, AttributeError) as exc:
        # Defence-in-depth — same #676 rationale as ``tool_jobs_retry``.
        return {"ok": False, "error": f"jobs list failed: {exc}"}
    return {
        "ok": True,
        "jobs": [_record_to_dict(row) for row in rows],
    }


@_with_config_error_envelope
def tool_jobs_retry(id: int) -> dict[str, Any]:
    """Reset a terminal-status job back to ``pending`` (#446).

    Mirrors ``parbaked jobs retry`` byte-for-byte: same envelope shape
    (``{"ok": True, "id": N, "status": "pending", "changed": True,
    "previous_status": "..."}``), same semantics (``done`` / ``failed``
    / ``cancelled`` are retryable; ``running`` is rejected; ``pending``
    is an idempotent no-op).

    Calls into :func:`parbaked.queue.retry_job` so the CLI and MCP
    surfaces can't drift — same precedent as ``tool_users_approve``
    sharing :func:`parbaked.auth.service.approve_user` (#228 / #356).
    """
    if not _in_parbaked_project():
        return _outside_project('jobs retry')
    # #676: type-guard ``id`` up front. Pre-fix, ``tool_jobs_retry(None)``
    # / ``tool_jobs_retry("abc")`` leaked a raw SQLAlchemy
    # ``InvalidRequestError`` from ``session.get(JobRecord, id)`` instead
    # of the standard envelope (same #661 family). ``bool`` is rejected
    # explicitly so ``True``/``False`` don't silently coerce to ``1``/``0``.
    if isinstance(id, bool) or not isinstance(id, int):
        return {
            "ok": False,
            "error": f"id must be an int, got {type(id).__name__}",
        }
    from sqlalchemy.exc import InvalidRequestError, OperationalError

    from parbaked.cli._db import open_engine
    from parbaked.queue import retry_job

    engine = open_engine()
    try:
        return retry_job(id, engine)
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return {
                "ok": False,
                "error": (
                    "_parbaked_jobs table not initialized — run "
                    "`parbaked dev` once to apply migrations"
                ),
            }
        raise
    except (OverflowError, ValueError):
        # #725: an out-of-range id (huge int) overflows SQLite's INTEGER
        # binding. Surface the standard envelope instead of leaking the
        # raw traceback. Mirrors the #718 CLI fix on the MCP side; same
        # envelope-discipline family as #661 / #676.
        return {"ok": False, "error": f"job id {id} is out of range"}
    except (InvalidRequestError, TypeError, AttributeError) as exc:
        # Defence-in-depth in case a non-int slips past the typeguard
        # (e.g. a subclass that satisfies ``isinstance(int)`` but breaks
        # SQLAlchemy's PK lookup). Same #661 envelope discipline.
        return {"ok": False, "error": f"jobs retry failed: {exc}"}


@_with_config_error_envelope
def tool_jobs_cancel(id: int) -> dict[str, Any]:
    """Mark a pending job as cancelled (#446).

    Mirrors ``parbaked jobs cancel`` — same envelope, same semantics
    (only ``pending`` rows are cancellable; everything else is
    rejected with a clear error). Shares the
    :func:`parbaked.queue.cancel_job` implementation with the CLI.
    """
    if not _in_parbaked_project():
        return _outside_project('jobs cancel')
    # #676: type-guard ``id`` up front. Same #661 family as
    # ``tool_jobs_retry`` — a non-int leaked ``InvalidRequestError`` from
    # the ``session.get(JobRecord, id)`` PK lookup.
    if isinstance(id, bool) or not isinstance(id, int):
        return {
            "ok": False,
            "error": f"id must be an int, got {type(id).__name__}",
        }
    from sqlalchemy.exc import InvalidRequestError, OperationalError

    from parbaked.cli._db import open_engine
    from parbaked.queue import cancel_job

    engine = open_engine()
    try:
        return cancel_job(id, engine)
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return {
                "ok": False,
                "error": (
                    "_parbaked_jobs table not initialized — run "
                    "`parbaked dev` once to apply migrations"
                ),
            }
        raise
    except (OverflowError, ValueError):
        # #725: huge-int id overflows SQLite INTEGER binding. Same
        # envelope-discipline family as #661 / #676; mirrors the #718
        # CLI fix on the MCP side.
        return {"ok": False, "error": f"job id {id} is out of range"}
    except (InvalidRequestError, TypeError, AttributeError) as exc:
        # Defence-in-depth — same rationale as ``tool_jobs_retry``.
        return {"ok": False, "error": f"jobs cancel failed: {exc}"}


@_with_config_error_envelope
def tool_jobs_purge(
    status: str | None = None,
    older_than: str = "7d",
) -> dict[str, Any]:
    """Delete terminal-status rows older than a cutoff (#446).

    Mirrors ``parbaked jobs purge``. ``status`` is a comma-separated
    list of terminal statuses (``done`` / ``failed`` / ``cancelled``);
    ``None`` (the default) means ``done,failed`` — ``cancelled`` is
    deliberately not swept unless an operator explicitly opts in, so
    the audit trail of "things I asked to stop" isn't silently wiped.

    ``older_than`` parses the same ``Nd`` / ``Nh`` shapes the CLI
    accepts. Returns ``{"ok": True, "deleted": N, "statuses": [...],
    "cutoff": "..."}`` on success, ``{"ok": False, "error": "..."}``
    on a parse or filter rejection.
    """
    if not _in_parbaked_project():
        return _outside_project('jobs purge')
    # #676: type-guard ``status`` and ``older_than`` up front. Pre-fix,
    # ``tool_jobs_purge(status=42)`` leaked raw ``AttributeError`` from
    # ``status.split(",")`` and ``tool_jobs_purge(older_than=None)``
    # leaked raw ``TypeError`` from inside ``parse_older_than`` (same
    # #661 family).
    if status is not None and not isinstance(status, str):
        return {
            "ok": False,
            "error": f"status must be a str, got {type(status).__name__}",
        }
    if not isinstance(older_than, str):
        return {
            "ok": False,
            "error": f"older_than must be a str, got {type(older_than).__name__}",
        }
    from sqlalchemy.exc import InvalidRequestError, OperationalError

    from parbaked.cli._db import open_engine
    from parbaked.queue import parse_older_than, purge_jobs

    try:
        older_than_seconds = parse_older_than(older_than)
    except (OverflowError, ValueError) as exc:
        # #725: a huge ``older_than`` value parses fine in Python
        # (arbitrary-precision ints) but overflows ``timedelta`` later.
        # Mirrors the #718 CLI fix on the MCP side.
        return {
            "ok": False,
            "error": str(exc) or "older_than out of range; use <= 36500d (100 years)",
        }

    if status is not None:
        raw_statuses = {s.strip() for s in status.split(",") if s.strip()}
        if not raw_statuses:
            return {
                "ok": False,
                "error": "status was empty after splitting on commas",
            }
        statuses = frozenset(raw_statuses)
    else:
        statuses = None

    engine = open_engine()
    try:
        return purge_jobs(
            engine,
            statuses=statuses,
            older_than_seconds=older_than_seconds,
        )
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return {
                "ok": False,
                "error": (
                    "_parbaked_jobs table not initialized — run "
                    "`parbaked dev` once to apply migrations"
                ),
            }
        raise
    except (OverflowError, ValueError):
        # #725: huge ``older_than`` overflows ``timedelta(seconds=...)``
        # inside ``purge_jobs``. Surface the standard envelope instead
        # of the raw traceback. Mirrors the #718 CLI fix on the MCP side.
        return {
            "ok": False,
            "error": "older_than out of range; use <= 36500d (100 years)",
        }
    except (InvalidRequestError, TypeError, AttributeError) as exc:
        # Defence-in-depth — same rationale as ``tool_jobs_retry``.
        return {"ok": False, "error": f"jobs purge failed: {exc}"}


def _mcp_safe_email_transport(config):
    """Return an EmailTransport safe to use over the MCP stdio channel.

    MCP speaks newline-delimited JSON-RPC over stdout — anything a tool
    writes to ``sys.stdout`` that isn't a valid JSON-RPC frame breaks
    the transport (#330). The default ``ConsoleEmail`` returned by
    :func:`make_email_transport` writes the rendered email straight to
    stdout, which is fine for ``parbaked dev`` but catastrophic for the
    agent surface.

    We swap it for a ``StringIO``-backed ``ConsoleEmail`` that captures
    the rendered output in-memory instead of touching stdout. Real
    transports (``ResendEmail``) are passed through unchanged — they
    don't write to stdout.

    Returns ``(transport, buffer)`` — ``buffer`` is the ``StringIO`` we
    captured into when we swapped, or ``None`` when we passed a real
    transport through. The tool surfaces the captured preview to the
    agent so audit visibility isn't lost.
    """
    from parbaked.cli._db import make_email_transport
    from parbaked.email.console import ConsoleEmail

    transport = make_email_transport(config)
    if isinstance(transport, ConsoleEmail):
        buffer = StringIO()
        return ConsoleEmail(buffer=buffer, config=config), buffer
    return transport, None


def _email_preview_from_buffer(buffer) -> str | None:
    """Return a (possibly truncated) preview of a captured email buffer.

    Caps the response at 4 KiB so a multi-attachment HTML mail doesn't
    bloat the JSON-RPC frame. ``None`` if nothing was captured (real
    transport path, or the swap didn't fire).
    """
    if buffer is None:
        return None
    text = buffer.getvalue()
    if not text:
        return None
    limit = 4096
    if len(text) > limit:
        return text[:limit] + f"\n... [truncated, full size {len(text)} bytes]"
    return text


def _no_such_table_response(exc) -> dict[str, Any] | None:
    """If ``exc`` is the SQLAlchemy "no such table" we'd see in a
    fresh-project-before-migrate state, return a friendly MCP error
    envelope; otherwise return ``None`` so the caller re-raises.

    Mirrors the CLI's ``cli/users.py::_translate_no_such_table`` so an
    agent that just ran ``tool_scaffold`` and immediately tries to
    ``users_approve`` / ``users_reject`` / ``users_issue_reset`` /
    ``admin_signin`` gets the same one-line "run `parbaked dev` once"
    hint instead of a raw 60-line SQLAlchemy traceback (#526). The
    read-side tools (``tool_users_list`` / ``tool_users_show``) already
    translated this error inline — the four user-mutating tools and
    ``admin_signin`` were missed by the original #500 / #514 sweep
    because their underlying service functions raise ``OperationalError``
    from a different call site than ``list_users``.

    Keeping this helper local to ``mcp/server.py`` rather than reusing
    the CLI's ``_translate_no_such_table`` because the CLI helper
    raises ``typer.Exit`` and prints — neither is appropriate over the
    MCP JSON-RPC channel.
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


@_with_config_error_envelope
def tool_users_approve(email: str) -> dict[str, Any]:
    """Wraps ``parbaked users approve``. Returns whether the row
    transitioned (False = was already active).

    Note: when the project is in console-email mode (no ``resend_key``
    configured), the rendered approval email is captured in-memory and
    returned in ``email_preview`` instead of being written to stdout —
    stdout is the MCP JSON-RPC transport and any non-frame bytes there
    corrupt the channel (#330).
    """
    if not _in_parbaked_project():
        return _outside_project('users approve')
    # #661: type-guard ``email`` up front. Pre-fix, a non-str argument
    # leaked raw ``AttributeError`` from ``email.lower()`` instead of
    # the standard envelope (same #642 family).
    if not isinstance(email, str):
        return {
            "ok": False,
            "error": f"email must be a str, got {type(email).__name__}",
        }
    # #714: surrogate-codepoint guard. A surrogate (U+D800–U+DFFF) is a
    # valid Python str but invalid UTF-8 — the downstream DB lookup /
    # rendered approval email raises raw ``UnicodeEncodeError`` past the
    # MCP envelope contract. Same family as #683 (NUL byte) / #693
    # (control chars).
    if any(0xD800 <= ord(c) <= 0xDFFF for c in email):
        return {
            "ok": False,
            "error": "email contains surrogate codepoints (not valid UTF-8)",
        }
    from sqlalchemy.exc import OperationalError
    from sqlmodel import select

    from parbaked.auth.models import User
    from parbaked.auth.service import approve_user
    from parbaked.cli._db import load_config, open_session
    from parbaked.email.templates import Templates
    from parbaked.hooks import load_consumer_hooks

    config = load_config()
    transport, preview_buffer = _mcp_safe_email_transport(config)
    session = next(open_session())
    # Emails are stored lower-cased at signup (#164); lower-case the
    # caller's argument so case variants resolve to the same row.
    # A fresh-project-before-migrate state raises OperationalError("no
    # such table: users") off the select — translate to the same
    # friendly hint tool_users_list / tool_users_show use (#526).
    try:
        user = session.exec(select(User).where(User.email == email.lower())).first()
    except OperationalError as exc:
        translated = _no_such_table_response(exc)
        if translated is not None:
            return translated
        raise
    if user is None:
        return {"ok": False, "error": f"no user with email {email!r}"}
    # Autoload the consumer's ``hooks.py`` so ``on_approve`` fires on the
    # MCP path too — fix for #356, the regression-after-#332 where the
    # CLI was patched but the MCP surface was missed. ``load_consumer_hooks``
    # lazy-imports ``parbaked.runtime`` so the FastAPI cost only lands when
    # an MCP tool actually needs it (boot stays slim).
    # ``_cli_active_scope`` installs a minimal active-Parbaked proxy so
    # consumer hooks calling ``session_scope()`` (the #636 contract)
    # don't hit "no active instance" on the MCP path. #663.
    from parbaked.runtime import _cli_active_scope
    with _cli_active_scope(session.bind):
        changed = approve_user(
            user, session,
            config=config, email=transport,
            templates=Templates(), hooks=load_consumer_hooks(), via="mcp",
        )
    response: dict[str, Any] = {
        "ok": True,
        # Return the canonical (stored, lower-cased) form, not the caller's
        # input — downstream consumers want one address per user, not one
        # per case-variant. Devin Review on PR #215.
        "email": user.email,
        "status": "active",
        "changed": changed,
    }
    preview = _email_preview_from_buffer(preview_buffer)
    if preview is not None:
        response["email_preview"] = preview
    return response


@_with_config_error_envelope
def tool_users_reject(email: str, *, no_email: bool = False) -> dict[str, Any]:
    """Reject a user by email. Symmetric to ``tool_users_approve``.

    Wraps :func:`parbaked.auth.service.reject_user` — the same function
    the CLI ``parbaked users reject`` and dashboard reject-button call,
    so the audit event, hook firing, and ``revoked_at`` rotation
    (#37) are identical across surfaces.

    Idempotent — re-rejecting a rejected user returns
    ``changed=False`` without touching the row or sending a
    duplicate notification email (#279).

    ``no_email=True`` swaps in a do-nothing transport so the rejection
    notice is suppressed. Useful when the agent is moderating a junk
    queue and doesn't want to re-send mail to addresses that are
    already obviously fake — mirrors the CLI's ``--no-email`` flag.

    When ``no_email=False`` and the project is in console-email mode,
    the rendered rejection email is captured in-memory and surfaced in
    ``email_preview`` rather than written to stdout — stdout is the MCP
    JSON-RPC transport (#330).
    """
    if not _in_parbaked_project():
        return _outside_project('users reject')
    # #661: type-guard ``email`` up front. Pre-fix, a non-str argument
    # leaked raw ``AttributeError`` from ``email.lower()`` instead of
    # the standard envelope (same #642 family).
    if not isinstance(email, str):
        return {
            "ok": False,
            "error": f"email must be a str, got {type(email).__name__}",
        }
    # #714: surrogate-codepoint guard. A surrogate (U+D800–U+DFFF) is a
    # valid Python str but invalid UTF-8 — the downstream DB lookup /
    # rendered rejection email raises raw ``UnicodeEncodeError`` past the
    # MCP envelope contract. Same family as #683 (NUL byte) / #693
    # (control chars).
    if any(0xD800 <= ord(c) <= 0xDFFF for c in email):
        return {
            "ok": False,
            "error": "email contains surrogate codepoints (not valid UTF-8)",
        }
    # #695: type-guard ``no_email`` BEFORE any DB write / email-send below.
    # Pre-fix, ``tool_users_reject("x@y", no_email=None)`` (and 42 / "true"
    # / []) was silently truthy-coerced — the rejection notification was
    # sent (or suppressed) opposite to what the agent intended. Same #601
    # family as ``_coerce_port``.
    if not isinstance(no_email, bool):
        return {
            "ok": False,
            "error": (
                f"no_email must be a bool, got {type(no_email).__name__}"
            ),
        }
    from sqlalchemy.exc import OperationalError
    from sqlmodel import select

    from parbaked.auth.models import User
    from parbaked.auth.service import reject_user
    from parbaked.cli._db import load_config, open_session
    from parbaked.email.base import EmailTransport
    from parbaked.email.templates import Templates
    from parbaked.hooks import load_consumer_hooks

    config = load_config()
    transport: EmailTransport
    preview_buffer: StringIO | None
    if no_email:
        # Local no-op transport — matches the CLI's _NullEmail. Defined
        # inline because this is the only MCP tool that needs it; if a
        # second tool ever wants the same skip-email switch we can hoist.
        class _NullTransport:
            def send(self, message):  # noqa: ARG002 — protocol stub
                return None

        transport = _NullTransport()  # type: ignore[assignment]
        preview_buffer = None
    else:
        transport, preview_buffer = _mcp_safe_email_transport(config)
    session = next(open_session())
    # Emails are stored lower-cased at signup (#164); lower-case the
    # caller's input so case variants resolve to the same row.
    # Fresh-project-before-migrate translates to a friendly hint instead
    # of leaking the raw SQLAlchemy traceback (#526).
    try:
        user = session.exec(select(User).where(User.email == email.lower())).first()
    except OperationalError as exc:
        translated = _no_such_table_response(exc)
        if translated is not None:
            return translated
        raise
    if user is None:
        return {"ok": False, "error": f"no user with email {email!r}"}
    # Autoload the consumer's ``hooks.py`` so ``on_reject`` fires on the
    # MCP path too — symmetric with the approve fix above (#356).
    # ``_cli_active_scope``: same #663 rationale as ``tool_users_approve``.
    from parbaked.runtime import _cli_active_scope
    with _cli_active_scope(session.bind):
        changed = reject_user(
            user, session,
            config=config, email=transport,
            templates=Templates(), hooks=load_consumer_hooks(), via="mcp",
        )
    response: dict[str, Any] = {
        "ok": True,
        # Return the canonical (lower-cased, stored) email — mirrors
        # tool_users_approve so consumers get one address per user
        # regardless of caller case (Devin Review on PR #215).
        "email": user.email,
        "status": "rejected",
        "changed": changed,
    }
    preview = _email_preview_from_buffer(preview_buffer)
    if preview is not None:
        response["email_preview"] = preview
    return response


@_with_config_error_envelope
def tool_users_issue_reset(email: str) -> dict[str, Any]:
    """Mint a one-shot password-reset URL for a user. Mirrors
    ``parbaked users issue-reset`` (#280).

    Useful when the app is running in dashboard-only mode (no email
    transport), or when the real reset email bounced and the admin
    needs to hand the link to the user over a trusted channel. The
    token is bound to the user's current ``password_hash`` (via
    :func:`parbaked.auth.tokens.create_password_reset_token`) — once
    the password changes, every outstanding reset URL for that
    account fails verification.

    Returns ``{"ok": True, "url": "...", "valid_for_hours": N}``. The
    URL carries the reset token by design — that's how a magic link
    works. The agent hands the URL to the user out-of-band.

    Mirrors the CLI's ``PARBAKED_APP_URL`` warning: if the base URL
    isn't configured anywhere parbaked respects (env, ``.env``, or
    ``parbaked.toml``) we include a ``warning`` field so the caller
    can surface it. The link is generated against ``config.app_url``
    either way — same shape as the CLI.
    """
    if not _in_parbaked_project():
        return _outside_project('users issue-reset')
    # #661: type-guard ``email`` up front. Pre-fix, a non-str argument
    # leaked raw ``AttributeError`` from ``email.lower()`` instead of
    # the standard envelope (same #642 family).
    if not isinstance(email, str):
        return {
            "ok": False,
            "error": f"email must be a str, got {type(email).__name__}",
        }
    # #727: surrogate-codepoint guard. Same-family sweep-gap close to
    # #714/PR #717, which added this to the 5 sibling email-accepting
    # MCP tools (``tool_users_show`` / ``tool_users_approve`` /
    # ``tool_users_reject`` / ``tool_scaffold`` / ``tool_eject``) but
    # narrowly missed this 6th one. A surrogate (U+D800–U+DFFF) is a
    # valid Python str but invalid UTF-8 — the downstream SQLAlchemy /
    # JSON encode path raises raw ``UnicodeEncodeError`` past the MCP
    # envelope contract. Same family as #683 (NUL byte) / #693 (control
    # chars).
    if any(0xD800 <= ord(c) <= 0xDFFF for c in email):
        return {
            "ok": False,
            "error": "email contains surrogate codepoints (not valid UTF-8)",
        }
    from sqlalchemy.exc import OperationalError
    from sqlmodel import select

    from parbaked.auth.models import User
    from parbaked.auth.tokens import create_password_reset_token
    from parbaked.cli._db import load_config, open_session
    from parbaked.cli.ops import (
        _read_dev_port,
        _user_set_app_url,
        resolved_localhost_base_url,
    )

    config = load_config()
    # Mirror tool_admin_signin's guard: without a signing secret,
    # ``create_password_reset_token`` raises ``RuntimeError`` and the
    # MCP call surfaces as an unhandled crash instead of a structured
    # error response (#280 Devin).
    if not config.effective_approval_secret():
        return {
            "ok": False,
            "error": (
                "No JWT / approval-token secret configured. Set "
                "PARBAKED_JWT_SECRET (or PARBAKED_APPROVAL_TOKEN_SECRET) "
                "and try again."
            ),
        }
    session = next(open_session())
    # Emails are stored lower-cased at signup (#164); lower-case the
    # caller's input so case variants resolve to the same row — same
    # discipline as tool_users_approve / tool_users_reject.
    # Fresh-project-before-migrate translates to a friendly hint instead
    # of leaking the raw SQLAlchemy traceback (#526).
    try:
        user = session.exec(select(User).where(User.email == email.lower())).first()
    except OperationalError as exc:
        translated = _no_such_table_response(exc)
        if translated is not None:
            return translated
        raise
    if user is None:
        return {"ok": False, "error": f"no user with email {email!r}"}

    reset_token = create_password_reset_token(user.id, user.password_hash, config)
    # Resolve via the shared helper so the URL auto-targets a sibling
    # ``parbaked dev --port N`` via ``.parbaked/dev_port`` (#333) — same
    # behaviour as the CLI's ``users issue-reset``.
    base_url = resolved_localhost_base_url(config)
    reset_url = f"{base_url}/auth/reset/{reset_token}"

    response: dict[str, Any] = {
        "ok": True,
        "email": user.email,
        "url": reset_url,
        "valid_for_hours": config.password_reset_expiry_hours,
    }
    # Warn only when BOTH the explicit-config path AND the running-dev
    # path failed to anchor the URL — the link target is genuinely
    # ambiguous then. With ``.parbaked/dev_port`` (#333) we no longer
    # warn just because env/.env/parbaked.toml is unset.
    if not _user_set_app_url() and _read_dev_port() is None:
        response["warning"] = (
            f"Generated reset URL for {base_url}. If your dev server is "
            "running on a different host/port, set "
            "PARBAKED_APP_URL=http://localhost:<port> before calling this tool."
        )
    return response


@_with_config_error_envelope
def tool_admin_signin() -> dict[str, Any]:
    """Mint a one-shot admin sign-in URL — break-glass recovery (#280).

    Mirrors ``parbaked admin signin``. Uses the project's local JWT
    secret via :func:`parbaked.auth.tokens.create_admin_signin_token`
    so the running app verifies the URL without any additional state.

    After #205, the token is bound to the current per-admin nonce
    stored in ``_parbaked_admin_signin_nonce``; the first verify
    rotates the nonce, so the URL is genuinely one-shot — any second
    use (or any peer URL minted off the same prior nonce) fails the
    rotation check.

    Returns ``{"ok": True, "url": "...", "valid_minutes": 15}``. The
    URL carries the signin token by design — same security shape as
    the CLI command. Anyone holding the URL becomes admin until exp
    (or until another signin burns the nonce).
    """
    if not _in_parbaked_project():
        return _outside_project('admin signin')
    from sqlalchemy.exc import OperationalError
    from sqlmodel import Session

    from parbaked.auth.tokens import (
        _ADMIN_SIGNIN_TTL_MINUTES,
        create_admin_signin_token,
    )
    from parbaked.cli._db import load_config, open_engine

    config = load_config()
    if not config.effective_approval_secret():
        return {
            "ok": False,
            "error": (
                "No JWT / approval-token secret configured. Set "
                "PARBAKED_JWT_SECRET (or PARBAKED_APPROVAL_TOKEN_SECRET) "
                "and try again."
            ),
        }

    # Fresh-project-before-migrate raises OperationalError("no such
    # table: _parbaked_admin_signin_nonce") off create_admin_signin_token
    # (#205). Translate to the same friendly hint the user-mutating
    # tools use (#526) instead of leaking the raw SQLAlchemy traceback.
    engine = open_engine()
    try:
        with Session(engine) as session:
            token = create_admin_signin_token(config, session)
    except OperationalError as exc:
        translated = _no_such_table_response(exc)
        if translated is not None:
            return translated
        raise
    # Match the CLI: auto-detect a sibling ``parbaked dev``'s bound port
    # via ``.parbaked/dev_port`` so the minted URL actually resolves to
    # the running server even when ``--port`` differs from 8000 (#333).
    from parbaked.cli.ops import resolved_localhost_base_url

    base_url = resolved_localhost_base_url(config)
    url = f"{base_url}/auth/admin/signin/{token}"

    return {
        "ok": True,
        "url": url,
        "valid_minutes": _ADMIN_SIGNIN_TTL_MINUTES,
    }


@_with_config_error_envelope
def tool_admin_bearer(ttl_hours: int = 12) -> dict[str, Any]:
    """Mint an admin Bearer token for ``/admin/api/*`` (#562).

    Returns the same admin-session JWT the cookie carries — drop it
    straight into ``Authorization: Bearer <token>`` against the JSON
    admin API. No HTML CSRF dance, no cookie scraping; the canonical
    programmatic-admin handshake.

    Pre-#562 an agent that wanted to drive ``/admin/api/*`` had to
    either replay the HTML admin login form (scrape the CSRF token off
    a GET first) or shell out to ``parbaked admin signin`` and follow
    the magic link in a browser. Both unfriendly for AI-driven
    workflows. This tool closes the gap: one MCP call, one Bearer
    token, ready to go.

    Returns ``{"ok": True, "token": "...", "token_type": "Bearer",
    "valid_hours": N}``. The token is the same shape
    ``parbaked.auth.tokens.create_admin_session_token`` mints for the
    cookie — same secret, same audience claim, same revocation table.
    Logging the cookie-flow out (``POST /auth/admin/logout``) revokes
    this token too (#359 / #424).

    ``ttl_hours`` defaults to the cookie's 12-hour ceiling; pass a
    smaller value for short-lived CI tokens.
    """
    if not _in_parbaked_project():
        return {"ok": False, "error": "not in a parbaked project (no parbaked.toml)"}

    from parbaked.auth.tokens import create_admin_session_token
    from parbaked.cli._db import load_config

    config = load_config()
    if not config.effective_approval_secret():
        return {
            "ok": False,
            "error": (
                "No JWT / approval-token secret configured. Set "
                "PARBAKED_JWT_SECRET (or PARBAKED_APPROVAL_TOKEN_SECRET) "
                "and try again."
            ),
        }

    # Coerce + range-check ttl_hours (#598). Pre-fix, ``ttl_hours="abc"``
    # leaked a raw ``TypeError`` and ``ttl_hours=2**63`` leaked an
    # ``OverflowError`` from the JWT ``exp`` claim. Reject ``bool``/
    # ``float`` explicitly — ``int(True)`` is ``1`` and ``int(0.5)`` is
    # ``0`` — same rubric as ``_coerce_port`` (#601).
    if isinstance(ttl_hours, bool):
        return {
            "ok": False,
            "error": f"ttl_hours must be an integer, got bool ({ttl_hours!r})",
        }
    if isinstance(ttl_hours, float):
        return {
            "ok": False,
            "error": f"ttl_hours must be an integer, got float ({ttl_hours!r})",
        }
    if not isinstance(ttl_hours, int):
        try:
            ttl_hours = int(ttl_hours)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return {
                "ok": False,
                "error": f"ttl_hours must be an integer (got {ttl_hours!r})",
            }
    # Cap at one week — anything longer and an agent-minted admin token
    # is a credential management problem, not a session.
    if not (1 <= ttl_hours <= 168):
        return {
            "ok": False,
            "error": f"ttl_hours must be between 1 and 168 (got {ttl_hours})",
        }

    token = create_admin_session_token(config, ttl_hours=ttl_hours)
    return {
        "ok": True,
        "token": token,
        "token_type": "Bearer",
        "valid_hours": ttl_hours,
    }


@_with_config_error_envelope
def tool_eject(
    target_dir: str | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Run ``parbaked eject`` and return the produced artifact list (#280).

    Mirrors the CLI command — calls :func:`parbaked.eject` (lifted to
    the public surface per #229) to produce a self-contained
    off-boarding export: schema.sql + data/*.csv + Dockerfile +
    fly.toml + .env.example + MANIFEST.md.

    ``target_dir`` defaults to ``./parbaked-export`` (the same default
    the CLI uses). The path must stay inside cwd — defence-in-depth
    from #285. Same containment discipline as ``tool_scaffold`` (#152).

    Eject refuses to write into a non-empty directory unless either
    (a) the directory already contains a prior parbaked-export
    MANIFEST.md, or (b) ``force=True`` is passed. Eject does NOT
    ``shutil.rmtree`` the target — files are overwritten by name, so
    unrelated artifacts in the target survive (#290).

    Returns ``{"ok": True, "target": "<abs path>", "files": [...]}``
    on success, ``{"ok": False, "error": "..."}`` on a refused
    overwrite. ``files`` lists the export's artifacts —
    schema/Dockerfile/fly.toml/.env.example/MANIFEST.md plus each
    data CSV. The agent can then read MANIFEST.md or the CSVs
    directly if it wants to verify the dump shape.
    """
    if not _in_parbaked_project():
        return _outside_project('eject')
    # #661: type-guard ``target_dir`` up front. Pre-fix, a non-str /
    # non-None argument leaked raw ``TypeError`` from the ``Path(...)``
    # construction instead of the standard envelope (same #642 family).
    if target_dir is not None and not isinstance(target_dir, str):
        return {
            "ok": False,
            "error": (
                f"target_dir must be a str or None, got "
                f"{type(target_dir).__name__}"
            ),
        }
    # #683: NUL byte (and other ASCII control chars) leak raw ``ValueError``
    # from ``Path(...)`` construction on POSIX. Reject up front with the
    # standard envelope (same #661 family).
    if target_dir is not None and any(
        ord(c) < 0x20 or c == "\x7f" for c in target_dir
    ):
        return {
            "ok": False,
            "error": (
                "target_dir must not contain NUL bytes or other ASCII "
                "control characters"
            ),
        }
    # #714: surrogate-codepoint guard. A surrogate (U+D800–U+DFFF) is a
    # valid Python str but invalid UTF-8 — encoding to bytes for the
    # filesystem write raises raw ``UnicodeEncodeError`` past the MCP
    # envelope contract. Same family as #683 (NUL byte) / #693 (control
    # chars).
    if target_dir is not None and any(
        0xD800 <= ord(c) <= 0xDFFF for c in target_dir
    ):
        return {
            "ok": False,
            "error": (
                "target_dir contains surrogate codepoints (not valid UTF-8)"
            ),
        }
    # #715: reject Unicode format / control chars (categories Cf / Cc).
    # Same family as #604 (app_name): bidi overrides (U+202E), zero-
    # width spaces (U+200B), BOM (U+FEFF) are invisible-but-present
    # codepoints that produce spoofable directory names. The ASCII
    # control-char check above only covers codepoints < 0x80; this
    # extends the rejection across the full Unicode range. Normal
    # Unicode (e.g. ``café``) stays accepted on filesystem args — only
    # format / control categories are rejected.
    if target_dir is not None:
        for ch in target_dir:
            if unicodedata.category(ch) in {"Cf", "Cc"}:
                return {
                    "ok": False,
                    "error": (
                        "target_dir must not contain Unicode format or "
                        "control characters (e.g. U+202E right-to-left "
                        "override, U+200B zero-width space) — they "
                        "produce spoofable directory names. Got "
                        f"codepoint U+{ord(ch):04X}."
                    ),
                }
    # #693: long-path guard. Pre-fix, a ≥255-char ``target_dir`` tripped
    # the OS-level filename limit and leaked raw ``OSError`` instead of
    # the standard envelope. Same family as #641 / #648 (route path
    # length).
    if target_dir is not None and len(target_dir) > 240:
        return {
            "ok": False,
            "error": (
                f"target_dir too long: {len(target_dir)} chars (max 240)"
            ),
        }
    # #695: type-guard ``force`` BEFORE the eject export below. Pre-fix,
    # ``tool_eject(force=None)`` (and 42 / "true" / []) was silently
    # truthy-coerced — eject would overwrite a non-empty target_dir
    # (force-truthy) when the agent didn't actually pass ``True``, or
    # refuse a directory the agent meant to clobber. Same #601 family
    # as ``_coerce_port``.
    if not isinstance(force, bool):
        return {
            "ok": False,
            "error": f"force must be a bool, got {type(force).__name__}",
        }

    from parbaked.cli._db import load_config
    from parbaked.eject import DEFAULT_OUTPUT
    from parbaked.eject import eject as _eject
    from parbaked.exceptions import EjectError

    target_path = (
        DEFAULT_OUTPUT if target_dir is None else Path(target_dir).expanduser()
    )

    # Resolve through cwd so a relative path lands inside the project,
    # an absolute path is honoured, and the containment check below
    # can reason against the resolved form. Resolve the parent because
    # the target itself may not exist yet on first call.
    target_abs = (
        target_path
        if target_path.is_absolute()
        else (Path.cwd() / target_path)
    ).resolve()
    cwd = Path.cwd().resolve()
    # Containment stays as defence-in-depth even though eject no longer
    # rmtree's the target (#290): an agent invoking ``tool_eject`` with
    # ``target_dir="."`` and ``force=True`` would otherwise scatter
    # schema.sql / Dockerfile / fly.toml / .env.example / MANIFEST.md
    # into the project root, clobbering live files. The scaffold tool's
    # containment check intentionally allows ``parent == cwd`` because
    # scaffold creates a subdirectory; eject's contract is different.
    # (#280 Devin — critical-vector belt; #290 — refuse-or-overwrite is
    # the braces.)
    if target_abs == cwd or not target_abs.is_relative_to(cwd):
        return {
            "ok": False,
            "error": (
                "eject target_dir must be a STRICT subdirectory of the "
                "current working directory — pointing at cwd itself would "
                "scatter export files across the project tree."
            ),
        }

    config = load_config()
    try:
        out = _eject(target_abs, config=config, force=force)
    except EjectError as exc:
        return {"ok": False, "error": str(exc)}

    # List the artifacts written so the agent can read / iterate without
    # an extra directory walk. Sort for determinism — the agent shouldn't
    # have to assume any particular ordering, but stable output makes
    # the tool predictable.
    files = sorted(
        str(p.relative_to(out))
        for p in out.rglob("*")
        if p.is_file()
    )
    return {
        "ok": True,
        "target": str(out),
        "files": files,
    }


@_with_config_error_envelope
def tool_email_setup_status() -> dict[str, Any]:
    """Report whether Resend is configured and which email mode is active.

    Delegates to :func:`parbaked.operations.email_status.email_status_dict`
    so this surface and the CLI's ``parbaked email status`` command
    return the exact same shape (#338).
    """
    if not _in_parbaked_project():
        return _outside_project('email status')
    from parbaked.cli._db import load_config
    from parbaked.operations.email_status import email_status_dict

    return email_status_dict(load_config())


def tool_deploy_status() -> dict[str, Any]:
    """Report whether ``parbaked deploy`` has run, with the fly URL if so."""
    if not _in_parbaked_project():
        return _outside_project('deploy status')
    state_path = Path(".parbaked/deploy.json")
    if not state_path.exists():
        return {"ok": True, "deployed": False}
    try:
        state = json.loads(state_path.read_text())
    except json.JSONDecodeError:
        return {"ok": True, "deployed": False}
    app_name = state.get("fly_app_name")
    return {
        "ok": True,
        "deployed": bool(app_name),
        "fly_app_name": app_name,
        "url": f"https://{app_name}.fly.dev" if app_name else None,
        "first_deploy_at": state.get("first_deploy_at"),
    }


@_with_config_error_envelope
def tool_status() -> dict[str, Any]:
    """Single-screen project state. Mirrors ``parbaked status`` output (#279).

    Today an agent has to call ``email_setup_status`` AND
    ``deploy_status`` separately and reassemble the picture. This one
    returns the same data sources the CLI's :func:`parbaked.cli.main.status`
    command pulls (load_config, .parbaked/deploy.json, SchemaVersion,
    .parbaked.json key list) in a single structured dict — no
    typer.echo / rich line formatting, no walls of color codes.

    Secret values are NEVER returned — only the *names* of keys present
    in ``.parbaked.json``. Even partial values give an attacker a head
    start on brute-forcing the rest, and tooling that prints secrets is
    how secrets leak into shell history / screenshots / pair sessions.
    The CLI status command has the same discipline.
    """
    import json as _json

    if not _in_parbaked_project():
        return _outside_project('status')

    from parbaked import __version__
    from parbaked.cli._db import load_config

    config = load_config()

    # Email block — same logic as tool_email_setup_status, returned as
    # a nested dict so the agent doesn't have to second-guess which
    # top-level keys are present in which mode.
    if not config.email_enabled:
        email_block: dict[str, Any] = {"mode": "disabled"}
    elif config.resend_key:
        email_block = {
            "mode": "resend",
            "from": config.effective_mail_from(),
            "admin_email": config.admin_email,
        }
    else:
        email_block = {
            "mode": "console",
            "admin_email": config.admin_email,
        }

    # Deploy block — same logic as tool_deploy_status. Always present
    # so the consumer can branch on ``deploy.deployed`` without
    # checking for key existence first.
    deploy_block: dict[str, Any] = {"deployed": False}
    state_path = Path(".parbaked/deploy.json")
    if state_path.exists():
        try:
            state = _json.loads(state_path.read_text())
        except (OSError, _json.JSONDecodeError):
            state = {}
        fly_app_name = state.get("fly_app_name")
        if fly_app_name:
            deploy_block = {
                "deployed": True,
                "fly_app_name": fly_app_name,
                "url": f"https://{fly_app_name}.fly.dev",
                "first_deploy_at": state.get("first_deploy_at"),
            }

    # Migration status — best-effort. A brand-new project that hasn't
    # booted yet has no DB. We mirror the CLI's "no DB yet" /
    # "applied N / latest M" shape but as structured fields so the
    # agent doesn't have to regex a free-form line.
    migrations_block: dict[str, Any] = {"state": "unknown"}
    try:
        from parbaked.migrations import LATEST_VERSION

        latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
    except ImportError:
        latest = None
    try:
        from sqlalchemy import inspect as _sa_inspect
        from sqlmodel import Session, select

        from parbaked.auth.models import SchemaVersion
        from parbaked.cli._db import open_engine

        engine = open_engine()
        inspector = _sa_inspect(engine)
        if inspector.has_table("_parbaked_schema_version"):
            with Session(engine) as session:
                row = session.exec(select(SchemaVersion)).first()
                current = row.version if row else 0
            migrations_block = {
                "state": "applied",
                "applied": current,
                "latest": latest,
                "up_to_date": (latest is not None and current == latest),
            }
        else:
            migrations_block = {"state": "no_db"}
    except Exception as exc:  # noqa: BLE001 — status must never crash
        migrations_block = {"state": "error", "error_type": exc.__class__.__name__}

    # Secret names only — values are never returned. Same discipline as
    # the CLI's status command.
    secrets_block: dict[str, Any]
    secrets_path = Path(".parbaked.json")
    if secrets_path.exists():
        try:
            stored = _json.loads(secrets_path.read_text())
        except (OSError, _json.JSONDecodeError):
            stored = {}
        secrets_block = {"file": str(secrets_path), "names": sorted(stored.keys())}
    else:
        secrets_block = {"file": None, "names": []}

    return {
        "ok": True,
        "parbaked_version": __version__,
        "app_name": config.app_name,
        "app_url": config.app_url,
        "env": str(config.env),
        # ``database_url`` is a config field, not a secret in the
        # ``.parbaked.json`` sense — SQLite URLs are paths, Postgres
        # URLs are deploy-time configured. The CLI status prints it
        # verbatim and we mirror that.
        "database_url": str(config.database_url),
        "email": email_block,
        "deploy": deploy_block,
        "migrations": migrations_block,
        "secrets": secrets_block,
    }


def tool_dev(port: int = 8000) -> dict[str, Any]:
    """Start ``parbaked dev`` in the background. Returns the local URL.

    The dev server is left running; the agent should expect the user to
    interact with the running app and call ``deploy`` when ready.
    """
    if not _in_parbaked_project():
        return _outside_project('dev')
    # Coerce non-int ``port`` to int up front (#579). Pre-fix,
    # ``tool_dev(port="abc")`` let the raw ``TypeError`` from the
    # downstream ``int(port)`` / ``socket.connect_ex`` escape the tool
    # boundary, leaving the MCP transport with an opaque crash instead
    # of a structured ``{ok: False, error: ...}`` envelope.
    port, error = _coerce_port(port)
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
    if not _port_bindable(port):
        return {
            "ok": False,
            "error": (
                f"port {port} requires elevated privileges "
                "(privileged port; try a port >= 1024)"
            ),
        }
    # Idempotency guard (#184): if something's already listening on this
    # port, assume it's a previous ``tool_dev`` call's uvicorn and return
    # the same URLs without spawning a doomed second process.
    if _port_in_use(port):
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
    cmd = ["uvicorn", "parbaked.runtime:create_app", "--factory",
           "--port", str(port), "--host", "127.0.0.1", "--reload"]
    # Mirror `parbaked dev` (cli/ops.py): prefer `uv run uvicorn` so we
    # pin to the project pyproject + auto-recover from "no .venv yet"
    # rather than launching whatever ``uvicorn`` happens to be first on
    # $PATH.
    if shutil.which("uv") is not None:
        cmd = ["uv", "run", *cmd]
    proc = subprocess.Popen(
        cmd,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        env={**os.environ, "PARBAKED_APP_URL": f"http://localhost:{port}"},
    )
    return {
        "ok": True,
        "pid": proc.pid,
        "url": f"http://localhost:{port}",
        "admin_url": f"http://localhost:{port}/auth/admin",
        "log": str(log_path),
    }


def tool_deploy() -> dict[str, Any]:
    """Run the deploy operation synchronously. Returns the live URL on
    success. This is the "ship it" tool — assumes ``parbaked init`` has
    already onboarded the project to fly.

    Pre-#228 this tool shelled out to the CLI binary
    (``subprocess.run(["parbaked", "deploy"])``) because there was no
    Python entry point for "deploy". Now both surfaces call
    :func:`parbaked.operations.deploy.run_deploy` directly so the MCP
    and CLI surfaces can't drift.
    """
    if not _in_parbaked_project():
        return _outside_project('deploy')
    # Reuse the wizard's state to grab the fly app name.
    from parbaked.cli.deploy_wizard import _load_state, already_onboarded
    if not already_onboarded():
        return {
            "ok": False,
            "error": (
                "Project hasn't been onboarded to fly yet. Run "
                "`parbaked init` from a terminal first — it handles the "
                "fly auth + launch flow which doesn't fit cleanly into "
                "the MCP model (it opens a browser, prompts for input)."
            ),
        }
    if shutil.which("fly") is None:
        return {
            "ok": False,
            "error": (
                "flyctl is not installed. Install it from "
                "https://fly.io/docs/flyctl/install/ "
                "(or `brew install flyctl` on macOS) and try again."
            ),
        }
    from parbaked.cli._db import load_config
    from parbaked.exceptions import ParbakedError
    from parbaked.operations.deploy import run_deploy

    try:
        config = load_config()
        rc = run_deploy(config)
    except (ParbakedError, ValueError) as exc:
        # ``ValueError`` covers malformed parbaked.toml — pydantic-settings'
        # toml source raises ``tomllib.TOMLDecodeError`` (a ``ValueError``
        # subclass) on syntax errors. ``ParbakedError`` covers the
        # generator's own friendly-error path (#121, #193, #221). Devin
        # caught that narrowing to only ParbakedError dropped malformed-
        # toml back into an unhandled exception inside MCP.
        return {"ok": False, "error": str(exc)}
    if rc != 0:
        return {"ok": False, "error": f"fly deploy exited {rc}"}
    state = _load_state()
    app_name = state.get("fly_app_name", "")
    return {
        "ok": True,
        "url": f"https://{app_name}.fly.dev" if app_name else None,
        "fly_app_name": app_name,
    }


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


def run() -> None:
    """Entry point for ``parbaked mcp`` CLI command. Blocks on stdio."""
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
        "directly (#280).",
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
}


# Quiet a bunch of unused-import linters that look at the module surface.
_ = contextlib
