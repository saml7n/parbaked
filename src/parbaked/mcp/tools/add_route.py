"""``tool_add_route`` — generate a ``routes/*.py`` file (#760 split).

Pre-#760 this lived inside ``parbaked.mcp.server``; the split moves the
definition here. ``server.py`` re-exports the function so
``from parbaked.mcp.server import tool_add_route`` still resolves.

The subtree-reservation check delegates to
:mod:`parbaked._reserved_paths` (#789 Lift 5 — single source of truth,
mirrors #755 Lifts 1-4). The kernel-mounted exact-path set comes from
:func:`parbaked._kernel_routes.get_kernel_exact_paths` (#898 — single
source of truth for kernel-mounted exact paths, mirrors #877's
prefix-tuple consolidation). The local ``_FASTAPI_OWNED_EXACT`` set
covers FastAPI's own exact paths (``/docs``, ``/redoc``,
``/openapi.json``) that FastAPI mounts itself — pinned here so the
MCP tool doesn't need a live FastAPI instance to know what's
reserved.

Pre-#898 this module carried its own hardcoded ``_RESERVED_EXACT``
literal that listed ``/health`` but missed ``/healthz`` (added by the
4B-LOW1 k8s-alias work in v1.4.0). ``tool_add_route("/healthz")``
returned ``ok=True`` and wrote the file; the next ``parbaked dev``
boot failed hard with a runtime collision against the kernel-mounted
``/healthz`` alias — the write-then-fail UX the tool's docstring
explicitly says it prevents. Reading from
:func:`get_kernel_exact_paths` closes the drift AND any future k8s
alias addition (``/readyz``, ``/livez``) inherits the rejection
automatically.
"""

from __future__ import annotations

import keyword
import os
import re
import textwrap
from pathlib import Path
from typing import Any

from parbaked._kernel_routes import get_kernel_exact_paths
from parbaked._reserved_paths import is_reserved_path
from parbaked.cli._paths import validate_path_arg
from parbaked.mcp._shared import load_config, with_config_error_envelope

#: FastAPI-owned EXACT paths the consumer can't claim. FastAPI mounts
#: ``/docs``, ``/redoc``, ``/openapi.json`` itself when ``Parbaked(...)``
#: wraps the app — listing them here keeps the MCP tool able to reject
#: them without a live FastAPI instance.
#:
#: Parbaked-kernel-mounted exact paths (``/health``, ``/healthz``,
#: future k8s aliases) live in
#: :func:`parbaked._kernel_routes.get_kernel_exact_paths` (#898 single
#: source of truth) and are unioned in below. Pre-#898 this module
#: carried both sets in one hardcoded ``_RESERVED_EXACT`` literal; the
#: ``/healthz`` drift surfaced when a v1.4.0 kernel-mount addition
#: wasn't propagated here, and TESTER Phase 7 pen-test on v1.4.1a3
#: caught the write-then-fail UX.
#:
#: The subtree reservation (``/auth/*``, ``/admin/api/*``) is enforced
#: by :func:`parbaked._reserved_paths.is_reserved_path`; this set
#: covers exact-match paths that aren't under those subtrees (or, in
#: the case of ``/auth`` / ``/admin/api``, the bare prefix string —
#: which ``is_reserved_path`` already covers, but listing them keeps
#: the error message specific). Reserved-name pattern mirrors
#: ``_RESERVED_MODEL_NAMES`` (#484/#507).
#:
#: NOTE: ``/admin`` is NOT in this set — a consumer SPA route at
#: ``/admin/foo`` (an in-app admin dashboard distinct from parbaked's
#: ``/auth/admin/*`` HTML tree) is legitimate consumer territory.
#: Pre-#789, the tool over-blocked ALL of ``/admin/*`` (false-positive
#: that bounced legit consumer HTML pages). Post-#789 only
#: ``/admin/api/`` is reserved, consistent with the SPA-fallback scope
#: split documented in ``runtime.py`` ``_BACKEND_PREFIXES``.
#:
#: Closes #521 (``/auth/*`` + ``/health``), #530 (``/docs`` /
#: ``/redoc``), #789 (``/admin/*`` over-block + ``/admin/api/*``
#: under-block drift between this tool and ``runtime``), and #898
#: (``/healthz`` drift between kernel mount and MCP-tool literal).
_FASTAPI_OWNED_EXACT: frozenset[str] = frozenset({
    "/docs",
    "/redoc",
    "/openapi.json",
})


def _reserved_path_collision(path: str) -> str | None:
    """Return a reservation label if ``path`` collides with one parbaked
    (or FastAPI under parbaked) owns, else ``None``.

    Exact-match paths return themselves (``"/health"``). Subtree
    matches return the prefix glob (``"/auth/*"`` / ``"/admin/api/*"``)
    so the error message can name the rule, not just one offending
    leaf.

    Subtree reservation goes through
    :func:`parbaked._reserved_paths.is_reserved_path` (#789 Lift 5
    single source of truth). The exact-match table here unions the
    kernel-mounted exact paths from
    :func:`parbaked._kernel_routes.get_kernel_exact_paths` (#898
    — ``/health``, ``/healthz``, future k8s aliases) with the
    FastAPI-owned exact paths (``/docs``, ``/redoc``,
    ``/openapi.json``) that FastAPI mounts itself.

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
    # Union the kernel-mounted exact paths with the FastAPI-owned ones.
    # Pulling the kernel set live (not stashed in a module-level frozen
    # snapshot) means a runtime-time addition to
    # ``get_kernel_exact_paths()`` flows through without an explicit
    # re-import — the same shape ``is_reserved_path`` uses for the
    # prefix tuple. The set itself is a frozenset so the union is
    # constant-time per call and the result hashable.
    reserved_exact = get_kernel_exact_paths() | _FASTAPI_OWNED_EXACT
    if candidate in reserved_exact:
        return candidate
    if is_reserved_path(candidate):
        # Name the reserved subtree, not the offending leaf.
        if candidate == "/auth" or candidate.startswith("/auth/"):
            return "/auth/*"
        return "/admin/api/*"
    return None


@with_config_error_envelope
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
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project('add_route')
    # #924: surface a broken ``parbaked.toml`` BEFORE writing any
    # ``routes/*.py`` file. Pre-fix, ``tool_add_route('/foo')`` against
    # a malformed parbaked.toml returned ``ok: True`` and wrote the
    # route file — agents would then layer further routes on top of a
    # project that won't boot. Every OTHER MCP tool surfaces the TOML
    # parse error via :func:`parbaked.mcp._shared.load_config` (the
    # ``ParbakedConfig`` constructor's ``_read_file`` translates
    # ``tomllib.TOMLDecodeError`` into ``ParbakedConfigError``, and the
    # ``@with_config_error_envelope`` decorator wraps it as the standard
    # MCP envelope). Mirror the same precheck here so the broken-toml
    # gate is byte-identical across the tool surface. The result is
    # intentionally discarded — we only need the parse to fire.
    load_config()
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
    # #755 Lift 1: shared path-arg guards (NUL / control chars,
    # surrogate codepoints, Unicode Cf/Cc) BEFORE the structural
    # checks below. Pre-#755 ``tool_add_route`` had no NUL / surrogate
    # / Cf-Cc guard at all — a path like ``/foo\x00bad`` would either
    # be silently truncated or leak a raw ``ValueError`` past the MCP
    # envelope. Family carry-over from #683 / #693 / #714 / #715,
    # closed structurally by the shared helper. The per-segment +
    # total-length caps (#641 / #648) are also threaded through here
    # so every guard lives in one place.
    reason = validate_path_arg(
        path, "path", max_segment_len=100, max_total_len=240,
    )
    if reason is not None:
        return {"ok": False, "error": reason}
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
    # #641 / #648: per-segment and total-length caps moved up into
    # the shared ``validate_path_arg`` call earlier in this function
    # (#755 Lift 1). The guards still fire before the filesystem
    # write; they just live in the shared helper now so every CLI
    # verb + MCP tool inherits the same cap surface.

    # Each segment must be either a valid Python module name (static
    # segment — the autoloader imports route files via ``importlib`` and
    # derives module names from path segments) OR a FastAPI-style
    # path-param segment shaped ``{name}`` where ``name`` is a valid
    # Python identifier (#15). Path-param segments stay in the route
    # decorator and never become part of a filename, so the identifier
    # rule applies to the bare param name inside the braces.
    #
    # The split: leading STATIC segments make up the filename (and the
    # router prefix), and from the first path-param segment onward the
    # remainder threads through to the ``@router.get(...)`` decorator
    # string. So ``/pin/{id}`` → file ``routes/pin.py``, prefix
    # ``/pin``, decorator ``"/{id}"``, handler ``(id: str)``.
    # ``/pin/{pin_id}/comments/{comment_id}`` → file ``routes/pin.py``,
    # prefix ``/pin``, decorator ``"/{pin_id}/comments/{comment_id}"``,
    # handler ``(pin_id: str, comment_id: str)``. The "static segments
    # before the first param" rule keeps the filename derivation
    # unambiguous and mirrors how a hand-written ``routes/pin.py`` with
    # ``@router.get("/{id}")`` already mounts under the autoloader.
    #
    # Pre-#15 every curly-brace segment was rejected outright with a
    # hint pointing at manual file editing (#644). That was a regression
    # on parbaked's agent-native positioning — every CRUD
    # ``GET /resource/{id}`` and ``DELETE /resource/{id}`` flow required
    # post-tool-call manual fixing. Sam 2026-05-25: "Allow path-params
    # with explicit type defaulting to str."
    static_parts: list[str] = []
    param_parts: list[str] = []  # raw segments after the first param (incl. statics)
    param_names: list[str] = []  # just the {name} bare names, in order
    seen_param = False
    for segment in parts:
        is_param = (
            len(segment) >= 2 and segment.startswith("{") and segment.endswith("}")
        )
        if is_param:
            inner = segment[1:-1]
            if not inner:
                return {
                    "ok": False,
                    "error": (
                        f"route path segment {segment!r} is an empty "
                        "path parameter — give it a name "
                        "(e.g. '{id}', '{user_id}')."
                    ),
                }
            if not inner.isidentifier() or keyword.iskeyword(inner):
                return {
                    "ok": False,
                    "error": (
                        f"route path-param name {inner!r} (in segment "
                        f"{segment!r}) is not a valid Python identifier. "
                        "Use letters, digits, and underscores; no "
                        "leading digit; not a reserved keyword."
                    ),
                }
            if inner in param_names:
                return {
                    "ok": False,
                    "error": (
                        f"route path-param name {inner!r} appears more "
                        f"than once in {path!r}; each path parameter "
                        "must be unique within a single route."
                    ),
                }
            seen_param = True
            param_parts.append(segment)
            param_names.append(inner)
            continue
        # Stray ``{`` / ``}`` in a non-param segment is a malformed
        # path-param — point at the right shape.
        if "{" in segment or "}" in segment:
            return {
                "ok": False,
                "error": (
                    f"route path segment {segment!r} has unbalanced or "
                    "embedded curly braces. Path parameters must be a "
                    "WHOLE segment shaped '{name}' where 'name' is a "
                    "valid Python identifier (e.g. '/pin/{id}', "
                    "'/pin/{pin_id}/comments/{comment_id}')."
                ),
            }
        # Static segment — must be a valid Python module name (it
        # either becomes a directory or, for the last static segment
        # before any param, the filename leaf).
        if not segment.isidentifier() or keyword.iskeyword(segment):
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
        if seen_param:
            # A static segment AFTER the first param stays in the
            # route decorator (alongside the params), it doesn't
            # affect the filename.
            param_parts.append(segment)
        else:
            static_parts.append(segment)

    # Need at least one leading static segment so the file has a name.
    # ``/{id}`` has no static prefix — there's no obvious filename leaf
    # and ``routes/index.py`` is the rejected root-shadow case (#416).
    if not static_parts:
        return {
            "ok": False,
            "error": (
                f"path {path!r} starts with a path parameter — "
                "tool_add_route needs at least one leading static "
                "segment so the route file has a name (e.g. "
                "'/items/{id}', not '/{id}'). Pick a resource name "
                "for the leading segment."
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
    # STATIC segment (which becomes the filename) triggers the
    # rejection (#525, #534). ``static_parts[-1]`` (not ``parts[-1]``)
    # so a path like ``/foo/{id}`` — where ``parts[-1]`` is the param
    # ``{id}`` but the filename leaf is the static ``foo`` — checks
    # the right segment (#15).
    if static_parts[-1].startswith("_"):
        return {
            "ok": False,
            "error": (
                "leading-underscore route filenames are reserved "
                f"(route file {static_parts[-1]!r}.py would be skipped "
                "by the runtime's autoloader); pick a non-underscore "
                "final path segment"
            ),
        }
    # ``/index`` (and ``/api/index``, etc.) would write a file the
    # autoloader's ``_path_to_prefix`` strips ``index`` from to derive
    # the URL prefix — so a path like ``/index`` ends up mounted at
    # ``/`` (the same crash the root-path rejection above is preventing),
    # and ``/api/index`` ends up mounted at ``/api`` (the response's
    # ``mounted_at`` field would lie). Reject any trailing ``index``
    # segment up front so the operator picks a leaf name that produces
    # an accurate mount (Devin caught this — #416 review). Check the
    # last STATIC segment, not the last URL segment, so a path like
    # ``/index/{id}`` (param suffix on the index leaf) still trips
    # the rejection — the filename ``index.py`` is what causes the
    # mount-prefix drift, regardless of what params hang off it (#15).
    if static_parts[-1] == "index":
        mounted_at = (
            "/" if len(static_parts) == 1
            else "/" + "/".join(static_parts[:-1])
        )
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
    routes_dir = Path("routes").resolve()
    rel = Path("routes") / Path(*static_parts[:-1]) / f"{static_parts[-1]}.py"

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
    leaf_name = f"{static_parts[-1]}.py".casefold()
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

    # Decorator path = ``param_parts`` joined with ``/`` and a leading
    # ``/`` if non-empty. Empty (no path-params) → ``""`` (the
    # pre-#15 shape, mounted at the bare prefix). The router is
    # included with ``prefix = "/" + "/".join(static_parts)`` so the
    # effective URL is ``prefix + decorator`` — matching how
    # ``runtime._path_to_prefix`` + FastAPI's ``include_router`` mount
    # a hand-written route file.
    decorator_path = "/" + "/".join(param_parts) if param_parts else ""
    # Handler signature: ``str`` defaults for every path-param, in the
    # order they appear in the URL. Sam's ruling: "default the type to
    # str, pass through to FastAPI as the path-param." Agents can edit
    # the generated file to widen to ``int`` / ``UUID`` / a Pydantic
    # model if they want stricter coercion.
    param_sig = ", ".join(f"{name}: str" for name in param_names)
    if requires_auth:
        # Path-params come first; the auth dependency stays last so
        # the generated signature reads left-to-right URL-order then
        # injected deps (the FastAPI idiom).
        sig = (
            f"{param_sig}, user = Depends(current_user)"
            if param_sig
            else "user = Depends(current_user)"
        )
        body = textwrap.dedent(f'''\
            """Generated by parbaked MCP server."""

            from fastapi import APIRouter, Depends
            from parbaked import current_user

            router = APIRouter()


            @router.{method}("{decorator_path}")
            def handler({sig}):
                # TODO: fill in the handler body
                return {{"email": user.email}}
            ''')
    else:
        body = textwrap.dedent(f'''\
            """Generated by parbaked MCP server."""

            from fastapi import APIRouter

            router = APIRouter()


            @router.{method}("{decorator_path}")
            def handler({param_sig}):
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
    #
    # ``mounted_at`` includes ANY path-param segments so the response
    # describes the full URL surface — ``/pin/{id}`` mounts at
    # ``/pin/{id}`` (the decorator path threaded through), not just
    # the ``/pin`` prefix. The agent gets back the same shape they
    # passed in, post-normalisation.
    mounted_at = "/" + "/".join(parts)
    result: dict[str, Any] = {
        "ok": True,
        "file": str(rel),
        "mounted_at": mounted_at,
        "method": method.upper(),
        "requires_auth": requires_auth,
    }
    if param_names:
        # Surface the parsed param names so callers can confirm the
        # ``str``-typed signature lines up with what they expect, and
        # so a quick test pin against the response shape ("did the
        # tool parse `pin_id` and `comment_id` correctly?") doesn't
        # need to round-trip through reading the generated file.
        result["path_params"] = list(param_names)
    return result
