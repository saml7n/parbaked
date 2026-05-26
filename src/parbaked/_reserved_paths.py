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
:mod:`parbaked.body_limit`.

Post-#929 the MATCHING SEMANTIC itself also lives in
:mod:`parbaked._kernel_routes` (the :func:`claim_check` registry —
:class:`ClaimKind` / :class:`ClaimResult`). The four sites that need
to answer "what owns this path?" now route through the registry with
the kind axis selecting which question they're asking. This module's
:func:`is_reserved_path` is a thin bool-returning wrapper around
``claim_check(path, kind=RESERVATION)`` — the registry returns
:attr:`ClaimResult.KERNEL_OWNED` for any reserved-subtree match, and
this helper translates that to ``True``. The narrow-vs-broad
asymmetry between sites is explicit per the kind axis instead of
buried in per-site predicate functions that drifted silently.
"""

from __future__ import annotations

from parbaked._kernel_routes import (
    ClaimKind,
    ClaimResult,
    claim_check,
    get_reserved_route_prefixes,
)

# Re-export to keep ``from parbaked._reserved_paths import
# get_reserved_route_prefixes`` working — the helper moved to
# :mod:`parbaked._kernel_routes` in #877 but the public name stayed
# importable from here for backward compatibility with consumer-test
# code.
__all__ = ["is_reserved_path", "get_reserved_route_prefixes"]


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

    Post-#929 the check delegates to
    :func:`parbaked._kernel_routes.claim_check` with
    :attr:`ClaimKind.RESERVATION` — same subtree-only semantic as the
    pre-#929 contract, but the source-of-truth membership check lives
    in the registry. Kernel-mounted exact paths (``/health``,
    ``/healthz``) and FastAPI-owned exact paths (``/docs``, ``/redoc``)
    are NOT caught by this helper — the runtime handles them via an
    exact-match check against ``app.routes``, and the MCP tool catches
    them via :attr:`ClaimKind.ADD_ROUTE`. Pre-#929 the same
    distinction was implicit; post-#929 the kind axis makes it
    explicit per call.
    """
    return claim_check(path, kind=ClaimKind.RESERVATION) is ClaimResult.KERNEL_OWNED
