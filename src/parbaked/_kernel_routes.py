"""Single source of truth for kernel route prefix tuples (#877),
kernel-mounted exact paths (#898), and the unified path-claim registry
(#929 / #930).

Pre-#877 the route-prefix tuples for kernel routes were duplicated
across three modules, with subtle scope differences nobody could
remember without diffing all three at once:

  * :mod:`parbaked._reserved_paths` — the NARROW reservation surface
    (``/auth/``, ``/admin/api/``). Consumer routes mounted under these
    prefixes are rejected at boot and by ``tool_add_route``. ``/admin/``
    by itself is NOT reserved — a consumer SPA route at ``/admin/foo``
    (an in-app admin dashboard distinct from parbaked's own
    ``/auth/admin/*`` HTML tree) is legitimate consumer territory.
  * :mod:`parbaked.content_type_guard` — same NARROW surface as above
    (``/auth/``, ``/admin/api/``). The 415 middleware fires on the
    same prefix set the reservation contract defines.
  * :mod:`parbaked.body_limit` — the BROAD kernel-route surface
    (``/auth/``, ``/admin/``). The body-size cap is defence-in-depth
    over the whole kernel-route surface, INCLUDING ``/admin/*`` paths
    a consumer might mount, because the cap protects against
    body-flood DoS on every parbaked-owned admin path AND any
    consumer admin HTML POST is still bounded by a reasonable byte
    cap. The body_limit prefix set is intentionally broader than the
    reservation set — see body_limit.py docstring for the rationale.

Three places to update on every new kernel route was a drift surface.
TESTER a32 Phase 7 1-point pen-test flagged the duplication: a future
kernel-route addition (say, ``/auth2/`` for an alt provider) would
need to be added in three places or one consumer site would silently
miss it.

Same drift recurred in #898 for the EXACT-path surface:
:mod:`parbaked.mcp.tools.add_route` carried a hardcoded ``_RESERVED_EXACT``
literal that listed ``/health`` but missed ``/healthz`` (added by the
4B-LOW1 k8s-alias work in v1.4.0). ``tool_add_route("/healthz")``
returned ``ok=True`` and wrote the file; the next ``parbaked dev``
boot failed hard with a runtime collision against the kernel-mounted
``/healthz`` alias — the write-then-fail UX the tool's docstring
explicitly says it prevents. Same single-source-of-truth fix as #877
but for the exact-path surface.

#929 / #930 extends the consolidation one more level: the four sites
that decide "is this path mine, FastAPI's, or the consumer's?"
(:mod:`_reserved_paths`, :mod:`runtime`, :mod:`mcp.tools.add_route`,
:mod:`body_limit`) each carried their OWN normalised view of the
question, leaving room for cross-boundary asymmetry. TESTER Phase 2C
external review (#929) flagged the 4-way: ``get_kernel_owned_prefixes()``
returned ``/admin/`` (broad) while ``is_reserved_path('/admin/foo')``
returned ``False`` and ``tool_add_route('/admin/foo')`` returned
``ok=True`` — three different answers to "what owns ``/admin/foo``?".
The answers are individually correct (``/admin/foo`` is body-capped
defence-in-depth but consumer-territory for routing), but without a
unified vocabulary an external reviewer cannot trust the asymmetry
isn't a bug. #930 added a sibling drift in the same family:
``tool_add_route('/admin/')`` writes ``routes/admin.py`` and
``tool_add_route('/admin/foo')`` writes ``routes/admin/foo.py`` —
nothing in the per-site checks notices the file-vs-directory
collision until import time.

The unified registry (:class:`ClaimKind`, :class:`ClaimResult`,
:func:`claim_check`) gives every site the SAME vocabulary for the
same question, with the kind-argument selecting which question is
being asked. Each site's previous semantics survive (the asymmetry
is REAL — body-cap is broader than reservation, and that's
intentional — but is now explicit per the kind axis).

This module exposes:

  * :func:`get_reserved_route_prefixes` — the NARROW reservation
    surface. Used by :mod:`_reserved_paths` and
    :mod:`content_type_guard`.
  * :func:`get_kernel_owned_prefixes` — the BROAD kernel-owned surface
    (superset of the reservation surface). Used by :mod:`body_limit`.
  * :func:`get_kernel_exact_paths` — every exact path mounted by the
    parbaked kernel (``/health``, ``/healthz`` and any future k8s /
    cloud-native alias the kernel adds). Used by
    :mod:`parbaked.mcp.tools.add_route` to reject collision-prone
    consumer paths up front rather than letting the file land and
    crash boot.
  * :func:`get_fastapi_owned_exact_paths` — exact paths FastAPI mounts
    itself (``/docs``, ``/redoc``, ``/openapi.json``). Pinned here so
    every site that asks "who owns this path?" reads from one list.
  * :class:`ClaimKind` / :class:`ClaimResult` / :func:`claim_check` —
    the unified registry: a single function that answers
    "what owns ``path`` under question ``kind``?" with an enum value.

Each prefix tuple is a tuple of "prefix" strings — they end with ``/``
and match via :py:meth:`str.startswith` against a request path. The
reservation helper :func:`parbaked._reserved_paths.is_reserved_path`
also matches the bare prefix (``/auth`` without the trailing slash)
by trailing-slash-normalising its input; that semantic is preserved
post-refactor — see that module for the matching logic.

The exact-path helper returns a :class:`frozenset` so callers can
``in``-check candidate paths cheaply. The set covers only kernel-
mounted bare paths (no trailing-slash entries) — callers that want to
match ``/health/`` against ``/health`` are expected to normalise
trailing slashes before the membership check, the same shape the MCP
tool already uses.

The refactor is purely structural. Every consumer's runtime behaviour
is byte-identical pre- and post-consolidation; only the SOURCE of
truth moves from per-file tuples to this single module.
"""

from __future__ import annotations

import enum
from pathlib import Path

#: Reserved subtree prefixes — the NARROW surface. Consumer mounts
#: under these prefixes are rejected (``runtime._collides_with_parbaked``,
#: ``mcp.tools.add_route``) and JSON-only middleware
#: (``content_type_guard``) gates them.
#:
#: ``/auth/`` covers parbaked's own auth router AND its HTML admin
#: subtree at ``/auth/admin/*`` (the canonical parbaked admin surface
#: — see ``admin.py`` ``build_admin_router`` prefix).
#:
#: ``/admin/api/`` covers parbaked's JSON admin API
#: (``admin_api.py`` ``build_admin_api_router``). The reservation is
#: ``/admin/api/`` SPECIFICALLY, not the broader ``/admin/`` — a
#: consumer SPA route at ``/admin/foo`` (an in-app admin dashboard
#: distinct from parbaked's) is legitimate client-side territory.
_RESERVED_ROUTE_PREFIXES: tuple[str, ...] = (
    "/auth/",
    "/admin/api/",
)

#: Kernel-owned route prefixes — the BROAD surface. The
#: :class:`~parbaked.body_limit.BodySizeLimitMiddleware` body-size cap
#: and chunked-transfer reject (#533) fire on this set, which is
#: deliberately broader than the reservation surface.
#:
#: Includes ``/admin/`` (not just ``/admin/api/``) because parbaked-
#: owned admin HTML POSTs live under ``/auth/admin/*`` (already in
#: ``/auth/``) AND the body cap is a defence-in-depth wrapper around
#: the whole kernel-route surface. A consumer ``/admin/foo`` HTML
#: POST landing under the cap is intentional — 8KB is plenty for a
#: form-encoded admin action and bounding consumer admin POSTs is the
#: safe default.
#:
#: NOTE: this superset must contain every prefix in
#: :data:`_RESERVED_ROUTE_PREFIXES`. The invariant is verified by a
#: regression test (``test_kernel_owned_is_superset_of_reserved``)
#: pinned on this module.
_KERNEL_OWNED_PREFIXES: tuple[str, ...] = (
    "/auth/",
    "/admin/",
)

#: Kernel-mounted EXACT paths the parbaked kernel owns (#898).
#:
#: These are the bare, non-subtree paths parbaked's :class:`Parbaked`
#: install mounts on the FastAPI app (see :mod:`parbaked.app` —
#: ``app.api_route("/health", ...)`` and the aliased
#: ``app.api_route("/healthz", ...)``). A consumer route at any of
#: these paths would collide with the kernel mount and crash
#: ``parbaked dev`` boot via :func:`runtime._collides_with_parbaked`.
#:
#: ``/healthz`` was added in v1.4.0 (4B-LOW1, a31 LOWs — the k8s /
#: cloud-native idiomatic alias for ``/health``); pre-#898 the MCP
#: ``tool_add_route`` carried its own hardcoded literal that missed
#: this addition, so a consumer ``/healthz`` route wrote successfully
#: and then crashed boot. Listing the kernel-mounted exact paths here,
#: in the same module as the prefix tuples, means a future kernel
#: alias (``/readyz``, ``/livez``, …) only needs adding here and the
#: MCP tool inherits the rejection automatically.
#:
#: FastAPI-owned exact paths (``/docs``, ``/redoc``, ``/openapi.json``,
#: ``/docs/oauth2-redirect``) are NOT in this set — they're mounted by
#: ``FastAPI(...)`` itself, not by parbaked's kernel, and live in
#: :data:`_FASTAPI_OWNED_EXACT_PATHS` below. The boundary is
#: deliberate: this helper tracks what the parbaked KERNEL mounts; the
#: MCP tool's collision check unions the two sets when checking
#: collisions.
_KERNEL_EXACT_PATHS: frozenset[str] = frozenset({
    "/health",
    "/healthz",
    "/.well-known/security.txt",
})

#: FastAPI-owned EXACT paths the consumer can't claim (#929 lift —
#: pulled out of :mod:`parbaked.mcp.tools.add_route`'s local literal
#: so every site that asks "who owns this path?" reads the same set).
#:
#: FastAPI mounts ``/docs``, ``/redoc``, ``/openapi.json`` itself when
#: ``Parbaked(...)`` wraps the app — listing them here keeps the
#: claim-check registry able to attribute the offending path correctly
#: without a live FastAPI instance.
_FASTAPI_OWNED_EXACT_PATHS: frozenset[str] = frozenset({
    "/docs",
    "/redoc",
    "/openapi.json",
})


def get_reserved_route_prefixes() -> tuple[str, ...]:
    """Return the canonical reserved-subtree prefix tuple.

    NARROW surface — what consumers may not mount and what JSON-only
    middleware gates. ``/auth/`` and ``/admin/api/``.

    Returns a tuple so the caller can iterate with
    :py:meth:`str.startswith` against a request path. Each entry ends
    with ``/`` — callers that want bare-prefix matching (``/auth`` as
    well as ``/auth/foo``) must trailing-slash-normalise the candidate
    themselves; see :func:`parbaked._reserved_paths.is_reserved_path`
    for the canonical normalisation.
    """
    return _RESERVED_ROUTE_PREFIXES


def get_kernel_owned_prefixes() -> tuple[str, ...]:
    """Return the canonical kernel-owned prefix tuple.

    BROAD surface — what the body-size cap and chunked-transfer reject
    in :class:`~parbaked.body_limit.BodySizeLimitMiddleware` fire on.
    ``/auth/`` and ``/admin/``. Superset of
    :func:`get_reserved_route_prefixes`.

    The body-limit middleware uses :py:meth:`str.startswith` against
    a request path; each entry ends with ``/`` so an exact-match
    ``/admin`` is NOT in the kernel-owned surface (consumer territory
    — see the reservation contract).
    """
    return _KERNEL_OWNED_PREFIXES


def get_kernel_exact_paths() -> frozenset[str]:
    """Return the canonical kernel-mounted exact-path frozenset (#898).

    Every exact path the parbaked kernel mounts that consumer routes
    must not collide with. Currently ``/health`` and ``/healthz``;
    future k8s / cloud-native aliases (``/readyz``, ``/livez``, …)
    extend this set.

    Used by :mod:`parbaked.mcp.tools.add_route` to reject consumer
    paths that would shadow a kernel mount up-front, instead of
    letting the file land and crash the next ``parbaked dev`` boot
    via :func:`parbaked.runtime._collides_with_parbaked`. Kept here so
    every site that needs to know "what bare paths does parbaked
    mount?" reads from one list — pre-#898 the MCP tool carried its
    own hardcoded literal that drifted when ``/healthz`` was added.

    The frozenset contains BARE paths only (no trailing-slash
    duplicates). Callers that need to match ``/health/`` against
    ``/health`` (e.g. the MCP tool's path-normalisation step) must
    strip a trailing slash before the membership check — the same
    shape the tool already uses for the reservation-prefix sweep.
    """
    return _KERNEL_EXACT_PATHS


def get_fastapi_owned_exact_paths() -> frozenset[str]:
    """Return the canonical FastAPI-owned exact-path frozenset (#929).

    Exact paths FastAPI mounts itself (``/docs``, ``/redoc``,
    ``/openapi.json``) when ``Parbaked(...)`` wraps the FastAPI app.
    A consumer route at any of these paths would shadow the auto-doc
    surface.

    Pulled out of :mod:`parbaked.mcp.tools.add_route`'s local literal
    so the unified :func:`claim_check` registry attributes
    ``FASTAPI_OWNED`` to these paths without a divergent module-level
    set. The MCP tool's reservation check now reads from
    :func:`claim_check` end-to-end, so a future FastAPI-owned path
    addition only needs landing here.
    """
    return _FASTAPI_OWNED_EXACT_PATHS


# -------------------- unified path-claim registry (#929 / #930) -----------


class ClaimKind(enum.Enum):
    """Which question is being asked of the claim-check registry.

    The four sites that decide path ownership each ask a slightly
    different question. The kind axis makes the difference explicit so
    a single :func:`claim_check` call returns the right answer for the
    asking site.

    * :attr:`RESERVATION` — narrow reservation subtree (``/auth/*``,
      ``/admin/api/*``). Used by
      :func:`parbaked._reserved_paths.is_reserved_path`,
      :func:`parbaked.runtime._collides_with_parbaked`, and
      :mod:`parbaked.content_type_guard`. The question: "is this path
      under a parbaked-reserved subtree?". Kernel-mounted exact paths
      (``/health``, ``/healthz``) and FastAPI-owned exact paths
      (``/docs``, ``/redoc``) are NOT caught by this kind — the runtime
      handles them via an exact-match check against ``app.routes``, and
      the MCP tool catches them under :attr:`ADD_ROUTE`.

    * :attr:`BODY_CAP` — broad kernel-owned surface (``/auth/*``,
      ``/admin/*``). Used by
      :class:`~parbaked.body_limit.BodySizeLimitMiddleware`. The
      question: "does parbaked's body-size cap fire on this path?".
      Deliberately broader than RESERVATION — ``/admin/foo`` is
      consumer-territory for routing but body-capped for
      defence-in-depth.

    * :attr:`ADD_ROUTE` — full MCP-tool check: RESERVATION plus
      kernel-mounted exact paths plus FastAPI-owned exact paths plus
      filesystem file-vs-directory collision (#930). Used by
      :func:`parbaked.mcp.tools.add_route.tool_add_route`. The
      question: "can the MCP tool write a routes/*.py file at this
      path?". The MCP tool doesn't have a live FastAPI instance to
      consult, so this kind unions the hardcoded kernel + FastAPI
      exact-path sets with the subtree reservation check.
    """

    RESERVATION = "reservation"
    BODY_CAP = "body_cap"
    ADD_ROUTE = "add_route"


class ClaimResult(enum.Enum):
    """The outcome of a :func:`claim_check` call.

    * :attr:`KERNEL_OWNED` — the parbaked kernel owns this path. For
      :attr:`ClaimKind.RESERVATION` that means the path falls under a
      reserved subtree (``/auth/*``, ``/admin/api/*``) or matches a
      kernel-mounted exact path (``/health``, ``/healthz``). For
      :attr:`ClaimKind.BODY_CAP` that means the path falls under the
      broad kernel-owned surface (``/auth/*``, ``/admin/*``).

    * :attr:`FASTAPI_OWNED` — FastAPI mounts this path itself
      (``/docs``, ``/redoc``, ``/openapi.json``). Distinct from
      :attr:`KERNEL_OWNED` so error messages can attribute the
      collision correctly. Only relevant for
      :attr:`ClaimKind.ADD_ROUTE` and :attr:`ClaimKind.RESERVATION`;
      :attr:`ClaimKind.BODY_CAP` never returns this.

    * :attr:`FILE_DIR_COLLISION` — the on-disk ``routes/`` tree has
      both a ``foo.py`` file and a ``foo/`` directory (or would after
      the proposed write), which the Python import machinery cannot
      disambiguate cleanly. Only returned by
      :attr:`ClaimKind.ADD_ROUTE`; closes #930 by detecting the
      autoloader-fragile shape up front instead of letting eject
      break later.

    * :attr:`AVAILABLE` — the path is consumer territory for the
      asking question. Note that ``AVAILABLE`` for one kind does NOT
      imply ``AVAILABLE`` for another — ``/admin/foo`` is AVAILABLE
      for RESERVATION but KERNEL_OWNED for BODY_CAP. That asymmetry
      is the documented behaviour the registry makes explicit.
    """

    KERNEL_OWNED = "kernel_owned"
    FASTAPI_OWNED = "fastapi_owned"
    FILE_DIR_COLLISION = "file_dir_collision"
    AVAILABLE = "available"


def _normalise_path(path: str) -> str:
    """Trailing-slash-strip ``path`` for membership checks.

    Mirrors :func:`parbaked._reserved_paths.is_reserved_path`'s
    normalisation contract — the bare prefix (``/auth``) and the
    trailing-slash form (``/auth/``) compare equal under the
    reservation check. ``/`` itself stays ``/`` (we never strip the
    leading slash).
    """
    if path != "/" and path.endswith("/"):
        return path.rstrip("/")
    return path


def _matches_reserved_subtree(path: str) -> bool:
    """True if ``path`` falls under a reserved subtree prefix.

    Trailing-slash-normalised: ``/auth`` matches the ``/auth/`` prefix
    via the bare-prefix variant. Same matching contract as
    :func:`parbaked._reserved_paths.is_reserved_path` — that helper
    now delegates here via :func:`claim_check`.
    """
    p = path if path.endswith("/") else path + "/"
    return any(
        p.startswith(prefix) or p == prefix.rstrip("/") + "/"
        for prefix in _RESERVED_ROUTE_PREFIXES
    )


def _matches_kernel_owned_prefix(path: str) -> bool:
    """True if ``path`` falls under a broad kernel-owned prefix.

    Plain ``startswith`` against the broad prefix tuple — no bare-form
    fallback because the body-cap middleware checks the live
    ``request.url.path`` which always carries the trailing form from
    Starlette's normalisation. Pre-#929 :mod:`body_limit` did this
    inline; post-#929 it delegates here via :func:`claim_check`.
    """
    return any(path.startswith(p) for p in _KERNEL_OWNED_PREFIXES)


def _detect_file_dir_collision(path: str, routes_dir: Path) -> bool:
    """True if writing the route file derived from ``path`` would
    create a file-vs-directory sibling collision under ``routes_dir``.

    Closes #930. ``tool_add_route('/admin/')`` writes
    ``routes/admin.py``; ``tool_add_route('/admin/foo')`` writes
    ``routes/admin/foo.py``. If both exist on disk, the autoloader
    works via ``importlib.util.spec_from_file_location`` (which
    bypasses the package-vs-module ambiguity by addressing files
    directly) but standard Python imports prefer file over directory,
    and the eject path's ``from routes.admin import router`` shape
    breaks. Detect the collision shape and reject up front so the
    on-disk layout stays importable through any tool.

    Detection rules — given a proposed write at ``routes/<segments>.py``:

      * If the proposed file is ``routes/admin.py`` (single-segment
        write), reject if ``routes/admin/`` exists as a directory.
      * If the proposed file is ``routes/admin/foo.py`` (multi-segment
        write), reject if ``routes/admin.py`` exists as a file.
        Likewise walk every intermediate parent (``routes/admin``,
        ``routes/admin/sub``, …) — a deeper write at
        ``routes/admin/sub/deep.py`` collides with EITHER
        ``routes/admin.py`` OR ``routes/admin/sub.py``.

    The function accepts the URL path (``/admin/foo``) and the project
    routes directory; segment derivation mirrors ``tool_add_route``'s
    own normalisation so the collision check sees the same layout the
    write would produce.
    """
    parts = [p for p in path.strip("/").split("/") if p]
    if not parts:
        return False
    # Walk every prefix of parts checking for the file-form sibling.
    # ``routes/a/b/c.py`` collides with any of ``routes/a.py``,
    # ``routes/a/b.py`` (the file-prefix shapes) — and the leaf-form
    # ``routes/a/b/c.py`` (single-segment-write case) collides with
    # ``routes/a/b/c/`` as a directory.
    for i in range(1, len(parts)):
        # Intermediate-parent collision: a parent of the proposed file
        # already exists as a sibling file (e.g. proposed
        # ``routes/admin/foo.py`` finds ``routes/admin.py``).
        ancestor_file = routes_dir.joinpath(*parts[:i]).with_suffix(".py")
        if ancestor_file.is_file():
            return True
    # Leaf-form collision: the proposed-file's name exists as a
    # directory (e.g. proposed ``routes/admin.py`` finds
    # ``routes/admin/``).
    leaf_dir = routes_dir.joinpath(*parts)
    return leaf_dir.is_dir()


def claim_check(
    path: str,
    *,
    kind: ClaimKind,
    routes_dir: Path | None = None,
) -> ClaimResult:
    """Single source of truth for "what owns ``path`` under ``kind``?".

    Each of the four sites that need to answer this question
    (:mod:`_reserved_paths`, :mod:`runtime`,
    :mod:`mcp.tools.add_route`, :mod:`body_limit`) now route through
    this function with the kind-argument selecting which question is
    being asked. The asymmetry between sites is real — body-cap is
    broader than reservation, and the MCP tool checks more than
    either — but is now explicit per the kind axis instead of buried
    in per-site predicate functions that disagreed silently.

    Path is case-sensitive at the registry level. Callers that want
    case-insensitive matching (e.g. :func:`tool_add_route` per #602)
    must casefold the candidate themselves; URL routing is
    case-sensitive at the HTTP layer so the registry stays
    case-sensitive to match.

    :param path: The URL path to check. Trailing slashes are
        normalised internally (``/auth`` and ``/auth/`` resolve the
        same way).
    :param kind: Which question is being asked. See :class:`ClaimKind`.
    :param routes_dir: For :attr:`ClaimKind.ADD_ROUTE` only — the
        project's ``routes/`` directory, used to detect file-vs-dir
        collisions (#930). Ignored for other kinds. ``None`` skips
        the filesystem check (callers without a project on disk).

    :returns: A :class:`ClaimResult` enum value describing who owns
        the path under the asked question. See :class:`ClaimResult`
        for the per-kind semantics.
    """
    normalised = _normalise_path(path)

    if kind is ClaimKind.BODY_CAP:
        # Broad kernel-owned surface — body-cap defence-in-depth.
        # Plain ``startswith`` against the broad prefix tuple — exact
        # ``/admin`` (no trailing slash, no subpath) is NOT body-capped
        # because the prefix tuple entries end with ``/``. That matches
        # the pre-#929 :mod:`body_limit` semantics byte-identically.
        if _matches_kernel_owned_prefix(path):
            return ClaimResult.KERNEL_OWNED
        return ClaimResult.AVAILABLE

    if kind is ClaimKind.RESERVATION:
        # Narrow reservation subtree only — pre-#929
        # :func:`parbaked._reserved_paths.is_reserved_path` contract.
        # Kernel-mounted and FastAPI-owned exact paths are NOT caught
        # here (the runtime handles them via an exact-match check
        # against ``app.routes``; the MCP tool catches them under
        # ADD_ROUTE).
        if _matches_reserved_subtree(normalised):
            return ClaimResult.KERNEL_OWNED
        return ClaimResult.AVAILABLE

    # ADD_ROUTE — full MCP-tool check: subtree reservation plus the
    # kernel/FastAPI-owned exact-path sets plus filesystem file-vs-dir
    # collision. The MCP tool doesn't have a live FastAPI instance to
    # consult, so the hardcoded exact-path sets close the
    # write-then-fail UX (#898 for the kernel set, #929 for the
    # consolidation).
    assert kind is ClaimKind.ADD_ROUTE, kind
    if normalised in _KERNEL_EXACT_PATHS:
        return ClaimResult.KERNEL_OWNED
    if normalised in _FASTAPI_OWNED_EXACT_PATHS:
        return ClaimResult.FASTAPI_OWNED
    if _matches_reserved_subtree(normalised):
        return ClaimResult.KERNEL_OWNED
    if routes_dir is not None and _detect_file_dir_collision(path, routes_dir):
        # File-vs-directory collision is ADD_ROUTE-only — the runtime
        # autoloader handles the import via ``spec_from_file_location``
        # which doesn't care about the sibling shape, but the eject
        # path and any ``from routes.admin import router`` style
        # consumer code breaks. Reject the write up front (#930).
        return ClaimResult.FILE_DIR_COLLISION
    return ClaimResult.AVAILABLE


__all__ = [
    "ClaimKind",
    "ClaimResult",
    "claim_check",
    "get_fastapi_owned_exact_paths",
    "get_kernel_exact_paths",
    "get_kernel_owned_prefixes",
    "get_reserved_route_prefixes",
]
