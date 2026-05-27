"""Tests for the unified path-claim registry (#929 / #930).

The registry (:func:`parbaked._kernel_routes.claim_check`) is the
single source of truth across the four sites that decide
"who owns this URL path?":

  1. :func:`parbaked._reserved_paths.is_reserved_path` — bool-returning
     subtree check used by ``content_type_guard`` and (via the runtime
     collision check) the autoloader.
  2. :func:`parbaked.runtime._collides_with_parbaked` — autoloader
     subtree + exact-path check at boot.
  3. :func:`parbaked.mcp.tools.add_route._reserved_path_collision` —
     MCP-tool full check at write-time (subtree + kernel-exact +
     FastAPI-owned exact + file-vs-directory).
  4. :class:`parbaked.body_limit.BodySizeLimitMiddleware._path_is_parbaked_owned`
     — broad kernel-owned surface for body-cap defence-in-depth.

Pre-#929 each site held its own predicate function. Cross-boundary
asymmetry was the documented behaviour (body-cap is broader than
reservation), but the per-site predicates were drift surfaces: TESTER
Phase 2C external review (#929) caught the 4-way ``/admin/``
asymmetry as "the kind of cross-boundary asymmetry external review is
meant to flag" — three different answers to "what owns
``/admin/foo``?" with no unified vocabulary explaining why.

#930 added a sibling drift: ``tool_add_route('/admin/')`` writes
``routes/admin.py`` while ``tool_add_route('/admin/foo')`` writes
``routes/admin/foo.py``. The on-disk layout ends up with a
``routes/admin.py`` file AND a ``routes/admin/`` directory; the
autoloader handles it via ``spec_from_file_location`` but the eject
path's ``from routes.admin import router`` shape breaks because
Python's standard import machinery prefers the file over the
directory.

The unified registry collapses both drifts: every site asks
``claim_check(path, kind=...)`` and reads back a :class:`ClaimResult`
enum value. The kind axis (``RESERVATION`` / ``BODY_CAP`` /
``ADD_ROUTE``) makes the asymmetry explicit per call. This module
pins the per-site dispositions so a future refactor that decouples
any site from the registry breaks loudly.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from parbaked._kernel_routes import (
    ClaimKind,
    ClaimResult,
    claim_check,
)

# -------------------- /admin/ disposition pin (4 sites, 1 answer) --------------------


@pytest.mark.parametrize(
    "path,kind,expected",
    [
        # ``/admin/foo`` — the headline #929 case. Expected:
        #   * RESERVATION: AVAILABLE (consumer SPA territory)
        #   * BODY_CAP:    KERNEL_OWNED (defence-in-depth)
        #   * ADD_ROUTE:   AVAILABLE (consumer SPA territory)
        # Pre-#929 the four sites had three different answers to "what
        # owns /admin/foo?". Post-#929 the registry returns one answer
        # per question, with the asymmetry between RESERVATION and
        # BODY_CAP explicit.
        ("/admin/foo", ClaimKind.RESERVATION, ClaimResult.AVAILABLE),
        ("/admin/foo", ClaimKind.BODY_CAP, ClaimResult.KERNEL_OWNED),
        ("/admin/foo", ClaimKind.ADD_ROUTE, ClaimResult.AVAILABLE),
        # ``/admin/api/users`` — the security case (#789). All three
        # kinds reject because the path is under the reserved subtree
        # AND the body cap fires.
        ("/admin/api/users", ClaimKind.RESERVATION, ClaimResult.KERNEL_OWNED),
        ("/admin/api/users", ClaimKind.BODY_CAP, ClaimResult.KERNEL_OWNED),
        ("/admin/api/users", ClaimKind.ADD_ROUTE, ClaimResult.KERNEL_OWNED),
        # ``/auth/login`` — same all-three-reject shape; the auth
        # subtree is the canonical end-to-end-owned surface.
        ("/auth/login", ClaimKind.RESERVATION, ClaimResult.KERNEL_OWNED),
        ("/auth/login", ClaimKind.BODY_CAP, ClaimResult.KERNEL_OWNED),
        ("/auth/login", ClaimKind.ADD_ROUTE, ClaimResult.KERNEL_OWNED),
        # ``/api/users`` — consumer territory under every kind.
        ("/api/users", ClaimKind.RESERVATION, ClaimResult.AVAILABLE),
        ("/api/users", ClaimKind.BODY_CAP, ClaimResult.AVAILABLE),
        ("/api/users", ClaimKind.ADD_ROUTE, ClaimResult.AVAILABLE),
    ],
)
def test_claim_check_disposition_matrix(
    path: str, kind: ClaimKind, expected: ClaimResult
) -> None:
    """**The #929 invariant.** For each (path, kind) cell the registry
    must return the documented disposition. The matrix is the
    authoritative answer to "what owns this path under this
    question?"; every site that asks differs only by the kind argument.

    ``/admin/foo`` under RESERVATION vs BODY_CAP is the canonical
    asymmetry — the pre-#929 4-way split flagged by TESTER Phase 2C
    external review. Post-#929 the asymmetry is explicit and
    self-documenting via the kind axis."""
    assert claim_check(path, kind=kind) is expected


def test_admin_foo_consistent_across_four_sites() -> None:
    """Per-site disposition pin for ``/admin/foo`` — the registry's
    answer must MATCH every site's pre-#929 behaviour byte-identically.

    The asymmetry is real (body-cap is broader than reservation) but
    is now explicit per the kind axis. A consumer ``/admin/foo`` route
    is legal (the MCP tool's ``_reserved_path_collision`` returns
    ``None``, ``is_reserved_path`` returns ``False``, the runtime
    autoloader doesn't reject) but body-capped (the body-limit
    middleware fires the 8KB cap)."""
    from parbaked._reserved_paths import is_reserved_path
    from parbaked.body_limit import BodySizeLimitMiddleware
    from parbaked.mcp.tools.add_route import _reserved_path_collision

    path = "/admin/foo"

    # Site 1: reservation check — AVAILABLE.
    assert is_reserved_path(path) is False

    # Site 2: runtime autoloader — would treat /admin/foo as consumer
    # territory (no collision with the empty parbaked_paths set). We
    # check the underlying registry call here rather than instantiating
    # the runtime — the wiring test in ``test_reserved_paths`` proves
    # the runtime imports claim_check.
    assert (
        claim_check(path, kind=ClaimKind.RESERVATION) is ClaimResult.AVAILABLE
    )

    # Site 3: MCP tool ADD_ROUTE — AVAILABLE (no routes/ dir on disk
    # in this test, but the subtree + exact-path branch returns
    # AVAILABLE).
    assert _reserved_path_collision(path) is None

    # Site 4: body-limit middleware — KERNEL_OWNED (body-capped).
    mw = BodySizeLimitMiddleware(app=None)  # type: ignore[arg-type]
    assert mw._path_is_parbaked_owned(path) is True


# -------------------- file-vs-directory collision pin (#930) --------------------


def test_file_dir_collision_file_then_dir(tmp_path: Path) -> None:
    """``tool_add_route('/admin/')`` writes ``routes/admin.py``; a
    subsequent ``tool_add_route('/admin/foo')`` would write
    ``routes/admin/foo.py`` — the sibling-file shape Python's import
    machinery can't disambiguate cleanly. Registry returns
    :attr:`ClaimResult.FILE_DIR_COLLISION` for the second write."""
    routes_dir = tmp_path / "routes"
    routes_dir.mkdir()
    (routes_dir / "admin.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
    )

    # The proposed /admin/foo write would create routes/admin/foo.py,
    # but routes/admin.py already exists — file-vs-dir collision.
    assert (
        claim_check("/admin/foo", kind=ClaimKind.ADD_ROUTE, routes_dir=routes_dir)
        is ClaimResult.FILE_DIR_COLLISION
    )


def test_file_dir_collision_dir_then_file(tmp_path: Path) -> None:
    """The reverse shape: ``tool_add_route('/admin/foo')`` writes
    ``routes/admin/foo.py`` first (creating the ``routes/admin/``
    directory); a subsequent ``tool_add_route('/admin/')`` would write
    ``routes/admin.py`` alongside it. Registry returns
    :attr:`ClaimResult.FILE_DIR_COLLISION`."""
    routes_dir = tmp_path / "routes"
    (routes_dir / "admin").mkdir(parents=True)
    (routes_dir / "admin" / "foo.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
    )

    # The proposed /admin/ write would create routes/admin.py, but
    # routes/admin/ already exists as a directory — file-vs-dir
    # collision.
    assert (
        claim_check("/admin/", kind=ClaimKind.ADD_ROUTE, routes_dir=routes_dir)
        is ClaimResult.FILE_DIR_COLLISION
    )


def test_file_dir_collision_deep_intermediate(tmp_path: Path) -> None:
    """A deep write like ``/foo/bar/baz`` collides with EITHER
    ``routes/foo.py`` (first-segment file) OR ``routes/foo/bar.py``
    (second-segment file). Walking every prefix catches the
    intermediate-parent shape too."""
    routes_dir = tmp_path / "routes"
    routes_dir.mkdir()
    (routes_dir / "foo").mkdir()
    (routes_dir / "foo" / "bar.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
    )

    # The proposed /foo/bar/baz write would create
    # routes/foo/bar/baz.py, but routes/foo/bar.py already exists as a
    # file — file-vs-dir collision on the second-segment prefix.
    assert (
        claim_check(
            "/foo/bar/baz", kind=ClaimKind.ADD_ROUTE, routes_dir=routes_dir
        )
        is ClaimResult.FILE_DIR_COLLISION
    )


def test_file_dir_no_collision_when_paths_disjoint(tmp_path: Path) -> None:
    """A consumer route at ``/widgets`` with ``routes/admin.py`` and
    ``routes/admin/`` not on disk must be AVAILABLE — the file-vs-dir
    check is sibling-pair-specific, not a blanket reject."""
    routes_dir = tmp_path / "routes"
    routes_dir.mkdir()
    (routes_dir / "admin.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
    )

    # /widgets has no collision with the existing /admin.py file —
    # the proposed write at routes/widgets.py is fine.
    assert (
        claim_check(
            "/widgets", kind=ClaimKind.ADD_ROUTE, routes_dir=routes_dir
        )
        is ClaimResult.AVAILABLE
    )


def test_file_dir_collision_skipped_without_routes_dir() -> None:
    """When ``routes_dir`` is ``None`` the file-vs-dir branch is
    skipped — callers without a project on disk (e.g. the registry's
    own unit tests) still get the reservation answer."""
    assert (
        claim_check("/admin/foo", kind=ClaimKind.ADD_ROUTE, routes_dir=None)
        is ClaimResult.AVAILABLE
    )


# -------------------- trailing-slash normalisation pin --------------------


@pytest.mark.parametrize(
    "path",
    [
        "/auth",
        "/auth/",
        "/auth/login",
        "/auth/login/",
        "/admin/api",
        "/admin/api/",
        "/admin/api/users",
        "/admin/api/users/",
    ],
)
def test_trailing_slash_normalised_under_reservation(path: str) -> None:
    """The registry normalises trailing slashes for the RESERVATION
    kind: both ``/auth`` and ``/auth/`` resolve to the same answer.

    Pre-#929 each site did its own normalisation (or didn't); the
    registry consolidates the normalisation in one place so a future
    site adding a new kind inherits the correct semantic for free."""
    assert (
        claim_check(path, kind=ClaimKind.RESERVATION) is ClaimResult.KERNEL_OWNED
    )


@pytest.mark.parametrize(
    "path",
    [
        # ``/health`` exact-match path — kernel-owned under ADD_ROUTE.
        "/health",
        "/health/",  # trailing slash normalised to the bare form
        "/healthz",
        "/healthz/",
        # FastAPI-owned exact paths — same trailing-slash discipline.
        "/docs",
        "/docs/",
    ],
)
def test_trailing_slash_normalised_under_add_route(path: str) -> None:
    """Trailing-slash normalisation extends to ADD_ROUTE: ``/docs/``
    and ``/docs`` both resolve as FastAPI-owned (the Devin pre-fix
    sub-bug Devin caught — see ``mcp/tools/add_route.py`` comment).
    Same for the kernel-mounted ``/health(z)`` exact paths."""
    claim = claim_check(path, kind=ClaimKind.ADD_ROUTE)
    assert claim in {ClaimResult.KERNEL_OWNED, ClaimResult.FASTAPI_OWNED}, (
        path,
        claim,
    )


# -------------------- per-site consumer wiring pins --------------------


def test_is_reserved_path_consumer_wired() -> None:
    """``is_reserved_path`` must route through the registry. A future
    refactor that detaches the helper from :func:`claim_check` shows
    up as a divergence between the two."""
    from parbaked._reserved_paths import is_reserved_path

    # Sample every meaningful disposition: subtree-positive, subtree-
    # negative, edge-case-same-letters-different-segment.
    for path, expected in [
        ("/auth/login", True),
        ("/admin/api/users", True),
        ("/admin/foo", False),
        ("/api/users", False),
        ("/health", False),  # exact-path; not caught by subtree-only
        ("/authentic", False),
    ]:
        registry_says = (
            claim_check(path, kind=ClaimKind.RESERVATION) is ClaimResult.KERNEL_OWNED
        )
        assert is_reserved_path(path) is expected
        assert registry_says is expected, (path, registry_says, expected)


def test_body_limit_consumer_wired() -> None:
    """``BodySizeLimitMiddleware._path_is_parbaked_owned`` must route
    through the registry with BODY_CAP kind."""
    from parbaked.body_limit import BodySizeLimitMiddleware

    mw = BodySizeLimitMiddleware(app=None)  # type: ignore[arg-type]
    for path, expected in [
        ("/auth/login", True),
        ("/admin/api/users", True),
        ("/admin/foo", True),  # body-capped (broad surface)
        ("/api/users", False),
        ("/", False),
    ]:
        assert mw._path_is_parbaked_owned(path) is expected, path
        registry_says = (
            claim_check(path, kind=ClaimKind.BODY_CAP) is ClaimResult.KERNEL_OWNED
        )
        assert registry_says is expected, (path, registry_says, expected)


def test_add_route_consumer_wired() -> None:
    """``_reserved_path_collision`` must route through the registry
    with ADD_ROUTE kind."""
    from parbaked.mcp.tools.add_route import _reserved_path_collision

    # Subtree-reserved path: rejected.
    collision = _reserved_path_collision("/auth/login")
    assert collision is not None
    assert collision[1] is ClaimResult.KERNEL_OWNED

    # FastAPI-owned exact path: rejected with FASTAPI_OWNED.
    collision = _reserved_path_collision("/docs")
    assert collision is not None
    assert collision[1] is ClaimResult.FASTAPI_OWNED

    # Consumer territory: AVAILABLE (no collision tuple returned).
    assert _reserved_path_collision("/admin/foo") is None
    assert _reserved_path_collision("/api/users") is None


def test_runtime_collides_consumer_wired() -> None:
    """``runtime._collides_with_parbaked`` must route through the
    registry with RESERVATION kind. The runtime additionally checks
    the live ``app.routes`` snapshot for the exact-path surface — the
    registry covers the subtree question."""
    from parbaked.runtime import _collides_with_parbaked

    # Empty parbaked_paths set proves the SUBTREE check fires
    # independently of the live exact-match branch.
    assert _collides_with_parbaked("/auth/login", set()) == "/auth/*"
    assert _collides_with_parbaked("/admin/api/users", set()) == "/admin/api/*"
    assert _collides_with_parbaked("/admin/foo", set()) is None
    assert _collides_with_parbaked("/api/users", set()) is None


# -------------------- file-vs-dir end-to-end via tool_add_route --------------------


def test_tool_add_route_rejects_file_dir_collision_dir_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end pin: ``tool_add_route('/admin/')`` after
    ``routes/admin/foo.py`` already exists must return ``ok=False``
    with an error mentioning the file-vs-dir collision (#930)."""
    monkeypatch.chdir(tmp_path)
    routes_dir = tmp_path / "routes"
    (routes_dir / "admin").mkdir(parents=True)
    (routes_dir / "admin" / "foo.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
    )
    # Stub the in-parbaked-project guard so the MCP tool runs.
    from parbaked.mcp import server as srv

    monkeypatch.setattr(srv, "_in_parbaked_project", lambda: True)

    from parbaked.mcp.tools.add_route import tool_add_route

    result = tool_add_route("/admin/")
    assert result["ok"] is False, result
    assert "file-vs-directory" in result["error"] or "collision" in result["error"]


def test_tool_add_route_rejects_file_dir_collision_file_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reverse end-to-end pin: ``tool_add_route('/admin/foo')`` after
    ``routes/admin.py`` already exists must return ``ok=False``."""
    monkeypatch.chdir(tmp_path)
    routes_dir = tmp_path / "routes"
    routes_dir.mkdir()
    (routes_dir / "admin.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
    )
    from parbaked.mcp import server as srv

    monkeypatch.setattr(srv, "_in_parbaked_project", lambda: True)

    from parbaked.mcp.tools.add_route import tool_add_route

    result = tool_add_route("/admin/foo")
    assert result["ok"] is False, result
    assert "file-vs-directory" in result["error"] or "collision" in result["error"]
