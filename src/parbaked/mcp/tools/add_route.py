"""``tool_add_route`` — generate a ``routes/*.py`` file (#760 split).

Pre-#760 this lived inside ``parbaked.mcp.server``; the split moves the
definition here. ``server.py`` re-exports the function so
``from parbaked.mcp.server import tool_add_route`` still resolves.

The subtree-reservation check delegates to
:mod:`parbaked._reserved_paths` (#789 Lift 5 — single source of truth,
mirrors #755 Lifts 1-4). The kernel-mounted exact-path set comes from
:func:`parbaked._kernel_routes.get_kernel_exact_paths` (#898 — single
source of truth for kernel-mounted exact paths, mirrors #877's
prefix-tuple consolidation).

Post-#929 the FULL collision check (subtree + kernel-exact +
FastAPI-owned exact + file-vs-directory) routes through the unified
:func:`parbaked._kernel_routes.claim_check` registry with
:attr:`ClaimKind.ADD_ROUTE`. The MCP tool, the runtime autoloader,
:func:`parbaked._reserved_paths.is_reserved_path`, and
:class:`parbaked.body_limit.BodySizeLimitMiddleware` all now ask the
same registry with the kind axis selecting which question is being
asked. Pre-#929 each site held its own predicate function and they
disagreed silently on edge cases (TESTER Phase 2C external review
flagged the 4-way ``/admin/`` asymmetry — #929).

Pre-#898 this module carried its own hardcoded ``_RESERVED_EXACT``
literal that listed ``/health`` but missed ``/healthz`` (added by the
4B-LOW1 k8s-alias work in v1.4.0). ``tool_add_route("/healthz")``
returned ``ok=True`` and wrote the file; the next ``parbaked dev``
boot failed hard with a runtime collision against the kernel-mounted
``/healthz`` alias — the write-then-fail UX the tool's docstring
explicitly says it prevents. Reading from the registry closes the
drift AND any future k8s alias addition (``/readyz``, ``/livez``)
inherits the rejection automatically.

#930 added a sibling drift: ``tool_add_route('/admin/')`` writes
``routes/admin.py`` while ``tool_add_route('/admin/foo')`` writes
``routes/admin/foo.py`` — the on-disk layout ends up with a
``routes/admin.py`` file AND a ``routes/admin/`` directory. The
autoloader handles the import via ``spec_from_file_location`` which
bypasses the package-vs-module ambiguity, but the eject path's
``from routes.admin import router`` shape breaks (Python prefers
file over directory and ignores the directory's contents). The
unified registry's :attr:`ClaimResult.FILE_DIR_COLLISION` return
catches the collision shape and surfaces it as a structured rejection
before the file lands.
"""

from __future__ import annotations

import ast
import keyword
import os
import re
import textwrap
from pathlib import Path
from typing import Any

from pydantic import StrictBool
from starlette.routing import compile_path

from parbaked._kernel_routes import (
    ClaimKind,
    ClaimResult,
    claim_check,
    get_fastapi_owned_exact_paths,
)
from parbaked.cli._paths import validate_path_arg
from parbaked.mcp._shared import load_config, with_config_error_envelope
from parbaked.runtime import _path_to_prefix

#: Back-compat re-export — pre-#929 :mod:`parbaked.mcp.server`
#: re-exports this name for tests that asserted the FastAPI-owned
#: exact set lived on the tool module. The single source of truth
#: moved to :func:`parbaked._kernel_routes.get_fastapi_owned_exact_paths`
#: (#929 consolidation), and this alias snapshots the helper at import
#: time so the back-compat shape stays a frozenset.
_FASTAPI_OWNED_EXACT: frozenset[str] = get_fastapi_owned_exact_paths()


def _reserved_path_collision(
    path: str, routes_dir: Path | None = None
) -> tuple[str, ClaimResult] | None:
    """Return ``(label, claim)`` if ``path`` collides with a reserved
    surface, else ``None``.

    ``label`` is the human-readable offender (``"/health"`` for an
    exact match, ``"/auth/*"`` for a subtree, the offending sibling
    path for a file-vs-dir collision) so the error message can name
    the rule, not just one offending leaf. ``claim`` is the
    :class:`ClaimResult` enum the registry returned — callers that
    want to specialise the error wording per claim-kind (e.g. "FastAPI
    owns /docs" vs "parbaked owns /health" vs "routes/admin.py and
    routes/admin/ both exist") can branch on it.

    Subtree reservation, kernel-mounted exact paths, FastAPI-owned
    exact paths, and file-vs-directory collision all route through the
    unified :func:`parbaked._kernel_routes.claim_check` registry with
    :attr:`ClaimKind.ADD_ROUTE` (#929 / #930 — single source of
    truth, replaces the per-site predicate functions).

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
    claim = claim_check(candidate, kind=ClaimKind.ADD_ROUTE, routes_dir=routes_dir)
    if claim is ClaimResult.AVAILABLE:
        return None
    if claim is ClaimResult.KERNEL_OWNED:
        # Exact-match kernel paths echo the offender; subtree matches
        # name the rule.
        if candidate in {"/auth", "/admin/api"} or candidate.startswith(("/auth/", "/admin/api/")):
            label = (
                "/auth/*"
                if (candidate == "/auth" or candidate.startswith("/auth/"))
                else "/admin/api/*"
            )
        else:
            label = candidate
        return (label, claim)
    if claim is ClaimResult.FASTAPI_OWNED:
        return (candidate, claim)
    if claim is ClaimResult.FILE_DIR_COLLISION:
        # Report the on-disk sibling that the proposed write would
        # collide with — the agent gets the actual offending path,
        # not just the abstract rule. Recompute the offender path the
        # registry would have flagged so the error message can name
        # it directly.
        assert routes_dir is not None  # registry only returns this when set
        offender = _file_dir_collision_offender(path, routes_dir)
        return (offender or candidate, claim)
    return None  # pragma: no cover — exhaustive over ClaimResult


def _file_dir_collision_offender(path: str, routes_dir: Path) -> str | None:
    """Return the on-disk path the proposed ``path`` write collides
    with under the file-vs-directory rule (#930), or ``None``.

    Mirrors the detection logic in
    :func:`parbaked._kernel_routes._detect_file_dir_collision` — walks
    every prefix of the URL segments looking for a sibling-file shape,
    then checks the leaf for a sibling-directory shape. Returns the
    first match so the rejection message can name the exact on-disk
    offender.
    """
    parts = [p for p in path.strip("/").split("/") if p]
    if not parts:
        return None
    for i in range(1, len(parts)):
        ancestor_file = routes_dir.joinpath(*parts[:i]).with_suffix(".py")
        if ancestor_file.is_file():
            return str(ancestor_file)
    leaf_dir = routes_dir.joinpath(*parts)
    if leaf_dir.is_dir():
        return str(leaf_dir)
    return None


def _registered_get_path(node: ast.expr) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if not (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "router"
        and func.attr in {"get", "api_route", "add_api_route"}
    ):
        return None
    keywords = {kw.arg: kw.value for kw in node.keywords}
    methods = keywords.get("methods")
    if (
        func.attr != "get"
        and methods is not None
        and not (isinstance(methods, ast.Constant) and methods.value is None)
        and not (
            isinstance(methods, (ast.List, ast.Tuple, ast.Set))
            and any(
                isinstance(item, ast.Constant)
                and isinstance(item.value, str)
                and item.value.upper() == "GET"
                for item in methods.elts
            )
        )
    ):
        return None
    path = node.args[0] if node.args else keywords.get("path")
    return path.value if isinstance(path, ast.Constant) and isinstance(path.value, str) else None


def _stream_collision(routes_dir: Path, stream_at: str) -> Path | None:
    stream_at = stream_at.rstrip("/")
    for source in sorted(routes_dir.rglob("*.py")):
        if source.name.startswith("_"):
            continue
        try:
            tree = ast.parse(source.read_bytes(), filename=str(source))
        except (OSError, SyntaxError):
            continue
        prefix = _path_to_prefix(source.relative_to(routes_dir))
        router_prefix = ""
        for statement in tree.body:
            if not isinstance(statement, ast.Assign) or not any(
                isinstance(target, ast.Name) and target.id == "router"
                for target in statement.targets
            ):
                continue
            if isinstance(statement.value, ast.Call):
                for argument in statement.value.keywords:
                    if (
                        argument.arg == "prefix"
                        and isinstance(argument.value, ast.Constant)
                        and isinstance(argument.value.value, str)
                    ):
                        router_prefix = argument.value.value
        for statement in tree.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                calls = statement.decorator_list
            elif isinstance(statement, ast.Expr):
                calls = [statement.value]
            else:
                continue
            for call in calls:
                path = _registered_get_path(call)
                if path is None:
                    continue
                mounted_path = prefix + router_prefix + path
                if mounted_path.rstrip("/") == stream_at:
                    return source.relative_to(routes_dir)
                if "{" in mounted_path:
                    try:
                        pattern, _, _ = compile_path(mounted_path)
                    except (AssertionError, ValueError):
                        continue
                    if pattern.match(stream_at) or pattern.match(f"{stream_at}/"):
                        return source.relative_to(routes_dir)
    return None


def _detect_file_model(
    models_py: Path,
    *,
    model: str | None,
    parts: list[str],
) -> tuple[str, list[str], list[tuple[str, str]], bool] | None:
    """Inspect ``models.py`` for a model with ``# parbaked:file`` fields (#705).

    Returns ``(class_name, file_fields, other_fields, has_user_id)`` when a
    matching model has at least one ``file`` field, else ``None``.
    """
    if not models_py.is_file():
        return None
    source = models_py.read_text()
    lines = source.splitlines()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    candidates: list[str] = []
    if model:
        candidates.append(model.lower())
    elif parts:
        leaf = parts[-1].lower()
        candidates.append(leaf)
        if leaf.endswith("s") and len(leaf) > 1:
            candidates.append(leaf[:-1])

    if not candidates:
        return None

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        if node.name.lower() not in candidates:
            continue
        file_fields: list[tuple[str, bool]] = []
        other_fields: list[tuple[str, str]] = []
        has_user_id = False
        table_name = node.name.lower()
        for stmt in node.body:
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and stmt.targets[0].id == "__tablename__"
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                table_name = stmt.value.value
                continue
            if not isinstance(stmt, ast.AnnAssign) or not isinstance(stmt.target, ast.Name):
                continue
            fname = stmt.target.id
            if fname == "id":
                continue
            if fname == "user_id":
                has_user_id = True
                continue
            src_line = lines[stmt.lineno - 1] if 1 <= stmt.lineno <= len(lines) else ""
            if "# parbaked:file" in src_line:
                ann = ast.unparse(stmt.annotation)
                is_optional = "None" in ann
                file_fields.append((fname, is_optional))
            else:
                ann = ast.unparse(stmt.annotation)
                is_optional = "None" in ann
                other_fields.append((fname, ann, is_optional))
        if file_fields:
            return (node.name, table_name, file_fields, other_fields, has_user_id)
    return None


@with_config_error_envelope
def tool_add_route(
    path: str,
    requires_auth: bool = False,
    http_method: str = "get",
    model: str | None = None,
    stream: StrictBool = False,
) -> dict[str, Any]:
    """Create a routes/*.py file from ``path``. The handler body is a
    placeholder the agent fills in by editing the file.

    Supported methods: GET, POST, PUT, PATCH, DELETE (OPTIONS / HEAD are
    derived automatically by FastAPI).

    With ``stream=True``, also generate a GET /_stream endpoint at the
    same route prefix. The stream follows the handler's authentication.
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project("add_route", mcp_only=True)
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
            "error": (f"http_method must be a str, got {type(http_method).__name__}"),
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
            "error": (f"requires_auth must be a bool, got {type(requires_auth).__name__}"),
        }
    if not isinstance(stream, bool):
        return {"ok": False, "error": f"stream must be a bool, got {type(stream).__name__}"}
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
        path,
        "path",
        max_segment_len=100,
        max_total_len=240,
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
                f"path {path!r} contains consecutive slashes; use a single '/' between segments"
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
    #
    # Post-#929 / #930 the collision check delegates to the unified
    # :func:`parbaked._kernel_routes.claim_check` registry via the
    # local wrapper, which detects subtree reservation, kernel-mounted
    # exact paths, FastAPI-owned exact paths, AND file-vs-directory
    # sibling collisions (#930) in one call. The ``routes_dir`` is
    # passed through so the file-vs-dir branch has the project layout
    # to inspect.
    normalised_path = "/" + "/".join(parts) if parts else "/"
    routes_dir = Path("routes")
    collision = _reserved_path_collision(normalised_path, routes_dir=routes_dir)
    if collision is not None:
        offender, claim = collision
        if claim is ClaimResult.FILE_DIR_COLLISION:
            return {
                "ok": False,
                "error": (
                    f"path {path!r} would create a file-vs-directory "
                    f"collision under routes/: the on-disk layout "
                    f"already has {offender!r}, and Python's import "
                    "machinery cannot disambiguate a routes/admin.py "
                    "file from a routes/admin/ directory. Pick a "
                    "different path or remove the conflicting sibling."
                ),
            }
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
        is_param = len(segment) >= 2 and segment.startswith("{") and segment.endswith("}")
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
        mounted_at = "/" if len(static_parts) == 1 else "/" + "/".join(static_parts[:-1])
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

    channel = "/" + "/".join(static_parts)
    stream_at = f"{channel}/_stream"
    if stream and (offender := _stream_collision(routes_dir, stream_at)) is not None:
        return {
            "ok": False,
            "error": f"GET {stream_at} is already registered in {Path('routes') / offender}",
        }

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
    request_name = "_pb_request"
    while request_name in param_names:
        request_name += "_"
    if stream:
        param_sig = ", ".join(filter(None, (f"{request_name}: Request", param_sig)))
    stream_import = ", sse_response" if stream else ""
    request_import = ", Request" if stream else ""
    response_import = "from fastapi.responses import StreamingResponse\n" if stream else ""
    response_import_inline = f"\n            {response_import.rstrip()}" if stream else ""
    event_name = {"put": "updated", "patch": "updated", "delete": "deleted"}.get(method, "created")
    placeholder = "# TODO: fill in the handler body"
    if stream:
        owner = ", owner_id=str(user.id)" if requires_auth else ""
        placeholder += (
            "\n                # Import publish_event from parbaked and call after commit:"
            f"\n                # publish_event({request_name}, {channel!r}, "
            f"{event_name!r}, row{owner})"
        )
    file_model_info = (
        _detect_file_model(Path("models.py"), model=model, parts=static_parts)
        if method == "post"
        else None
    )
    effective_requires_auth = requires_auth
    if file_model_info is not None:
        model_name, table_name, file_fields, other_fields, has_user_id = file_model_info
        use_auth = requires_auth or has_user_id
        effective_requires_auth = use_auth
        param_name_set = set(param_names)
        other_type_map = {fname: ftype for fname, ftype, _ in other_fields}
        sig_parts: list[str] = ["_pb_request: Request"]
        for pname in param_names:
            ptype = other_type_map.get(pname, "str")
            sig_parts.append(f"{pname}: {ptype}")
        for fname, ftype, is_opt in other_fields:
            if fname in param_name_set:
                continue
            default_expr = "Form(default=None)" if is_opt else "Form(...)"
            sig_parts.append(f"{fname}: {ftype} = {default_expr}")
        file_param_names: dict[str, str] = {}
        for fname, is_optional in file_fields:
            param_var = f"{fname}_file" if fname in param_name_set else fname
            file_param_names[fname] = param_var
            if is_optional:
                sig_parts.append(f"{param_var}: UploadFile | None = File(default=None)")
            else:
                sig_parts.append(f"{param_var}: UploadFile = File(...)")
        sig_parts.append("_pb_session = Depends(get_session)")
        if use_auth:
            sig_parts.append("_pb_user = Depends(current_user)")
        sig = ", ".join(sig_parts)

        extra_imports: list[str] = []
        all_types = " ".join(ftype for _, ftype, _ in other_fields)
        if "datetime" in all_types:
            extra_imports.append("from datetime import datetime")
        if "UUID" in all_types:
            extra_imports.append("from uuid import UUID")
        extra_import_block = ("\n".join(extra_imports) + "\n") if extra_imports else ""

        pb_imports = "current_user, get_session" if use_auth else "get_session"
        publish_line = ""
        if stream:
            pb_imports += ", publish_event, sse_response"
            owner = ", owner_id=str(_pb_user.id)" if use_auth else ""
            publish_line = (
                f"    publish_event(_pb_request, {channel!r}, 'created', _pb_row{owner})\n"
            )
        init_args = [f"{fname}={fname}" for fname, _, _ in other_fields]
        if has_user_id:
            init_args.append("user_id=_pb_user.id")
        for fname, is_optional in file_fields:
            init_args.append(f"{fname}=None" if is_optional else f'{fname}=""')
        init_str = ", ".join(init_args)
        has_form_fields = any(fname not in param_name_set for fname, _, _ in other_fields)
        fi_list = ["APIRouter", "Depends", "File"]
        if has_form_fields:
            fi_list.append("Form")
        fi_list.extend(["HTTPException", "Request", "UploadFile"])
        fastapi_imports = ", ".join(fi_list)
        save_lines: list[str] = []
        for fname, is_optional in file_fields:
            pvar = file_param_names[fname]
            if is_optional:
                save_lines.append(f"        if {pvar} is not None:")
                save_lines.append(
                    f"            _pb_path = save_upload("
                    f'{pvar}, table="{table_name}", row_id=_pb_row.id, '
                    "config=_pb_uploads_cfg, base_dir=_pb_uploads_root)"
                )
                save_lines.append("            _pb_saved_paths.append(_pb_path)")
                save_lines.append(f"            _pb_row.{fname} = _pb_path")
            else:
                save_lines.append(
                    f"        _pb_path = save_upload("
                    f'{pvar}, table="{table_name}", row_id=_pb_row.id, '
                    "config=_pb_uploads_cfg, base_dir=_pb_uploads_root)"
                )
                save_lines.append("        _pb_saved_paths.append(_pb_path)")
                save_lines.append(f"        _pb_row.{fname} = _pb_path")
        save_block = "\n".join(save_lines)
        body = (
            '"""Generated by parbaked MCP server."""\n\n'
            f"{extra_import_block}"
            f"from fastapi import {fastapi_imports}\n"
            f"{response_import}"
            f"from models import {model_name}\n"
            f"from parbaked import {pb_imports}\n"
            "from parbaked.uploads import (\n"
            "    UploadError,\n"
            "    delete_upload,\n"
            "    resolve_uploads_root,\n"
            "    save_upload,\n"
            ")\n\n"
            "router = APIRouter()\n\n\n"
            f'@router.post("{decorator_path}")\n'
            f"def handler({sig}):\n"
            "    _pb = getattr(_pb_request.app.state, 'parbaked', None)\n"
            "    _pb_uploads_cfg = getattr(getattr(_pb, 'config', None), 'uploads', None)\n"
            "    _pb_uploads_root = resolve_uploads_root(\n"
            "        _pb_uploads_cfg, project_root=getattr(_pb, 'project_root', None)\n"
            "    )\n"
            f"    _pb_row = {model_name}({init_str})\n"
            "    _pb_session.add(_pb_row)\n"
            "    _pb_session.flush()\n"
            "    _pb_saved_paths: list[str] = []\n"
            "    try:\n"
            f"{save_block}\n"
            "        _pb_session.add(_pb_row)\n"
            "        _pb_session.commit()\n"
            "    except UploadError as exc:\n"
            "        _pb_session.rollback()\n"
            "        for _p in _pb_saved_paths:\n"
            "            delete_upload(_p, config=_pb_uploads_cfg, base_dir=_pb_uploads_root)\n"
            "        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc\n"
            "    except Exception:\n"
            "        _pb_session.rollback()\n"
            "        for _p in _pb_saved_paths:\n"
            "            delete_upload(_p, config=_pb_uploads_cfg, base_dir=_pb_uploads_root)\n"
            "        raise\n"
            "    _pb_session.refresh(_pb_row)\n"
            f"{publish_line}"
            "    return _pb_row\n"
        )
    elif requires_auth:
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

            from fastapi import APIRouter, Depends{request_import}{response_import_inline}
            from parbaked import current_user{stream_import}

            router = APIRouter()


            @router.{method}("{decorator_path}")
            def handler({sig}):
                {placeholder}
                return {{"email": user.email}}
            ''')
    else:
        pb_import = "\n            from parbaked import sse_response" if stream else ""
        body = textwrap.dedent(f'''\
            """Generated by parbaked MCP server."""

            from fastapi import APIRouter{request_import}{response_import_inline}{pb_import}

            router = APIRouter()


            @router.{method}("{decorator_path}")
            def handler({param_sig}):
                {placeholder}
                return {{"ok": True}}
            ''')

    if stream:
        user_dep = ", user = Depends(current_user)" if effective_requires_auth else ""
        owner = ", owner_id=str(user.id)" if effective_requires_auth else ""
        stream_route = (
            "@router.get(\n"
            '    "/_stream",\n'
            "    response_class=StreamingResponse,\n"
            "    responses={\n"
            '        200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}},\n'
            "    },\n"
            ")\n"
            f"async def stream_events(request: Request{user_dep}):\n"
            f"    return sse_response(request, {channel!r}{owner})\n\n\n"
        )
        # Register the literal path before a REST handler such as GET /{id}.
        router_line = "router = APIRouter()\n\n\n"
        body = body.replace(router_line, router_line + stream_route, 1)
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
        "requires_auth": effective_requires_auth,
    }
    if file_model_info is not None:
        result["multipart"] = True
        result["file_fields"] = [fname for fname, _ in file_model_info[2]]
    if stream:
        result.update(stream=True, stream_at=stream_at)
    if param_names:
        # Surface the parsed param names so callers can confirm the
        # ``str``-typed signature lines up with what they expect, and
        # so a quick test pin against the response shape ("did the
        # tool parse `pin_id` and `comment_id` correctly?") doesn't
        # need to round-trip through reading the generated file.
        result["path_params"] = list(param_names)
    return result
