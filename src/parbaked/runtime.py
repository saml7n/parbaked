"""Kernel runtime — ``create_app()`` finds your routes instead of you wiring them (#45).

Convention::

    routes/index.py         → /
    routes/dashboard.py     → /dashboard
    routes/api/users.py     → /api/users

Each file must expose a module-level ``router: APIRouter``. Files without
one (or files starting with ``_``) are skipped quietly. Import errors
abort startup with a diagnostic that names the offending file — no
silent skipping of broken modules.

User routes that want the authenticated active user::

    from fastapi import APIRouter, Depends
    from parbaked.runtime import current_user

    router = APIRouter()

    @router.get("")
    def view(user = Depends(current_user)):
        return {"email": user.email}

The dependency resolves to the per-app :class:`Parbaked` instance set
up by ``create_app()`` — bound on ``request.app.state.parbaked`` so
multiple parbaked apps in the same process stay isolated (#793 Lift 6).
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import inspect
import logging
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlmodel import Session

from parbaked._kernel_routes import ClaimKind, ClaimResult, claim_check
from parbaked._path_utils import ensure_project_root_importable

# Kept as a top-level import so ``runtime.is_reserved_path`` resolves
# at the module attribute layer — :mod:`tests.test_reserved_paths`
# pins the import plumbing on this attribute path so a future refactor
# that decouples this site from the helper breaks loudly. The
# collision-check function itself routes through the unified
# :func:`claim_check` registry post-#929; this import stays for the
# back-compat surface only.
from parbaked._reserved_paths import is_reserved_path  # noqa: F401
from parbaked.app import Parbaked
from parbaked.config import ParbakedConfig

if TYPE_CHECKING:
    from parbaked.auth.models import User

logger = logging.getLogger("parbaked.runtime")

_active: Parbaked | None = None
_bearer = HTTPBearer(auto_error=False)


#: Deprecation message emitted from :func:`_get_active` (#793 Lift 6).
#: ``runtime._active`` was a module-level mutable that ``create_app()``
#: overwrote on every call — fine for the production "one process, one
#: app" shape, but in any multi-app process (pytest fixtures, mounted
#: multi-tenant ASGI, hot-reload harnesses) the helpers
#: (``current_user`` / ``get_session`` / ``session_scope``) silently
#: late-bound to the LAST app created, not the app owning the request.
#: That's a cross-tenant data-routing primitive. The fix lifts the
#: lookup off the module global onto :attr:`fastapi.FastAPI.state` —
#: ``request.app.state.parbaked`` — which is per-app by construction.
#: Internal callers MUST use ``request.app.state.parbaked``; this shim
#: stays for one minor (target removal: v1.5) so out-of-request callers
#: (queue ``enqueue``, ``_cli_active_scope`` hook bodies) don't break
#: in lockstep.
_GET_ACTIVE_DEPRECATION_MSG = (
    "parbaked.runtime._get_active() is deprecated and will be removed in "
    "v1.5 — read the per-app instance off the request instead: "
    "``request.app.state.parbaked``. Module-level state breaks cross-app "
    "isolation when multiple parbaked apps share a process (#793 Lift 6)."
)


def _get_active() -> Parbaked:
    """**Deprecated.** Return the most-recently-created ``Parbaked`` instance.

    Use ``request.app.state.parbaked`` from inside a FastAPI request
    handler instead. This shim is retained for back-compat with
    out-of-request call sites (``parbaked.queue.enqueue``,
    ``_cli_active_scope`` hook bodies) and is scheduled for removal in
    v1.5. See :data:`_GET_ACTIVE_DEPRECATION_MSG` for the rationale.
    """
    import warnings

    warnings.warn(
        _GET_ACTIVE_DEPRECATION_MSG,
        DeprecationWarning,
        stacklevel=2,
    )
    if _active is None:
        raise RuntimeError(
            "parbaked.runtime has no active instance — call create_app() "
            "before issuing requests."
        )
    return _active


def _pb_from_request(request: Request) -> Parbaked:
    """Return the per-app :class:`Parbaked` bound on ``request.app.state``
    (#793 Lift 6).

    This is the single source of truth for request handlers — each
    parbaked app stamps itself onto ``app.state.parbaked`` during
    :meth:`Parbaked.install`, and FastAPI's request routing guarantees
    ``request.app`` is the app that owns the request (including when
    apps are mounted under a parent ASGI via ``parent.mount("/sub",
    subapp)``).

    Raises ``RuntimeError`` with the same diagnostic shape the old
    ``_get_active()`` produced — covering the "FastAPI app constructed
    directly, never installed against parbaked" case.
    """
    pb = getattr(request.app.state, "parbaked", None)
    if pb is None:
        raise RuntimeError(
            "request.app.state.parbaked is not set — this FastAPI app "
            "wasn't built via parbaked.create_app() or Parbaked(app). "
            "Wire the helpers against a parbaked-installed app."
        )
    return pb


class _CliActiveProxy:
    """Minimal stand-in for :class:`Parbaked` covering the engine-only
    surface :func:`session_scope` / :func:`get_session` read (#663).

    The CLI and MCP surfaces don't go through ``create_app()`` — they
    bring up a service-layer engine via
    :func:`parbaked.cli._db.open_engine` and call into
    ``approve_user`` / ``reject_user`` / ``delete_user`` directly. Those
    service functions can fire consumer lifecycle hooks, and a hook
    body that reaches for ``with session_scope() as s:`` (the #636
    surface) would otherwise raise ``RuntimeError("no active
    instance")`` because ``_active`` is unset on the CLI / MCP path.

    :func:`_cli_active_scope` installs one of these as the active
    instance for the duration of a hook-firing call; on exit the
    previous ``_active`` is restored, so HTTP tests that share the
    process aren't affected.
    """

    __slots__ = ("engine",)

    def __init__(self, engine: Any) -> None:
        self.engine = engine


@contextlib.contextmanager
def _cli_active_scope(engine: Any):
    """Temporarily install a :class:`_CliActiveProxy` as the module-level
    active instance so :func:`session_scope` works inside hooks fired
    from CLI / MCP commands (#663). Restores the previous value on
    exit, including on exceptions.
    """
    global _active
    if _active is not None:
        # A real Parbaked is already installed (HTTP test sharing the
        # process, or a wrapping command that already set one up).
        # Leave it alone — that engine is the authoritative one.
        yield
        return
    previous = _active
    _active = _CliActiveProxy(engine)  # type: ignore[assignment]
    try:
        yield
    finally:
        _active = previous


def current_user(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> User:
    """FastAPI dependency for the authenticated active user.

    Reads the per-app :class:`Parbaked` instance off
    ``request.app.state.parbaked`` (#793 Lift 6) — every parbaked-built
    app stamps itself onto its own ``app.state``, so this lookup is
    correct even when multiple parbaked apps share a Python process.
    Pre-fix the helper consulted a module-level global that
    ``create_app()`` overwrote on every call, so a process running two
    apps (pytest fixtures, mounted multi-tenant ASGI, hot-reload
    harnesses) silently late-bound every request handler to whichever
    app was created LAST — a cross-tenant data-routing primitive.

    Plain ``def`` (not ``async def``) — none of the underlying work
    awaits. FastAPI routes sync dependencies through the threadpool so
    the bcrypt / DB calls don't stall the event loop (#206).
    """
    pb = _pb_from_request(request)
    with Session(pb.engine) as session:
        return pb.current_user(creds=creds, session=session)


def get_session(request: Request = None):  # type: ignore[assignment]
    """FastAPI dependency that yields a SQLModel ``Session`` against
    parbaked's database — the same engine ``current_user`` and the auth
    routes use, so foreign keys to ``users.id`` resolve correctly.

    Use this in consumer routes that read or write tables::

        from sqlmodel import Session, select
        from parbaked import current_user, get_session
        from models import Note

        @router.get("")
        def list_notes(
            user = Depends(current_user),
            session: Session = Depends(get_session),
        ):
            return session.exec(
                select(Note).where(Note.user_id == user.id)
            ).all()

    Reads the per-app :class:`Parbaked` off ``request.app.state.parbaked``
    (#793 Lift 6) — FastAPI injects ``request`` automatically when this
    is wired via ``Depends(get_session)`` from a route handler. That's
    the request-scoped per-app isolation contract :func:`current_user`
    documents.

    ``request`` defaults to ``None`` so the bare-generator form keeps
    working from non-request callers (test code that drives the
    generator directly to assert the engine binding). Without a
    request, falls back to the deprecated module-level
    ``_get_active()`` shim — same v1.5 removal timeline.

    This is a **bare generator** so FastAPI's ``Depends(...)`` injection
    machinery can drive the request-scoped open/close lifecycle. Calling
    it directly as ``with get_session() as s:`` raises ``TypeError`` —
    use :func:`session_scope` (the ``@contextmanager`` sibling) from
    hooks, background jobs, scripts, and anywhere else that doesn't
    have a FastAPI ``Depends`` container (#636).
    """
    pb = _pb_from_request(request) if request is not None else _get_active()
    with Session(pb.engine) as session:
        yield session


@contextlib.contextmanager
def session_scope(request: Request | None = None):
    """Context-manager form of :func:`get_session` for hooks + standalone use (#636).

    FastAPI route handlers should still use ``Depends(get_session)`` —
    this helper is for code paths that don't have a Depends container
    (lifecycle hooks in ``hooks.py``, background jobs, ad-hoc scripts,
    standalone REPL sessions).

    **Per-app isolation (#793 Lift 6).** Pass the live :class:`Request`
    when one is available so the engine resolves off
    ``request.app.state.parbaked`` — the same single-source-of-truth
    lookup :func:`current_user` and :func:`get_session` use. Without a
    request (the CLI / MCP / background-job surfaces that have no
    request to thread through), :func:`session_scope` falls back to
    the deprecated module-level ``_get_active()`` shim so existing
    hook bodies keep working. The shim is scheduled for removal in v1.5;
    consumer route handlers that already have a ``Request`` should
    forward it.

    **Auto-commits on clean exit (#681).** When the ``with`` body
    exits without raising, ``session_scope`` calls ``session.commit()``
    automatically so writes accumulated via ``session.add(...)`` /
    ``session.delete(...)`` land in the database. When the body raises,
    the pending writes are rolled back and the exception propagates.
    This matches SQLAlchemy's :meth:`Session.begin` contract and means
    the natural agent-written shape ``with session_scope() as s:
    s.add(x)`` (no explicit commit) does what it looks like it does.
    Pre-#681 the same code silently dropped writes because the
    underlying ``Session(engine)`` context manager just closed the
    session without committing — a footgun that produced "the row
    isn't there but the code ran successfully" failures with no
    diagnostic.

    Explicit ``session.commit()`` calls inside the body remain valid
    — the trailing auto-commit becomes a no-op (commit on a clean
    session does nothing) so existing code that calls ``commit()``
    explicitly continues to work without change::

        from parbaked import session_scope
        from models import Note

        def on_signup(user):
            # No explicit commit — auto-committed on exit.
            with session_scope() as session:
                session.add(Note(user_id=user.id, text="welcome"))

            # Explicit commit also fine — auto-commit is a no-op.
            with session_scope() as session:
                session.add(Note(user_id=user.id, text="welcome"))
                session.commit()

    Calling :func:`session_scope` outside a request, before
    ``create_app()`` has run (and without an active CLI scope) raises
    ``RuntimeError`` with the same diagnostic the other helpers produce.
    """
    pb = _pb_from_request(request) if request is not None else _get_active()
    session = Session(pb.engine)
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _path_to_prefix(rel: Path) -> str:
    """Convert ``routes/api/users.py`` → ``/api/users``, ``index.py`` → ``""``."""
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "index":
        parts = parts[:-1]
    if not parts:
        return ""
    return "/" + "/".join(parts)


def _load_route_module(file_path: Path, module_name: str) -> Any:
    """Import a routes/*.py file. Raises on import failure with the file path."""
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot build import spec for {file_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _collides_with_parbaked(path: str, parbaked_paths: set[str]) -> str | None:
    """Return the offending parbaked path if ``path`` shadows it, else None.

    Two collision shapes (#190):
      1. Exact match — user route ``/health`` vs parbaked ``/health``,
         or any FastAPI-owned exact path already on ``app.routes``
         (``/docs``, ``/redoc``, ``/openapi.json``).
      2. Namespace overlap — any user path under one of the
         parbaked-reserved subtrees (``/auth/*``, ``/admin/api/*``).

    The reserved-subtree set lives in :mod:`parbaked._reserved_paths`
    (#789 Lift 5 — single source of truth, mirrors #755 Lifts 1-4).
    Pre-#789 this helper only blocked ``/auth/*`` and missed the
    ``/admin/api/*`` subtree, so a manually-dropped
    ``routes/admin/api/users.py`` mounted cleanly at boot and shadowed
    the real admin JSON API — an exfiltration primitive a vibe-coding
    agent could trip into accidentally. Routing through
    ``is_reserved_path()`` closes that gap.

    Post-#929 the subtree check delegates to the unified path-claim
    registry (:func:`parbaked._kernel_routes.claim_check` with
    :attr:`ClaimKind.RESERVATION`). Same semantic — the registry is
    the single source of truth across this helper, ``is_reserved_path``,
    ``content_type_guard``, and the MCP ``tool_add_route``. ``/health``
    and other kernel-mounted exact paths land in the exact-match
    branch above (against the live ``app.routes`` snapshot), not via
    the registry — the runtime has live FastAPI state available, so
    it doesn't need the hardcoded kernel-exact set the MCP tool reads
    from.
    """
    if path in parbaked_paths:
        return path
    claim = claim_check(path, kind=ClaimKind.RESERVATION)
    if claim is ClaimResult.KERNEL_OWNED:
        # Return the reservation glob (not the leaf) so the error
        # message names the rule, not just one offending path.
        if path == "/auth" or path.startswith("/auth/"):
            return "/auth/*"
        return "/admin/api/*"
    return None


def _discover_routes(app: FastAPI, routes_dir: Path) -> tuple[int, dict[str, int]]:
    """Walk ``routes_dir``, mount any module-level ``router`` onto ``app``.

    Returns a tuple of ``(total_mounted, by_subdir)``. ``by_subdir`` maps
    each top-level subdirectory under ``routes_dir`` to the number of
    route files mounted from it; files mounted directly under
    ``routes_dir`` (no subdirectory) are bucketed under ``""``. The
    banner uses this to summarise the route surface as e.g.
    ``5 (/api × 3, /webhooks × 2)`` so a consumer can confirm a
    ``routes/webhooks/foo.py`` actually got picked up (#306).

    Raises ``RuntimeError`` with the offending path on the first import
    failure — partial discovery is worse than a clear stop.

    Also raises ``RuntimeError`` if a user route shadows (or is shadowed by)
    a parbaked-owned path (``/health``, anything under ``/auth/*`` or
    ``/admin/api/*`` — see :mod:`parbaked._reserved_paths`). Same
    loud-error pattern as the import-failure branch: silently overwriting
    parbaked's ``/auth/login`` (or having yours overwritten) is worse than
    a clear startup stop (#190, #789).
    """
    by_subdir: dict[str, int] = {}
    if not routes_dir.exists():
        logger.debug("routes_dir %s does not exist — skipping discovery.", routes_dir)
        return 0, by_subdir

    # Snapshot the set of paths parbaked has already mounted on ``app``
    # so we can detect user routes that collide with them. ``app.routes``
    # at this point contains everything ``Parbaked(...)`` installed:
    # /health, /auth/*, /auth/admin/*, plus FastAPI's docs/openapi.
    parbaked_paths: set[str] = {
        getattr(r, "path", None) for r in app.routes if getattr(r, "path", None)
    }
    parbaked_paths.discard(None)  # type: ignore[arg-type]

    count = 0
    for file_path in sorted(routes_dir.rglob("*.py")):
        if file_path.name.startswith("_"):
            continue
        rel = file_path.relative_to(routes_dir)
        module_name = "parbaked_routes." + ".".join(
            p.replace("-", "_") for p in rel.with_suffix("").parts
        )
        try:
            module = _load_route_module(file_path, module_name)
        except Exception as exc:
            raise RuntimeError(
                f"Failed to import route file {file_path}: {exc}"
            ) from exc

        router = getattr(module, "router", None)
        if not isinstance(router, APIRouter):
            logger.debug(
                "Skipping %s — no module-level `router: APIRouter`.", file_path
            )
            continue
        prefix = _path_to_prefix(rel)

        # Compute the full paths this router would mount BEFORE calling
        # include_router. Each route inside the user's APIRouter has its
        # own ``.path`` (e.g. ``""`` or ``"/sub"``); the effective path is
        # ``prefix + route.path``. Checking before include_router keeps the
        # error message precise and avoids leaving partial state on app.
        for route in router.routes:
            sub_path = getattr(route, "path", None)
            if sub_path is None:
                continue
            full_path = prefix + sub_path
            # FastAPI normalises trailing slashes (``""`` becomes the
            # prefix itself); collapse to be safe.
            if full_path.endswith("/") and len(full_path) > 1:
                full_path = full_path.rstrip("/")
            if not full_path:
                full_path = "/"
            offender = _collides_with_parbaked(full_path, parbaked_paths)
            if offender is not None:
                raise RuntimeError(
                    f"Route file {file_path} mounts {full_path!r}, which "
                    f"collides with parbaked-owned path {offender!r}. "
                    f"Rename or move the file — parbaked reserves /health, "
                    f"/auth/*, and /admin/api/* (see "
                    f"parbaked/_reserved_paths.py)."
                )

        app.include_router(router, prefix=prefix)
        count += 1
        # Bucket by top-level subdirectory for the banner's "routes" row.
        # ``rel.parts[0]`` is either the first directory name (e.g.
        # ``"api"``, ``"webhooks"``) or, for a file directly under
        # ``routes/``, the filename — distinguished by ``len > 1``.
        bucket = rel.parts[0] if len(rel.parts) > 1 else ""
        by_subdir[bucket] = by_subdir.get(bucket, 0) + 1
        logger.info("Mounted %s at %s", file_path, prefix or "/")
    return count, by_subdir


#: Route attributes that map 1-to-1 to ``FastAPI.add_api_route`` kwargs.
#: Used by ``_add_trailing_slash_aliases`` (#618, #666) so the alias
#: route preserves the canonical route's dependencies, response model,
#: status code, response class, OpenAPI metadata, etc. Any kwarg
#: ``add_api_route`` accepts that maps to a same-named attribute on
#: :class:`fastapi.routing.APIRoute` belongs here. ``methods`` is
#: forwarded from the canonical route (POST or GET); ``include_in_schema``
#: is forced to ``False`` on the alias so ``/openapi.json`` stays
#: canonical.
_ALIAS_PRESERVED_ATTRS: tuple[str, ...] = (
    "response_model",
    "status_code",
    "tags",
    "dependencies",
    "summary",
    "description",
    "response_description",
    "responses",
    "deprecated",
    "operation_id",
    "response_model_include",
    "response_model_exclude",
    "response_model_by_alias",
    "response_model_exclude_unset",
    "response_model_exclude_defaults",
    "response_model_exclude_none",
    "response_class",
    "openapi_extra",
)


#: Verbs that get a trailing-slash alias. GET joined POST under #666;
#: HEAD joined under #685 to close the verb-asymmetry carry-over —
#: ``HEAD /health/`` was 404'ing while ``GET /health/`` was 200, even
#: though the canonical ``/health`` route declares both verbs (#564).
#: The walker intersects with each route's own method list, so HEAD
#: only fires when the canonical route declares it (POST-only routes
#: don't get a stray HEAD alias). OPTIONS/PUT/PATCH/DELETE stay out:
#: rarely used on bare GET-style paths, and adding them would balloon
#: the route table for no observed regression.
_ALIAS_METHODS: frozenset[str] = frozenset({"GET", "POST", "HEAD"})


def _add_trailing_slash_aliases(app: FastAPI) -> None:
    """For every GET or POST route on ``app``, register a trailing-
    slash alias that points at the same endpoint (#618 for POST,
    #666 extending to GET).

    Why framework-level, not per-route: Starlette's
    ``redirect_slashes`` doesn't propagate through ``APIRouter`` mount
    boundaries on POST under real uvicorn (only ``TestClient`` short-
    circuits the mount stack), so ``POST /auth/login/`` returned 405 in
    production — the bug #568 originally fixed for ``/auth/login`` and
    #613 extended to the sibling auth POSTs. Per-route aliasing
    doesn't cover the admin HTML form posts (``/auth/admin/login``,
    ``/auth/admin/logout``, ``/auth/admin/{id}/approve|reject``), the
    JSON admin API (``/admin/api/users/{email}/approve|reject|reset-
    password``), or consumer routes added by ``tool_add_route``. #666
    extends the same discipline to GET: ``/health/`` / ``/openapi.json/``
    / ``/admin/api/users/`` were 404'ing because the route handler
    didn't accept the slash form even though #650/#656's SPA-fallback
    normalisation correctly declined to rewrite the 404 into HTML.
    This pass runs ONCE at boot, after every router is mounted, and
    adds a trailing-slash duplicate for every GET/POST route that
    doesn't already have one. The alias is ``include_in_schema=False``
    so the canonical form stays the only documented route in
    ``/openapi.json``.

    Per-route aliases from #568 / #613 are preserved as belt-and-
    braces: the dedup-set check below skips any route whose ``path +
    "/"`` is already registered, so the explicit stacked decorators in
    ``auth/router.py`` don't double-register.

    Attribute preservation: every kwarg that ``add_api_route`` accepts
    AND that lives on :class:`fastapi.routing.APIRoute` as a same-named
    attribute is forwarded from the canonical route to the alias (see
    :data:`_ALIAS_PRESERVED_ATTRS`). That includes ``dependencies``
    (auth, rate-limit, CSRF), ``response_model``, ``status_code``,
    ``responses`` (the 401 / 429 envelope), and ``response_class``.
    Stripping any of these would silently downgrade the alias relative
    to the canonical route — e.g. a rate-limited route's alias firing
    without the rate-limit dependency would be a worse bug than the
    405 we're fixing.

    The canonical route's ``methods`` are forwarded to the alias
    (intersected with :data:`_ALIAS_METHODS`) so a route declared as
    ``methods=["GET", "POST"]`` produces a single alias carrying both
    verbs rather than two separate aliases.

    Idempotent: re-running the pass on an already-aliased app is a
    no-op because the dedup check sees the existing trailing form.
    """
    from fastapi.routing import APIRoute

    # Snapshot of (path, frozen-methods) pairs already registered, so
    # the dedup check is verb-aware: a POST alias at ``/x/`` from #618
    # must not block a fresh GET alias at ``/x/`` under #666.
    existing: set[tuple[str, frozenset[str]]] = set()
    for r in app.routes:
        path = getattr(r, "path", "")
        methods = frozenset(getattr(r, "methods", None) or ())
        existing.add((path, methods))

    # Collect first, mutate second. ``app.add_api_route`` appends to
    # ``app.routes``, so iterating-while-appending would alias the
    # aliases (infinite growth on each ``/x/`` that lacks a ``/x//``).
    aliases_to_add: list[tuple[APIRoute, frozenset[str]]] = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        methods = frozenset(route.methods or ())
        alias_methods = methods & _ALIAS_METHODS
        if not alias_methods:
            continue
        path = route.path
        if not path or path.endswith("/"):
            # Empty paths shouldn't exist on a real route, and a route
            # already terminating in ``/`` is the trailing form (or
            # the bare root ``"/"``) — neither needs an alias.
            continue
        alias_path = path + "/"
        # Skip if a route with the same path AND a superset of these
        # methods is already registered (the #568 / #613 stacked-
        # decorator case, or a consumer who hand-rolled both shapes).
        already = False
        for existing_path, existing_methods in existing:
            if existing_path == alias_path and alias_methods <= existing_methods:
                already = True
                break
        if already:
            continue
        aliases_to_add.append((route, alias_methods))
        # Reserve the alias slot so a second route at the same path
        # carrying overlapping verbs doesn't double-register.
        existing.add((alias_path, alias_methods))

    for route, alias_methods in aliases_to_add:
        kwargs: dict[str, Any] = {}
        for attr in _ALIAS_PRESERVED_ATTRS:
            if hasattr(route, attr):
                kwargs[attr] = getattr(route, attr)
        app.add_api_route(
            route.path + "/",
            route.endpoint,
            methods=sorted(alias_methods),
            include_in_schema=False,
            name=(route.name + "_trailing_slash_alias") if route.name else None,
            **kwargs,
        )


# Back-compat alias: pre-#666 callers (and the #618 test suite that
# pins the helper-is-idempotent contract) reach ``_add_post_trailing_
# slash_aliases``. Keep the old name as a thin alias on the
# generalised pass so external imports stay green.
_add_post_trailing_slash_aliases = _add_trailing_slash_aliases


def create_app(
    *,
    config_path: Path | str | None = None,
    routes_dir: Path | str | None = None,
    config: ParbakedConfig | None = None,
    **parbaked_kwargs: Any,
) -> FastAPI:
    """Build a FastAPI app with parbaked wired up + routes auto-discovered.

    This is the v1.0-stable entry point — the same code path
    ``parbaked dev`` invokes. Use it from a ``wsgi.py`` / ``asgi.py``
    when you want to run under a different ASGI server (Gunicorn,
    Hypercorn, Granian, …)::

        # wsgi.py
        from parbaked.runtime import create_app
        app = create_app()

        # then: gunicorn -k uvicorn.workers.UvicornWorker wsgi:app

    Parameters:

    ``config_path``
        Optional path to a non-default ``parbaked.toml`` location
        (the directory containing it, or the file itself). Used for
        monorepo layouts where the parbaked project root isn't the
        cwd. Ignored when ``config=`` is passed explicitly.

    ``routes_dir``
        Override the auto-discovery directory. Defaults to
        ``config.routes_dir`` (set in ``parbaked.toml`` or via
        ``PARBAKED_ROUTES_DIR``).

    ``config``
        A pre-built :class:`ParbakedConfig`. Takes precedence over
        ``config_path``.

    ``**parbaked_kwargs``
        Forwarded verbatim to :class:`Parbaked` — pass ``email=``,
        ``database_url=``, hooks, etc.

    Returns a fresh :class:`fastapi.FastAPI` instance. Calling
    ``create_app()`` twice returns two independent apps (the
    module-level ``current_user`` dependency tracks the most-recent
    instance — fine for the production "one process, one app" shape).
    """
    global _active

    # If ``config_path`` is set AND no explicit ``config=`` was passed,
    # the project root is somewhere other than cwd — every downstream
    # discovery step (``models.py`` import, ``hooks.py`` import,
    # routes/ walk, frontend source_dir lookup) must resolve relative
    # to it. Pre-#519 we only chdir'd for the ``ParbakedConfig()``
    # call and restored cwd before the autoload calls — leaving every
    # other resolution looking at the wrong dir (route auto-discovery
    # missed the project's routes/, models.py never imported, frontend
    # source_dir warning fired). The fix is to shift cwd for the
    # ENTIRE create_app body when config_path is the load-bearing
    # input, restoring on a single outer finally.
    #
    # **When ``config=`` IS passed explicitly, ``config_path`` is
    # ignored** — that's the documented contract from the docstring
    # ("Ignored when config= is passed explicitly"). Pre-#546 review
    # the chdir fired unconditionally when ``config_path`` was set,
    # silently breaking that contract for callers passing both
    # (e.g. test fixtures, embedding consumers). Devin caught the
    # regression; the gate now matches the docstring.
    #
    # FastAPI itself doesn't touch cwd; the only callers that do are
    # the discovery helpers we want to redirect anyway.
    import os
    prev_cwd = Path.cwd()
    chdir_done = False
    if config_path is not None and config is None:
        target = Path(config_path)
        if target.is_file():
            target = target.parent
        os.chdir(target.resolve())
        chdir_done = True
    try:
        return _create_app_inner(
            config=config,
            routes_dir=routes_dir,
            parbaked_kwargs=parbaked_kwargs,
        )
    finally:
        if chdir_done:
            os.chdir(prev_cwd)


def _create_app_inner(
    *,
    config: ParbakedConfig | None,
    routes_dir: Path | str | None,
    parbaked_kwargs: dict[str, Any],
) -> FastAPI:
    """Inner body of ``create_app`` — extracted so the cwd-restore
    ``finally`` in ``create_app`` wraps every discovery step that
    keys off the project root (#519)."""
    global _active

    if config is None:
        # #745 belt-and-braces. The parent ``parbaked dev`` CLI now
        # pre-flights ``ParbakedConfig()`` before spawning uvicorn
        # (see ``parbaked.cli.ops.dev``) so a typo in ``.env`` like
        # ``PARBAKED_ENV=prod`` surfaces as #734's friendly envelope
        # BEFORE the child ever starts. But this code path also fires
        # when somebody runs ``uvicorn parbaked.runtime:create_app
        # --factory`` directly (bypassing the parbaked CLI) — in that
        # case the parent's pre-flight never ran, and pre-fix the
        # uvicorn child dumped the raw 60-line ``Process SpawnProcess-1``
        # + pydantic ``ValidationError`` traceback on every reload
        # cycle. Catch the same two error shapes
        # ``parbaked.cli._db.load_config`` catches, format the same
        # ``PARBAKED_<UPPER>='val': reason`` message, and print it to
        # stderr + exit 1. Plain text — Rich would re-render as a
        # traceback panel through uvicorn's logger and defeat the
        # point. Sibling-family completion of #734.
        from pydantic import ValidationError as _ValidationError
        from sqlalchemy.exc import NoSuchModuleError as _NoSuchModuleError
        try:
            config = ParbakedConfig()
        except _ValidationError as exc:
            from parbaked.cli._db import _format_validation_error
            print(f"✗ {_format_validation_error(exc)}", file=sys.stderr)
            sys.exit(1)
        except _NoSuchModuleError as exc:
            from parbaked.cli._db import _format_no_such_module
            print(f"✗ {_format_no_such_module(exc)}", file=sys.stderr)
            sys.exit(1)

    # Best-effort import of the project's ``models.py`` BEFORE Parbaked
    # runs ``SQLModel.metadata.create_all``. Without this, any
    # SQLModel table the consumer defines doesn't get registered with
    # metadata until ``_discover_routes`` later imports a route file
    # that imports the model — by which time create_all has run and
    # the table never exists. See issue #122.
    consumer_tables = _autoload_consumer_models()

    # Auto-discover lifecycle hooks from ``hooks.py`` at the project
    # root (#288). Without this, ``parbaked dev`` users have no way to
    # wire hooks since ``parbaked dev`` invokes ``create_app()`` with no
    # kwargs — the documented surface (``on_signup`` / ``on_verify`` /
    # ``on_approve`` / ``on_reject`` / ``on_delete``) becomes
    # unreachable. Explicit kwargs in ``create_app(on_signup=...)``
    # still win (precedence: explicit kwargs > hooks.py); tests and
    # advanced wiring keep the direct-kwarg path.
    hooks_kwargs = _autoload_consumer_hooks(Path.cwd())
    # Merge so explicit ``parbaked_kwargs`` overrides ``hooks.py``-
    # discovered callables for the same hook name. This lets
    # ``create_app(on_signup=mock)`` in a test fixture trump a stale
    # ``hooks.py`` that the test workspace happens to have on disk.
    merged_kwargs = {**hooks_kwargs, **parbaked_kwargs}

    # Set OpenAPI title/version/description from config + parbaked version
    # so ``/openapi.json`` shows the consumer's app_name and the kernel
    # version rather than FastAPI's default "FastAPI" / "0.1.0" (#186).
    # Consumers wiring their own FastAPI() can still override at install
    # time, but the create_app() path — which is what the docs steer
    # everyone toward — gets a sensible OpenAPI banner for free.
    #
    # In production we also disable the auto-generated Swagger UI
    # (``/docs``) and ReDoc (``/redoc``) endpoints (#220). They leak the
    # full route surface (including admin routes) to anonymous viewers
    # — not a hard CVE since the routes are still auth-gated, but a
    # needless information disclosure. Dev still gets them so the
    # explorer-driven workflow keeps working. ``/openapi.json`` stays
    # reachable in both envs: the OpenAPI contract is the API contract,
    # and existing tests/external clients depend on it.
    from parbaked import __version__ as _pb_version
    _is_prod = config.env == "production"
    app = FastAPI(
        title=config.app_name,
        version=_pb_version,
        description=(
            f"{config.app_name} — API surface (auth, admin, user routes). "
            f"Built on parbaked v{_pb_version}."
        ),
        docs_url=None if _is_prod else "/docs",
        redoc_url=None if _is_prod else "/redoc",
    )
    # ``Parbaked(app, ...)`` runs ``Parbaked.install`` which in turn
    # runs ``apply_migrations`` → ``SQLModel.metadata.create_all`` against
    # whatever's currently registered on metadata. That means: the
    # parbaked-owned tables (``users``, ``_parbaked_schema_version``)
    # plus whatever the consumer's ``models.py`` declared above. Tables
    # defined INSIDE ``routes/*.py`` files won't be picked up — the route
    # files haven't been imported yet, so their ``SQLModel`` subclasses
    # aren't on metadata at this point. The kernel-runtime convention is
    # "tables live in models.py" (#233; see AGENTS.md "Wiring a per-user
    # table"). Previously there was a second ``create_all`` after
    # ``_discover_routes`` as a safety net — that masked the convention
    # and was removed; if you need a route-defined table to exist, move
    # it to ``models.py``.
    # Defer the boot banner until AFTER ``_discover_routes`` so the
    # banner can report the route surface alongside the models/hooks
    # discovery (#306). Otherwise the banner prints before routes have
    # been mounted and the consumer can't tell from a single line of
    # output whether ``routes/webhooks/foo.py`` was actually picked up.
    # The caller's ``banner=False`` request (if any) still wins.
    show_banner = merged_kwargs.pop("banner", True)

    # ``parbaked --quiet dev`` exports ``PARBAKED_VERBOSITY=quiet`` into
    # the uvicorn child process so the banner + ``parbaked.runtime``
    # INFO logs that the parent's ``set_verbosity`` adjusted can't
    # reach this re-imported process (#387, fix for #384 regression).
    # We honour the env var here so the same suppression lands whether
    # ``create_app`` is invoked by ``parbaked dev`` or directly from a
    # consumer's ``wsgi.py``. ``--verbose`` symmetrically bumps the
    # ``parbaked`` logger to DEBUG. Default (env unset, or set to
    # ``"normal"``) preserves pre-#387 behaviour exactly — banner on,
    # logger at INFO.
    import os as _os
    _verbosity = _os.environ.get("PARBAKED_VERBOSITY", "").strip().lower()
    if _verbosity == "quiet":
        show_banner = False
    # #745 belt-and-braces (database_url leg). ``ParbakedConfig()``
    # above succeeds for ``PARBAKED_DATABASE_URL=not://valid`` because
    # pydantic-settings doesn't eagerly validate URL syntax — the
    # ``NoSuchModuleError`` surfaces lazily inside ``Parbaked.__init__``
    # at ``create_engine(url, ...)`` time. Wrap that here too so the
    # ``uvicorn parbaked.runtime:create_app --factory`` path (bypassing
    # the parbaked CLI parent pre-flight) gets the same friendly stderr
    # text + exit 1 envelope instead of a raw sqlalchemy traceback.
    from sqlalchemy.exc import NoSuchModuleError as _NoSuchModuleError_pb
    try:
        pb = Parbaked(app, config=config, banner=False, **merged_kwargs)
    except _NoSuchModuleError_pb as exc:
        from parbaked.cli._db import _format_no_such_module
        print(f"✗ {_format_no_such_module(exc)}", file=sys.stderr)
        sys.exit(1)
    # Set the parbaked logger level AFTER ``Parbaked.__init__`` runs —
    # its ``configure_logging()`` call resets the logger to INFO on the
    # first invocation in this process (the uvicorn child is fresh).
    # Setting it before would be silently overridden. ``show_banner`` is
    # set earlier because it's a local variable, not a logger level.
    if _verbosity == "quiet":
        logging.getLogger("parbaked").setLevel(logging.WARNING)
    elif _verbosity == "verbose":
        logging.getLogger("parbaked").setLevel(logging.DEBUG)
    # ``Parbaked.install`` already bound ``self`` on ``app.state.parbaked``
    # — that's the single source of truth the request-scoped helpers
    # (``current_user`` / ``get_session`` / ``session_scope``) read off
    # (#793 Lift 6). We still write the module global here for back-
    # compat with ``parbaked.queue.enqueue`` and the ``_cli_active_scope``
    # hook-body path, both of which call ``_get_active()`` outside any
    # request. The shim emits a ``DeprecationWarning`` and is scheduled
    # for removal in v1.5.
    _active = pb

    resolved_routes_dir = (
        Path(routes_dir) if routes_dir is not None else Path(config.routes_dir)
    )
    route_count, route_breakdown = _discover_routes(app, resolved_routes_dir)

    # Framework-level trailing-slash alias pass (#618 for POST, #666
    # for GET). Runs AFTER every router is mounted (parbaked-owned +
    # consumer ``routes/*.py``) so it picks up the entire GET/POST
    # surface — admin HTML form posts, the ``/admin/api/*`` JSON
    # surface, GET probes like ``/health/`` and ``/openapi.json/``,
    # and consumer routes from ``tool_add_route`` all get the same
    # NOT-405 / NOT-404 contract that #568 landed for ``/auth/login``.
    # Per-route aliasing (the stacked ``@router.post("/x", "/x/")``
    # pattern in ``auth/router.py``) doesn't reach admin or consumer
    # routes; this pass does it once, here, for the whole app.
    _add_trailing_slash_aliases(app)

    _mount_frontend(app, config)

    # Durable job worker (#308 part 1 / #445) — start a background
    # polling thread iff the consumer has registered any
    # ``@queue.register``-decorated functions. No-op when the registry
    # is empty (most apps don't use the durable queue; an unused thread
    # would burn a process slot and add noise to ``ps`` output for no
    # gain). We check ``_REGISTRY`` AFTER route discovery so the
    # consumer's ``routes/`` imports (where ``@register`` typically
    # lives — alongside the route that ``enqueue``'s the function) had
    # a chance to populate the registry.
    from parbaked import queue as _queue
    if _queue._REGISTRY:
        worker = _queue.JobWorker(pb.engine)
        worker.start()
        app.state.parbaked_worker = worker

        @app.on_event("shutdown")
        def _stop_parbaked_worker() -> None:
            # ``stop()`` is idempotent — safe even if uvicorn fires
            # shutdown twice during a noisy reload cycle.
            worker.stop()

    if show_banner:
        # Stash the discovery snapshot on the instance so the banner
        # builder can read it without a wider signature change. Only the
        # banner consumes this — it isn't part of the public ``Parbaked``
        # surface.
        pb._discovered = {
            "models": list(consumer_tables),
            "hooks": sorted(hooks_kwargs.keys()),
            "routes_total": route_count,
            "routes_by_subdir": dict(route_breakdown),
        }
        pb._print_banner()
    return app


#: Tables that parbaked owns. Used to subtract parbaked's own metadata
#: from a snapshot taken after the consumer's ``models.py`` imports, so
#: the banner can report "N consumer tables" without counting the auth /
#: schema-version tables the kernel installs unconditionally.
_PARBAKED_OWNED_TABLES = frozenset({
    "users",
    "_parbaked_schema_version",
    "_parbaked_admin_signin_nonce",
    "_parbaked_admin_revocations",
    "_parbaked_jobs",  # #308 part 1 / #445 — durable job queue
})


#: URL prefixes the SPA fallback must refuse — anything under these is a
#: documented backend surface (#331). ``/auth/*`` is parbaked's own auth
#: API, ``/api/*`` is the consumer's API namespace (``routes/api/*.py``),
#: ``/webhooks/*`` is the consumer's webhook surface, ``/admin/api/*``
#: is parbaked's admin JSON API (#359 / #453). A typo'd path under any
#: of these (``/auth/loginz``, ``/api/userz``, ``/admin/api/usurs``)
#: must return the natural FastAPI 404 JSON, not get silently rewritten
#: to a 200 + HTML ``index.html`` body — that would make a JSON
#: consumer think their request succeeded and is part of the wider
#: "SPA mount eats API 404s" family of bugs (#132 fixed the bare-path
#: JSON-consumer case; #304 fixed the static-asset case; #331 fixed
#: the prefix case for /auth/api/webhooks; #532 closed the /admin/api
#: gap that landed when the admin JSON API came in but its prefix was
#: never added here).
#:
#: Scope note: ``/admin/api/`` is listed specifically rather than the
#: broader ``/admin/``. parbaked's own admin HTML lives under
#: ``/auth/admin/*`` (already covered by ``/auth/``); ``/admin/api/*``
#: is the dedicated JSON namespace. A consumer SPA route at ``/admin``
#: (an in-app admin dashboard distinct from parbaked's) is a
#: legitimate client-side path and must still fall back to
#: ``index.html`` — narrowing to ``/admin/api/`` keeps that working.
#: Same split as the route-reservation contract in
#: :mod:`parbaked._reserved_paths` (#789): reserved subtrees are
#: ``/auth/*`` and ``/admin/api/*``; ``/admin/foo`` (non-api) is
#: consumer HTML territory.
_BACKEND_PREFIXES = (
    "/auth/",
    "/api/",
    "/webhooks/",
    "/admin/api/",
    # FastAPI auto-doc subpaths (#671): /docs/foo, /redoc/x,
    # /openapi.json/x — any subpath under these MUST NOT fall to the
    # SPA. The bare forms are in _BACKEND_EXACT (#664); the prefix
    # tuple here catches subpaths the same way /auth/* is handled.
    "/docs/",
    "/redoc/",
    "/openapi.json/",
)

#: Exact-match backend paths the SPA fallback must refuse alongside the
#: prefix set above. ``/health`` is parbaked-owned and the route resolves
#: before the SPA mount in normal operation — this guard is a
#: belt-and-suspenders so even if a future refactor reorders mounts the
#: fallback can't silently hand back ``index.html`` for it.
#:
#: The bare ``/auth``, ``/api``, ``/webhooks``, ``/admin/api`` entries
#: close the trailing-slash gap (#357 for the first three, #548
#: review for ``/admin/api``): the prefix tuple above only catches
#: ``/auth/`` (with slash), so a bare ``GET /auth`` would fall
#: through to the SPA and return 200 HTML — the same
#: JSON-consumer-corruption bug #331 fixed for typo'd subpaths, just
#: at the segment boundary. ``/admin/api`` (no trailing slash) was
#: missed when #532 added the ``/admin/api/`` prefix; Devin caught
#: the gap on #548. Lookalikes like ``/apidocs`` / ``/authentic`` /
#: ``/admin/apicalypse`` are NOT matched because they're neither
#: exact-equal nor under the trailing-slash prefix.
#:
#: ``/openapi.json``, ``/docs``, ``/redoc``, and ``/docs/oauth2-redirect``
#: are FastAPI-owned (mounted by ``FastAPI(...)`` itself, see #220
#: for the prod-disable gating). #650's trailing-slash strip
#: normalises ``/openapi.json/`` to ``/openapi.json`` and so on, but
#: that only helps if the bare form is in this exact set. ``/docs/``
#: + ``/redoc/`` (and any other FastAPI auto-doc trailing-slash form)
#: were leaking the SPA shell to JSON consumers — same family as
#: #650, missed because the doc paths weren't on this list (#664).
#: ``/openapi.json`` was incidentally covered by the static-asset
#: gate (``.json`` extension shortcut) before but is named here
#: explicitly now so the ``/openapi.json/`` trailing-slash form
#: routes through the same normaliser as the rest.
_BACKEND_EXACT = frozenset(
    {
        "/health",
        "/healthz",  # 4B-LOW1 (a31 LOWs) — k8s-idiomatic alias for /health
        "/auth",
        "/api",
        "/webhooks",
        "/admin/api",
        "/openapi.json",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
    }
)


def _is_static_sqlmodel_source(source: bytes) -> bool:
    """Accept only a small, side-effect-free declarative models.py subset."""
    try:
        body = ast.parse(source).body
    except (SyntaxError, ValueError):
        return False

    imports = {
        "__future__": {"annotations"},
        "datetime": {"date", "datetime", "time", "timedelta"},
        "decimal": {"Decimal"},
        "sqlmodel": {"Field", "SQLModel"},
        "typing": {"Optional", "Union"},
        "uuid": {"UUID"},
    }
    imported: set[str] = set()
    types = {"bool", "bytes", "dict", "float", "frozenset", "int", "list", "set", "str", "tuple"}
    generics = {"dict", "frozenset", "list", "Optional", "set", "tuple", "Union"}

    def literal(node: ast.AST) -> bool:
        if isinstance(node, ast.Constant):
            return True
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return all(literal(item) for item in node.elts)
        if isinstance(node, ast.Dict):
            return all(key is not None and literal(key) for key in node.keys) and all(
                literal(value) for value in node.values
            )
        return (
            isinstance(node, ast.UnaryOp)
            and isinstance(node.op, (ast.USub, ast.UAdd))
            and isinstance(node.operand, ast.Constant)
            and type(node.operand.value) in {int, float, complex}
        )

    def annotation(node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in types or node.id in imported - {"Field", "SQLModel", "annotations"}
        if isinstance(node, ast.Constant):
            return node.value is None or node.value is Ellipsis
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return annotation(node.left) and annotation(node.right)
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            args = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
            return (
                node.value.id in generics
                and annotation(node.value)
                and all(annotation(arg) for arg in args)
            )
        return False

    def assignment(node: ast.stmt) -> tuple[str, ast.expr] | None:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and literal(node.value)
        ):
            return node.targets[0].id, node.value
        return None

    def docstring(node: ast.stmt) -> bool:
        return (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )

    def static_field(node: ast.stmt) -> bool:
        if docstring(node) or isinstance(node, ast.Pass):
            return True
        target = assignment(node)
        if target is not None:
            name, value = target
            return (
                name == "__tablename__"
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
            ) or (name == "model_config" and isinstance(value, ast.Dict))
        if not (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and not node.target.id.startswith("_")
            and node.target.id not in imported | types
            and annotation(node.annotation)
        ):
            return False
        value = node.value
        return (
            value is None
            or literal(value)
            or (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id == "Field"
                and "Field" in imported
                and all(literal(arg) for arg in value.args)
                and all(kw.arg is not None and literal(kw.value) for kw in value.keywords)
            )
        )

    models: set[str] = set()
    for node in body:
        if docstring(node):
            continue
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in imports:
            allowed = imports[node.module]
            if not all(name.asname is None and name.name in allowed for name in node.names):
                return False
            if models:
                return False
            imported.update(name.name for name in node.names)
            continue
        target = assignment(node)
        if target is not None and target[0].isupper() and target[0] not in imported | models:
            continue
        if not (
            isinstance(node, ast.ClassDef)
            and not node.decorator_list
            and not getattr(node, "type_params", ())
            and len(node.bases) == 1
            and isinstance(node.bases[0], ast.Name)
            and node.bases[0].id == "SQLModel"
            and "SQLModel" in imported
            and node.name not in types | imported | models
            and not node.name.startswith("_")
            and all(
                kw.arg == "table" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                for kw in node.keywords
            )
            and all(static_field(field) for field in node.body)
        ):
            return False
        models.add(node.name)
    return bool(models)


def _autoload_consumer_models(*, reuse_unchanged: bool = False) -> list[str]:
    """Import ``models`` from cwd if it exists, so consumer SQLModel
    tables register with metadata before Parbaked's create_all runs.

    No ``models.py`` / ``models/`` → silent no-op (truly nothing to
    say); returns ``[]``. Otherwise the file exists and we MUST be able
    to import it, or the consumer will hit ``no such table`` on first
    query — abort boot with a clear, file-named ``RuntimeError``
    instead, matching ``_discover_routes``' contract for broken route
    files (#181).

    Returns the sorted list of consumer-side tables the import added to
    ``SQLModel.metadata`` (#306). The banner uses this to confirm that
    ``models.py`` was picked up and which tables it declared.

    Eject can reuse an unchanged single-file import whose tables are
    still registered. Startup always takes the normal import path.
    """
    import importlib
    from importlib.machinery import SourceFileLoader
    from pathlib import Path as _P
    from types import ModuleType

    from sqlmodel import SQLModel

    models_file = _P("models.py")
    models_pkg = _P("models")
    if not models_file.exists() and not models_pkg.is_dir():
        return []
    offender = models_file if models_file.exists() else models_pkg
    cwd = _P.cwd()
    source = None
    source_bytes = None
    if offender == models_file and not models_pkg.is_dir():
        with contextlib.suppress(OSError, RuntimeError):
            path = models_file.resolve()
            source_bytes = path.read_bytes()
            source = (cwd, path, hashlib.sha256(source_bytes).digest())

    def matches_source(module: ModuleType) -> bool:
        if source is None:
            return False
        file = getattr(module, "__file__", None)
        if file:
            with contextlib.suppress(OSError, RuntimeError):
                return _P(file).resolve() == source[1]
        return False

    source_changed = False
    existing = sys.modules.get("models")
    if reuse_unchanged and existing is not None and matches_source(existing):
        cached = vars(existing).get("__parbaked_autoload__")
        if cached is not None:
            cached_source, tables = cached
            if cached_source == source and all(
                SQLModel.metadata.tables.get(name) is table for name, table in tables.items()
            ):
                return sorted(tables)
            source_changed = cached_source[:2] == source[:2] and cached_source != source

    # Make cwd importable in case the consumer's project isn't an
    # installed package. Shared with the hooks autoload via
    # ``ensure_project_root_importable`` (#428) — both helpers need the
    # same sys.path scaffolding, and growing it in two places is what
    # made #356 possible. The models branch *removes* the entry once
    # tables are registered (single-shot import; sibling lookups
    # already resolved); the hooks branch leaves it behind for the
    # lifetime of the process (hook bodies fire later).
    added = ensure_project_root_importable(cwd)
    # Pop any cached models module from a different cwd (test/dev
    # scenarios that boot multiple parbaked apps in one process).
    # Production sees this branch on second-and-onwards reloads.
    sys.modules.pop("models", None)
    before = set(SQLModel.metadata.tables)
    loaded_from_source = False
    try:
        spec = importlib.util.find_spec("models") if source_changed else None
        if (
            spec is not None
            and type(spec.loader) is SourceFileLoader
            and spec.origin is not None
            and source_bytes is not None
            and source is not None
            and _P(spec.origin).resolve() == source[1]
        ):
            # Timestamp-based bytecode can remain valid after a same-size edit.
            mod = importlib.util.module_from_spec(spec)
            sys.modules["models"] = mod
            try:
                exec(compile(source_bytes, spec.origin, "exec", dont_inherit=True), vars(mod))
            except BaseException:
                sys.modules.pop("models", None)
                raise
            loaded_from_source = True
        else:
            mod = importlib.import_module("models")
    except Exception as exc:
        raise RuntimeError(
            f"Failed to import models file {offender}: {exc!r}. "
            "Fix the import error above — leaving it in place would "
            "let boot succeed but produce 'no such table' SQL errors "
            "the first time a route queries a table this file should "
            "have defined."
        ) from exc
    finally:
        if added:
            with contextlib.suppress(ValueError):
                sys.path.remove(str(cwd.resolve()))
    # Compute consumer-side additions: tables registered during the
    # import that aren't parbaked-owned.
    after = set(SQLModel.metadata.tables)
    new_consumer = sorted(
        name for name in after
        if name not in _PARBAKED_OWNED_TABLES and name not in before
    )
    if new_consumer:
        if (
            source_bytes is not None
            and matches_source(mod)
            and _is_static_sqlmodel_source(source_bytes)
        ):
            loader = mod.__loader__
            with contextlib.suppress(ImportError, OSError, SyntaxError, ValueError):
                if loaded_from_source or (
                    type(loader) is SourceFileLoader
                    and loader.get_code("models")
                    == compile(source_bytes, loader.path, "exec", dont_inherit=True)
                ):
                    vars(mod)["__parbaked_autoload__"] = (
                        source,
                        {name: SQLModel.metadata.tables[name] for name in new_consumer},
                    )
        return new_consumer
    # If no tables were added, the banner still reflects all
    # consumer-side tables already in metadata.
    return sorted(
        name for name in after if name not in _PARBAKED_OWNED_TABLES
    )


#: Lifecycle hook names auto-discovered from ``hooks.py`` (#288). Mirrors
#: the surface ``Parbaked.__init__`` accepts and matches the dataclass
#: fields on :class:`parbaked.hooks.Hooks`. Keep in sync if a new hook
#: lands.
_KNOWN_HOOK_NAMES = ("on_signup", "on_verify", "on_approve", "on_reject", "on_delete")


def _autoload_consumer_hooks(project_root: Path) -> dict[str, Any]:
    """Import ``hooks.py`` from ``project_root`` if it exists; return a
    dict of hook name → callable suitable for forwarding to
    :class:`Parbaked` via ``create_app``'s ``**parbaked_kwargs`` (#288).

    Looks for module-level names matching the hook API:
    ``on_signup`` / ``on_verify`` / ``on_approve`` / ``on_reject`` /
    ``on_delete``. Missing names are silently fine — consumers wire only
    the events they care about. Anything else in the module (helper
    functions, constants, imports) is ignored.

    Missing ``hooks.py`` → silent no-op (returns ``{}``), exactly like
    the ``_autoload_consumer_models`` ``no models.py`` branch — a
    consumer who hasn't written any hooks shouldn't see noise.

    Broken ``hooks.py`` (syntax error, ImportError) → loud ``RuntimeError``
    naming the file, mirroring the ``_autoload_consumer_models`` contract
    from #181. Silently swallowing the failure would leave the consumer
    with documented-but-non-firing hooks — a worse debug experience than
    a clear boot stop.

    Non-callable hook symbols (e.g. ``on_signup = "literal"``) → log a
    WARNING naming the offending symbol and skip it. The module imported
    fine, the typo is recoverable, and crashing boot for a stale symbol
    a dev forgot to delete would feel punishing.

    Async hook functions (``async def on_signup(...)``) → log a clear
    WARNING and skip registration (#800). Pre-fix, the autoload accepted
    them and the hook-firing code called them synchronously — the
    coroutine was created and dropped, Python emitted a buried
    ``RuntimeWarning: coroutine was never awaited``, and the hook
    silently never ran. Same shape as the #767 silent-correctness-failure
    family. Native async-hook support is a v1.5 roadmap item; for v1.4
    the consumer should wrap async work in a ``parbaked.jobs`` enqueue
    from a sync hook.

    Adds ``project_root`` to ``sys.path`` so hook bodies can resolve
    sibling-module imports (``from models import Link``,
    ``from utils import slack_ping``) regardless of caller surface
    (#409). The HTTP path got this implicitly via uvicorn's cwd default;
    the CLI / MCP surfaces (#332 / #356) did not, so hooks "fired" but
    silently raised ``ModuleNotFoundError`` inside the swallowed
    traceback. Idempotent on repeated calls.
    """
    hooks_file = project_root / "hooks.py"
    if not hooks_file.exists():
        return {}

    # Unlike ``_autoload_consumer_models`` (which removes its sys.path
    # entry once tables are registered), we deliberately leave the
    # project root on sys.path: hook bodies can lazy-import siblings
    # at fire time (#409 repro: ``from models import Link`` inside
    # ``on_approve``), which happens after this helper returns. CLI /
    # MCP processes exit shortly after the command runs and the HTTP
    # path already has cwd on sys.path via uvicorn, so the mutation
    # matches what every other surface already lives with.
    # Shared scaffolding helper (#428): same code path the models
    # autoload uses, so a future tweak to "what does on-sys.path mean
    # for consumer code?" only has to land in one place.
    ensure_project_root_importable(project_root)

    module_name = "parbaked_consumer_hooks"
    # Pop any cached module from a prior boot (test scenarios that
    # build multiple parbaked apps in one process — same pattern as the
    # models autoload).
    sys.modules.pop(module_name, None)
    try:
        spec = importlib.util.spec_from_file_location(module_name, hooks_file)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot build import spec for {hooks_file}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    except Exception as exc:
        # Drop the half-imported module so a later retry doesn't pick
        # up a partially-initialised module object.
        sys.modules.pop(module_name, None)
        raise RuntimeError(
            f"Failed to import hooks file {hooks_file}: {exc!r}. "
            "Fix the import error above — leaving it in place would "
            "let boot succeed but produce silently-non-firing lifecycle "
            "hooks the consumer has documented in hooks.py."
        ) from exc

    discovered: dict[str, Any] = {}
    for name in _KNOWN_HOOK_NAMES:
        candidate = getattr(module, name, None)
        if candidate is None:
            continue
        if not callable(candidate):
            logger.warning(
                "hooks.py exposes %r but it is not callable (got %r) — "
                "skipping. Lifecycle hooks must be module-level functions.",
                name,
                type(candidate).__name__,
            )
            continue
        if inspect.iscoroutinefunction(candidate):
            # #800: ``async def`` hook functions are silently dropped by
            # the v1.4 sync-only hook runner — the coroutine is created
            # and never awaited, Python emits a stray RuntimeWarning
            # that's easy to miss in JSON logs, and the hook never
            # actually runs. Warn loudly and skip registration so the
            # consumer sees the problem at boot, not via a missing
            # side-effect days later. Native async-hook support is a
            # v1.5 roadmap item.
            logger.warning(
                "hooks.py exposes %r as an async function (`async def`) — "
                "async hooks are not supported in v1.4 and would be "
                "silently dropped (the coroutine is created but never "
                "awaited). Skipping registration. Wrap async work in a "
                "`parbaked.jobs` enqueue from a sync hook instead; native "
                "async-hook support is on the v1.5 roadmap.",
                name,
            )
            continue
        discovered[name] = candidate
    return discovered


def _mount_frontend(app: FastAPI, config: ParbakedConfig) -> None:
    """Mount the user's frontend at ``/`` if a ``[frontend]`` block is
    configured (#115).

    When ``build_command`` is set, the runtime image holds the build
    output at ``source_dir/dist_subpath`` (see ``deploy_gen``); we
    serve that. Otherwise the raw ``source_dir`` is the static root.

    Skipped silently when the directory doesn't exist — that way a
    dev who hasn't run their frontend build yet can still hit the API
    while iterating.

    ``html=True`` gives SPA fallback: any unmatched path (that the
    earlier auth/user routers also didn't claim) serves ``index.html``
    so HTML5 history routing works for React Router / Vue Router /
    etc. without server changes.

    Replacing the starter ``web/index.html`` with your own framework?
    The starter quietly satisfies a contract with the auth API (CSP
    nonce on inline scripts, label-for pairing, ``autocomplete=``
    tokens password managers expect, 422 detail array rendering, the
    three-state ``/auth/me`` machine, etc.). See AGENTS.md →
    "Replacing the starter — what you take on" for the full list (#316).
    """
    if not config.frontend or not config.frontend.source_dir:
        return
    from fastapi import HTTPException
    from fastapi.responses import HTMLResponse
    from fastapi.staticfiles import StaticFiles
    from starlette.exceptions import HTTPException as StarletteHTTPException
    from starlette.responses import FileResponse

    from parbaked.security_headers import CSP_NONCE_PLACEHOLDER

    serve_root = Path(config.frontend.source_dir)
    if config.frontend.build_command:
        serve_root = serve_root / config.frontend.dist_subpath
    if not serve_root.is_dir():
        logger.warning(
            "frontend mount: %s does not exist — frontend will not be served. "
            "Check ``source_dir`` in parbaked.toml, or remove the [frontend] "
            "block if you don't want a frontend mounted.",
            serve_root,
        )
        return
    # Directory exists but index.html is missing → StaticFiles would still
    # mount, but the SPA fallback (html=True) plus the SPAStaticFiles 404
    # rewrite would just return 404s with no diagnostic. Warn loudly so a
    # vibe-coder who emptied web/ by accident doesn't burn 20 minutes
    # chasing a phantom routing bug (#171).
    if not (serve_root / "index.html").is_file():
        logger.warning(
            "frontend mount: %s/index.html not found — frontend will 404. "
            "Drop an index.html into %s, or remove the [frontend] block "
            "from parbaked.toml.",
            serve_root,
            serve_root,
        )

    class SPAStaticFiles(StaticFiles):
        """``StaticFiles`` with SPA history-routing fallback.

        Starlette's ``html=True`` serves ``index.html`` for directory
        roots but 404s for arbitrary unmatched paths like
        ``/dashboard/settings``. SPAs that use HTML5 history routing
        (React Router, Vue Router) need those to serve ``index.html``
        too so the client-side router can pick up the path. Catch the
        404 and rewrite.

        Gate the rewrite on the ``Accept`` header so that JSON-explicit
        API clients (``Accept: application/json``) still get a 404
        instead of being silently handed an HTML body. Browsers send
        ``Accept: text/html,...`` (or ``*/*``) and continue to get the
        SPA fallback. Missing ``Accept`` is treated as ``*/*`` because
        that's what most clients default to. (#132)

        Also gate on the request *path*: a request for any path that
        ends in a non-``.html`` file extension (``/favicon.ico``,
        ``/robots.txt``, ``/apple-touch-icon.png``, ``/manifest.json``,
        ``/static/main.js``) is the browser asking for a specific
        asset — if it isn't on disk, the honest answer is 404.
        Returning ``index.html``'s body for ``GET /favicon.ico``
        (#304) is actively misleading: the browser tries to render
        10KB of HTML as an icon, silently fails, and the developer's
        Network tab shows ``favicon.ico`` served as ``text/html`` with
        no console error. Paths with no extension (``/dashboard``,
        ``/profile``) are still treated as client-side routes and
        fall back to ``index.html``.
        """

        async def __call__(self, scope, receive, send):
            # Starlette's ``StaticFiles.__call__`` asserts
            # ``scope["type"] == "http"`` (starlette/staticfiles.py:91).
            # parbaked declares no ``@router.websocket(...)`` endpoints
            # in v1.4, but uvicorn still routes WS upgrades through the
            # catch-all ``/`` mount — without this short-circuit every
            # WS upgrade tripped the assertion, returned a 500 with
            # ~30 lines of Rich traceback, and crashed BEFORE reaching
            # slowapi's ``@_limit`` decorators. Net result pre-fix
            # (#737): (1) ~150x log-volume amplification per malicious
            # WS probe, (2) brute-force buckets on ``/auth/login`` etc.
            # stayed fresh because the limiter never saw the upgrades,
            # (3) the raw ``AssertionError`` leaked the starlette
            # internal path to the client.
            #
            # NEW family — sibling of #722 (uvicorn-layer XFF rewrite):
            # both are scope/transport-layer confusions where the wrong
            # ASGI surface handles a request shape it was never built
            # for.
            if scope["type"] != "http":
                if scope["type"] == "websocket":
                    # Policy-violation close code (1008): the SPA mount
                    # is HTTP-only and the upgrade is refused.
                    await send({"type": "websocket.close", "code": 1008})
                    return
                # ``lifespan`` and any other ASGI scope: silent
                # passthrough. Raising would break startup/shutdown
                # of any parent ASGI app that delegates lifespan here.
                return
            return await super().__call__(scope, receive, send)

        @staticmethod
        def _path_looks_like_static_asset(path: str) -> bool:
            """True if ``path`` ends in a non-HTML file extension —
            i.e. the browser is asking for a specific static asset,
            not a client-side SPA route.

            ``.html`` / ``.htm`` (and the empty extension) are
            deliberately excluded: a hand-typed ``/about.html`` from a
            developer mid-migration should still fall back to the SPA
            (the SPA is itself HTML — the fallback isn't lying about
            the content type), and a bare path like ``/dashboard`` is
            unambiguously a route.

            We don't bother with an explicit allowlist of asset
            extensions (.ico/.png/.js/.css/...). Any extension that
            isn't ``.html``/``.htm`` is, by convention, a file the
            browser expects to receive verbatim. New asset types
            (.avif, .webmanifest, .woff3) get covered for free.
            """
            last_segment = path.rsplit("/", 1)[-1]
            if "." not in last_segment:
                return False
            ext = last_segment.rsplit(".", 1)[-1].lower()
            # An empty extension (``foo.``) isn't an asset request.
            if not ext:
                return False
            return ext not in ("html", "htm")

        @staticmethod
        def _path_is_backend_reserved(scope) -> bool:
            """True if the request URL targets a documented backend
            surface — anything under ``/auth/``, ``/api/``, ``/webhooks/``
            or the exact ``/health`` route (#331).

            The SPA fallback must refuse to rewrite 404s for these
            paths: ``/auth/loginz`` is a typo'd parbaked auth route,
            ``/api/userz`` is a typo'd consumer API route, and the
            JSON consumer that issued the request expects a 4xx JSON
            body — handing them ``index.html`` and a 200 silently
            corrupts the API contract.

            We read the URL path off the scope rather than the
            normalised ``path`` argument ``StaticFiles`` produces
            (which has stripped its leading ``/`` and applied OS
            separators). Keeping the prefix list in real-URL shape
            (``"/auth/"``) keeps it greppable next to the docs.

            Before the membership check, normalise the scope path
            (#576): uvicorn does not collapse leading double-slashes,
            so ``//health`` / ``///admin/api`` / ``/Auth/login`` /
            ``/health%00`` all reach this helper verbatim and would
            silently fall through to the SPA. JS consumers building
            URLs via ``new URL("/admin/api/users", baseURL)`` with a
            trailing-slash baseURL produce ``//admin/api/users``,
            which is the exact shape that breaks on ``JSON.parse`` of
            an HTML 200. The normalisation is local to this check —
            we don't mutate ``scope["path"]`` because other consumers
            (logging, routing) want the raw form.

            Trailing slash is also collapsed (#650): monitoring
            scrapers hitting ``GET /health/`` (curl/requests/wget with
            default ``Accept: */*``) used to fall through to the SPA
            and receive 200 HTML. ``/openapi.json/`` and
            ``/admin/api/users/`` had the same shape. a13's #618 added
            a framework-level POST trailing-slash alias but GET stayed
            shadowed. Strip a single trailing ``/`` so ``/health/``
            normalises to ``/health`` and the backend handler runs.
            Guard ``len > 1`` so the root path ``/`` (the SPA's own
            entry point) is left alone.
            """
            url_path = scope.get("path", "") or ""
            # NUL byte / %00 in the URL is never a legitimate parbaked
            # path. Treat as reserved so the SPA fallback refuses it
            # and the underlying 404 propagates.
            if "\x00" in url_path or "%00" in url_path.lower():
                return True
            # Collapse runs of ``/`` into a single ``/`` and lowercase
            # for the comparison — parbaked-owned paths are lowercase
            # by convention, so ``/Auth/login`` must not bypass.
            url_path = re.sub(r"/+", "/", url_path).lower()
            # Strip a single trailing ``/`` so ``/health/`` normalises
            # to ``/health`` (#650). Keep the root ``/`` intact.
            if len(url_path) > 1 and url_path.endswith("/"):
                url_path = url_path.rstrip("/")
            if url_path in _BACKEND_EXACT:
                return True
            return any(url_path.startswith(p) for p in _BACKEND_PREFIXES)

        @staticmethod
        def _accepts_html(scope) -> bool:
            accept = ""
            for raw_key, raw_value in scope.get("headers", []):
                # ASGI guarantees lower-case header names, but be
                # defensive: some test clients are sloppy.
                if raw_key.lower() == b"accept":
                    accept = raw_value.decode("latin-1")
                    break
            if not accept:
                # No Accept header → treat as */* (curl, most stdlib
                # clients). Serve the SPA so a copy-pasted URL still
                # works.
                return True
            tokens = [tok.split(";", 1)[0].strip().lower() for tok in accept.split(",")]
            return "text/html" in tokens or "*/*" in tokens or "text/*" in tokens

        @staticmethod
        def _stamp_csp_nonce(response, scope):
            """If ``response`` is an HTML ``FileResponse`` carrying the
            CSP-nonce placeholder, read its body, substitute the real
            per-request nonce, and return an :class:`HTMLResponse` with
            the rewritten body. Non-HTML / non-FileResponse responses
            (and HTML responses without the placeholder) pass through.

            The nonce lives on ``scope["state"]["csp_nonce"]`` — the
            ``SecurityHeadersMiddleware`` mints it per request before
            the static mount runs (#262).
            """
            if not isinstance(response, FileResponse):
                return response
            media_type = (response.media_type or "").lower()
            if not media_type.startswith("text/html"):
                return response
            # ``request.state`` lives at ``scope["state"]`` in Starlette.
            state = scope.get("state") or {}
            nonce = state.get("csp_nonce")
            if not nonce:
                # No nonce on the scope (security middleware not wired,
                # or this path bypasses it). Leave the placeholder
                # in-place rather than ship broken HTML — the route is
                # already broken and silent substitution would mask it.
                return response
            file_path = getattr(response, "path", None)
            if file_path is None:
                return response
            try:
                body = Path(file_path).read_bytes()
            except OSError:
                return response
            if body is None or CSP_NONCE_PLACEHOLDER.encode() not in body:
                return response
            rewritten = body.replace(
                CSP_NONCE_PLACEHOLDER.encode(), nonce.encode()
            )
            html_response = HTMLResponse(
                rewritten, status_code=response.status_code
            )
            # The body changes on every response because the substituted
            # nonce is per-request. The FileResponse's ETag /
            # Last-Modified are stat-derived (inode, mtime, size) and
            # would tell the browser "the response hasn't changed" —
            # triggering a 304 on conditional requests and pinning the
            # nonce to whatever was minted at first fetch. That would
            # collapse per-request rotation back to a static value,
            # making the nonce equivalent to ``'unsafe-inline'`` for
            # return visitors (#262, Devin). Force ``no-store`` so the
            # browser always re-fetches and gets a fresh nonce.
            html_response.headers["cache-control"] = "no-store"
            return html_response

        async def get_response(self, path, scope):
            try:
                response = await super().get_response(path, scope)
            except (HTTPException, StarletteHTTPException) as exc:
                # SPA fallback fires only when ALL of these hold:
                #   - it's a 404 (other errors propagate verbatim)
                #   - the client accepts HTML (#132 — JSON consumers
                #     get the honest 404)
                #   - the path doesn't look like a static-asset
                #     request (#304 — a missing /favicon.ico should
                #     404, not get handed index.html and rendered as a
                #     broken icon)
                #   - the URL path isn't under a documented backend
                #     prefix (#331 — a typo'd /auth/loginz or
                #     /api/userz must surface as 404 JSON, not get
                #     rewritten to a 200 + index.html and silently
                #     break the JSON-API contract for consumers)
                if (
                    exc.status_code == 404
                    and self._accepts_html(scope)
                    and not self._path_looks_like_static_asset(path)
                    and not self._path_is_backend_reserved(scope)
                ):
                    response = await super().get_response("index.html", scope)
                else:
                    raise
            return self._stamp_csp_nonce(response, scope)

    app.mount(
        "/",
        SPAStaticFiles(directory=str(serve_root), html=True),
        name="frontend",
    )
    logger.info("Mounted frontend from %s at /", serve_root)


def _reset_for_tests() -> None:
    """Clear the module-level active instance. Test-only."""
    global _active
    _active = None
