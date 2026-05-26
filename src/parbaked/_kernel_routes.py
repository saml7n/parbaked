"""Single source of truth for kernel route prefix tuples (#877) and
kernel-mounted exact paths (#898).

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

This module exposes three helpers that return the canonical tuples:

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
#: ``FastAPI(...)`` itself, not by parbaked's kernel, and the MCP tool
#: lists them in its own FastAPI-owned set. The boundary is
#: deliberate: this helper tracks what the parbaked KERNEL mounts; the
#: MCP tool unions it with the FastAPI-owned set when checking
#: collisions.
_KERNEL_EXACT_PATHS: frozenset[str] = frozenset({
    "/health",
    "/healthz",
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
