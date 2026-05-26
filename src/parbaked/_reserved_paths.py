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

Post-#877 the prefix TUPLE itself lives in
:mod:`parbaked._kernel_routes` so the same set drives the reservation
check here, the JSON-only middleware in
:mod:`parbaked.content_type_guard`, and (via the broader
kernel-owned superset) the body-size cap in
:mod:`parbaked.body_limit`. The matching SEMANTIC (trailing-slash
normalisation, subpath sweep) stays here — only the source of truth
moves.
"""

from __future__ import annotations

from parbaked._kernel_routes import get_reserved_route_prefixes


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
        for prefix in get_reserved_route_prefixes()
    )
