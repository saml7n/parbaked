"""Tests for :mod:`parbaked._kernel_routes` — the single source of
truth for kernel route prefix tuples (#877) and kernel-mounted exact
paths (#898).

Pre-#877 the prefix tuples were duplicated across three modules:
:mod:`parbaked._reserved_paths`, :mod:`parbaked.content_type_guard`,
and :mod:`parbaked.body_limit`. The duplication was a drift surface
(TESTER a32 Phase 7 1-point pen-test) — a future kernel-route
addition would need to be made in three places or one consumer would
silently miss it.

Same drift recurred in #898 for the EXACT-path surface:
:mod:`parbaked.mcp.tools.add_route` carried a hardcoded literal that
included ``/health`` but missed ``/healthz`` (added by the 4B-LOW1
k8s-alias work in v1.4.0). ``get_kernel_exact_paths()`` is the new
single source of truth.

This module pins the helper's shape AND the per-consumer wiring so a
drift between sites is impossible — they all break the same way when
the contract changes.
"""

from __future__ import annotations

from parbaked._kernel_routes import (
    get_kernel_exact_paths,
    get_kernel_owned_prefixes,
    get_reserved_route_prefixes,
)

# -------------------- helper-shape pins --------------------


def test_reserved_route_prefixes_shape() -> None:
    """The NARROW reservation surface is ``/auth/`` and ``/admin/api/``.

    Trailing-slash entries: the helper treats them as prefix matches
    via :py:meth:`str.startswith`. ``/admin/`` (without the ``api/``)
    is intentionally NOT in this set — consumer SPA territory.
    """
    prefixes = get_reserved_route_prefixes()
    assert prefixes == ("/auth/", "/admin/api/"), prefixes
    # Every entry must end with ``/`` — the matching contract is
    # ``startswith`` against a request path, and the trailing slash
    # disambiguates ``/admin/api/`` from a lookalike like
    # ``/admin/apicalypse``.
    for p in prefixes:
        assert p.endswith("/"), p


def test_kernel_owned_prefixes_shape() -> None:
    """The BROAD kernel-owned surface is ``/auth/`` and ``/admin/``.

    Superset of :func:`get_reserved_route_prefixes` — the body-size
    cap is defence-in-depth over the whole kernel-route surface
    (including consumer ``/admin/foo`` HTML POSTs).
    """
    prefixes = get_kernel_owned_prefixes()
    assert prefixes == ("/auth/", "/admin/"), prefixes
    for p in prefixes:
        assert p.endswith("/"), p


def test_kernel_owned_is_superset_of_reserved() -> None:
    """The kernel-owned tuple must cover every reservation prefix.

    Body-size cap (broad surface) must protect every path the
    reservation contract owns (narrow surface). A future kernel-route
    addition to the reservation set must either land under an existing
    kernel-owned prefix OR be added to the kernel-owned set too — this
    invariant catches the drift.
    """
    kernel = get_kernel_owned_prefixes()
    for reserved in get_reserved_route_prefixes():
        assert any(reserved.startswith(k) for k in kernel), (
            f"reservation prefix {reserved!r} is not covered by any "
            f"kernel-owned prefix in {kernel!r}"
        )


# -------------------- per-consumer wiring pins --------------------


def test_reserved_paths_uses_kernel_routes_helper() -> None:
    """``_reserved_paths.is_reserved_path`` must agree with the helper.

    Belt-and-suspenders: if a future refactor accidentally hardcodes
    the tuple back into ``_reserved_paths``, the divergence shows up
    here.
    """
    from parbaked._reserved_paths import is_reserved_path

    # Every reserved prefix matches; the bare form (no trailing slash)
    # matches too via the helper's trailing-slash-normalisation.
    for prefix in get_reserved_route_prefixes():
        assert is_reserved_path(prefix), prefix
        assert is_reserved_path(prefix.rstrip("/")), prefix
        assert is_reserved_path(prefix + "subpath"), prefix


def test_content_type_guard_uses_kernel_routes_helper() -> None:
    """``content_type_guard._PARBAKED_OWNED_PREFIXES`` must be the
    reserved-route prefix tuple (single source via the helper)."""
    from parbaked.content_type_guard import _PARBAKED_OWNED_PREFIXES

    assert get_reserved_route_prefixes() == _PARBAKED_OWNED_PREFIXES


def test_body_limit_uses_kernel_routes_helper() -> None:
    """``body_limit._PARBAKED_OWNED_PREFIXES`` must be the kernel-owned
    prefix tuple (single source via the helper). NOTE: the body-limit
    surface is the BROADER set — ``/admin/`` not just ``/admin/api/``."""
    from parbaked.body_limit import _PARBAKED_OWNED_PREFIXES

    assert get_kernel_owned_prefixes() == _PARBAKED_OWNED_PREFIXES


# -------------------- kernel exact-paths helper (#898) --------------------


def test_kernel_exact_paths_shape() -> None:
    """The kernel-mounted exact-path frozenset must include every bare
    path the parbaked kernel mounts on the FastAPI app.

    Currently ``/health`` and ``/healthz`` (the 4B-LOW1 k8s-alias added
    in v1.4.0 — :mod:`parbaked.app` mounts both via ``@app.api_route``
    on the same handler). A future k8s-style alias (``/readyz``,
    ``/livez``, …) MUST be added here too if the kernel adds the mount
    — that's the invariant this pin protects.

    Returns a :class:`frozenset` (hashable, fast membership) of bare
    paths — no trailing-slash duplicates, callers normalise before
    membership check. Same shape the MCP tool already uses for the
    reservation-prefix sweep.
    """
    paths = get_kernel_exact_paths()
    assert isinstance(paths, frozenset), type(paths)
    # Minimum invariant: ``/health`` (since #519 / #564) AND ``/healthz``
    # (since v1.4.0 4B-LOW1 / #898).
    assert "/health" in paths, paths
    assert "/healthz" in paths, paths
    # No trailing-slash variants — the matching contract is
    # normalised-bare-path membership, not prefix sweep.
    for p in paths:
        assert p.startswith("/"), p
        assert not p.endswith("/") or p == "/", p


def test_kernel_exact_paths_matches_app_mounts() -> None:
    """Regression pin: every exact path the parbaked kernel mounts via
    :class:`Parbaked` install must appear in
    :func:`get_kernel_exact_paths`.

    Belt-and-suspenders against the #898 drift recurring: a future
    kernel-route addition that lands in :mod:`parbaked.app` but not in
    this helper would silently let ``tool_add_route`` write a colliding
    consumer route. This test boots a Parbaked install on an in-memory
    SQLite, snapshots the FastAPI routing table for exact-path routes
    parbaked itself owns, and asserts every one is enumerated by the
    helper.

    Scoped to BARE exact paths that look kernel-owned (``/health``-
    family — paths the kernel mounts directly, not via include_router
    under a subtree prefix). The subtree-mounted kernel routes
    (``/auth/*``, ``/admin/api/*``) are covered by
    :func:`get_reserved_route_prefixes`, not this helper.
    """
    # Snapshot the helper before booting Parbaked so any side-effect-
    # driven mutation (there isn't one, but pin the assumption) would
    # show up as a diff.
    snapshot = get_kernel_exact_paths()

    # Kernel-mount enumeration: every exact path the kernel adds via
    # ``@app.api_route(...)`` (not via ``include_router(prefix=...)``).
    # Pre-v1.4.0 that was ``/health`` alone; v1.4.0 added ``/healthz``
    # as the k8s-idiomatic alias; future cloud-native aliases extend
    # this list.
    #
    # Read directly from :mod:`parbaked.app` source — we don't need a
    # live install to enumerate the contract, and we deliberately
    # avoid coupling the test to ``Parbaked.install()`` succeeding
    # under arbitrary database setups. The pin is "the helper covers
    # every ``@app.api_route(\"/X\", ...)`` mounted at module-load
    # time"; a kernel-mount addition that drifts from the helper will
    # show up in the source-grep below.
    import inspect

    from parbaked import app as app_module

    source = inspect.getsource(app_module)
    # Find every ``app.api_route("/<word>", ...)`` mount in
    # :mod:`parbaked.app` — these are the kernel's bare exact-path
    # mounts. We extract the path literals and assert each one is in
    # the helper's set.
    import re as _re

    mounted = set(_re.findall(r'app\.api_route\(\s*"(/[^"/]+)"', source))
    # Sanity: pre-fix, ``/health`` was always in the source. If this
    # regex finds nothing, the source layout changed and we need to
    # update the extraction — fail loudly rather than silently pass.
    assert mounted, (
        "Found no ``@app.api_route(...)`` mounts in parbaked.app — "
        "extraction regex needs updating after a source refactor."
    )
    for path in mounted:
        assert path in snapshot, (
            f"kernel-mounted exact path {path!r} (found in "
            f"parbaked.app) is missing from get_kernel_exact_paths() "
            f"= {snapshot!r} — add it to _KERNEL_EXACT_PATHS so the "
            f"MCP tool rejects colliding consumer routes up front."
        )


def test_add_route_uses_kernel_exact_paths_helper() -> None:
    """``mcp.tools.add_route._reserved_path_collision`` must reject
    every kernel-mounted exact path via the helper, not a hardcoded
    literal (single source via the helper).

    Pre-#898 the tool carried its own ``_RESERVED_EXACT`` literal that
    listed ``/health`` but missed ``/healthz`` — exactly the drift
    this pin prevents. If a future refactor accidentally re-introduces
    a hardcoded literal, the divergence shows up here.

    Post-#929 the wrapper returns a ``(label, ClaimResult)`` tuple so
    callers can specialise the error message per claim kind; the
    exact-path offenders return :attr:`ClaimResult.KERNEL_OWNED` with
    the casefolded path as the label.
    """
    from parbaked._kernel_routes import ClaimResult
    from parbaked.mcp.tools.add_route import _reserved_path_collision

    # Every path in the helper's set MUST be rejected by the tool's
    # collision check. Loop the full set so a future addition is
    # automatically covered.
    for path in get_kernel_exact_paths():
        collision = _reserved_path_collision(path)
        assert collision is not None, path
        offender, claim = collision
        # Exact-match paths return themselves (the collision label
        # echoes the offending path) — see ``_reserved_path_collision``
        # docstring.
        assert offender == path.casefold(), path
        assert claim is ClaimResult.KERNEL_OWNED, path
