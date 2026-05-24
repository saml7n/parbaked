"""Single source of truth for the parbaked route-reservation contract (#789 Lift 5).

Defines which path prefixes are RESERVED for parbaked kernel routes
(consumer apps must not claim them) vs CONSUMER (free to use).

Pre-#789, four sites disagreed on what was reserved:
  * ``runtime._collides_with_parbaked`` blocked only ``/auth/*`` plus
    exact-matches against currently-mounted routes — silently missed
    the ``/admin/api/*`` subtree, so a manually-dropped
    ``routes/admin/api/users.py`` mounted cleanly and shadowed the
    real admin JSON API (security exfiltration primitive).
  * ``mcp.tools.add_route._RESERVED_PREFIXES`` over-blocked ALL of
    ``/admin/*``, including legitimate consumer ``/admin/foo`` HTML
    pages.
  * ``body_limit.py`` + the ``runtime.py`` SPA-fallback comment held
    yet a third view of what ``/admin/*`` meant.

One helper, one contract. Lift 5 shape, mirrors #755 Lifts 1-4.
"""

from __future__ import annotations

#: Reserved subtrees — consumer mounts here are rejected at boot
#: (``runtime._collides_with_parbaked``) AND rejected by
#: ``tool_add_route`` (``mcp.tools.add_route``). Same set, single
#: source.
#:
#: ``/auth/`` covers parbaked's own auth router and its HTML admin
#: subtree at ``/auth/admin/*`` (which is the canonical parbaked
#: admin surface — see ``admin.py`` ``build_admin_router`` prefix).
#:
#: ``/admin/api/`` covers parbaked's JSON admin API (``admin_api.py``
#: ``build_admin_api_router``). The reservation is ``/admin/api/``
#: SPECIFICALLY, not the broader ``/admin/`` — a consumer SPA route
#: at ``/admin/foo`` (an in-app admin dashboard distinct from
#: parbaked's) is legitimate client-side territory. The
#: ``runtime.py`` SPA-fallback ``_BACKEND_PREFIXES`` comment
#: documents this scope split; this helper enforces it.
_RESERVED_SUBTREES: tuple[str, ...] = (
    "/auth/",
    "/admin/api/",
)


def is_reserved_path(path: str) -> bool:
    """True if ``path`` is in a parbaked-reserved subtree.

    Case-sensitive, trailing-slash-normalized. Matches both the bare
    prefix (``/auth``, ``/admin/api``) and any subpath (``/auth/x``,
    ``/admin/api/users``). Does NOT match same-letters-different-segment
    paths (``/authentic``, ``/administrators``) — those are consumer
    territory.

    Callers that want case-insensitive matching (e.g. the MCP
    ``tool_add_route`` casefolds inputs before reservation checks per
    #602) must casefold the candidate themselves — the helper stays
    case-sensitive so the runtime's HTTP-layer collision check matches
    the on-wire case-sensitive routing semantics.
    """
    p = path if path.endswith("/") else path + "/"
    return any(
        p.startswith(prefix) or p == prefix.rstrip("/") + "/"
        for prefix in _RESERVED_SUBTREES
    )
