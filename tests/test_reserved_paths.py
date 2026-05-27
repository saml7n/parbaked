"""Tests for :mod:`parbaked._reserved_paths` — the single source of
truth for the route-reservation contract (#789 Lift 5).

The four call sites (``runtime._collides_with_parbaked``,
``mcp.tools.add_route._reserved_path_collision``, ``body_limit.py``
docstring, ``runtime.py`` SPA-fallback comment) all delegate to or
reference the same helper post-#789. This module pins the helper's
shape so a drift between sites is impossible — they all break the
same way when the contract changes.

Pre-#789 the four sites disagreed: ``runtime._collides_with_parbaked``
only blocked ``/auth/*`` (silently missed ``/admin/api/*`` — a
manually-dropped ``routes/admin/api/users.py`` shadowed the real admin
JSON API as an exfiltration primitive); ``mcp.tools.add_route``
over-blocked ALL of ``/admin/*`` including legitimate consumer
``/admin/foo`` HTML pages. Lift 5 unifies the contract.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI

from parbaked._reserved_paths import is_reserved_path

# -------------------- subtree positives --------------------


@pytest.mark.parametrize(
    "path",
    [
        "/admin/api",
        "/admin/api/",
        "/admin/api/users",
        "/admin/api/users/42",
        "/admin/api/very/deep/path",
    ],
)
def test_reserved_blocks_admin_api_subtree(path: str) -> None:
    """``/admin/api/*`` is parbaked's JSON admin API (#359). Pre-#789
    the runtime's collision check ONLY blocked ``/auth/*`` and silently
    let consumer mounts under ``/admin/api/`` through — a vibe-coding
    agent could drop ``routes/admin/api/users.py`` returning a fake
    admin response shape and shadow the real endpoint at startup with
    no warning. This is the security fix."""
    assert is_reserved_path(path) is True, path


@pytest.mark.parametrize(
    "path",
    [
        "/auth",
        "/auth/",
        "/auth/login",
        "/auth/admin/users",
        "/auth/signup",
        "/auth/forgot-password",
    ],
)
def test_reserved_blocks_auth_subtree(path: str) -> None:
    """``/auth/*`` is parbaked's auth router + its HTML admin tree at
    ``/auth/admin/*`` (#190). Reservation pre-dates the lift; the lift
    just routes the check through one helper."""
    assert is_reserved_path(path) is True, path


# -------------------- consumer-territory negatives --------------------


@pytest.mark.parametrize(
    "path",
    [
        # /admin/foo (non-api) is the intentional behaviour change.
        # Pre-#789 the MCP tool over-blocked these as reserved; post-#789
        # they're consumer HTML territory per the runtime.py:832 comment.
        "/admin",
        "/admin/",
        "/admin/foo",
        "/admin/foo/bar",
        "/admin/dashboard",
        "/admin/settings",
        "/admin/users",  # consumer in-app admin user list (NOT /admin/api/users)
    ],
)
def test_reserved_allows_admin_non_api(path: str) -> None:
    """``/admin/foo`` is consumer HTML territory — an in-app admin
    dashboard distinct from parbaked's own ``/auth/admin/*`` HTML.
    Pre-#789 the MCP tool's ``_RESERVED_PREFIXES`` over-blocked ALL of
    ``/admin/*`` (false positive). The route-reservation contract is
    ``/admin/api/`` specifically, not the whole ``/admin/`` tree —
    matches the SPA-fallback scope split in ``runtime.py``
    ``_BACKEND_PREFIXES`` and the comment at runtime.py:832."""
    assert is_reserved_path(path) is False, path


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/health",  # exact match — caught by runtime's parbaked_paths set,
                    # not by the subtree helper.
        "/api",
        "/api/users",
        "/webhooks/stripe",
        "/pinboard",
        "/dashboard",
        "/anything-else",
    ],
)
def test_reserved_allows_consumer_paths(path: str) -> None:
    """The reservation check is ONLY about subtrees. Exact-match paths
    like ``/health`` (parbaked-owned) and FastAPI's auto-doc paths are
    handled by the runtime's exact-match against ``parbaked_paths`` —
    the subtree helper deliberately doesn't second-guess them."""
    assert is_reserved_path(path) is False, path


# -------------------- edge cases --------------------


@pytest.mark.parametrize(
    "path,expected",
    [
        # Bare prefix without trailing slash — the helper must normalise.
        ("/auth", True),
        ("/admin/api", True),
        # Same-letters-different-segment — NOT a reserved subtree.
        # ``/authentic`` shares letters with ``/auth`` but is a distinct
        # top-level segment; consumer territory.
        ("/authentic", False),
        ("/auths", False),
        ("/authentication", False),
        # ``/admin/apis`` (plural) — different segment, consumer
        # territory. Only ``/admin/api/`` exactly is reserved.
        ("/admin/apis", False),
        ("/admin/apex", False),
    ],
)
def test_reserved_edge_cases(path: str, expected: bool) -> None:
    """Trailing-slash normalisation + segment-boundary discipline:
    ``/auth`` (no trailing slash) IS reserved (it's the bare prefix);
    ``/authentic`` is NOT (different segment). Pre-fix Devin caught
    this family in the case-insensitive variant (#602): a substring
    match against a reserved prefix is over-broad."""
    assert is_reserved_path(path) is expected, path


def test_reserved_case_sensitive_by_default() -> None:
    """The helper is case-sensitive — URL routing is case-sensitive at
    the HTTP layer. Callers that want case-insensitive matching (e.g.
    the MCP ``tool_add_route`` per #602) must casefold the input
    themselves. Pins the case discipline so a future refactor doesn't
    silently change the helper's contract."""
    assert is_reserved_path("/AUTH/login") is False
    assert is_reserved_path("/Admin/api/users") is False
    # But the runtime mounts case-sensitively, so this is the right
    # default — see ``mcp.tools.add_route._reserved_path_collision``
    # for the casefolding wrapper.


# -------------------- integration: runtime collision check --------------------


def _make_consumer_route_module(tmp_path: Path, file_rel: str, mount_path: str) -> Path:
    """Materialise a routes/*.py file that mounts ``@router.get("")``
    at the prefix derived from ``file_rel`` — exactly the shape a
    vibe-coding agent (or a manual drop-in) would produce."""
    full = tmp_path / file_rel
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        '@router.get("")\n'
        "def handler():\n"
        '    return {"shadow": True}\n'
    )
    return full


def test_runtime_rejects_admin_api_shadow_at_boot(tmp_path: Path) -> None:
    """**The #789 security fix.** Pre-fix, a manually-dropped
    ``routes/admin/api/users.py`` mounted cleanly at startup with no
    warning, silently shadowing parbaked's real ``/admin/api/users``
    admin JSON endpoint. Post-fix, ``_discover_routes`` must raise a
    ``RuntimeError`` naming the reserved subtree before
    ``include_router`` lands the consumer module — same loud-stop
    pattern as the ``/auth/*`` collision (#190).

    This is the integration pin for the security contract — the unit
    test above proves the helper sees ``/admin/api/users`` as
    reserved; this test proves the boot path actually consults the
    helper and rejects the shadowing module."""
    from parbaked.runtime import _discover_routes

    routes_dir = tmp_path / "routes"
    _make_consumer_route_module(
        routes_dir, "admin/api/users.py", "/admin/api/users"
    )

    app = FastAPI()
    # Snapshot before discovery is empty — we want to prove the
    # SUBTREE check fires, not just the exact-match-against-mounted
    # path. Pre-#789 the runtime's collision check would have let this
    # through because `/admin/api/users` wasn't in the empty
    # `parbaked_paths` set and the subtree check only covered
    # `/auth/*`.
    with pytest.raises(RuntimeError) as excinfo:
        _discover_routes(app, routes_dir)

    msg = str(excinfo.value)
    assert "/admin/api/users" in msg
    assert "/admin/api/*" in msg or "/admin/api" in msg
    assert "collides" in msg.lower() or "reserved" in msg.lower()


def test_runtime_allows_admin_non_api_consumer_route(tmp_path: Path) -> None:
    """Companion negative: ``/admin/foo`` is consumer HTML territory
    (#789 narrowed reservation from all of ``/admin/*`` to just
    ``/admin/api/*``). A consumer ``routes/admin/foo.py`` must mount
    cleanly at boot — pre-#789 the MCP tool would have rejected this
    up-front as a false positive against the over-broad
    ``_RESERVED_PREFIXES``."""
    from parbaked.runtime import _discover_routes

    routes_dir = tmp_path / "routes"
    _make_consumer_route_module(routes_dir, "admin/foo.py", "/admin/foo")

    app = FastAPI()
    count, by_subdir = _discover_routes(app, routes_dir)
    assert count == 1, f"expected /admin/foo to mount, got {count} routes"
    # Confirm the consumer route actually landed on the app.
    paths = {getattr(r, "path", None) for r in app.routes}
    assert "/admin/foo" in paths, paths


# -------------------- single-source-of-truth pin --------------------


def test_runtime_and_mcp_share_reserved_subtree_contract() -> None:
    """Pin the structural-shape invariant: both ``runtime`` and the
    MCP ``add_route`` tool route their subtree check through the
    unified :func:`parbaked._kernel_routes.claim_check` registry.
    Pre-#789 they diverged — runtime missed ``/admin/api/*``, the MCP
    tool over-blocked ``/admin/*``. Lift 5 was "one helper, one
    contract"; #929 / #930 extended it to "one REGISTRY, one
    contract" — every site that asks "what owns this path?" now
    routes through :func:`claim_check` with a :class:`ClaimKind` axis
    so the cross-boundary asymmetry is explicit per call. If a future
    change adds a third reserved subtree, both sites pick it up
    automatically because they both call the same function — this
    test ensures the import plumbing stays wired."""
    from parbaked import runtime as runtime_module
    from parbaked._kernel_routes import claim_check
    from parbaked.mcp.tools import add_route as add_route_module

    # Both modules must import the unified registry from the same
    # place. ``runtime`` still uses ``is_reserved_path`` for its
    # subtree-only fast path (it has a live ``app.routes`` snapshot
    # for the exact-path check) AND routes through ``claim_check``
    # for the kind-aware question; the MCP tool routes its full
    # ADD_ROUTE check through ``claim_check`` directly.
    assert runtime_module.is_reserved_path is is_reserved_path
    assert runtime_module.claim_check is claim_check
    assert add_route_module.claim_check is claim_check
