"""Tests for :mod:`parbaked._kernel_routes` — the single source of
truth for kernel route prefix tuples (#877).

Pre-#877 the prefix tuples were duplicated across three modules:
:mod:`parbaked._reserved_paths`, :mod:`parbaked.content_type_guard`,
and :mod:`parbaked.body_limit`. The duplication was a drift surface
(TESTER a32 Phase 7 1-point pen-test) — a future kernel-route
addition would need to be made in three places or one consumer would
silently miss it.

This module pins the helper's shape AND the per-consumer wiring so a
drift between sites is impossible — they all break the same way when
the contract changes.
"""

from __future__ import annotations

from parbaked._kernel_routes import (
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
