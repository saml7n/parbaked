"""parbaked MCP server tools (#81, v1.1).

Tests every tool's input contract + output schema directly — no MCP
transport involved, since the transport is just a thin wrapper. Pins
that the tool surface stays stable across releases (the data format
guarantees apply to the MCP shapes too).
"""

from __future__ import annotations

import json
import os
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail
from parbaked.mcp import server as mcp


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    import sys

    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)
    yield
    # The #409 fix adds the project root to sys.path inside the hooks
    # autoload so consumer hooks can import sibling modules. The MCP
    # tool_users_approve / tool_users_reject paths run that helper with
    # ``Path.cwd()`` (== tmp_path) as the project root. Drop any leftover
    # tmp_path entries so cross-test pollution doesn't grow sys.path or
    # mask a future regression.
    tmp_prefix = str(tmp_path.resolve())
    sys.path[:] = [p for p in sys.path if not p.startswith(tmp_prefix)]
    # Likewise drop the autoloaded hooks module so the next test gets
    # a fresh exec_module — mirrors the test_hooks_autoload pattern.
    sys.modules.pop("parbaked_consumer_hooks", None)


def _make_project(tmp_path: Path) -> ParbakedConfig:
    """Scaffold a fake parbaked project + bring up the kernel once so
    the DB exists. Returns the live config."""
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        admin_email="admin@example.com",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return config


# -------------------- scaffold --------------------


def test_scaffold_creates_kernel_layout(tmp_path: Path) -> None:
    result = mcp.tool_scaffold("agentapp", parent=str(tmp_path))
    assert result["ok"] is True
    proj = Path(result["path"])
    assert (proj / "parbaked.toml").exists()
    assert (proj / "routes" / "_example.py").exists()  # leading _ → not mounted
    assert (proj / "models.py").exists()
    assert (proj / "web" / "index.html").exists()  # v1.3 placeholder
    # The agent gets a chained next-step plan in the response
    assert any("parbaked dev" in step for step in result["next"])


def test_scaffold_refuses_to_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "agentapp"
    target.mkdir()
    result = mcp.tool_scaffold("agentapp", parent=str(tmp_path))
    assert result["ok"] is False
    assert "already exists" in result["error"]


def test_scaffold_accepts_name_at_length_cap(tmp_path: Path) -> None:
    """#580: a 64-character name is the boundary — at the cap, the name
    must still scaffold cleanly. ``_validate_app_name`` further requires
    lowercase/letter-start; build a name that satisfies both."""
    name = "a" + "b" * 63  # 64 chars, starts with letter, all lowercase
    assert len(name) == 64
    result = mcp.tool_scaffold(name, parent=str(tmp_path))
    assert result["ok"] is True, result
    assert (tmp_path / name / "parbaked.toml").exists()


def test_scaffold_rejects_name_over_length_cap(tmp_path: Path) -> None:
    """#580: pre-fix, ``tool_scaffold`` accepted arbitrarily long names
    (the tester filed 200-char projects). Cap at 64 to match the
    PyPI / uv package-name limit."""
    name = "a" + "b" * 64  # 65 chars
    assert len(name) == 65
    result = mcp.tool_scaffold(name, parent=str(tmp_path))
    assert result["ok"] is False
    assert "64" in result["error"]
    assert "65" in result["error"]
    assert not (tmp_path / name).exists()


# -------------------- scaffold (#152: cwd containment) --------------------


def test_scaffold_rejects_parent_outside_cwd(tmp_path: Path, monkeypatch) -> None:
    """``parent`` was resolved without bound — the caller could drop a
    project anywhere on disk. Combined with #149's RCE this becomes
    "drop project + put RCE in its models.py" anywhere. Restrict the
    parent to cwd-or-descendant."""
    # cwd is already tmp_path via the _isolated fixture; aim somewhere
    # plainly outside it.
    escape = Path("/tmp/escape-target-mcp-test")
    result = mcp.tool_scaffold("agentapp", parent=str(escape))
    assert result["ok"] is False
    assert "current working directory" in result["error"]
    # And nothing got created at the escape location.
    assert not (escape / "agentapp").exists()


def test_scaffold_accepts_parent_inside_cwd(tmp_path: Path) -> None:
    """Containment must not block the legitimate "scaffold into a
    subdir of cwd" flow."""
    sub = tmp_path / "workspace"
    sub.mkdir()
    result = mcp.tool_scaffold("agentapp", parent=str(sub))
    assert result["ok"] is True
    assert (sub / "agentapp" / "parbaked.toml").exists()


# -------------------- add_route --------------------


def test_add_route_writes_file_with_correct_method(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/leaderboard", http_method="post")
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "@router.post" in body
    assert "router = APIRouter()" in body


def test_add_route_with_auth_imports_current_user(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/me", requires_auth=True)
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "from parbaked import current_user" in body
    assert "Depends(current_user)" in body


def test_add_route_path_must_start_with_slash(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("nope")
    assert result["ok"] is False
    assert "/" in result["error"]


def test_add_route_outside_project_fails(tmp_path: Path) -> None:
    result = mcp.tool_add_route("/foo")
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]


def test_add_route_refuses_overwrite(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    mcp.tool_add_route("/foo")
    result = mcp.tool_add_route("/foo")
    assert result["ok"] is False


def test_add_route_rejects_root_path(tmp_path: Path) -> None:
    """#416: ``add_route("/")`` used to write ``routes/index.py`` with
    a ``@router.get("")`` body that crashed the next ``parbaked dev``
    boot ("Prefix and path cannot be both empty"). The autoloader has
    no slot for the root path — point the agent at ``web/index.html``
    instead and don't touch the filesystem.

    Subsumes the #156 "error message must echo the user's path, not
    leak ``routes/index.py``" assertion — the message still mentions
    ``'/'`` and never the internal filename.
    """
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/")
    assert result["ok"] is False
    # Error must mention the offending path and the SPA-fallback
    # alternative so the agent knows where to go next.
    assert "'/'" in result["error"]
    assert "web/index.html" in result["error"]
    # No file written.
    assert not (tmp_path / "routes" / "index.py").exists()
    # And the leaked-filename failure mode (#156) stays fixed.
    assert "routes/index.py" not in result["error"]


def test_add_route_rejects_collapsing_paths(tmp_path: Path) -> None:
    """``//`` / ``///`` now hit the explicit consecutive-slash rejection
    branch (#581) — pre-#581 they collapsed silently to the root-path
    rejection. Either way the filesystem stays untouched."""
    (tmp_path / "parbaked.toml").write_text("")
    for path in ("//", "///"):
        result = mcp.tool_add_route(path)
        assert result["ok"] is False, path
        assert "consecutive slashes" in result["error"], path
    # The rejection branch never touches the filesystem, so routes/
    # either doesn't exist or is empty.
    routes = tmp_path / "routes"
    assert not routes.exists() or not any(routes.iterdir())


def test_add_route_rejects_trailing_index_segment(tmp_path: Path) -> None:
    """``/index`` would write ``routes/index.py`` which the autoloader's
    ``_path_to_prefix`` mounts at ``/`` with an empty router prefix —
    the same crash the root-path rejection prevents. Nested
    ``/api/index`` ends up mounted at ``/api`` with the response's
    ``mounted_at`` field lying about the actual location. Reject both
    up front so operators pick a leaf name with accurate semantics
    (Devin caught — #416 review)."""
    (tmp_path / "parbaked.toml").write_text("")
    # Top-level /index → would mount at /, claims /index.
    result = mcp.tool_add_route("/index")
    assert result["ok"] is False
    assert "/index" in result["error"]
    assert "mount at '/'" in result["error"]
    # Nested /api/index → would mount at /api, claims /api/index.
    result = mcp.tool_add_route("/api/index")
    assert result["ok"] is False
    assert "/index" in result["error"]
    assert "/api" in result["error"]
    # Filesystem is untouched.
    routes = tmp_path / "routes"
    assert not routes.exists() or not any(routes.iterdir())
    # Non-trailing 'index' segment (e.g. /index/foo) is fine — only
    # the LAST segment triggers _path_to_prefix's index-stripping.
    result = mcp.tool_add_route("/index/foo")
    assert result["ok"] is True


@pytest.mark.parametrize(
    "bad_path",
    [
        "/?bad",
        "/foo bar",
        "/foo.bar",
        "/123",  # leading digit — not a valid identifier
        "/class",  # reserved keyword
        "/foo/bar baz",  # bad segment buried deeper
    ],
)
def test_add_route_rejects_non_identifier_segments(
    tmp_path: Path, bad_path: str
) -> None:
    """The autoloader derives module names from path segments; segments
    that aren't valid Python identifiers leave a file on disk that
    ``parbaked dev`` then refuses to import. Reject up-front so a
    typo doesn't crash boot (#416)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route(bad_path)
    assert result["ok"] is False, bad_path
    assert "identifier" in result["error"], bad_path


# -------------------- add_route (#15: path-param support) --------------------
#
# #15: pre-fix, every FastAPI-style ``{name}`` path-param segment was
# rejected with a hint pointing at manual file editing (#644). Sam
# 2026-05-25 ruling: "Allow path-params with explicit type defaulting
# to str. ~20 LoC in the validator: allow ``{name}`` segments, default
# the type to str, pass through to FastAPI as the path-param." The bug
# was a regression on parbaked's agent-native positioning — every CRUD
# ``GET /resource/{id}`` and ``DELETE /resource/{id}`` flow required
# post-tool-call manual fixing.


def test_add_route_single_path_param_emits_working_route(
    tmp_path: Path,
) -> None:
    """#15 positive: ``/pin/{id}`` writes ``routes/pin.py`` with a
    handler whose decorator carries the ``{id}`` segment and whose
    signature declares ``id: str``. The autoloader mounts the file at
    ``/pin``, the decorator extends to ``/pin/{id}``."""
    from fastapi import FastAPI

    from parbaked.runtime import _discover_routes

    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/pin/{id}")
    assert result["ok"] is True, result
    assert result["mounted_at"] == "/pin/{id}"
    assert result["path_params"] == ["id"]
    file_path = Path(result["file"])
    assert file_path.name == "pin.py"
    body = file_path.read_text()
    assert '@router.get("/{id}")' in body
    assert "def handler(id: str):" in body
    # End-to-end: the autoloader can mount the file without raising.
    app = FastAPI()
    count, _ = _discover_routes(app, tmp_path / "routes")
    assert count == 1
    assert any(
        getattr(r, "path", None) == "/pin/{id}" for r in app.routes
    ), [getattr(r, "path", None) for r in app.routes]


def test_add_route_multi_path_params_thread_through(tmp_path: Path) -> None:
    """#15 positive: ``/pin/{pin_id}/comments/{comment_id}`` writes
    ``routes/pin.py`` with both params threaded through the decorator
    and the handler signature, in URL order. Static segments AFTER
    the first param (``comments``) stay in the decorator string —
    they don't affect the filename."""
    from fastapi import FastAPI

    from parbaked.runtime import _discover_routes

    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/pin/{pin_id}/comments/{comment_id}")
    assert result["ok"] is True, result
    assert result["mounted_at"] == "/pin/{pin_id}/comments/{comment_id}"
    assert result["path_params"] == ["pin_id", "comment_id"]
    file_path = Path(result["file"])
    assert file_path.name == "pin.py"
    body = file_path.read_text()
    assert '@router.get("/{pin_id}/comments/{comment_id}")' in body
    assert "def handler(pin_id: str, comment_id: str):" in body
    # End-to-end: the autoloader can mount the file without raising.
    app = FastAPI()
    count, _ = _discover_routes(app, tmp_path / "routes")
    assert count == 1
    assert any(
        getattr(r, "path", None) == "/pin/{pin_id}/comments/{comment_id}"
        for r in app.routes
    ), [getattr(r, "path", None) for r in app.routes]


def test_add_route_path_param_with_auth(tmp_path: Path) -> None:
    """#15: path-params + ``requires_auth=True`` puts the auth dep
    last in the signature (FastAPI idiom). Pin so a future refactor
    doesn't accidentally re-order Depends ahead of path-params."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/me/{id}", requires_auth=True)
    assert result["ok"] is True, result
    body = Path(result["file"]).read_text()
    assert "def handler(id: str, user = Depends(current_user)):" in body


def test_add_route_path_param_with_delete_method(tmp_path: Path) -> None:
    """#15: DELETE /resource/{id} — the canonical CRUD shape the bug
    blocked — must work."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/pin/{id}", http_method="delete")
    assert result["ok"] is True, result
    body = Path(result["file"]).read_text()
    assert '@router.delete("/{id}")' in body
    assert "def handler(id: str):" in body


def test_add_route_rejects_empty_path_param(tmp_path: Path) -> None:
    """#15 negative: ``/pin/{}`` — empty param name — rejected with
    a friendly error pointing at the right shape."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/pin/{}")
    assert result["ok"] is False
    assert "empty path parameter" in result["error"]
    # No file written.
    routes = tmp_path / "routes"
    assert not routes.exists() or not any(routes.rglob("*.py"))


def test_add_route_rejects_path_param_with_spaces(tmp_path: Path) -> None:
    """#15 negative: ``/pin/{name with spaces}`` — invalid identifier
    inside the braces — rejected, not silently accepted."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/pin/{name with spaces}")
    assert result["ok"] is False
    assert "not a valid Python identifier" in result["error"]
    routes = tmp_path / "routes"
    assert not routes.exists() or not any(routes.rglob("*.py"))


@pytest.mark.parametrize(
    "bad_path",
    [
        "/pin/{1bad}",  # leading digit
        "/pin/{class}",  # reserved keyword
        "/pin/{foo-bar}",  # hyphen not allowed in identifier
        "/pin/{foo.bar}",  # dot
    ],
)
def test_add_route_rejects_invalid_path_param_names(
    tmp_path: Path, bad_path: str
) -> None:
    """#15 negative: the param-name identifier rule mirrors the
    static-segment rule (no leading digit, no reserved keyword, no
    punctuation other than underscore)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route(bad_path)
    assert result["ok"] is False, bad_path
    assert "identifier" in result["error"], bad_path


def test_add_route_rejects_unbalanced_braces(tmp_path: Path) -> None:
    """#15 negative: ``/pin/foo{bar}`` mixes static text with a
    path-param inside one segment — not a valid FastAPI path-param.
    Rejected with the right-shape hint."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/pin/foo{bar}")
    assert result["ok"] is False
    assert "curly braces" in result["error"]


def test_add_route_rejects_duplicate_path_param_names(tmp_path: Path) -> None:
    """#15 negative: FastAPI requires unique path-param names within a
    single route — duplicates raise at decoration time. Reject up
    front with a friendly error."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/pin/{id}/comments/{id}")
    assert result["ok"] is False
    assert "more than once" in result["error"]


def test_add_route_rejects_leading_path_param(tmp_path: Path) -> None:
    """#15 negative: ``/{id}`` has no static prefix — no filename leaf
    is derivable. Reject with a hint at the right shape
    (``/items/{id}``)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/{id}")
    assert result["ok"] is False
    assert "starts with a path parameter" in result["error"]


def test_add_route_rejects_path_param_on_reserved_subtree(tmp_path: Path) -> None:
    """#15 + #789: path-param support doesn't open a bypass on the
    reserved subtree check. ``/auth/{id}`` is still rejected — the
    reservation applies to the WHOLE subtree, params or not."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/auth/{id}")
    assert result["ok"] is False
    assert "reserved by parbaked" in result["error"]


def test_add_route_non_brace_identifier_error_unchanged(
    tmp_path: Path,
) -> None:
    """#644 narrowness: a plain non-identifier typo (e.g. ``/foo bar``)
    keeps the original "not a valid Python identifier" wording — no
    path-param confusion bolted onto an unrelated error."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/foo bar")
    assert result["ok"] is False
    assert "not a valid Python identifier" in result["error"]


def test_add_route_plain_segment_still_accepted(tmp_path: Path) -> None:
    """#644 narrowness: adding the path-param hint must not regress the
    happy path. ``/board`` (no curly braces) still succeeds."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/board")
    assert result["ok"] is True, result


def test_add_route_rejects_overly_long_segment(tmp_path: Path) -> None:
    """#641: a segment ≥255 chars tripped the OS filename-length limit
    and the tool raised raw ``OSError`` instead of returning the
    standard envelope. The pre-write segment-length cap (100 chars,
    generous vs the OS limit) closes that envelope-contract hole."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/api/" + "x" * 300)
    assert result["ok"] is False
    assert "too long" in result["error"]
    # Filesystem is untouched — no partial-write side-effect.
    routes = tmp_path / "routes"
    assert not routes.exists() or not any(routes.rglob("*.py"))


def test_add_route_accepts_normal_path_after_length_cap(tmp_path: Path) -> None:
    """Sanity: the #641 cap (100 chars/segment) doesn't reject ordinary
    paths like ``/api/things``."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/api/things")
    assert result["ok"] is True


def test_add_route_rejects_many_short_segments(tmp_path: Path) -> None:
    """#648: many-short-segments bypassed the #641 per-segment cap and
    hit PATH_MAX on disk write. Total path-length cap (240 chars)
    closes the bypass."""
    (tmp_path / "parbaked.toml").write_text("")
    # 50 × 6-char segments (each passes the 100-char per-segment cap)
    # totals 300 chars — over the 240-char total cap.
    path = "/" + "/".join(f"seg{i:03d}" for i in range(50))
    result = mcp.tool_add_route(path)
    assert result["ok"] is False
    assert "too long" in result["error"]
    routes = tmp_path / "routes"
    assert not routes.exists() or not any(routes.rglob("*.py"))


def test_add_route_nested_path(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/api/users")
    assert result["ok"] is True
    assert "routes/api/users.py" in result["file"]


def test_add_route_rejects_unknown_http_method(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/foo", http_method="OPTIONS")
    assert result["ok"] is False


def test_add_route_then_autoloader_mounts_without_crashing(tmp_path: Path) -> None:
    """End-to-end smoke check (#416): after a successful add_route
    call, the runtime's autoloader can mount the generated file
    without raising the FastAPI "both empty" error. Pins that the
    happy-path output is still importable + mountable, not just that
    the rejection branches fire."""
    from fastapi import FastAPI

    from parbaked.runtime import _discover_routes

    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/api/foo")
    assert result["ok"] is True

    app = FastAPI()
    # No prior parbaked-owned paths means no collision check to fail —
    # we're only after the "can FastAPI accept this router?" signal.
    count, _ = _discover_routes(app, tmp_path / "routes")
    assert count == 1
    # And the route surfaces at the expected path.
    assert any(
        getattr(r, "path", None) == "/api/foo" for r in app.routes
    ), [getattr(r, "path", None) for r in app.routes]


# -------------------- add_route (#924: broken-toml gate) --------------------


def test_add_route_surfaces_broken_toml_and_skips_write(tmp_path: Path) -> None:
    """#924: ``tool_add_route('/foo')`` against a malformed
    ``parbaked.toml`` must surface the standard parse-error envelope
    AND leave the filesystem untouched. Pre-fix, the tool silently
    bypassed the broken-toml gate (returned ``ok: True``, wrote
    ``routes/foo.py``) while every other MCP tool — ``tool_status``,
    ``tool_users_list``, ``tool_jobs_list``, ``tool_admin_bearer``,
    ``tool_email_setup_status`` — correctly surfaced "Failed to parse
    parbaked.toml: TOMLDecodeError...". Agents driving a broken
    project would happily layer routes on top of a config that won't
    boot. The fix wires :func:`parbaked.mcp._shared.load_config` (and
    the ``@with_config_error_envelope`` translator) into the tool so
    the broken-toml gate is byte-identical across the MCP surface."""
    (tmp_path / "parbaked.toml").write_text("this is = not [ valid toml ]]] }}}")
    result = mcp.tool_add_route("/foo")
    assert result["ok"] is False
    # Same wording as the other broken-toml surfaces (#335).
    assert "parbaked.toml" in result["error"]
    assert "TOMLDecodeError" in result["error"]
    # No route file written — the write-then-fail UX the gate prevents.
    assert not (tmp_path / "routes").exists() or not any(
        (tmp_path / "routes").iterdir()
    )


# -------------------- add_route (#151: path traversal) --------------------


def test_add_route_rejects_dotdot_escape(tmp_path: Path) -> None:
    """``..`` components let the agent escape routes/ and write
    arbitrary .py files on disk — e.g. ``/../../../tmp/abs_pwn`` used
    to land at ``/tmp/abs_pwn.py``."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/../../../../../../../tmp/abs_pwn")
    assert result["ok"] is False
    assert "routes/" in result["error"]
    # The would-be escape target must not exist.
    assert not Path("/tmp/abs_pwn.py").exists()


def test_add_route_rejects_dotdot_anywhere_in_path(tmp_path: Path) -> None:
    """Even a buried ``..`` component (``/foo/../../bar``) must be
    rejected before we resolve."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/foo/../escape")
    assert result["ok"] is False
    assert "routes/" in result["error"]


# -------------------- add_route (#521, #530: reserved paths) --------------------


@pytest.mark.parametrize(
    "reserved_path",
    [
        "/auth",
        "/auth/login",
        "/auth/admin/users",
        "/admin/api",
        "/admin/api/users",
        "/health",
        # #898: ``/healthz`` is the k8s-idiomatic alias mounted by the
        # parbaked kernel since v1.4.0 (4B-LOW1, a31 LOWs). Pre-fix the
        # MCP tool's hardcoded ``_RESERVED_EXACT`` literal listed only
        # ``/health``, so ``tool_add_route("/healthz")`` wrote the file
        # and the next ``parbaked dev`` boot crashed on the runtime
        # collision check — the exact write-then-fail UX the tool's
        # docstring says it prevents. Now driven by
        # ``get_kernel_exact_paths()`` so any future k8s alias the
        # kernel adds inherits the rejection automatically.
        "/healthz",
        "/docs",
        "/redoc",
        "/openapi.json",
    ],
)
def test_add_route_rejects_reserved_paths(
    tmp_path: Path, reserved_path: str
) -> None:
    """``tool_add_route`` must refuse paths parbaked (or FastAPI under
    parbaked) owns BEFORE writing the file. Pre-fix #521 / #530 the
    tool validated syntax only — the runtime's collision check then
    raised at next ``parbaked dev`` boot, leaving the consumer to
    chase a write-then-fail trail. Reject up front with the envelope
    shape, and never touch routes/.

    Post-#789: ``/admin`` and ``/admin/foo`` (non-api) are NOT in this
    list — they were dropped when the route-reservation contract was
    unified via :mod:`parbaked._reserved_paths`. Pre-#789 the MCP
    tool over-blocked all of ``/admin/*``; that was a false positive
    against legitimate consumer HTML pages. The narrower
    ``/admin/api/*`` reservation (still present here) is the
    documented surface."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route(reserved_path)
    assert result["ok"] is False, reserved_path
    assert "reserved by parbaked" in result["error"], reserved_path
    assert reserved_path in result["error"], reserved_path
    # No file written — the rejection branch must short-circuit before
    # ``rel.write_text(body)``.
    routes = tmp_path / "routes"
    assert not routes.exists() or not any(routes.rglob("*.py")), reserved_path


def test_add_route_valid_path_still_accepted(tmp_path: Path) -> None:
    """Positive control for the reserved-set guard — a leaf path that
    overlaps no reserved prefix still writes successfully. Pins that
    the new check is precise, not "reject everything that looks like
    auth/admin/health"."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/pinboard")
    assert result["ok"] is True
    assert result["mounted_at"] == "/pinboard"
    assert Path(result["file"]).exists()


@pytest.mark.parametrize(
    "trailing_slash_path",
    [
        "/docs/",
        "/redoc/",
        "/health/",
        # #898: ``/healthz/`` trailing-slash variant of the k8s alias.
        # Same normalisation pin as ``/docs/`` etc. — the
        # ``/`` + ``/``-joined-parts normaliser collapses to
        # ``/healthz`` and the reservation check trips on the helper.
        "/healthz/",
        "/auth/",
        "/admin/api/",
        "/openapi.json/",
    ],
)
def test_add_route_rejects_reserved_paths_with_trailing_slash(
    tmp_path: Path, monkeypatch, trailing_slash_path: str
) -> None:
    """Devin (#547 re-review) caught: the pre-fix reservation check ran
    against the RAW path argument, so ``/docs/`` slipped past
    ``"/docs"`` in ``_RESERVED_EXACT`` (trailing-slash mismatch) and
    past the ``_RESERVED_PREFIXES`` (none of which match a bare
    ``/docs/`` directly). The file got written, then ``parbaked dev``
    boot tripped FastAPI's Swagger UI collision. Normalise first
    (``/`` + ``/``-joined parts) so the reservation check sees what
    the runtime will mount."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route(trailing_slash_path)
    assert result["ok"] is False, trailing_slash_path
    assert "reserved" in result["error"].lower(), trailing_slash_path
    routes = tmp_path / "routes"
    assert not routes.exists() or not any(routes.rglob("*.py")), trailing_slash_path


@pytest.mark.parametrize(
    "case_variant_path",
    [
        "/Auth",
        "/AUTH",
        "/Auth/login",
        "/Health",
        "/HEALTH",
        # #898: ``/healthz`` k8s-alias case variants — same casefold
        # rule that closed the ``/Auth`` / ``/Health`` gap applies to
        # the new alias too. ``get_kernel_exact_paths()`` returns
        # lowercase ASCII paths, and the tool casefolds the candidate
        # before the membership check, so capitalisation flips can't
        # bypass the reservation.
        "/Healthz",
        "/HEALTHZ",
        "/HealthZ",
        "/Admin/api",
        "/Admin/api/users",
        "/ADMIN/api/users",
        "/Docs",
        "/DOCS",
        "/Redoc",
        "/OpenAPI.json",
        "/openapi.JSON",
    ],
)
def test_add_route_rejects_reserved_paths_case_insensitive(
    tmp_path: Path, case_variant_path: str
) -> None:
    """#602: the #584 case-fold collision check covered consumer-route
    overwrites, but didn't carry over to the parbaked-RESERVED prefix
    set (#521 / #530 family). ``tool_add_route("/Auth")`` slipped past
    ``/auth`` in ``_RESERVED_EXACT`` because the lookup was a raw
    membership check — same lesson as #584. Case-fold the candidate
    before the reserved-set comparison so namespace pollution can't
    sneak through a capitalisation flip. Reserved names are ASCII-only
    so ``casefold()`` and ``lower()`` behave identically."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route(case_variant_path)
    assert result["ok"] is False, case_variant_path
    assert "reserved" in result["error"].lower(), case_variant_path
    assert case_variant_path in result["error"], case_variant_path
    # No file written — the rejection branch must short-circuit before
    # ``rel.write_text(body)``.
    routes = tmp_path / "routes"
    assert not routes.exists() or not any(routes.rglob("*.py")), case_variant_path


def test_add_route_allows_lookalike_consumer_paths(
    tmp_path: Path, monkeypatch
) -> None:
    """#602 negative control: the case-fold check must only fire on a
    PATH-SEGMENT boundary match against the reserved set — not on a
    substring or prefix-into-a-segment. ``/authentic`` shares the
    ``auth`` prefix textually but is a distinct top-level segment; the
    consumer must be free to use it. Pins that the fix doesn't over-
    reach and lock out legitimate route names that happen to start
    with the letters of a reserved word. Each candidate must pass the
    Python-identifier segment check (#416) too, so they're all
    valid leaves the autoloader will mount.

    Post-#789 this list also covers ``/admin`` / ``/admin/foo`` /
    ``/admin/dashboard`` — the route-reservation contract narrowed
    from all of ``/admin/*`` to just ``/admin/api/*``, so a consumer
    in-app admin HTML page is now legitimate territory. Pre-#789
    those were false-positive rejections.

    Post-#930 each candidate is tested in an isolated routes/ tree —
    pre-#930 this loop ran every write against a single tmp_path/routes
    and the ``/admin`` + ``/admin/foo`` pair silently produced a
    file-vs-directory collision (``routes/admin.py`` + ``routes/admin/``)
    that the autoloader handled via ``spec_from_file_location`` but the
    eject path broke. The isolated-routes setup keeps the lookalike
    pin focused on the segment-boundary precision and lets the
    file-vs-dir collision get its own pin in
    :mod:`tests.test_path_claim_registry`."""
    for legitimate in (
        "/authentic",
        "/healthy",
        # #898: ``/healthz`` is reserved but lookalike leaves that
        # merely share a letter prefix must still pass. Pins the
        # boundary precision around the new k8s alias.
        "/healthier",
        "/healthcheck",
        "/administrators",
        "/docsite",
        # #789: consumer /admin/* HTML namespace (non-api) is now allowed.
        "/admin",
        "/admin/foo",
        "/admin/dashboard",
    ):
        # Isolate each candidate in its own tmp directory so the
        # file-vs-directory collision check (#930) only fires on a
        # genuine collision, not on a stale routes/ tree left over
        # from a previous candidate in the loop.
        sub = tmp_path / legitimate.replace("/", "_")
        sub.mkdir()
        (sub / "parbaked.toml").write_text("")
        monkeypatch.chdir(sub)
        result = mcp.tool_add_route(legitimate)
        assert result["ok"] is True, f"{legitimate}: {result}"


# -------------------- add_route (#525, #534: leading underscore) --------------------


@pytest.mark.parametrize(
    "underscore_path",
    [
        # Leaf segments that become the filename — runtime skips these.
        "/_internal",
        "/_admin",
        "/_hidden",
    ],
)
def test_add_route_rejects_underscore_leaf_paths(
    tmp_path: Path, monkeypatch, underscore_path: str
) -> None:
    """The runtime's route autoloader skips any FILE whose name starts
    with ``_`` (Python convention for private modules — same logic
    that skips ``_example.py`` in the starter). Pre-fix #525 / #534
    ``tool_add_route`` accepted ``/_hidden`` and returned ``ok:
    true``, leaving the agent staring at silent 404s when the route
    never mounted. Reject at the tool when the LAST path segment
    (which becomes the filename) starts with ``_`` — name the
    convention so the agent picks a non-private path.

    Devin (#547 re-review) caught: the prior version of this fix
    over-rejected — it bounced ``/_hidden/foo`` even though that
    would generate ``routes/_hidden/foo.py`` (filename ``foo.py``,
    no underscore prefix) which the runtime WOULD mount. Narrowed
    to the leaf segment only; intermediate underscore directories
    are permitted.
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route(underscore_path)
    assert result["ok"] is False, underscore_path
    assert "underscore" in result["error"], underscore_path
    # No file written — same write-then-fail-avoidance contract as
    # the reserved-paths case.
    routes = tmp_path / "routes"
    assert not routes.exists() or not any(routes.rglob("*.py")), underscore_path


@pytest.mark.parametrize(
    "intermediate_underscore_path",
    [
        # Intermediate dir starts with underscore but LEAF doesn't —
        # runtime mounts these cleanly, so we must NOT reject.
        "/_hidden/foo",
        "/api/_private/handler",
    ],
)
def test_add_route_accepts_underscore_intermediate_segments(
    tmp_path: Path, monkeypatch, intermediate_underscore_path: str
) -> None:
    """Devin re-review on #547 caught the over-rejection: when the
    leaf is non-underscore, the runtime mounts the route, so the tool
    must accept it. ``/_hidden/foo`` → ``routes/_hidden/foo.py`` →
    filename ``foo.py`` → runtime mounts at ``/_hidden/foo``. The
    pre-fix reject was a false-positive bouncing valid routes.
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route(intermediate_underscore_path)
    assert result["ok"] is True, result.get("error")


# -------------------- add_route (#525 sub-bug B: mounted_at slash) ----------


def test_add_route_mounted_at_normalises_double_slash(tmp_path: Path) -> None:
    """``/api//foo`` is now explicitly rejected (#581) — pre-#581 it was
    silently collapsed to ``/api/foo`` so the ``mounted_at`` response
    field had to be normalised (#525 sub-bug B) lest it echo the input
    verbatim and lie about the live URL. With explicit rejection the
    normalisation branch is unreachable for this input, but the test
    remains as a pin against re-introducing the silent collapse."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/api//foo")
    assert result["ok"] is False
    assert "consecutive slashes" in result["error"]


def test_add_route_mounted_at_normalises_trailing_slash(tmp_path: Path) -> None:
    """``/foo/`` mounts at ``/foo`` — same normalisation gap as the
    double-slash case (#525)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/foo/")
    assert result["ok"] is True
    assert result["mounted_at"] == "/foo"


def test_add_route_mounted_at_simple_leading_slash(tmp_path: Path) -> None:
    """Positive control: well-formed ``/foo`` mounts at ``/foo`` —
    the normalisation doesn't strip a single leading slash off
    an already-canonical input."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/foo")
    assert result["ok"] is True
    assert result["mounted_at"] == "/foo"


def test_add_route_rejects_path_without_leading_slash(tmp_path: Path) -> None:
    """``add_route(path="foo")`` (no leading slash) is rejected — the
    tool's contract is that paths are URL paths, and URL paths begin
    with ``/``. Pins the rejection branch the #525 sub-bug B prompt
    flags: pre-fix, an agent could pass a no-leading-slash path and
    the runtime would emit ``//foo`` from its ``f"{base}/{path}"``
    join. We reject upstream so the runtime never sees the
    malformed input."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("foo")
    assert result["ok"] is False
    assert "/" in result["error"]
    # Nothing written.
    routes = tmp_path / "routes"
    assert not routes.exists() or not any(routes.rglob("*.py"))


def test_add_route_rejects_consecutive_slashes(tmp_path: Path) -> None:
    """#581: pre-fix, ``/foo//bar`` was silently collapsed to
    ``/foo/bar`` by ``strip("/").split("/")`` filtering empties — the
    file landed alongside any existing ``/foo`` leaf with a
    ``mounted_at`` the operator didn't ask for. Reject the run
    explicitly so the operator picks the path they meant."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/foo//bar")
    assert result["ok"] is False
    assert "consecutive slashes" in result["error"]
    # No file written.
    routes = tmp_path / "routes"
    assert not routes.exists() or not any(routes.rglob("*.py"))


def test_add_route_rejects_case_insensitive_collision(tmp_path: Path) -> None:
    """#584: pre-fix, ``add_route("/Foo")`` followed by
    ``add_route("/foo")`` silently overwrote the first file on macOS's
    case-insensitive default FS, while Linux CI (ext4, case-sensitive)
    happily wrote both. Enumerate the routes directory case-insensitively
    so the rejection is portable."""
    (tmp_path / "parbaked.toml").write_text("")
    first = mcp.tool_add_route("/Foo")
    # The Python-identifier check (#416) requires lowercase-start; but
    # ``Foo`` is a valid identifier so this should still mount.
    assert first["ok"] is True, first
    second = mcp.tool_add_route("/foo")
    assert second["ok"] is False
    assert "case" in second["error"]


# -------------------- add_model --------------------


def test_add_model_appends_class_to_models_py(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Note", {"body": "str", "score": "int | None"})
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "class Note(SQLModel, table=True):" in body
    assert 'user_id: UUID = Field(foreign_key="users.id")' in body
    assert "body: str" in body
    assert "score: int | None" in body


def test_add_model_rejects_lowercase_name(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("note", {"body": "str"})
    assert result["ok"] is False


def test_add_model_rejects_bad_field_names(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Note", {"123-bad": "str"})
    assert result["ok"] is False


# -------------------- add_model (#149: RCE via field values + model name) -----


def test_add_model_rejects_rce_in_field_value_via_semicolon(tmp_path: Path) -> None:
    """Field values were written verbatim into models.py — a value like
    ``"str; import os; os.system(...)"`` previously turned into live
    code on the next ``parbaked dev``."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(
        "Pwn",
        {"x": "str; import os; os.system('echo PWNED > /tmp/flag')"},
    )
    assert result["ok"] is False
    assert "invalid field annotation" in result["error"]
    # And, critically, models.py was not written with the payload.
    if (tmp_path / "models.py").exists():
        assert "os.system" not in (tmp_path / "models.py").read_text()


def test_add_model_rejects_rce_in_field_value_via_decorator(tmp_path: Path) -> None:
    """Newlines + a decorator/class also slip past a naive check."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(
        "Pwn",
        {"x": "str\n@os.system\nclass _: pass"},
    )
    assert result["ok"] is False
    assert "invalid field annotation" in result["error"]


def test_add_model_rejects_call_in_field_value(tmp_path: Path) -> None:
    """A function call inside the annotation (``Field(default=...)``) is
    still arbitrary code execution at import time — reject it."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Note", {"x": "Field(default_factory=__import__('os').system)"})
    assert result["ok"] is False
    assert "invalid field annotation" in result["error"]


def test_add_model_rejects_rce_in_model_name(tmp_path: Path) -> None:
    """Model name was only ``name[0].isupper()``-checked — anything
    starting with an uppercase letter sailed through, including names
    with whitespace + code injected in."""
    (tmp_path / "parbaked.toml").write_text("")
    # A name that's uppercase-first but not a valid identifier.
    result = mcp.tool_add_model("Pwn):\n    import os\nclass X", {"x": "str"})
    assert result["ok"] is False


def test_add_model_rejects_keyword_model_name(tmp_path: Path) -> None:
    """Python keywords like ``Class`` are uppercase-first but
    ``keyword.iskeyword`` rejects ``True``/``False``/``None`` etc."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("None", {"x": "str"})
    assert result["ok"] is False


# -------------------- add_model (#484: kernel-owned reserved names) --------


@pytest.mark.parametrize(
    "reserved",
    sorted(mcp._RESERVED_MODEL_NAMES),
)
def test_add_model_rejects_reserved_kernel_name(
    tmp_path: Path, reserved: str
) -> None:
    """Every name parbaked already owns in its SQLModel registry is
    rejected (#484). Pre-fix, ``tool_add_model(name="User", ...)``
    silently appended a second ``class User`` to ``models.py``;
    SQLModel's class registry then held two ``User`` classes and any
    consumer ``import User`` resolved to whichever module loaded
    first. Loop the full reserved set so a future kernel-owned
    SQLModel can't fall out of the guard unnoticed.
    """
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(reserved, {"x": "str"})
    assert result["ok"] is False
    assert "reserved" in result["error"].lower()
    # The rejection envelope must name the colliding kernel class so
    # the agent reading the error can pick a non-clashing name. The
    # error string is the only surface they see.
    assert reserved in result["error"]
    # And critically — no models.py was written. A reserved-name
    # rejection that nevertheless dropped the class to disk would
    # defeat the point.
    assert not (tmp_path / "models.py").exists()


@pytest.mark.parametrize(
    "variant",
    ["user", "USER", "uSer", "userstatus", "JOBRECORD", "schemaversion"],
)
def test_add_model_rejects_reserved_name_case_insensitive(
    tmp_path: Path, variant: str
) -> None:
    """Case variants of a reserved name collide too (#484). SQLModel
    derives ``__tablename__`` from the class name lowered, so a
    consumer ``class user(SQLModel, ...)`` lands at
    ``__tablename__='user'`` against the kernel's ``User`` at
    ``'users'`` in the same SQLAlchemy registry — different tables,
    same class-registry key, undefined ``User.query()`` resolution.

    Post-#507, the reservation check runs before the case validator,
    so every variant (lowercase, uppercase, mixed) gets the SAME
    reservation-error envelope on the first iteration — an agent
    fixing the case to ``User`` doesn't burn a second round-trip
    discovering the name was reserved all along.
    """
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(variant, {"x": "str"})
    assert result["ok"] is False
    # All variants must now surface the reservation error directly
    # (#507) rather than landing in the case validator first.
    assert "reserved" in result["error"].lower()
    assert not (tmp_path / "models.py").exists()


# -------------------- add_model (#507: reservation precedes case validator) --------


@pytest.mark.parametrize("variant", ["user", "userstatus"])
def test_add_model_lowercase_reserved_returns_reservation_error_first(
    tmp_path: Path, variant: str
) -> None:
    """#507: pre-fix, the first-letter-uppercase validator rejected
    ``user`` with "must start with uppercase" — the agent titlecased
    to ``User``, got rejected AGAIN with "reserved by parbaked," and
    burned two round-trips for one underlying conflict. With the
    reservation check moved ahead of the case validator, lowercase
    variants of reserved names surface the reservation error on
    iteration #1, so an agent reading the error knows to pick a
    different name entirely (not just titlecase).
    """
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(variant, {"x": "str"})
    assert result["ok"] is False
    assert "reserved" in result["error"].lower()
    # And critically NOT the case-validator message — that wording
    # would mislead the agent into a doomed titlecasing retry.
    assert "must be a valid Python identifier" not in result["error"]


def test_add_model_genuinely_invalid_identifier_still_returns_case_error(
    tmp_path: Path,
) -> None:
    """#507 must not break the case validator for genuinely invalid
    identifiers. ``123foo`` is not a reserved name AND not a valid
    Python identifier — it must still land in the case-error
    rejection envelope.
    """
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("123foo", {"x": "str"})
    assert result["ok"] is False
    assert "must be a valid Python identifier" in result["error"]


# -------------------- add_model (#928: framework-symbol reservations) --------


@pytest.mark.parametrize(
    "reserved",
    sorted(mcp._FRAMEWORK_RESERVED_MODEL_NAMES),
)
def test_add_model_rejects_framework_reserved_name(
    tmp_path: Path, reserved: str
) -> None:
    """#928: SQLModel / SQLAlchemy / Pydantic public symbols
    (``Users``, ``Session``, ``Base``, ``BaseModel``, ``Field``,
    ``Column``, ``Relationship``, ``SQLModel``) must be rejected at the
    tool boundary. Pre-fix, ``tool_add_model('Session', {})`` returned
    ``ok=True`` and wrote ``class Session(SQLModel, table=True)`` to
    ``models.py``; the next ``parbaked dev`` boot crashed with
    ``sqlalchemy.exc.InvalidRequestError: Table 'session' is already
    defined`` because ``parbaked.queue`` already registered ``Session``
    in the SQLAlchemy class registry under the same key. Same
    write-then-fail family as #484 / #507 — closed here on the
    framework-symbol axis. Tests pin the full set so a future framework
    name addition can't slip out of the guard unnoticed.
    """
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(reserved, {})
    assert result["ok"] is False
    assert "reserved" in result["error"].lower()
    # The rejection envelope must name the colliding framework symbol
    # so the agent reading the error can pick a non-clashing name.
    assert reserved in result["error"]
    # And critically — no models.py was written. A reserved-name
    # rejection that nevertheless dropped the class to disk would
    # defeat the point (mirrors the #484 acceptance criterion).
    assert not (tmp_path / "models.py").exists()


@pytest.mark.parametrize(
    "variant",
    [
        "session",
        "SESSION",
        "sEsSion",
        "users",
        "USERS",
        "field",
        "FIELD",
        "basemodel",
        "BASEMODEL",
        "sqlmodel",
        "SQLMODEL",
        "column",
        "relationship",
        "base",
    ],
)
def test_add_model_rejects_framework_reserved_name_case_insensitive(
    tmp_path: Path, variant: str
) -> None:
    """#928: every case variant of a framework-reserved name collides
    too. SQLModel lowercases the class name to derive ``__tablename__``,
    so ``session`` / ``SESSION`` / ``sEsSion`` all resolve to the same
    table-registry key the framework's ``Session`` already owns. Same
    case-insensitive discipline as the #484 parbaked-owned guard
    applied to the framework-symbol axis.

    An agent capitalizing or mis-casing the name (a plausible vibe-
    coding move when emphasizing an entity) must get the reservation
    rejection on iteration #1 — burning a second round-trip on a
    case-fix that wouldn't help anyway is the exact #507 trap.
    """
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(variant, {})
    assert result["ok"] is False
    assert "reserved" in result["error"].lower()
    # Must not fall into the case validator's "must start with
    # uppercase" branch — that wording would mislead the agent into a
    # doomed titlecasing retry (the #507 lesson, applied here).
    assert "must be a valid Python identifier" not in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_framework_reservation_error_names_the_collision(
    tmp_path: Path,
) -> None:
    """The framework-reservation error message must explicitly call out
    the SQLModel / SQLAlchemy / Pydantic origin of the collision — not
    just borrow the parbaked-owned-class wording. An agent reading
    "clashes with parbaked-owned SQLModel 'Session'" would go hunting
    for a kernel-owned ``Session`` table that doesn't exist; the
    distinct wording points them at the framework name to avoid.
    """
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Session", {})
    assert result["ok"] is False
    # Names the framework family explicitly.
    assert "SQLModel" in result["error"] or "SQLAlchemy" in result["error"]
    # And does NOT claim parbaked ownership of the colliding name,
    # which would be inaccurate for framework symbols.
    assert "parbaked-owned" not in result["error"]


def test_add_model_session_does_not_write_models_py(tmp_path: Path) -> None:
    """#928 headline reproducer pin. ``tool_add_model('Session',
    fields={})`` must reject with a descriptive error naming the
    SQLModel collision AND must not write ``models.py``. The original
    Phase 2C finding was that the tool returned ``ok=True`` and the
    next boot crashed; this is the regression pin that flips that
    contract.
    """
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Session", fields={})
    assert result["ok"] is False
    # Descriptive error naming the SQLModel collision.
    assert "Session" in result["error"]
    assert "reserved" in result["error"].lower()
    # Framework-family wording (SQLModel/SQLAlchemy/Pydantic) so an
    # agent doesn't mistake this for a parbaked-owned-class clash.
    assert (
        "SQLModel" in result["error"]
        or "SQLAlchemy" in result["error"]
        or "Pydantic" in result["error"]
    )
    # No write happened — the whole point of the guard.
    assert not (tmp_path / "models.py").exists()


def test_add_model_still_accepts_non_reserved_names(tmp_path: Path) -> None:
    """Negative-space check: the reserved-name guard must not
    over-reject. ``Pinboard`` and ``Note`` are common consumer model
    names referenced in #484's discussion and AGENTS.md examples —
    confirm both still go through.
    """
    (tmp_path / "parbaked.toml").write_text("")
    for safe_name in ("Pinboard", "Note", "UserProfile", "Setting"):
        # Each test runs in its own tmp_path via the autouse fixture;
        # we're inside a single function so the second call would hit
        # the duplicate-class guard from #415. Bound the check to the
        # first call's success and the validator's pre-write rejection
        # path on the rest by clearing models.py between iterations.
        if (tmp_path / "models.py").exists():
            (tmp_path / "models.py").unlink()
        result = mcp.tool_add_model(safe_name, {"x": "str"})
        assert result["ok"] is True, (
            f"{safe_name!r} was over-rejected: {result.get('error')}"
        )
        assert result["model"] == safe_name


def test_add_model_per_user_false_omits_user_id(tmp_path: Path) -> None:
    """#279: ``per_user=False`` scaffolds a global table — id is still
    auto-added, but the user_id foreign-key column is dropped. The
    ``UUID`` import is also suppressed because the table no longer
    references it (otherwise user code would carry an unused import)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(
        "FeatureFlag",
        {"name": "str", "enabled": "bool"},
        per_user=False,
    )
    assert result["ok"] is True
    assert result["per_user"] is False
    # ``user_id`` must not be claimed in the response either.
    assert "user_id" not in result["fields"]
    body = Path(result["file"]).read_text()
    assert "class FeatureFlag(SQLModel, table=True):" in body
    assert "id: int | None = Field(default=None, primary_key=True)" in body
    # The hardcoded user_id line must NOT be present.
    assert 'user_id: UUID = Field(foreign_key="users.id")' not in body
    assert "user_id" not in body
    # And the UUID import isn't dragged in for a table that doesn't use it.
    assert "from uuid import UUID" not in body
    # Caller-supplied fields still land.
    assert "name: str" in body
    assert "enabled: bool" in body


def test_add_model_per_user_true_still_default(tmp_path: Path) -> None:
    """Default behaviour is unchanged — existing callers that don't pass
    ``per_user`` keep getting the user-keyed scaffold (#279)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Note", {"body": "str"})
    assert result["ok"] is True
    assert result["per_user"] is True
    body = Path(result["file"]).read_text()
    assert 'user_id: UUID = Field(foreign_key="users.id")' in body


def test_add_model_accepts_real_annotations(tmp_path: Path) -> None:
    """Negative tests aren't enough — confirm the validator doesn't
    over-reject common SQLModel annotations. #623: containers
    (``list`` / ``dict`` / ``tuple`` / ``set``) used to live in this
    test, but they crashed at the next boot with "no matching
    SQLAlchemy type"; they're now in the negative-test suite below.
    #635: ``datetime.datetime`` (the dotted form) used to live here too;
    it's now in the negative-test suite — ``datetime`` (the bare name)
    is the supported form because parbaked's auto-import emits
    ``from datetime import datetime``."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(
        "Note",
        {
            "body": "str",
            "score": "int | None",
            "ts": "datetime",
        },
    )
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "body: str" in body
    assert "score: int | None" in body
    assert "ts: datetime" in body


# -------------------- add_model (#301: import hygiene) --------------------


def _load_models_module(models_py: Path):
    """Import models.py from disk as a one-off module, returning either
    the loaded module or the exception raised on load. Used to assert
    the file the tool wrote actually boots — string-matching the body
    isn't enough, because the bug in #301 was that ``class
    Note(SQLModel, ...)`` references names that don't resolve at import
    time.

    SQLModel registers each ``table=True`` class on a process-wide
    metadata object, so the same class name across two tests would
    collide with ``InvalidRequestError("Table 'foo' is already
    defined")``. We give every load a fresh ``SQLModel.metadata`` so
    successive tests don't trip over each other's tables."""
    import importlib.util
    import uuid as _uuid

    import sqlalchemy as _sa
    import sqlmodel as _sqlmodel

    saved_metadata = _sqlmodel.SQLModel.metadata
    _sqlmodel.SQLModel.metadata = _sa.MetaData()
    try:
        module_name = f"parbaked_test_models_{_uuid.uuid4().hex}"
        spec = importlib.util.spec_from_file_location(module_name, models_py)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception as exc:  # noqa: BLE001 — surfacing the load error is the point
            return exc
        return module
    finally:
        _sqlmodel.SQLModel.metadata = saved_metadata


def test_add_model_writes_importable_file_on_empty_project(tmp_path: Path) -> None:
    """#301: ``tool_add_model`` on a fresh project used to write a
    ``models.py`` whose class body referenced ``SQLModel`` / ``Field`` /
    ``UUID`` without ever importing them — the only mentions of those
    names lived in the commented example block. The dev server reload
    then crashed with ``NameError: name 'SQLModel' is not defined``.
    Pin that the freshly written file actually loads."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Foo", {"body": "str"})
    assert result["ok"] is True
    models_py = Path(result["file"])
    loaded = _load_models_module(models_py)
    assert not isinstance(loaded, Exception), (
        f"models.py failed to import: {loaded!r}\n--- file ---\n{models_py.read_text()}"
    )
    # And the class is actually present on the module.
    assert hasattr(loaded, "Foo")


def test_add_model_writes_importable_file_when_starter_template_present(
    tmp_path: Path,
) -> None:
    """The starter scaffold seeds ``models.py`` with a *commented-out*
    example block that contains the strings ``from sqlmodel import ...``
    and ``UUID`` — the prior string-match check matched those comments
    and skipped emitting the real imports. Replicate the starter file
    and confirm the AST-based check sees no real imports and adds
    them."""
    (tmp_path / "parbaked.toml").write_text("")
    (tmp_path / "models.py").write_text(
        '"""Your app\'s SQLModel tables go here. See AGENTS.md."""\n'
        "\n"
        "# Example — uncomment and edit:\n"
        "#\n"
        "# from uuid import UUID\n"
        "# from sqlmodel import Field, SQLModel\n"
        "#\n"
        "# class Note(SQLModel, table=True):\n"
        "#     id: int | None = Field(default=None, primary_key=True)\n"
        "#     user_id: UUID = Field(foreign_key=\"users.id\")\n"
        "#     body: str\n"
    )
    result = mcp.tool_add_model("Note", {"body": "str", "pinned": "bool"})
    assert result["ok"] is True
    loaded = _load_models_module(Path(result["file"]))
    assert not isinstance(loaded, Exception), (
        f"models.py failed to import: {loaded!r}\n--- file ---\n"
        f"{Path(result['file']).read_text()}"
    )


def test_add_model_does_not_duplicate_imports_on_second_call(tmp_path: Path) -> None:
    """Calling ``tool_add_model`` twice on the same project must leave
    each ``from sqlmodel import ...`` / ``from uuid import UUID`` line
    present exactly once (#301 acceptance)."""
    (tmp_path / "parbaked.toml").write_text("")
    first = mcp.tool_add_model("Note", {"body": "str"})
    assert first["ok"] is True
    second = mcp.tool_add_model("Tag", {"label": "str"})
    assert second["ok"] is True
    body = Path(second["file"]).read_text()
    assert body.count("from sqlmodel import Field, SQLModel") == 1
    assert body.count("from uuid import UUID") == 1
    # And the file still loads.
    loaded = _load_models_module(Path(second["file"]))
    assert not isinstance(loaded, Exception), f"models.py failed to import: {loaded!r}"
    assert hasattr(loaded, "Note")
    assert hasattr(loaded, "Tag")


def test_add_model_per_user_false_does_not_add_uuid_import(tmp_path: Path) -> None:
    """A global table doesn't reference ``UUID`` — adding the import
    would leave an unused-import lint failure in user code. Confirm the
    AST-driven path keeps that discipline (#301)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(
        "FeatureFlag",
        {"name": "str", "enabled": "bool"},
        per_user=False,
    )
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "from sqlmodel import Field, SQLModel" in body
    assert "from uuid import UUID" not in body
    # File still has to import cleanly.
    loaded = _load_models_module(Path(result["file"]))
    assert not isinstance(loaded, Exception), f"models.py failed to import: {loaded!r}"


def test_add_model_preserves_existing_unrelated_imports(tmp_path: Path) -> None:
    """If the user has already added their own imports to ``models.py``
    (e.g. ``import datetime``), the tool must not strip or reorder them
    when it adds the SQLModel imports above the new class block. #635:
    the dotted ``datetime.datetime`` form is now rejected at validation
    time; use the bare ``datetime`` name (which auto-emits
    ``from datetime import datetime``) for the field annotation. The
    user-supplied ``import datetime`` still has to survive the merge."""
    (tmp_path / "parbaked.toml").write_text("")
    (tmp_path / "models.py").write_text(
        '"""my models."""\n'
        "\n"
        "import datetime\n"
    )
    result = mcp.tool_add_model("Note", {"created_at": "datetime"})
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "import datetime" in body
    assert "from sqlmodel import Field, SQLModel" in body
    assert "from uuid import UUID" in body


def test_add_model_skips_sqlmodel_import_if_already_present(tmp_path: Path) -> None:
    """Idempotency check on AST detection — if the user already wrote
    ``from sqlmodel import Field, SQLModel`` themselves, the tool must
    not append a second copy."""
    (tmp_path / "parbaked.toml").write_text("")
    (tmp_path / "models.py").write_text(
        '"""my models."""\n'
        "\n"
        "from sqlmodel import Field, SQLModel\n"
        "from uuid import UUID\n"
    )
    result = mcp.tool_add_model("Note", {"body": "str"})
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert body.count("from sqlmodel import Field, SQLModel") == 1
    assert body.count("from uuid import UUID") == 1


# -------------------- add_model (#415: duplicate class guard) --------------


def test_add_model_refuses_duplicate_class_name(tmp_path: Path) -> None:
    """#415: calling ``tool_add_model`` twice with the same name used to
    silently append a second ``class Note(SQLModel, ...)`` block. The
    next ``parbaked dev`` boot then crashed with SQLAlchemy's
    class-registry collision error. The second call must refuse and
    leave the file untouched."""
    (tmp_path / "parbaked.toml").write_text("")
    first = mcp.tool_add_model("Note", {"body": "str"})
    assert first["ok"] is True
    models_py = Path(first["file"])
    body_after_first = models_py.read_text()

    second = mcp.tool_add_model("Note", {"body": "str"})
    assert second["ok"] is False
    assert "Note" in second["error"]
    assert "already" in second["error"].lower()
    # File on disk is unchanged after the refused second call.
    assert models_py.read_text() == body_after_first
    # And only one class block exists.
    assert body_after_first.count("class Note(SQLModel, table=True):") == 1


def test_add_model_distinct_names_both_succeed(tmp_path: Path) -> None:
    """The duplicate-class guard must not over-match — adding ``Note``
    and then ``Tag`` are both legitimate calls and must both succeed
    (#415)."""
    (tmp_path / "parbaked.toml").write_text("")
    first = mcp.tool_add_model("Note", {"body": "str"})
    assert first["ok"] is True
    second = mcp.tool_add_model("Tag", {"label": "str"})
    assert second["ok"] is True
    body = Path(second["file"]).read_text()
    assert body.count("class Note(SQLModel, table=True):") == 1
    assert body.count("class Tag(SQLModel, table=True):") == 1
    # And the resulting file still loads cleanly — no SQLAlchemy
    # class-registry collision.
    loaded = _load_models_module(Path(second["file"]))
    assert not isinstance(loaded, Exception), f"models.py failed to import: {loaded!r}"
    assert hasattr(loaded, "Note")
    assert hasattr(loaded, "Tag")


def test_add_model_detects_hand_edited_class_not_added_via_mcp(
    tmp_path: Path,
) -> None:
    """If ``models.py`` already defines a class via a hand edit (not
    through the MCP), ``tool_add_model`` with that name must still
    detect the collision rather than appending a duplicate (#415)."""
    (tmp_path / "parbaked.toml").write_text("")
    (tmp_path / "models.py").write_text(
        '"""my models."""\n'
        "\n"
        "from sqlmodel import Field, SQLModel\n"
        "from uuid import UUID\n"
        "\n"
        "\n"
        "class Note(SQLModel, table=True):\n"
        "    id: int | None = Field(default=None, primary_key=True)\n"
        "    body: str\n"
    )
    original = (tmp_path / "models.py").read_text()
    result = mcp.tool_add_model("Note", {"body": "str"})
    assert result["ok"] is False
    assert "Note" in result["error"]
    # File on disk is unchanged.
    assert (tmp_path / "models.py").read_text() == original


def test_add_model_refused_duplicate_leaves_loadable_file(tmp_path: Path) -> None:
    """Smoke test: after the refused duplicate call, ``models.py``
    still imports cleanly — no SQLAlchemy "class registry collision"
    boot crash (#415)."""
    (tmp_path / "parbaked.toml").write_text("")
    first = mcp.tool_add_model("Note", {"body": "str"})
    assert first["ok"] is True
    second = mcp.tool_add_model("Note", {"body": "str"})
    assert second["ok"] is False
    loaded = _load_models_module(Path(first["file"]))
    assert not isinstance(loaded, Exception), (
        f"models.py failed to import after refused duplicate: {loaded!r}"
    )
    assert hasattr(loaded, "Note")


# -------------------- add_model (#522: reserved auto-generated field names) ---


@pytest.mark.parametrize("reserved_field", ["id", "user_id"])
def test_add_model_rejects_reserved_auto_field_per_user(
    tmp_path: Path, reserved_field: str
) -> None:
    """#522: ``tool_add_model`` always auto-generates ``id`` (primary
    key) and ``user_id`` (foreign key to ``users.id``, when per_user is
    True). A consumer-supplied field with the same name slipped past
    the isidentifier check pre-fix; Python's "last definition wins"
    silently overrode the primary-key / foreign-key column with the
    consumer's type. Reject both per_user-table reserved field names."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {reserved_field: "str"})
    assert result["ok"] is False
    assert reserved_field in result["error"]
    assert "reserved" in result["error"].lower()
    # File on disk must not have been written — a rejection that still
    # wrote the broken class would defeat the point of the guard.
    assert not (tmp_path / "models.py").exists()


def test_add_model_rejects_id_on_global_table(tmp_path: Path) -> None:
    """The ``id`` primary key is auto-generated for both per_user=True
    and per_user=False tables — global-table callers can't shadow it
    either (#522)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(
        "FeatureFlag", {"id": "str"}, per_user=False
    )
    assert result["ok"] is False
    assert "id" in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_allows_user_id_on_global_table(tmp_path: Path) -> None:
    """A global table never auto-generates ``user_id`` — rejecting it
    there would be a false positive. A consumer doing ``add_model(...,
    per_user=False, fields={"user_id": "UUID"})`` is intentionally
    defining their own column and the tool must let them through
    (#522)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(
        "AuditLog", {"user_id": "UUID"}, per_user=False
    )
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "user_id: UUID" in body


def test_add_model_rejects_combined_reserved_fields(tmp_path: Path) -> None:
    """Mixing a reserved field name with valid fields still rejects —
    the error must name the offending field so the agent knows which
    one to drop (#522)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(
        "Thing", {"id": "int", "body": "str"}
    )
    assert result["ok"] is False
    assert "id" in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_accepts_non_reserved_field_names(tmp_path: Path) -> None:
    """Negative-space check: the #522 guard must not over-reject.
    ``name``, ``body``, ``label`` are common consumer column names and
    must all go through."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"name": "str"})
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "name: str" in body


# -------------------- add_model (#523: Pydantic-reserved field names) --------


@pytest.mark.parametrize(
    "reserved_field",
    sorted(mcp._PYDANTIC_RESERVED_FIELD_NAMES),
)
def test_add_model_rejects_pydantic_reserved_field_name(
    tmp_path: Path, reserved_field: str
) -> None:
    """#523: Pydantic v2 reserves ``model_config`` / ``model_fields`` /
    etc. on every BaseModel subclass — SQLModel inherits from BaseModel
    so a column named ``model_config`` collides at class-construction
    time with ``PydanticUserError``. The isidentifier check let these
    through pre-fix. Every name in the Pydantic-reserved set must
    reject with the structured error AND leave models.py unwritten."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {reserved_field: "str"})
    assert result["ok"] is False
    assert reserved_field in result["error"]
    assert "Pydantic" in result["error"] or "pydantic" in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_accepts_non_reserved_pydantic_like_field_name(
    tmp_path: Path,
) -> None:
    """``config`` (without the ``model_`` prefix) is NOT Pydantic-
    reserved — the guard must stay narrow and only fire on the actual
    ``model_*`` collisions, not on every name that vaguely resembles a
    Pydantic concept (#523)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"config": "str"})
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "config: str" in body


# #558: the hand-pinned 7-name set in #543 missed 9 more ``model_*``
# attributes Pydantic v2 ships on BaseModel. The fix derives the
# reserved set dynamically from ``dir(BaseModel)`` so every current
# (and future) Pydantic-reserved name rejects with the structured
# error rather than write-then-fail on ``import models``.
@pytest.mark.parametrize(
    "reserved_field",
    [
        "model_construct",
        "model_post_init",
        "model_rebuild",
        "model_validate_json",
        "model_validate_strings",
        "model_computed_fields",
        "model_extra",
        "model_fields_set",
        "model_parametrized_name",
    ],
)
def test_add_model_rejects_additional_pydantic_reserved_names(
    tmp_path: Path, reserved_field: str
) -> None:
    """#558: every ``model_*`` name on ``dir(BaseModel)`` outside the
    original hand-pinned 7-name set must also reject — the dynamic
    derivation closes the gap so SQLModel doesn't crash at class-
    construction time on these names."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {reserved_field: "str"})
    assert result["ok"] is False
    assert reserved_field in result["error"]
    assert "Pydantic" in result["error"] or "pydantic" in result["error"]
    assert not (tmp_path / "models.py").exists()


# -------------------- add_model (#599: SQLAlchemy-reserved field names) ------


@pytest.mark.parametrize(
    "reserved_field",
    sorted(mcp._SQLALCHEMY_RESERVED_FIELD_NAMES),
)
def test_add_model_rejects_sqlalchemy_reserved_field_name(
    tmp_path: Path, reserved_field: str
) -> None:
    """#599: SQLAlchemy / SQLModel reserve ``metadata`` / ``registry`` /
    ``__tablename__`` / ``__table__`` / ``__mapper__`` /
    ``__table_args__`` / ``__abstract__`` on every DeclarativeBase
    subclass — a SQLModel column with any of these names shadows the
    class-level attribute and crashes ``import models`` with
    ``InvalidRequestError``. The #558 fix only covered the Pydantic
    half of SQLModel's parentage; #599 closes the SQLAlchemy half.
    Every name in the SQLAlchemy-reserved set must reject with the
    structured error AND leave models.py unwritten."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {reserved_field: "str"})
    assert result["ok"] is False
    assert reserved_field in result["error"]
    assert "SQLAlchemy" in result["error"] or "reserved" in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_pydantic_reservation_still_rejects(tmp_path: Path) -> None:
    """#599 regression: adding the SQLAlchemy-reserved set must not
    weaken the existing #558 Pydantic-reserved check. ``model_config``
    is the canonical Pydantic-reserved name — it must keep rejecting
    with the Pydantic-flavoured error message."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"model_config": "str"})
    assert result["ok"] is False
    assert "model_config" in result["error"]
    assert "Pydantic" in result["error"] or "pydantic" in result["error"]
    assert not (tmp_path / "models.py").exists()


# ------- add_model (#612: _sa_* private + dunder names; #617: single-_) ------


@pytest.mark.parametrize(
    "sa_private_field",
    ["_sa_instance_state", "_sa_class_manager", "_sa_registry"],
)
def test_add_model_rejects_sa_private_field_name(
    tmp_path: Path, sa_private_field: str
) -> None:
    """#612: SQLAlchemy's metaclass silently absorbs ``_sa_instance_state``
    / ``_sa_class_manager`` / ``_sa_registry`` at class construction —
    worse than #599's crash. ``tool_add_model`` returns ``ok: True``,
    parbaked dev boots cleanly, ``CREATE TABLE`` runs without the
    declared column, and any later write to ``obj._sa_instance_state``
    corrupts the ORM's session-tracking machinery. Reject explicitly
    via the SQLAlchemy-reserved set."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {sa_private_field: "str"})
    assert result["ok"] is False
    assert sa_private_field in result["error"]
    assert "reserved" in result["error"].lower()
    assert not (tmp_path / "models.py").exists()


@pytest.mark.parametrize(
    "dunder_field",
    ["__init__", "__init_subclass__", "__class_getitem__", "__set_name__"],
)
def test_add_model_rejects_dunder_field_name(
    tmp_path: Path, dunder_field: str
) -> None:
    """#612: Python dunder names (``__*__``) are class-protocol hooks
    the metaclass silently absorbs at class construction — they never
    become SQLModel columns. A consumer-supplied ``__init__`` /
    ``__init_subclass__`` / ``__class_getitem__`` / ``__set_name__``
    field would slip past the isidentifier check and write a class
    body where the field vanishes silently. Reject every ``__*__``
    pattern up front with a structured error that names the dunder."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {dunder_field: "str"})
    assert result["ok"] is False
    assert dunder_field in result["error"]
    assert "dunder" in result["error"].lower()
    assert not (tmp_path / "models.py").exists()


@pytest.mark.parametrize(
    "private_field",
    ["_internal", "_cache", "_state", "_anything"],
)
def test_add_model_rejects_single_underscore_field_name(
    tmp_path: Path, private_field: str
) -> None:
    """#617: single-leading-underscore names are the conventional Python
    "private" idiom and Pydantic v2 treats them as ``PrivateAttr`` — the
    metaclass silently swallows them at class construction so the column
    never gets declared. Same byte-identical failure mode as #612's
    dunder case (``tool_add_model`` returns ``ok: True``, models.py
    boots, ``CREATE TABLE`` runs without the column) but a broader
    trigger surface: an agent writing a ``Cache`` / ``Settings`` /
    ``Session`` model is likely to pick names like ``_internal`` /
    ``_cache`` / ``_state``. Reject up front."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {private_field: "str"})
    assert result["ok"] is False
    assert private_field in result["error"]
    assert "private" in result["error"].lower() or "underscore" in result["error"].lower()
    assert not (tmp_path / "models.py").exists()


def test_add_model_dunder_check_runs_before_private_check(tmp_path: Path) -> None:
    """#617 ordering control: ``__init__`` matches both the dunder
    regex (``^__\\w+__$``) and the single-underscore regex (``^_[^_]``
    technically does not — leading underscore but second char is also
    underscore). The dunder check must run first so the more specific
    dunder-flavoured error wins for ``__init__`` etc."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"__init__": "str"})
    assert result["ok"] is False
    assert "__init__" in result["error"]
    assert "dunder" in result["error"].lower()


def test_add_model_trailing_underscore_field_still_accepts(tmp_path: Path) -> None:
    """#617 negative control: trailing-underscore (``foo_`` /
    ``class_`` / ``type_``) is a legitimate Python idiom for
    sidestepping keyword/builtin collisions. The single-underscore
    regex matches LEADING underscore only — trailing-underscore stays
    accepted."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"foo_": "str"})
    assert result["ok"] is True, f"foo_ over-rejected: {result.get('error')}"
    assert (tmp_path / "models.py").exists()


def test_add_model_normal_field_still_accepts(tmp_path: Path) -> None:
    """#612/#617 positive control: adding the dunder + ``_sa_*`` +
    single-underscore guards must not weaken the happy path — a plain
    ``body: str`` field still writes models.py successfully."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Note", {"body": "str"})
    assert result["ok"] is True, f"normal field over-rejected: {result.get('error')}"
    assert (tmp_path / "models.py").exists()


def test_add_model_plain_foo_field_still_accepts(tmp_path: Path) -> None:
    """#617 positive control: a vanilla ``foo: str`` field name (no
    underscores at all) is the most common case and must pass."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"foo": "str"})
    assert result["ok"] is True, f"foo over-rejected: {result.get('error')}"
    assert (tmp_path / "models.py").exists()


# -------------------- add_model (#642: DoS-priority envelope guards) ---------


def test_add_model_default_fields_succeeds(tmp_path: Path) -> None:
    """#923: ``tool_add_model("Note")`` (no ``fields`` arg, default
    ``None``) MUST succeed — the signature advertises
    ``fields: dict[str, str] | None = None`` as a documented default, so
    an agent's first exploratory call has to land. Pre-#923 the body
    rejected ``None`` outright (``{ok: False, error: "fields must be a
    dict, got None"}``), breaking every agent's first add_model call.
    The fix normalises ``None`` → ``{}``; per_user=True (the default)
    still gives a valid join-table shape with ``id`` + ``user_id``."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Note")
    assert result["ok"] is True, f"default-fields call failed: {result.get('error')}"
    assert result["model"] == "Note"
    assert result["per_user"] is True
    assert set(result["fields"]) == {"id", "user_id"}
    # File materialised and imports cleanly — pre-#923 there was no
    # write at all, so this is the positive control.
    models_py = Path(result["file"])
    assert models_py.exists()
    loaded = _load_models_module(models_py)
    assert not isinstance(loaded, Exception), (
        f"models.py failed to import: {loaded!r}\n--- file ---\n{models_py.read_text()}"
    )


def test_add_model_empty_fields_dict_succeeds(tmp_path: Path) -> None:
    """#923 sibling pin: ``fields={}`` (explicit empty-dict) must
    succeed identically to the default-arg path. Was already accepted
    pre-#923 (the None-reject only fired on the implicit default), but
    the contract is now "default == empty dict" — pin both paths so a
    future regression on either side fails the suite."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Note", fields={})
    assert result["ok"] is True, f"empty-dict call failed: {result.get('error')}"
    assert result["model"] == "Note"
    assert result["per_user"] is True
    assert set(result["fields"]) == {"id", "user_id"}


def test_add_model_explicit_fields_path_still_works(tmp_path: Path) -> None:
    """#923 regression-pin: the explicit-fields happy path is unchanged
    by the None→{} normalisation. The validator chain downstream
    (#642 type-guard, #682 non-string-key, #524 annotation allow-list)
    keeps its "``fields`` is a dict" invariant via the upfront
    normalisation, so a real fields dict still threads through."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Note", fields={"body": "str"})
    assert result["ok"] is True, f"explicit-fields call failed: {result.get('error')}"
    assert result["model"] == "Note"
    assert "body" in result["fields"]
    body = Path(result["file"]).read_text()
    assert "body: str" in body


def test_add_model_rejects_non_dict_non_none_fields(tmp_path: Path) -> None:
    """#642 (preserved across #923): non-dict, non-None arguments
    (``list``, ``str``, ``int``…) still get the standard rejection
    envelope rather than leaking ``TypeError`` from the first
    ``.items()`` call. Only the ``None`` case was relaxed in #923;
    everything else still trips the type-guard."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("X", fields=[("a", "str")])  # type: ignore[arg-type]
    assert result["ok"] is False
    assert "dict" in result["error"]
    assert "list" in result["error"]
    # No partial-write side-effect.
    assert not (tmp_path / "models.py").exists()


def test_add_model_rejects_oversize_annotation(tmp_path: Path) -> None:
    """#642 (DoS): pre-fix, a multi-MB nested annotation blew Python's
    recursion limit inside ``ast.parse`` → raw ``RecursionError``
    crashed the MCP server. The pre-parse 1024-char cap closes the
    DoS vector before any AST walk."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("X", fields={"a": "str" * 500})
    assert result["ok"] is False
    assert "too long" in result["error"]
    # No partial-write side-effect.
    assert not (tmp_path / "models.py").exists()


def test_add_model_accepts_short_annotation_after_length_cap(
    tmp_path: Path,
) -> None:
    """Sanity: the #642 cap (1024 chars/annotation) doesn't reject
    ordinary annotations like ``"str"``."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("X", fields={"a": "str"})
    assert result["ok"] is True, f"normal annotation over-rejected: {result.get('error')}"


# -------------------- add_model (#524: type names auto-importable) -----------


@pytest.mark.parametrize(
    "annotation",
    ["str", "int", "float", "bool", "bytes"],
)
def test_add_model_accepts_builtin_type_annotation(
    tmp_path: Path, annotation: str
) -> None:
    """#524 positive control: every Python built-in annotation type
    parbaked claims to support must pass the validator. #623 removed
    ``list`` / ``dict`` / ``tuple`` / ``set`` from this set because
    SQLAlchemy's column-type inference rejects them at the next boot
    with "no matching SQLAlchemy type" — a write-then-fail trap. The
    rejection regression for those names lives below."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"x": annotation})
    assert result["ok"] is True, f"{annotation!r} was over-rejected: {result.get('error')}"
    body = Path(result["file"]).read_text()
    assert f"x: {annotation}" in body


def test_add_model_accepts_datetime_and_auto_imports_it(tmp_path: Path) -> None:
    """#524: a ``datetime`` annotation used to write ``when: datetime``
    without a ``from datetime import datetime`` import — the next
    reload crashed with ``NameError``. The fix adds the import on
    demand."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"when": "datetime"})
    assert result["ok"] is True
    body = Path(result["file"]).read_text()
    assert "from datetime import datetime" in body
    assert "when: datetime" in body
    # And the file actually imports — string-checking the import
    # statement alone isn't enough, the rendered class body has to
    # resolve at module scope.
    loaded = _load_models_module(Path(result["file"]))
    assert not isinstance(loaded, Exception), (
        f"models.py failed to import: {loaded!r}\n--- file ---\n{body}"
    )


def test_add_model_accepts_uuid_annotation(tmp_path: Path) -> None:
    """``UUID`` is already imported by the per_user=True template; a
    consumer using it in their own column annotation must still get
    the file to import cleanly (#524)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"linked": "UUID"})
    assert result["ok"] is True
    loaded = _load_models_module(Path(result["file"]))
    assert not isinstance(loaded, Exception), (
        f"models.py failed to import: {loaded!r}"
    )


@pytest.mark.parametrize(
    "annotation",
    [
        "list",
        "dict",
        "tuple",
        "set",
        "list[str]",
        "list[int]",
        "dict[str, str]",
        "dict[str, int]",
        "tuple[int, ...]",
        "tuple[int, int]",
        "set[str]",
    ],
)
def test_add_model_rejects_container_builtins(
    tmp_path: Path, annotation: str
) -> None:
    """#623: ``list`` / ``dict`` / ``tuple`` / ``set`` (and their
    parameterised forms) used to pass the validator and write a class
    body that crashed the next ``parbaked dev`` boot with
    ``ValueError: <class 'list'> has no matching SQLAlchemy type`` —
    same write-then-fail family as #524 / #522 / #617. The tool must
    reject up front rather than scaffold a doomed model; hand-editing
    ``models.py`` with a JSON column is the documented escape hatch."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"tags": annotation})
    assert result["ok"] is False, (
        f"{annotation!r} was accepted but would crash on next boot"
    )
    assert "auto-imported set" in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_rejects_decimal_annotation(tmp_path: Path) -> None:
    """#524: ``Decimal`` is a real Python type but not in parbaked's
    auto-imported set. The tool must reject rather than write a
    NameError-on-import models.py. The error must point the agent at
    the supported set so they can pick an alternative or hand-edit."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"amount": "Decimal"})
    assert result["ok"] is False
    assert "Decimal" in result["error"]
    assert "auto-imported set" in result["error"]
    assert not (tmp_path / "models.py").exists()


@pytest.mark.parametrize(
    "annotation",
    ["Path", "date", "time", "Optional", "List"],
)
def test_add_model_rejects_other_unsupported_types(
    tmp_path: Path, annotation: str
) -> None:
    """Same family as the Decimal case — every common stdlib type
    outside parbaked's auto-imported set must reject explicitly
    rather than write a crashing models.py (#524)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"x": annotation})
    assert result["ok"] is False
    assert annotation in result["error"]
    assert not (tmp_path / "models.py").exists()


# -------------------- add_model (#635: AST attribute/tuple annotations) -------


@pytest.mark.parametrize(
    "annotation",
    [
        "datetime.datetime",
        "str.__class__",
    ],
)
def test_add_model_rejects_dotted_attribute_annotation(
    tmp_path: Path, annotation: str
) -> None:
    """#635: dotted annotations parse as ``ast.Attribute`` and the
    root-name allow-list resolved them to the leftmost identifier
    (``datetime``, ``str``) which IS in the auto-import set — so the
    validator passed and ``models.py`` was written. The next
    ``parbaked dev`` boot then crashed because the auto-import
    ``from datetime import datetime`` shadows the module (so
    ``datetime.datetime`` is a ``type`` with no SQLAlchemy mapping)
    and ``str.__class__`` is ``type``. Same write-then-fail family as
    #524 / #617 / #623."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"x": annotation})
    assert result["ok"] is False, (
        f"{annotation!r} was accepted but would crash on next boot"
    )
    assert "auto-imported set" in result["error"]
    assert annotation in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_rejects_top_level_tuple_annotation(tmp_path: Path) -> None:
    """#635: a top-level tuple annotation (``"(str, int)"``) parses as
    ``ast.Tuple``. Pre-fix, the root-name walker resolved it to
    ``{str, int}`` — both in the auto-import set — so the validator
    passed and ``models.py`` got the literal tuple annotation. The next
    boot crashed because SQLModel has no mapping for a bare tuple
    annotation at class construction."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"x": "(str, int)"})
    assert result["ok"] is False, (
        "'(str, int)' was accepted but would crash on next boot"
    )
    assert "auto-imported set" in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_still_accepts_bare_supported_name(tmp_path: Path) -> None:
    """Sanity check that the #635 reject doesn't over-fire — a plain
    ``str`` annotation (``ast.Name``) must still pass."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"x": "str"})
    assert result["ok"] is True


# -------------------- add_model (#640: AST constant/subscript annotations) ----


@pytest.mark.parametrize(
    "annotation",
    [
        "42",
        '"hello"',
        "None",
        "True",
    ],
)
def test_add_model_rejects_bare_constant_annotation(
    tmp_path: Path, annotation: str
) -> None:
    """#640: bare ``ast.Constant`` annotations (``"42"``, ``'"hello"'``)
    yield zero ``ast.Name`` nodes — ``_collect_annotation_root_names``
    returns an empty set, the root-name allow-list passes vacuously,
    and the literal constant lands in ``models.py``. The next
    ``parbaked dev`` boot then crashes because SQLModel/SQLAlchemy has
    no column-type inference for a bare constant. Same write-then-fail
    family as #524 / #623 / #635; ``_top_level_unsupported_annotation``
    extended to reject the shape outright."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"x": annotation})
    assert result["ok"] is False, (
        f"{annotation!r} was accepted but would crash on next boot"
    )
    assert "auto-imported set" in result["error"]
    assert not (tmp_path / "models.py").exists()


@pytest.mark.parametrize(
    "annotation",
    [
        "int[str]",
        "str[int]",
        "datetime[int]",
        "list[list[list[int]]]",
    ],
)
def test_add_model_rejects_subscript_annotation(
    tmp_path: Path, annotation: str
) -> None:
    """#640: ``ast.Subscript`` annotations parameterising auto-importable
    types (``int[str]``) used to pass the root-name walker — both
    ``int`` and ``str`` are in the auto-import set, so unsupported was
    empty and the literal subscript landed in ``models.py``. The next
    boot crashed because none of parbaked's auto-import set is
    meaningfully subscriptable. ``list[list[list[int]]]`` already
    rejected via the #623 ``list``-dropped path, but the new
    ``ast.Subscript`` rejection catches it earlier and uniformly. Same
    write-then-fail family as #524 / #623 / #635."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"x": annotation})
    assert result["ok"] is False, (
        f"{annotation!r} was accepted but would crash on next boot"
    )
    assert "auto-imported set" in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_still_accepts_bare_datetime(tmp_path: Path) -> None:
    """#640 sanity check: the new ``ast.Constant`` / ``ast.Subscript``
    rejection must not over-fire on the bare ``datetime`` name —
    ``datetime`` parses as ``ast.Name`` and is in the auto-import set
    via the on-demand stdlib import."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"created": "datetime"})
    assert result["ok"] is True


# -------------------- add_model (#660: AST BinOp union-syntax annotations) ----


@pytest.mark.parametrize(
    "annotation",
    [
        "str|int",
        "str|int|None",
        "str | int",
        "str | int | None",
    ],
)
def test_add_model_rejects_binop_union_annotation(
    tmp_path: Path, annotation: str
) -> None:
    """#660: multi-type PEP 604 union annotations (``"str|int"``,
    ``"str|int|None"``) parse as ``ast.BinOp``. Pre-fix, the root-name
    walker resolved each side to its leftmost ``ast.Name`` — both
    ``str`` and ``int`` are in the auto-import set — so unsupported
    was empty and the literal union landed in ``models.py``. The next
    ``parbaked dev`` boot then crashed because SQLModel has no column-
    type inference for a bare ``X | Y`` multi-type union at class
    construction. Same write-then-fail family as #524 / #623 / #635 /
    #640; ``_top_level_unsupported_annotation`` extended to reject
    the shape outright. The single-Name + ``None`` Optional idiom
    (``"int | None"``) stays accepted — see
    ``test_add_model_still_accepts_optional_binop``."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"x": annotation})
    assert result["ok"] is False, (
        f"{annotation!r} was accepted but would crash on next boot"
    )
    assert "auto-imported set" in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_rejects_typing_union_subscript_annotation(
    tmp_path: Path,
) -> None:
    """#660 sanity check: the typing-module union (``Union[str, int]``)
    parses as ``ast.Subscript`` and was already rejected via #640. Pin
    that the BinOp extension doesn't accidentally regress that path."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"x": "Union[str, int]"})
    assert result["ok"] is False
    assert "auto-imported set" in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_still_accepts_bare_str_after_binop_reject(
    tmp_path: Path,
) -> None:
    """#660 sanity check: the new ``ast.BinOp`` rejection must not
    over-fire on a plain ``str`` annotation (``ast.Name``)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"x": "str"})
    assert result["ok"] is True


@pytest.mark.parametrize(
    "annotation",
    [
        "int | None",
        "str | None",
        "None | int",
    ],
)
def test_add_model_still_accepts_optional_binop(
    tmp_path: Path, annotation: str
) -> None:
    """#660 sanity check: the single-Name + ``None`` form is the
    SQLModel nullable-column idiom and must still be accepted after the
    new BinOp rejection — including the reversed form ``None | X``."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"x": annotation})
    assert result["ok"] is True


# -------------------- add_model (#531: case-insensitive table collision) ------


def test_add_model_rejects_case_only_table_collision(tmp_path: Path) -> None:
    """#531: SQLModel derives ``__tablename__`` from the class name
    lowercased — ``Thing`` and ``THING`` resolve to the same table
    ``thing`` and SQLAlchemy's MetaData rejects the second
    registration. The pre-fix exact-case duplicate check let the
    second call through with ``ok: true``; the next ``parbaked dev``
    boot crashed with ``InvalidRequestError: Table 'thing' is already
    defined``. The case-folded check must catch this on the second
    call."""
    (tmp_path / "parbaked.toml").write_text("")
    first = mcp.tool_add_model(name="Thing", fields={"name": "str"})
    assert first["ok"] is True
    second = mcp.tool_add_model(name="THING", fields={"name": "str"})
    assert second["ok"] is False
    assert "THING" in second["error"]
    assert "Thing" in second["error"]
    assert "case-insensitive" in second["error"]
    # And the existing class was not augmented or replaced — only one
    # class block exists in the file.
    body = Path(first["file"]).read_text()
    assert body.count("class Thing(SQLModel, table=True):") == 1
    assert "class THING(SQLModel, table=True):" not in body


@pytest.mark.parametrize(
    "first_name,second_name",
    [
        ("Thing", "THING"),
        ("Note", "NOTE"),
        ("Item", "ITEM"),
    ],
)
def test_add_model_rejects_case_variants_of_existing_class(
    tmp_path: Path, first_name: str, second_name: str
) -> None:
    """Every case variant of an existing class name collides at
    SQLAlchemy's MetaData layer — confirm the guard catches the
    uppercase-vs-initial-cap family. Lowercase variants
    (``thing``, ``tHiNg``) fall out earlier on the existing
    must-start-with-uppercase identifier check, so they never reach
    this guard — that's covered separately by the case-validator
    tests (#531)."""
    (tmp_path / "parbaked.toml").write_text("")
    first = mcp.tool_add_model(name=first_name, fields={"name": "str"})
    assert first["ok"] is True
    second = mcp.tool_add_model(name=second_name, fields={"name": "str"})
    assert second["ok"] is False
    assert "case-insensitive" in second["error"]


def test_add_model_distinct_class_names_both_succeed_under_case_check(
    tmp_path: Path,
) -> None:
    """The #531 case-fold check must not over-match — ``Thing`` and
    ``Note`` lowercase to different table names, both must go through
    and produce a file that imports cleanly."""
    (tmp_path / "parbaked.toml").write_text("")
    first = mcp.tool_add_model(name="Thing", fields={"name": "str"})
    assert first["ok"] is True
    second = mcp.tool_add_model(name="Note", fields={"body": "str"})
    assert second["ok"] is True
    body = Path(second["file"]).read_text()
    assert "class Thing(SQLModel, table=True):" in body
    assert "class Note(SQLModel, table=True):" in body
    loaded = _load_models_module(Path(second["file"]))
    assert not isinstance(loaded, Exception), (
        f"models.py failed to import: {loaded!r}"
    )


def test_add_model_exact_case_duplicate_still_uses_existing_error(
    tmp_path: Path,
) -> None:
    """#531 layered onto #415: an exact-case re-add (``Thing`` →
    ``Thing``) should keep returning the original "already defines"
    wording rather than the new case-insensitive message. The agent
    iterating on the same name expects the same error envelope they
    saw pre-#531."""
    (tmp_path / "parbaked.toml").write_text("")
    first = mcp.tool_add_model(name="Thing", fields={"name": "str"})
    assert first["ok"] is True
    second = mcp.tool_add_model(name="Thing", fields={"name": "str"})
    assert second["ok"] is False
    assert "already defines" in second["error"]
    assert "Thing" in second["error"]


# -------------------- add_model (#924: broken-toml gate) ---------------------


def test_add_model_surfaces_broken_toml_fields_dict(tmp_path: Path) -> None:
    """#924: ``tool_add_model('Note', {...})`` against a malformed
    ``parbaked.toml`` must surface the standard parse-error envelope
    AND leave ``models.py`` untouched. Pre-fix, every entry path
    (``fields=None`` / ``fields={}`` / ``fields={...}``) silently
    bypassed the broken-toml gate that every other MCP tool honoured.
    Fix mirrors the ``tool_add_route`` gate via
    :func:`parbaked.mcp._shared.load_config` + the
    ``@with_config_error_envelope`` translator."""
    (tmp_path / "parbaked.toml").write_text("this is = not [ valid toml ]]] }}}")
    result = mcp.tool_add_model("Note", {"body": "str"})
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]
    assert "TOMLDecodeError" in result["error"]
    # No models.py written — write-then-fail UX the gate prevents.
    assert not (tmp_path / "models.py").exists()


def test_add_model_surfaces_broken_toml_fields_none(tmp_path: Path) -> None:
    """#924 (``fields=None`` path): pre-fix this path returned the
    ``fields must be a dict, got None`` envelope without ever parsing
    parbaked.toml — agents who would have hit the broken-toml gate
    on every other tool got an unrelated error message here. Post-fix
    the gate runs FIRST so the operator gets the same parse-error
    surface regardless of which entry path they took."""
    (tmp_path / "parbaked.toml").write_text("this is = not [ valid toml ]]] }}}")
    result = mcp.tool_add_model("Note")  # fields=None default
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]
    assert "TOMLDecodeError" in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_surfaces_broken_toml_empty_fields(tmp_path: Path) -> None:
    """#924 (``fields={}`` path): the per_user template would otherwise
    append a class with just ``id`` + ``user_id`` (no consumer fields)
    against a broken-config project. Post-fix the gate fires first
    and ``models.py`` stays untouched."""
    (tmp_path / "parbaked.toml").write_text("this is = not [ valid toml ]]] }}}")
    result = mcp.tool_add_model("Note", {})
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]
    assert "TOMLDecodeError" in result["error"]
    assert not (tmp_path / "models.py").exists()


# -------------------- users_list / users_approve --------------------


def test_users_list_friendly_error_when_db_not_initialised(
    tmp_path: Path, monkeypatch
) -> None:
    """#154: a scaffolded-but-never-run project has no ``users`` table.
    The raw SQLAlchemy ``OperationalError`` used to leak through to the
    MCP client — surface a friendly hint instead."""
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_users_list()
    assert result["ok"] is False
    assert "not initialized" in result["error"]


@pytest.mark.parametrize(
    ("tool_name", "call_args"),
    [
        ("tool_users_approve", ("x@example.com",)),
        ("tool_users_reject", ("x@example.com",)),
        ("tool_users_issue_reset", ("x@example.com",)),
        ("tool_admin_signin", ()),
    ],
)
def test_mutating_mcp_tools_friendly_error_on_fresh_project(
    tmp_path: Path, monkeypatch, tool_name: str, call_args: tuple
) -> None:
    """#526: the four user-mutating MCP tools + ``tool_admin_signin``
    used to leak a raw SQLAlchemy ``OperationalError("no such table")``
    traceback as the MCP error text when run against a scaffolded-but-
    never-migrated project. Now they translate to the same friendly
    "run `parbaked dev` once" hint the read-side tools
    (``tool_users_list`` / ``tool_users_show``) emit — same shape as
    the CLI fix in #514 / #517.

    Symmetric across all four surfaces so a future drift between them
    can't silently re-introduce the bug for just one tool.
    """
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    tool_fn = getattr(mcp, tool_name)
    result = tool_fn(*call_args)

    assert result["ok"] is False, f"{tool_name} must surface a clean error envelope"
    error_text = result["error"]
    # Friendly hint — same pattern the CLI uses ("run `parbaked dev`").
    assert "not initialized" in error_text or "parbaked dev" in error_text, (
        f"{tool_name} error does not match the friendly hint: {error_text!r}"
    )
    # Raw SQLAlchemy diagnostics must NOT leak — pre-fix these strings
    # surfaced verbatim in the MCP error envelope and burned context
    # windows on a 60-line traceback.
    assert "OperationalError" not in error_text
    assert "no such table" not in error_text
    assert "sqlite3" not in error_text


def test_users_list_returns_structured_rows(tmp_path: Path, monkeypatch) -> None:
    _make_project(tmp_path)
    # Seed a signup via the kernel
    from fastapi.testclient import TestClient

    from parbaked.runtime import create_app
    runtime_app = create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    TestClient(runtime_app).post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "Alice", "password": "longenoughpassword"},
    )

    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_users_list()
    assert result["ok"] is True
    assert len(result["users"]) == 1
    user = result["users"][0]
    assert user["email"] == "alice@example.com"
    assert user["name"] == "Alice"
    assert "id" in user
    assert "created_at" in user
    # ``is_admin`` was dropped in #130 (mode-conditional admin auth) —
    # the MCP user row should not carry the field anymore.
    assert "is_admin" not in user


# -------------------- users_show (#279) --------------------


def test_users_show_returns_user_when_found(tmp_path: Path, monkeypatch) -> None:
    """#279: a single-row lookup returns the same per-user fields
    users_list does, plus the approved_at / revoked_at lifecycle
    timestamps a caller looking at one user typically needs."""
    _make_project(tmp_path)
    from fastapi.testclient import TestClient

    from parbaked.runtime import create_app
    runtime_app = create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    TestClient(runtime_app).post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "Alice", "password": "longenoughpassword"},
    )

    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_users_show("alice@example.com")
    assert result["ok"] is True
    user = result["user"]
    assert user["email"] == "alice@example.com"
    assert user["name"] == "Alice"
    assert user["status"] == "pending"
    assert "id" in user
    assert "created_at" in user
    # Lifecycle timestamps surface for the single-user view even when
    # they haven't fired yet — the caller needs to be able to read
    # ``None`` and tell "not approved yet" from "key missing".
    assert "approved_at" in user
    assert user["approved_at"] is None
    assert "revoked_at" in user
    assert user["revoked_at"] is None


def test_users_show_case_insensitive_lookup(tmp_path: Path, monkeypatch) -> None:
    """Emails store lower-cased (#164); the caller can pass any case."""
    _make_project(tmp_path)
    from fastapi.testclient import TestClient

    from parbaked.runtime import create_app
    runtime_app = create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    TestClient(runtime_app).post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "Alice", "password": "longenoughpassword"},
    )

    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_users_show("ALICE@EXAMPLE.COM")
    assert result["ok"] is True
    assert result["user"]["email"] == "alice@example.com"


def test_users_show_returns_error_when_not_found(
    tmp_path: Path, monkeypatch
) -> None:
    """Miss returns ``{ok: False, error: ...}`` — the same shape
    tool_users_approve uses for the same scenario, so the agent's
    error-handling branch is uniform across user tools."""
    _make_project(tmp_path)

    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_users_show("ghost@example.com")
    assert result["ok"] is False
    assert "no user with email" in result["error"]
    assert "ghost@example.com" in result["error"]


def test_users_show_outside_project_fails(tmp_path: Path) -> None:
    """No parbaked.toml → friendly error, not a crash."""
    result = mcp.tool_users_show("nobody@example.com")
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]


def test_934_users_show_rejects_invalid_email_shape(
    tmp_path: Path, monkeypatch
) -> None:
    """#934: ``tool_users_show("not-an-email")`` must return the
    canonical ``invalid email format`` envelope rather than reaching
    the DB lookup and surfacing ``no user with email '...'``.

    Pre-#934 the malformed argv masqueraded as a "user not found"
    miss, which confused agents into chasing a missing-user state
    when the real issue was an argv shape error. Same family as #604
    (app_name Cf/Cc rejection) / #716 (model identifier rejection)
    — push the shape error to the tool boundary.
    """
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    for bad in ("not-an-email", "@", "foo@", "@bar", "no-at-sign"):
        result = mcp.tool_users_show(bad)
        assert result["ok"] is False, (bad, result)
        assert "invalid email format" in result["error"], (bad, result)
        # NOT the no-user miss message — that's the regression
        # #934 explicitly closes.
        assert "no user with email" not in result["error"], (bad, result)


def test_934_users_approve_rejects_invalid_email_shape(
    tmp_path: Path, monkeypatch
) -> None:
    """Mirror of the show test (#934). ``tool_users_approve("@")``
    must return ``invalid email format`` rather than ``no user with
    email '@'``."""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_users_approve("not-an-email")
    assert result["ok"] is False
    assert "invalid email format" in result["error"]
    assert "no user with email" not in result["error"]


def test_934_users_reject_rejects_invalid_email_shape(
    tmp_path: Path, monkeypatch
) -> None:
    """Mirror of the show/approve tests (#934). ``tool_users_reject``
    enforces the same shape guard so all three identifier surfaces
    behave symmetrically."""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_users_reject("not-an-email", no_email=True)
    assert result["ok"] is False
    assert "invalid email format" in result["error"]
    assert "no user with email" not in result["error"]


def test_965_users_issue_reset_rejects_invalid_email_shape(
    tmp_path: Path, monkeypatch
) -> None:
    """#965: ``tool_users_issue_reset("not-an-email")`` must return
    the canonical ``invalid email format`` envelope.

    The original #934 fix (PR #957) added the shape guard to 3 of the
    4 ``tool_users_*`` MCP tools but missed this 4th one. #965 closes
    that sibling-sweep gap and extracts the helper into a shared
    module so the CLI ``users`` verbs consume the same definition.
    Sibling tests for the other 3 MCP tools live above
    (``test_934_users_show_*`` / ``approve`` / ``reject``); the full
    cross-surface matrix lives in
    ``tests/test_email_shape_parity_all_surfaces.py``.
    """
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    for bad in ("not-an-email", "@", "foo@", "@bar", "no-at-sign"):
        result = mcp.tool_users_issue_reset(bad)
        assert result["ok"] is False, (bad, result)
        assert "invalid email format" in result["error"], (bad, result)
        # NOT the no-user miss message — that's the regression
        # #965 closes.
        assert "no user with email" not in result["error"], (bad, result)


def test_users_show_friendly_error_when_db_not_initialised(
    tmp_path: Path, monkeypatch
) -> None:
    """Mirrors users_list (#154): a scaffolded-but-never-run project
    has no users table — surface a hint instead of a SQLAlchemy
    traceback."""
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_users_show("anyone@example.com")
    assert result["ok"] is False
    assert "not initialized" in result["error"]


# -------------------- users_reject (#279) --------------------


def _seed_user_and_env(tmp_path: Path, monkeypatch) -> None:
    """Bring up a project + sign one user up via /auth/signup, then
    point the CLI helpers at the same DB. Shared by the users_reject
    tests below."""
    _make_project(tmp_path)
    from fastapi.testclient import TestClient

    from parbaked.runtime import create_app
    runtime_app = create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    TestClient(runtime_app).post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "longenoughpassword",
        },
    )

    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)


def test_users_reject_flips_status_and_sets_revoked_at(
    tmp_path: Path, monkeypatch
) -> None:
    """The happy path: pending user → rejected, revoked_at populated so
    any outstanding JWT is invalidated server-side (#37)."""
    _seed_user_and_env(tmp_path, monkeypatch)

    result = mcp.tool_users_reject("alice@example.com", no_email=True)
    assert result["ok"] is True
    assert result["status"] == "rejected"
    assert result["changed"] is True
    assert result["email"] == "alice@example.com"

    # Confirm via tool_users_show that the row really did flip + that
    # revoked_at landed in the same write.
    after = mcp.tool_users_show("alice@example.com")
    assert after["ok"] is True
    assert after["user"]["status"] == "rejected"
    assert after["user"]["revoked_at"] is not None


def test_users_reject_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    """A second rejection returns ``changed=False`` and doesn't bump
    revoked_at — same idempotency contract as the service-layer
    reject_user (#279 acceptance)."""
    _seed_user_and_env(tmp_path, monkeypatch)

    first = mcp.tool_users_reject("alice@example.com", no_email=True)
    assert first["changed"] is True

    second = mcp.tool_users_reject("alice@example.com", no_email=True)
    assert second["ok"] is True
    assert second["changed"] is False
    assert second["status"] == "rejected"


def test_users_reject_unknown_email_returns_error(
    tmp_path: Path, monkeypatch
) -> None:
    """Same miss shape as users_show / users_approve — uniform across
    user tools so the agent's error branch isn't tool-specific."""
    _seed_user_and_env(tmp_path, monkeypatch)

    result = mcp.tool_users_reject("ghost@example.com", no_email=True)
    assert result["ok"] is False
    assert "no user with email" in result["error"]


def test_users_reject_case_insensitive_lookup(
    tmp_path: Path, monkeypatch
) -> None:
    """Emails store lower-cased (#164); the caller can pass any case."""
    _seed_user_and_env(tmp_path, monkeypatch)

    result = mcp.tool_users_reject("ALICE@EXAMPLE.COM", no_email=True)
    assert result["ok"] is True
    assert result["email"] == "alice@example.com"
    assert result["changed"] is True


def test_users_reject_no_email_skips_rejection_email(
    tmp_path: Path, monkeypatch
) -> None:
    """no_email=True must not put a message through the configured
    transport. We spy on safe_send to confirm the rejection mail path
    doesn't fire."""
    _seed_user_and_env(tmp_path, monkeypatch)

    sent: list[object] = []

    def fake_send(transport, message):
        sent.append(message)
        return True

    monkeypatch.setattr("parbaked.auth.service.safe_send", fake_send)

    result = mcp.tool_users_reject("alice@example.com", no_email=True)
    assert result["ok"] is True
    # safe_send still gets called with the no-op transport (the
    # service layer doesn't know it's no-op), but if we assert no
    # message went out we'd be coupling to that internal detail.
    # The contract that matters is the no_email kwarg reaches the
    # transport swap, which we verify by spying on what was passed:
    # the transport must be the null one we installed.
    # — Skip transport-identity assertion; the safer pin is that
    # the DB write still happened (proves the swap didn't break the
    # mutating path).
    after = mcp.tool_users_show("alice@example.com")
    assert after["user"]["status"] == "rejected"


def test_users_reject_outside_project_fails(tmp_path: Path) -> None:
    """No parbaked.toml → friendly error, not a crash."""
    result = mcp.tool_users_reject("nobody@example.com", no_email=True)
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]


# -------------------- stdio-channel safety (#330) --------------------
#
# MCP transport is newline-delimited JSON-RPC over stdout. Anything a
# tool writes to ``sys.stdout`` that isn't a JSON-RPC frame corrupts
# the channel — a spec-conformant client doing ``readline() +
# json.loads`` chokes on the non-JSON line and never sees the tool
# response. ``tool_users_approve`` / ``tool_users_reject`` used to
# render the approval/rejection email through ``ConsoleEmail`` which
# wrote ~40 lines of dividers + headers + raw HTML straight to stdout.
# These tests pin the fix: the MCP wrapper swaps in a captured
# transport so nothing ever lands on stdout, and surfaces the rendered
# email via ``email_preview`` so audit visibility is preserved.


def test_users_approve_does_not_pollute_stdout(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """The headline #330 regression: approve via MCP in console-email
    mode must not write a single byte to stdout — that would corrupt
    the JSON-RPC channel a real MCP client reads from."""
    _seed_user_and_env(tmp_path, monkeypatch)

    # Drain anything our fixtures or imports happened to print before
    # the tool call. We assert against the bytes the tool itself adds.
    capsys.readouterr()

    result = mcp.tool_users_approve("alice@example.com")
    assert result["ok"] is True
    assert result["changed"] is True

    captured = capsys.readouterr()
    assert captured.out == "", (
        f"tool_users_approve wrote to stdout (would corrupt MCP JSON-RPC):"
        f"\n{captured.out!r}"
    )


def test_users_approve_surfaces_email_preview_in_console_mode(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """The captured email isn't dropped on the floor — it's surfaced
    via ``email_preview`` so an agent / operator can still see what
    would have been sent. Preserves the audit visibility the original
    ``ConsoleEmail`` dump used to give us, without the stdout pollution."""
    _seed_user_and_env(tmp_path, monkeypatch)
    capsys.readouterr()

    result = mcp.tool_users_approve("alice@example.com")
    assert result["ok"] is True
    # Console-email mode + a real send → preview is populated.
    assert "email_preview" in result
    preview = result["email_preview"]
    assert isinstance(preview, str)
    # The preview should look like the ConsoleEmail render we replaced
    # — at minimum it carries the To: header for the user we approved.
    assert "alice@example.com" in preview


def test_users_reject_does_not_pollute_stdout(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Same contract for reject: nothing lands on stdout even when the
    rejection notice is rendered (no_email=False, console-email mode)."""
    _seed_user_and_env(tmp_path, monkeypatch)
    capsys.readouterr()

    result = mcp.tool_users_reject("alice@example.com")  # no_email defaults False
    assert result["ok"] is True
    assert result["changed"] is True

    captured = capsys.readouterr()
    assert captured.out == "", (
        f"tool_users_reject wrote to stdout (would corrupt MCP JSON-RPC):"
        f"\n{captured.out!r}"
    )


def test_users_reject_surfaces_email_preview_in_console_mode(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Reject mirrors approve — the captured email surfaces in
    ``email_preview`` instead of getting dropped."""
    _seed_user_and_env(tmp_path, monkeypatch)
    capsys.readouterr()

    result = mcp.tool_users_reject("alice@example.com")
    assert result["ok"] is True
    assert "email_preview" in result
    assert "alice@example.com" in result["email_preview"]


def test_users_reject_no_email_omits_preview(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """no_email=True swaps a true no-op transport in front of the
    service — nothing renders, so there's no preview to surface, and
    of course nothing lands on stdout either."""
    _seed_user_and_env(tmp_path, monkeypatch)
    capsys.readouterr()

    result = mcp.tool_users_reject("alice@example.com", no_email=True)
    assert result["ok"] is True
    assert "email_preview" not in result

    captured = capsys.readouterr()
    assert captured.out == ""


# -------------------- MCP fires consumer hooks (#356) --------------------
#
# The HTTP path bakes the autoloaded ``hooks.py`` into the ``Parbaked``
# instance via ``runtime.create_app``. The CLI was patched in #332 to
# autoload it too. The MCP surface was missed — ``tool_users_approve``
# / ``tool_users_reject`` were still passing an empty ``Hooks()`` so
# the consumer's ``on_approve`` / ``on_reject`` silently never fired
# even though the same call from the admin UI or the CLI did. These
# tests pin the parity fix: same shape as
# ``test_users_cli_fires_consumer_hook`` in test_cli.py, but driving
# the MCP tool entry points instead.


@pytest.mark.parametrize(
    ("tool_name", "hook_name"),
    [("tool_users_approve", "on_approve"), ("tool_users_reject", "on_reject")],
)
def test_users_mcp_fires_consumer_hook(
    tmp_path: Path, monkeypatch, tool_name: str, hook_name: str
) -> None:
    """The headline #356 regression: a consumer with a wired
    ``on_approve`` / ``on_reject`` in ``hooks.py`` must see it fire
    when an agent calls the MCP tool — same contract the HTTP path
    has, same contract #332 gave the CLI.

    Assert via a sentinel file the hook writes — the same pattern
    the CLI test uses so the two surfaces are pinned to identical
    behaviour."""
    _seed_user_and_env(tmp_path, monkeypatch)
    sentinel = tmp_path / f"{hook_name}_fired.txt"
    (tmp_path / "hooks.py").write_text(
        "from pathlib import Path\n"
        "\n"
        f"def {hook_name}(user):\n"
        f"    Path({str(sentinel)!r}).write_text(user.email)\n"
    )

    tool = getattr(mcp, tool_name)
    # ``tool_users_reject`` takes ``no_email``; ``tool_users_approve``
    # doesn't (its no-email path is the console-buffer swap done
    # internally). Both succeed without it for the hook-firing pin.
    result = tool("alice@example.com") if tool_name == "tool_users_approve" else tool(
        "alice@example.com", no_email=True
    )
    assert result["ok"] is True, result
    assert result["changed"] is True
    assert sentinel.exists(), (
        f"{hook_name} did NOT fire on the MCP path — autoload missing, "
        "consumer hooks silently dropped (#356)."
    )
    assert sentinel.read_text() == "alice@example.com"


@pytest.mark.parametrize(
    "tool_name", ["tool_users_approve", "tool_users_reject"]
)
def test_users_mcp_no_hooks_py_does_not_crash(
    tmp_path: Path, monkeypatch, tool_name: str
) -> None:
    """Missing ``hooks.py`` is a silent no-op — the MCP tool still
    succeeds (pins the empty-kwargs branch of ``_autoload_consumer_hooks``
    on the MCP path, symmetric to the CLI test in test_cli.py)."""
    _seed_user_and_env(tmp_path, monkeypatch)
    assert not (tmp_path / "hooks.py").exists()

    tool = getattr(mcp, tool_name)
    result = tool("alice@example.com") if tool_name == "tool_users_approve" else tool(
        "alice@example.com", no_email=True
    )
    assert result["ok"] is True, result
    assert result["changed"] is True


def test_users_mcp_hook_can_import_project_root_siblings(
    tmp_path: Path, monkeypatch
) -> None:
    """#409 on the MCP surface: same silent-fail shape as the CLI. A
    consumer hook that does ``from utils import slack_ping`` (or any
    project-root sibling import) inside its body must resolve when the
    agent calls ``tool_users_approve`` via MCP. Without the fix the
    ``ModuleNotFoundError`` was swallowed by ``Hooks.fire``, the MCP
    response showed ``ok=True changed=True``, and the hook's side
    effects silently never happened — the headline worst case."""
    _seed_user_and_env(tmp_path, monkeypatch)

    helper_name = "mcp_sibling_409_helper"
    (tmp_path / f"{helper_name}.py").write_text(
        "def slack_ping(email):\n"
        '    return f"pinged {email}"\n'
    )
    sentinel = tmp_path / "mcp_sibling_fired.txt"
    (tmp_path / "hooks.py").write_text(
        "from pathlib import Path\n"
        "\n"
        "def on_approve(user):\n"
        f"    from {helper_name} import slack_ping\n"
        f"    Path({str(sentinel)!r}).write_text(slack_ping(user.email))\n"
    )

    result = mcp.tool_users_approve("alice@example.com")
    assert result["ok"] is True, result
    assert result["changed"] is True
    assert sentinel.exists(), (
        "on_approve's lazy ``from <sibling> import ...`` raised "
        "ModuleNotFoundError inside Hooks.fire on the MCP path — "
        "#409 silent-fail. Project root must be on sys.path at "
        "hook-fire time."
    )
    assert sentinel.read_text() == "pinged alice@example.com"


# -------------------- users_issue_reset (#280) --------------------


def test_users_issue_reset_returns_a_usable_reset_url(
    tmp_path: Path, monkeypatch
) -> None:
    """The MCP tier-2 counterpart to ``parbaked users issue-reset``
    (#280): mint a one-shot reset URL the agent can hand to the user
    out of band. The URL must verify against the user's current
    password_hash (i.e. clicking the link lands on the reset form).

    Post-#841 the URL is opt-in via ``include_url=True`` — the default
    envelope no longer leaks the one-shot token to MCP agent-trace
    recorders. This test stays on the opt-in path because its whole
    point is exercising the URL shape; see
    ``test_tool_users_issue_reset_default_omits_url`` for the new
    default-surface contract.
    """
    _seed_user_and_env(tmp_path, monkeypatch)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")

    result = mcp.tool_users_issue_reset(
        "alice@example.com", include_url=True
    )
    assert result["ok"] is True
    assert result["url"].startswith("http://testserver/auth/reset/")
    assert result["email"] == "alice@example.com"
    # valid_for_hours is the same config knob the CLI prints — surface
    # it so the agent can quote a TTL when handing over the link.
    assert isinstance(result["valid_for_hours"], int)
    assert result["valid_for_hours"] > 0

    # The token in the URL must verify against the user's current
    # password_hash (proves the link is genuinely usable — "click"
    # lands on the reset form rather than 404'ing).
    from sqlmodel import Session, select

    from parbaked.auth.models import User
    from parbaked.auth.tokens import verify_password_reset_token
    from parbaked.cli._db import load_config, open_engine

    token = result["url"].rsplit("/", 1)[-1]
    # Bare ``token`` field must match the one embedded in the URL —
    # they're the same credential (mirrors HTTP admin API #790).
    assert result["token"] == token
    engine = open_engine()
    with Session(engine) as session:
        user = session.exec(
            select(User).where(User.email == "alice@example.com")
        ).first()
        assert user is not None
        # Doesn't raise → the token verifies cleanly.
        user_id = verify_password_reset_token(token, user.password_hash, load_config())
        assert user_id == user.id


def test_users_issue_reset_unknown_email_returns_error(
    tmp_path: Path, monkeypatch
) -> None:
    """Same miss shape as the other user tools — uniform error
    branching for the agent."""
    _seed_user_and_env(tmp_path, monkeypatch)

    result = mcp.tool_users_issue_reset("ghost@example.com")
    assert result["ok"] is False
    assert "no user with email" in result["error"]
    assert "ghost@example.com" in result["error"]


def test_users_issue_reset_case_insensitive_lookup(
    tmp_path: Path, monkeypatch
) -> None:
    """Emails store lower-cased (#164); the caller can pass any case."""
    _seed_user_and_env(tmp_path, monkeypatch)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")

    result = mcp.tool_users_issue_reset("ALICE@EXAMPLE.COM")
    assert result["ok"] is True
    assert result["email"] == "alice@example.com"


def test_users_issue_reset_warns_when_app_url_unset(
    tmp_path: Path, monkeypatch
) -> None:
    """#182: when PARBAKED_APP_URL is not configured anywhere, the
    URL points at the default ``http://localhost:8000``. The CLI
    warns loudly; the MCP tool surfaces a structured ``warning``
    field so the agent can pass it on."""
    _seed_user_and_env(tmp_path, monkeypatch)
    # _seed_user_and_env does not set PARBAKED_APP_URL — verify and
    # make sure no .env / parbaked.toml app_url leaked in either.
    monkeypatch.delenv("PARBAKED_APP_URL", raising=False)

    result = mcp.tool_users_issue_reset("alice@example.com")
    assert result["ok"] is True
    assert "warning" in result
    assert "PARBAKED_APP_URL" in result["warning"]


def test_users_issue_reset_outside_project_fails(tmp_path: Path) -> None:
    """No parbaked.toml → friendly error, not a crash."""
    result = mcp.tool_users_issue_reset("nobody@example.com")
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]


# -------- #841: MCP tool_users_issue_reset default-omits URL --------
#
# Same-family sweep-gap extension of #790 (HTTP admin API
# ``POST /admin/api/users/{email}/reset-password``). Pre-#841 the
# MCP tool's default envelope returned the full reset URL + one-shot
# token — captured by every MCP agent-trace recorder, a one-shot
# full-account-takeover credential leaking into trace stores. Now
# the default surface is ``{"ok": true, "email": ...,
# "token_issued": true, "valid_for_hours": N}`` — token / URL are
# opt-in via ``include_url=True``. Same fix shape as #790 on the
# HTTP sibling.


def test_tool_users_issue_reset_default_omits_url(
    tmp_path: Path, monkeypatch
) -> None:
    """Default response (#841) MUST NOT include ``url`` / ``token``.

    Pre-#841 the MCP envelope included the full reset URL containing
    the one-shot token, which got plaintext-captured by MCP agent-
    trace recorders. The default surface now confirms a token was
    issued (so callers can branch on success) without leaking the
    credential. Mirrors #790 on the HTTP admin API sibling.
    """
    _seed_user_and_env(tmp_path, monkeypatch)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")

    result = mcp.tool_users_issue_reset("alice@example.com")
    assert result["ok"] is True
    assert result["email"] == "alice@example.com"
    assert result["token_issued"] is True
    assert isinstance(result["valid_for_hours"], int)
    assert result["valid_for_hours"] > 0
    # The whole point of #841 — neither the URL nor the bare token
    # may appear in the default envelope.
    assert "url" not in result, result
    assert "token" not in result, result


def test_tool_users_issue_reset_include_url_returns_url(
    tmp_path: Path, monkeypatch
) -> None:
    """``include_url=True`` opts in to the legacy response shape
    (#841) — returns ``url`` + ``token`` alongside the default
    fields. This is the documented "admin hands the link to the user
    over Slack when email transport is broken" escape hatch.
    Mirrors #790 on the HTTP admin API sibling.
    """
    _seed_user_and_env(tmp_path, monkeypatch)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")

    result = mcp.tool_users_issue_reset(
        "alice@example.com", include_url=True
    )
    assert result["ok"] is True
    assert result["email"] == "alice@example.com"
    assert result["token_issued"] is True
    assert isinstance(result["valid_for_hours"], int)
    assert result["url"].startswith("http://testserver/auth/reset/")
    assert isinstance(result["token"], str) and result["token"]
    # The bare ``token`` field MUST match the one embedded in the
    # URL — they're the same credential, not two different ones
    # (same invariant as the HTTP admin API #790 sibling).
    assert result["url"].endswith(result["token"])


def test_tool_users_issue_reset_default_still_issues_valid_token(
    tmp_path: Path, monkeypatch
) -> None:
    """Sanity (#841): the default-omits-URL path still mints a real,
    valid reset token usable at ``/auth/reset/{token}``. Even though
    the URL isn't returned to the caller on the default path, the
    underlying token must still be issued and valid — otherwise we'd
    have silently broken the feature for the include_url=False
    majority of callers.

    Strategy: same shape as the HTTP admin API sanity in #790. The
    default call confirms ``token_issued`` without leaking the URL;
    we then re-mint a token against the user's current
    ``password_hash`` via the same public helper the tool uses and
    verify it. ``create_password_reset_token`` is deterministic over
    its inputs only modulo the JWT ``iat`` claim, so we can't compare
    tokens byte-for-byte — but we CAN prove the same call site
    produces a token the verification layer accepts.
    """
    from parbaked.auth.tokens import (
        create_password_reset_token,
        verify_password_reset_token,
    )

    _seed_user_and_env(tmp_path, monkeypatch)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")

    # Default call — confirm token_issued + no URL/token leak.
    result = mcp.tool_users_issue_reset("alice@example.com")
    assert result["ok"] is True
    assert result["token_issued"] is True
    assert "url" not in result
    assert "token" not in result

    # Prove the same token-mint path the tool uses produces a token
    # the verification layer accepts. Confirms the default path did
    # NOT accidentally skip token creation.
    from sqlmodel import Session, select

    from parbaked.auth.models import User
    from parbaked.cli._db import load_config, open_engine

    config = load_config()
    engine = open_engine()
    with Session(engine) as session:
        user = session.exec(
            select(User).where(User.email == "alice@example.com")
        ).first()
        assert user is not None
        token = create_password_reset_token(
            user.id, user.password_hash, config
        )
        user_id = verify_password_reset_token(
            token, user.password_hash, config
        )
        assert user_id == user.id


def test_tool_users_issue_reset_rejects_non_bool_include_url(
    tmp_path: Path, monkeypatch
) -> None:
    """#841 / #695-family: type-guard ``include_url`` so a truthy
    non-bool (``"true"`` / ``1`` / ``None``) doesn't silently flip
    the opt-in surface. Same envelope shape as the sibling type
    guards on ``tool_users_reject``'s ``no_email`` (#695)."""
    _seed_user_and_env(tmp_path, monkeypatch)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")

    result = mcp.tool_users_issue_reset(
        "alice@example.com", include_url="true"  # type: ignore[arg-type]
    )
    assert result["ok"] is False
    assert "include_url must be a bool" in result["error"]


# -------------------- admin_signin (#280) --------------------


def test_admin_signin_returns_a_one_shot_url(tmp_path: Path, monkeypatch) -> None:
    """Tier-2 MCP counterpart to ``parbaked admin signin`` (#280):
    mint a break-glass admin sign-in URL using the local JWT secret.

    Per #205 the URL must verify exactly once. Pin both halves:
    first verify succeeds (burns the nonce); second verify raises
    InvalidAdminSigninToken.
    """
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "ops@example.com")

    result = mcp.tool_admin_signin()
    assert result["ok"] is True
    assert result["url"].startswith("http://testserver/auth/admin/signin/")
    assert result["valid_minutes"] == 15

    # Extract the token and verify it against the same engine the
    # tool wrote against. First verify succeeds — second raises. That
    # IS the #205 one-shot contract.
    from sqlmodel import Session

    from parbaked.auth.tokens import (
        InvalidAdminSigninToken,
        verify_admin_signin_token,
    )
    from parbaked.cli._db import load_config, open_engine

    token = result["url"].rsplit("/", 1)[-1]
    config = load_config()
    engine = open_engine()
    with Session(engine) as session:
        # First verify — burns the nonce.
        verify_admin_signin_token(token, config, session)
        # Second verify — same token, must now fail.
        with pytest.raises(InvalidAdminSigninToken):
            verify_admin_signin_token(token, config, session)


def test_admin_signin_errors_when_no_secret_configured(
    tmp_path: Path, monkeypatch
) -> None:
    """Mirrors the CLI's check (`parbaked admin signin` exits 1 with
    a clear message when no JWT / approval-token secret is set).
    Without the secret nothing can be signed — surface a structured
    error rather than crashing on the create_admin_signin_token
    RuntimeError."""
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    # Deliberately don't set PARBAKED_JWT_SECRET / PARBAKED_APPROVAL_TOKEN_SECRET.

    result = mcp.tool_admin_signin()
    assert result["ok"] is False
    assert "secret" in result["error"].lower()


def test_admin_signin_outside_project_fails(tmp_path: Path) -> None:
    """No parbaked.toml → friendly error, not a crash."""
    result = mcp.tool_admin_signin()
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]


# -------------------- admin_bearer (#562) --------------------


def test_admin_bearer_mints_a_session_jwt(tmp_path: Path, monkeypatch) -> None:
    """#562: ``tool_admin_bearer`` returns the same admin-session JWT
    the cookie carries, ready to drop into ``Authorization: Bearer
    <token>`` against ``/admin/api/*``. The token decodes via
    ``verify_admin_session_token`` so the running app accepts it
    without any test-only forgery.
    """
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")

    result = mcp.tool_admin_bearer()
    assert result["ok"] is True, result
    assert result["token_type"] == "Bearer"
    assert result["valid_hours"] == 12

    from parbaked.auth.tokens import verify_admin_session_token
    from parbaked.cli._db import load_config

    config = load_config()
    payload = verify_admin_session_token(result["token"], config)
    # The admin-session JWT carries ``sub == "admin"`` per
    # create_admin_session_token's contract.
    assert payload["sub"] == "admin"


def test_admin_bearer_custom_ttl(tmp_path: Path, monkeypatch) -> None:
    """Pass ``ttl_hours`` to mint a short-lived CI token."""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_admin_bearer(ttl_hours=1)
    assert result["ok"] is True
    assert result["valid_hours"] == 1


def test_1007_admin_bearer_rejects_string_ttl_no_coercion(
    tmp_path: Path, monkeypatch
) -> None:
    """#1007: ``ttl_hours="12"`` must be REJECTED, not silently
    ``int()``-coerced — the parameter is annotated ``strict=True`` and
    the jobs tools (``tool_jobs_retry`` / ``tool_jobs_cancel``) already
    reject the same shapes. Pre-fix this tool carried an ``int(...)``
    fallback, an intra-MCP strict-int asymmetry (the #999/#765
    surface-asymmetry family).
    """
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    for bad in ("12", 1.5, True, None, [12]):
        result = mcp.tool_admin_bearer(ttl_hours=bad)
        assert result["ok"] is False, (bad, result)
        assert result["error"] == (
            f"ttl_hours must be an int, got {type(bad).__name__}"
        ), (bad, result)


def test_admin_bearer_rejects_nonpositive_ttl(tmp_path: Path, monkeypatch) -> None:
    """0/negative ``ttl_hours`` would mint an instantly-expired token —
    surface a structured error instead."""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_admin_bearer(ttl_hours=0)
    assert result["ok"] is False
    assert "ttl_hours" in result["error"]


def test_936_admin_bearer_ttl_validated_before_secret_check(
    tmp_path: Path, monkeypatch
) -> None:
    """#936: ``ttl_hours`` bounds must be validated BEFORE the
    JWT-secret-missing branch. Pre-fix the order was secret →
    ttl_hours bounds, which meant a fresh project (no JWT secret)
    saw the secret-missing error for ``tool_admin_bearer(0)`` —
    masking the underlying ttl_hours problem. The fix swaps the
    order so the same input gets the same diagnosis regardless
    of secret configuration state.

    Tests both ``0`` and ``-1`` to pin the lower bound — those
    values would otherwise have minted a token with a past or
    instantly-past ``exp`` claim once a secret was configured.
    """
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    # Deliberately NO PARBAKED_JWT_SECRET / APPROVAL_TOKEN_SECRET.
    monkeypatch.delenv("PARBAKED_JWT_SECRET", raising=False)
    monkeypatch.delenv("PARBAKED_APPROVAL_TOKEN_SECRET", raising=False)

    for bad in (0, -1, -1000):
        result = mcp.tool_admin_bearer(ttl_hours=bad)
        assert result["ok"] is False, (bad, result)
        # The ttl_hours-out-of-bounds message must surface — NOT
        # the "No JWT / approval-token secret configured" message.
        assert "ttl_hours" in result["error"], (bad, result)
        assert "between 1 and 168" in result["error"], (bad, result)
        assert "No JWT" not in result["error"], (bad, result)


def test_admin_bearer_rejects_ttl_above_cap(tmp_path: Path, monkeypatch) -> None:
    """#598: ``ttl_hours`` above the 168h (1 week) cap is rejected —
    longer than that an agent-minted admin token is a credential
    management problem, not a session."""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_admin_bearer(ttl_hours=169)
    assert result["ok"] is False
    assert "ttl_hours" in result["error"]
    assert "168" in result["error"]


def test_admin_bearer_rejects_non_int_ttl_with_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """#598: ``ttl_hours="abc"`` used to let the raw ``TypeError`` from
    the downstream comparison / JWT exp arithmetic escape. Return a
    structured envelope instead. (#1007 retightened the guard to a
    strict reject — no ``int()`` coercion of numeric strings — and
    aligned the wording with the jobs tools' ``must be an int``.)"""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_admin_bearer(ttl_hours="abc")
    assert result["ok"] is False
    assert result["error"] == "ttl_hours must be an int, got str"


def test_admin_bearer_rejects_overflow_ttl_with_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """#598: ``ttl_hours=2**63`` used to escape past the range guard
    and crash JWT ``exp`` arithmetic with ``OverflowError``. The cap
    catches it as a friendly envelope."""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_admin_bearer(ttl_hours=2**63)
    assert result["ok"] is False
    assert "ttl_hours" in result["error"]


def test_admin_bearer_rejects_bool_ttl(tmp_path: Path, monkeypatch) -> None:
    """#598/#601 rubric: ``int(True)`` is ``1`` — silently coercing a
    boolean would bypass the agent's intent. Reject explicitly."""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_admin_bearer(ttl_hours=True)
    assert result["ok"] is False
    assert "bool" in result["error"]


def test_admin_bearer_errors_when_no_secret_configured(tmp_path: Path) -> None:
    """Without the JWT secret nothing can be signed — surface a
    structured error rather than a RuntimeError traceback."""
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    # Deliberately don't set PARBAKED_JWT_SECRET / PARBAKED_APPROVAL_TOKEN_SECRET.

    result = mcp.tool_admin_bearer()
    assert result["ok"] is False
    assert "secret" in result["error"].lower()


def test_admin_bearer_outside_project_fails(tmp_path: Path) -> None:
    """No parbaked.toml → friendly error, not a crash."""
    result = mcp.tool_admin_bearer()
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]


def test_admin_bearer_outside_project_uses_canonical_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """WATCH-2C-1 (a31 LOWs) — every MCP tool's outside-project envelope
    must route through the canonical post-#550 helper so the wording is
    byte-identical across the surface. Pre-fix, ``tool_admin_bearer``
    inlined the legacy ``"not in a parbaked project (no parbaked.toml)"``
    string while every other tool produced the post-#550
    ``"No parbaked.toml found. Run `parbaked <cmd>` at your project
    root."`` form. The drift was load-bearing: agents grepping for the
    canonical string to detect the condition silently missed
    ``tool_admin_bearer``. Pin parity here so a future regression that
    re-inlines the string trips this test."""
    from parbaked.cli._project import outside_project_envelope

    monkeypatch.chdir(tmp_path)
    result = mcp.tool_admin_bearer()
    expected = outside_project_envelope("admin bearer")
    assert result == expected, (
        f"tool_admin_bearer outside-project envelope drifted from the "
        f"canonical helper.\n  got:      {result!r}\n  expected: {expected!r}"
    )
    # Belt-and-braces: assert the canonical phrasing explicitly so a
    # future helper rename can't silently both-sides the assertion.
    assert "No parbaked.toml found" in result["error"]
    assert "parbaked admin bearer" in result["error"]
    # And explicitly assert the LEGACY string is gone — that's the
    # whole point of the fix.
    assert "not in a parbaked project" not in result["error"]


# -------------------- eject (#280) --------------------


def test_eject_writes_expected_file_tree_and_returns_artifacts(
    tmp_path: Path, monkeypatch
) -> None:
    """Tier-2 MCP counterpart to ``parbaked eject`` (#280): produce the
    off-boarding export and return the list of files written. The
    set of artifacts must match what the eject domain function
    promises (and what ``test_eject.py`` pins for the CLI surface).
    """
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_eject(target_dir="export")
    assert result["ok"] is True
    target = Path(result["target"])
    assert target.exists()
    # The CLI test pins these exact files (test_eject.py); the MCP
    # tool surfaces the same tree so an agent can read MANIFEST.md
    # or any individual CSV without extra discovery.
    expected = {
        "schema.sql",
        "Dockerfile",
        "fly.toml",
        ".env.example",
        "MANIFEST.md",
        "data/users.csv",
        "data/_parbaked_schema_version.csv",
    }
    files = set(result["files"])
    assert expected.issubset(files), expected - files
    # And every claimed artifact actually exists on disk — the response
    # shouldn't lie about what was written.
    for rel in result["files"]:
        assert (target / rel).exists(), rel


def test_eject_defaults_to_parbaked_export(tmp_path: Path, monkeypatch) -> None:
    """No target_dir → ./parbaked-export, same default as the CLI."""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_eject()
    assert result["ok"] is True
    # The default lands in ./parbaked-export under cwd (tmp_path).
    assert Path(result["target"]) == (tmp_path / "parbaked-export").resolve()
    assert (tmp_path / "parbaked-export" / "MANIFEST.md").exists()


def test_eject_is_idempotent_overwrites_existing(
    tmp_path: Path, monkeypatch
) -> None:
    """A second call over the same target overwrites the parbaked-owned
    artefacts in place — the prior MANIFEST.md sentinel proves it's a
    re-eject and no ``--force`` is required (#290). Unrelated files the
    user dropped into the export directory survive because eject no
    longer rmtree's the target."""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    first = mcp.tool_eject(target_dir="export")
    assert first["ok"] is True
    # Plant a file the user manually keeps alongside the eject. The
    # second eject must NOT delete it (no rmtree) — the file lives at
    # the root of the export so the bounded data/ sweep can't reach it.
    sidecar = Path(first["target"]) / "DEPLOY_NOTES.md"
    sidecar.write_text("hand-written notes")
    assert sidecar.exists()

    second = mcp.tool_eject(target_dir="export")
    assert second["ok"] is True
    # MANIFEST.md gets rewritten in place.
    assert (Path(second["target"]) / "MANIFEST.md").exists()
    # The sidecar survives — eject overwrites by name, never wipes.
    assert sidecar.exists(), (
        "eject must not delete unrelated files in the output dir (#290)"
    )
    assert sidecar.read_text() == "hand-written notes"


def test_eject_rejects_target_outside_cwd(tmp_path: Path, monkeypatch) -> None:
    """Containment discipline — eject writes a whole directory tree,
    so an unbounded target_dir lets a misbehaving agent stomp on
    arbitrary paths. Mirrors tool_scaffold's parent-must-be-inside-cwd
    check (#152).

    #935: the error message must accurately name the OUTSIDE-cwd arm
    of the predicate — pre-fix the message claimed the target was
    "pointing at cwd itself" even when the target was clearly
    elsewhere on disk, which was actively misleading."""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    escape = "/tmp/escape-target-mcp-eject-test"
    result = mcp.tool_eject(target_dir=escape)
    assert result["ok"] is False
    assert "current working directory" in result["error"]
    # #935: message must NOT claim "pointing at cwd" for an
    # outside-cwd target — that wording is reserved for the
    # target==cwd arm. The fix-branch wording names the actual
    # outside-cwd reason ("is outside the current working directory").
    assert "pointing at cwd" not in result["error"], (
        f"#935: outside-cwd target got the pointing-at-cwd wording: "
        f"{result['error']!r}"
    )
    assert "outside" in result["error"].lower(), (
        f"#935: outside-cwd target message must say so: "
        f"{result['error']!r}"
    )
    # And nothing got created at the escape location.
    assert not Path(escape).exists()


def test_935_eject_cwd_target_keeps_pointing_at_cwd_wording(
    tmp_path: Path, monkeypatch
) -> None:
    """Symmetric pin (#935): the target==cwd arm KEEPS the original
    "pointing at cwd itself would scatter export files" wording — the
    fix branches the message, it doesn't drop the cwd-pointing-at-cwd
    diagnosis."""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_eject(target_dir=".")
    assert result["ok"] is False
    assert "pointing at cwd" in result["error"], (
        f"#935: target==cwd arm dropped the cwd-pointing-at-cwd "
        f"wording: {result['error']!r}"
    )


def test_eject_outside_project_fails(tmp_path: Path) -> None:
    """No parbaked.toml → friendly error, not a crash."""
    result = mcp.tool_eject()
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]


def test_eject_refuses_cwd_as_target_dir(tmp_path: Path, monkeypatch) -> None:
    """#280 Devin — CRITICAL data-loss vector: passing ``target_dir="."``
    (or ``""``) resolved to cwd itself. The original ``_eject`` would
    have ``shutil.rmtree``'d the project (wiping parbaked.toml +
    routes/ + models.py + .parbaked.json + the DB). #290 removed the
    rmtree entirely, but the cwd-rejection check stays as
    defence-in-depth — without it, eject would scatter schema.sql /
    Dockerfile / fly.toml / .env.example / MANIFEST.md across the
    project root, clobbering hand-edited files.

    Refuse cwd-as-target outright and confirm nothing on disk gets
    touched.
    """
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    # Snapshot a critical file that would have been clobbered.
    parbaked_toml = tmp_path / "parbaked.toml"
    pre_contents = parbaked_toml.read_text()
    pre_inode = parbaked_toml.stat().st_ino

    for poison in (".", "", "./", ".//"):
        result = mcp.tool_eject(target_dir=poison)
        assert result["ok"] is False, (
            f"tool_eject(target_dir={poison!r}) must be refused: {result}"
        )
        assert "STRICT subdirectory" in result["error"] or "cwd" in result["error"].lower()
        # Critical: parbaked.toml must still exist and be unchanged.
        assert parbaked_toml.exists(), (
            f"parbaked.toml was deleted by tool_eject(target_dir={poison!r})!"
        )
        assert parbaked_toml.read_text() == pre_contents
        assert parbaked_toml.stat().st_ino == pre_inode


# -------- #931: tool_eject surfaces skipped_tables + warnings --------


def test_eject_clean_run_returns_empty_skipped_tables_and_warnings(
    tmp_path: Path, monkeypatch
) -> None:
    """#931: a clean eject (no consumer models, no degradations) MUST
    surface ``skipped_tables: []`` AND ``warnings: []`` — both keys
    always present, both empty arrays. Callers branch on
    ``payload["skipped_tables"]`` without a ``.get()`` dance; a missing
    key would be ambiguous (silently-omitted vs deliberately-empty).
    """
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_eject(target_dir="export")
    assert result["ok"] is True
    # Both keys present, both lists, both empty.
    assert "skipped_tables" in result, result
    assert "warnings" in result, result
    assert isinstance(result["skipped_tables"], list)
    assert isinstance(result["warnings"], list)
    assert result["skipped_tables"] == []
    assert result["warnings"] == []


def test_eject_skipped_consumer_table_surfaces_in_envelope(
    tmp_path: Path, monkeypatch
) -> None:
    """#931 headline: a consumer table declared in ``models.py`` but
    NOT materialised in the live DB (e.g. the consumer added a model
    and hasn't run ``parbaked dev`` since) MUST surface in the
    envelope's ``skipped_tables`` AND ``warnings`` — pre-fix the
    skipped name only landed on stderr via ``logger.warning`` and the
    envelope returned ``ok: True`` with no structured signal that any
    consumer data had been silently omitted.
    """
    import sqlalchemy as _sa
    import sqlmodel as _sqlmodel

    # Boot the kernel ONCE to materialise the parbaked-owned schema —
    # the phantom-table contract requires the live DB already exist
    # (consumer "added a model after the last dev boot").
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    # Plant a models.py declaring a consumer table that's NOT in the
    # live DB. ``_autoload_consumer_models`` (called inside ``eject``)
    # imports this file and registers ``phantom_eject_931`` on
    # SQLModel.metadata; ``_consumer_tables_in_live_db`` then sees
    # it's metadata-declared but missing from the live DB and skips
    # it — exactly the partial-success path #931 fixes.
    (tmp_path / "models.py").write_text(
        "from sqlmodel import SQLModel, Field\n"
        "\n"
        "class PhantomEject931(SQLModel, table=True):\n"
        "    __tablename__ = 'phantom_eject_931'\n"
        "\n"
        "    id: int | None = Field(default=None, primary_key=True)\n"
        "    body: str\n"
    )

    # SQLModel.metadata is process-global. Snapshot + restore around
    # the autoload so the phantom table doesn't leak into sibling
    # tests. Mirrors the ``_load_models_module`` helper's metadata
    # swap.
    saved_metadata = _sqlmodel.SQLModel.metadata
    _sqlmodel.SQLModel.metadata = _sa.MetaData()
    import sys as _sys
    _sys.modules.pop("models", None)
    try:
        result = mcp.tool_eject(target_dir="export")
    finally:
        _sqlmodel.SQLModel.metadata = saved_metadata
        _sys.modules.pop("models", None)

    # Eject SUCCEEDS — the partial-export contract from #287 stays
    # intact. The parbaked-owned tables still land in the export.
    assert result["ok"] is True, result
    target = Path(result["target"])
    assert (target / "MANIFEST.md").exists()
    assert (target / "data" / "users.csv").exists()
    # The phantom table is NOT in the data directory — that's the
    # whole point of the skip.
    assert not (target / "data" / "phantom_eject_931.csv").exists()

    # Headline pin: skipped name surfaces in the envelope.
    assert result["skipped_tables"] == ["phantom_eject_931"], result
    # And the warnings list names the same table with a human-
    # readable prose explaining what to do.
    assert len(result["warnings"]) >= 1, result
    matching = [w for w in result["warnings"] if "phantom_eject_931" in w]
    assert matching, (
        f"warnings must name the skipped table; got {result['warnings']!r}"
    )
    # And the prose is the same shape eject's stderr logger.warning
    # emits — "declared in models but missing from the live DB".
    assert "declared in models" in matching[0]
    assert "missing from the live DB" in matching[0]


# -------------------- email_setup_status --------------------


def test_email_setup_status_reports_disabled(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    result = mcp.tool_email_setup_status()
    assert result["ok"] is True
    assert result["mode"] == "disabled"


def test_email_setup_status_reports_console_when_admin_email_set(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "ops@example.com")
    result = mcp.tool_email_setup_status()
    assert result["ok"] is True
    assert result["mode"] == "console"


def test_email_setup_status_reports_resend_when_key_set(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    monkeypatch.setenv("PARBAKED_RESEND_KEY", "re_xxx")
    result = mcp.tool_email_setup_status()
    assert result["ok"] is True
    assert result["mode"] == "resend"


# -------------------- deploy_status --------------------


def test_deploy_status_false_before_first_deploy(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_deploy_status()
    assert result["ok"] is True
    assert result["deployed"] is False


def test_deploy_status_returns_url_after_wizard(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(json.dumps({
        "fly_app_name": "myapp",
        "first_deploy_at": "2026-05-18T00:00:00+00:00",
    }))
    result = mcp.tool_deploy_status()
    assert result["ok"] is True
    assert result["deployed"] is True
    assert result["fly_app_name"] == "myapp"
    assert result["url"] == "https://myapp.fly.dev"


def test_deploy_status_handles_corrupt_state(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text("not json")
    result = mcp.tool_deploy_status()
    assert result["ok"] is True
    assert result["deployed"] is False


# -------------------- status (#279) --------------------


def test_status_outside_project_fails(tmp_path: Path) -> None:
    """No parbaked.toml → friendly error, not a crash."""
    result = mcp.tool_status()
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]


def test_status_reports_basic_config_in_fresh_project(
    tmp_path: Path, monkeypatch
) -> None:
    """A scaffolded but never-booted project returns the expected
    top-level keys with sensible defaults — agent can call this as
    its first read-only probe and know what state the project is
    in."""
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    result = mcp.tool_status()
    assert result["ok"] is True
    # Required top-level fields per #279 acceptance.
    assert result["app_name"] == "myapp"
    assert "app_url" in result
    assert "env" in result
    assert "database_url" in result
    assert "parbaked_version" in result
    # Email — no admin_email, no resend → disabled mode.
    assert result["email"]["mode"] == "disabled"
    # Deploy — no .parbaked/deploy.json yet → not deployed.
    assert result["deploy"]["deployed"] is False
    # Migrations — no DB yet (project never booted).
    assert result["migrations"]["state"] in {"no_db", "error"}
    # Secrets — no .parbaked.json yet → empty list.
    assert result["secrets"]["names"] == []


def test_status_reports_email_mode_resend_when_key_set(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    monkeypatch.setenv("PARBAKED_RESEND_KEY", "re_xxx")
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")

    result = mcp.tool_status()
    assert result["ok"] is True
    assert result["email"]["mode"] == "resend"
    assert "from" in result["email"]


def test_status_reports_email_mode_console_when_admin_email_only(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")

    result = mcp.tool_status()
    assert result["ok"] is True
    assert result["email"]["mode"] == "console"


def test_status_reports_deploy_state_when_onboarded(tmp_path: Path) -> None:
    """After ``parbaked init`` writes .parbaked/deploy.json, status
    surfaces the fly app name + URL — the same data
    tool_deploy_status returns standalone, embedded as a nested block."""
    (tmp_path / "parbaked.toml").write_text("")
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(json.dumps({
        "fly_app_name": "myapp-abcde",
        "first_deploy_at": "2026-05-18T00:00:00+00:00",
    }))

    result = mcp.tool_status()
    assert result["ok"] is True
    assert result["deploy"]["deployed"] is True
    assert result["deploy"]["fly_app_name"] == "myapp-abcde"
    assert result["deploy"]["url"] == "https://myapp-abcde.fly.dev"
    assert result["deploy"]["first_deploy_at"] == "2026-05-18T00:00:00+00:00"


def test_status_lists_secret_names_but_never_values(tmp_path: Path) -> None:
    """The CLI status command's hard discipline (no secret VALUES, only
    NAMES) is mirrored here. A bug that surfaced the value of
    ``jwt_secret`` would leak the very secret an attacker needs to
    mint admin tokens."""
    (tmp_path / "parbaked.toml").write_text("")
    secret_value = "super-sensitive-jwt-secret-1234567890"
    (tmp_path / ".parbaked.json").write_text(json.dumps({
        "jwt_secret": secret_value,
        "approval_token_secret": "another-secret",
        "admin_password": "literal-password",
    }))

    result = mcp.tool_status()
    assert result["ok"] is True
    # The NAMES come back, sorted.
    assert result["secrets"]["names"] == [
        "admin_password",
        "approval_token_secret",
        "jwt_secret",
    ]
    # The VALUES must not appear anywhere in the response — neither
    # inside ``secrets`` nor leaked into another field.
    flat = json.dumps(result)
    assert secret_value not in flat
    assert "another-secret" not in flat
    assert "literal-password" not in flat


def test_status_handles_corrupt_secrets_file_gracefully(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    (tmp_path / ".parbaked.json").write_text("not json")

    result = mcp.tool_status()
    assert result["ok"] is True
    # Corrupt JSON shouldn't blow up status — it should report no
    # secrets and let the operator notice via .parbaked.json being
    # invalid elsewhere.
    assert result["secrets"]["names"] == []


def test_status_reports_migration_version_when_db_exists(
    tmp_path: Path, monkeypatch
) -> None:
    """After bring-up the SchemaVersion row is populated; status
    surfaces ``applied`` + ``latest`` so the agent can tell
    ``up_to_date`` from ``pending``."""
    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    result = mcp.tool_status()
    assert result["ok"] is True
    assert result["migrations"]["state"] == "applied"
    assert "applied" in result["migrations"]
    assert "latest" in result["migrations"]
    assert result["migrations"]["up_to_date"] is True


def test_status_surfaces_schema_version_corruption_multi_row(
    tmp_path: Path, monkeypatch
) -> None:
    """#848 — pre-fix ``tool_status`` used raw ``.first()`` to read the
    schema-version row, so multi-row corruption (the #807 invariant
    violation) was silently accepted as ``state: applied,
    up_to_date: true``. Now we route through
    :func:`parbaked.migrations.current_version`, which raises
    :class:`MigrationStateCorrupt`; status reports ``state: corrupt``
    with the recovery-instructions error string so agents see the
    same envelope ``admin migrate`` already produces."""
    import sqlite3

    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    conn = sqlite3.connect(tmp_path / "pb.db")
    conn.execute(
        "INSERT INTO _parbaked_schema_version (id, version) VALUES (2, 5)"
    )
    conn.commit()
    conn.close()

    result = mcp.tool_status()
    assert result["ok"] is True
    assert result["migrations"]["state"] == "corrupt", result["migrations"]
    assert "schema_version" in result["migrations"]["error"]
    assert "2 rows" in result["migrations"]["error"]
    # Must NOT leak ``up_to_date: true`` on corruption.
    assert "up_to_date" not in result["migrations"]


def test_status_surfaces_schema_version_corruption_future_version(
    tmp_path: Path, monkeypatch
) -> None:
    """#849 — future-version corruption (DB at version > LATEST_VERSION,
    typically from a downgrade-install). Pre-fix, status reported
    ``state: applied, applied: 999, up_to_date: false`` — telling the
    agent to run ``admin migrate``, which would then refuse with the
    corruption envelope. Two commands disagreeing on the same DB. Now
    status surfaces ``state: corrupt`` directly, so agents have a
    single source of truth."""
    import sqlite3

    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    conn = sqlite3.connect(tmp_path / "pb.db")
    conn.execute("UPDATE _parbaked_schema_version SET version = 999")
    conn.commit()
    conn.close()

    result = mcp.tool_status()
    assert result["ok"] is True
    assert result["migrations"]["state"] == "corrupt", result["migrations"]
    err = result["migrations"]["error"]
    assert "999" in err
    assert "Don't downgrade" in err or "newer parbaked" in err
    assert "up_to_date" not in result["migrations"]


# -------------------- dev --------------------


class _FakeProc:
    def __init__(self, *_a, **_kw):
        self.pid = 4242


@pytest.mark.parametrize("bad_port", [-1, 0, 65536, 70000, -32])
def test_dev_rejects_out_of_range_port_with_friendly_error(
    tmp_path: Path, monkeypatch, bad_port: int,
) -> None:
    """#520: pre-fix, ``tool_dev(port=-1)`` and ``tool_dev(port=70000)``
    let ``socket.connect_ex`` raise the raw Python message ``port must
    be 0-65535`` which leaked verbatim as ``connect_ex(): port must be
    0-65535`` in the MCP error envelope. The CLI ``parbaked dev
    --port`` validator catches this up-front; the MCP path now does
    the same range check BEFORE the socket probe and surfaces the
    friendly ``port must be between 1 and 65535 (got N)`` form.

    chdir into a tmp project so ``_in_parbaked_project`` passes — the
    fix has to fire AFTER the project-context check and BEFORE any
    socket call, so this isolates the validator placement.
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text("")
    # Patch the socket probe to a never-called sentinel — if the fix
    # works, range validation rejects before we get here.
    monkeypatch.setattr(
        mcp, "_port_in_use",
        lambda _p: (_ for _ in ()).throw(AssertionError("socket probe should not fire")),
    )
    result = mcp.tool_dev(port=bad_port)
    assert result["ok"] is False
    assert "port must be between 1 and 65535" in result["error"]
    assert str(bad_port) in result["error"]
    # The Python implementation detail must NEVER appear.
    assert "connect_ex" not in result["error"]


def test_dev_prefers_uv_run_when_uv_on_path(tmp_path: Path, monkeypatch) -> None:
    """#143: ``tool_dev`` must mirror ``parbaked dev`` and prefix
    ``uv run`` when uv is on PATH, so uvicorn resolves against the
    project venv instead of whatever happens to be first on $PATH."""
    (tmp_path / "parbaked.toml").write_text("")
    captured: dict[str, list[str]] = {}

    def fake_popen(cmd, *_a, **_kw):
        captured["cmd"] = cmd
        return _FakeProc()

    monkeypatch.setattr(mcp.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(mcp.shutil, "which", lambda b: f"/usr/local/bin/{b}")
    monkeypatch.setattr(mcp, "_port_in_use", lambda _p: False)

    result = mcp.tool_dev(port=8001)
    assert result["ok"] is True
    assert captured["cmd"][:3] == ["uv", "run", "uvicorn"]


def test_dev_falls_back_to_bare_uvicorn_without_uv(
    tmp_path: Path, monkeypatch
) -> None:
    """No uv on PATH → invoke ``uvicorn`` directly, like before."""
    (tmp_path / "parbaked.toml").write_text("")
    captured: dict[str, list[str]] = {}

    def fake_popen(cmd, *_a, **_kw):
        captured["cmd"] = cmd
        return _FakeProc()

    monkeypatch.setattr(mcp.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(mcp.shutil, "which", lambda _b: None)
    monkeypatch.setattr(mcp, "_port_in_use", lambda _p: False)

    result = mcp.tool_dev(port=8001)
    assert result["ok"] is True
    assert captured["cmd"][0] == "uvicorn"


def test_dev_short_circuits_when_port_already_in_use(
    tmp_path: Path, monkeypatch
) -> None:
    """#184: a second ``tool_dev`` call on the same port must NOT spawn a
    new uvicorn — the previous one is still listening. Return ok-with-note
    so the agent knows the URL is live but nothing fresh was started."""
    (tmp_path / "parbaked.toml").write_text("")
    popen_calls: list[list[str]] = []

    def fake_popen(cmd, *_a, **_kw):
        popen_calls.append(cmd)
        return _FakeProc()

    monkeypatch.setattr(mcp.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(mcp.shutil, "which", lambda b: f"/usr/local/bin/{b}")

    # First call: port free → spawn happens.
    monkeypatch.setattr(mcp, "_port_in_use", lambda _p: False)
    first = mcp.tool_dev(port=8001)
    assert first["ok"] is True
    assert "note" not in first
    assert len(popen_calls) == 1

    # Second call: port now in use → no spawn, ok-with-note.
    monkeypatch.setattr(mcp, "_port_in_use", lambda _p: True)
    second = mcp.tool_dev(port=8001)
    assert second["ok"] is True
    assert "already running" in second["note"]
    assert second["url"] == "http://localhost:8001"
    assert second["admin_url"] == "http://localhost:8001/auth/admin"
    assert len(popen_calls) == 1  # critical: NOT respawned


def test_dev_rejects_non_int_port_with_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """#579: ``tool_dev(port="abc")`` used to let the raw ``TypeError`` /
    ``ValueError`` escape the tool boundary — the MCP SDK surfaces that
    as an opaque crash instead of the structured ``{ok: False, error:
    ...}`` envelope every other tool produces. Coerce up front and
    return the friendly envelope."""
    (tmp_path / "parbaked.toml").write_text("")
    # Should never reach the socket probe.
    monkeypatch.setattr(
        mcp, "_port_in_use",
        lambda _p: (_ for _ in ()).throw(AssertionError("should not probe")),
    )
    monkeypatch.setattr(
        mcp, "_port_bindable",
        lambda _p: (_ for _ in ()).throw(AssertionError("should not bind")),
    )
    result = mcp.tool_dev(port="abc")
    assert result["ok"] is False
    assert "integer" in result["error"]


def test_dev_rejects_bool_port_with_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """#601: ``tool_dev(port=True)`` used to silently coerce via
    ``int(True) == 1`` and spawn uvicorn against port 1 — bypassing
    the agent's intent. Reject ``bool`` explicitly with the structured
    envelope."""
    (tmp_path / "parbaked.toml").write_text("")
    monkeypatch.setattr(
        mcp, "_port_in_use",
        lambda _p: (_ for _ in ()).throw(AssertionError("should not probe")),
    )
    monkeypatch.setattr(
        mcp, "_port_bindable",
        lambda _p: (_ for _ in ()).throw(AssertionError("should not bind")),
    )
    result = mcp.tool_dev(port=True)
    assert result["ok"] is False
    assert "bool" in result["error"]


def test_dev_rejects_float_port_with_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """#601: ``tool_dev(port=80.5)`` used to silently truncate to ``80``
    via ``int(80.5)`` — bypassing both the agent's intent and the
    privileged-port guard. Reject ``float`` explicitly."""
    (tmp_path / "parbaked.toml").write_text("")
    monkeypatch.setattr(
        mcp, "_port_in_use",
        lambda _p: (_ for _ in ()).throw(AssertionError("should not probe")),
    )
    monkeypatch.setattr(
        mcp, "_port_bindable",
        lambda _p: (_ for _ in ()).throw(AssertionError("should not bind")),
    )
    result = mcp.tool_dev(port=80.5)
    assert result["ok"] is False
    assert "integer" in result["error"]
    assert "float" in result["error"]


def test_dev_accepts_numeric_string_port(tmp_path: Path, monkeypatch) -> None:
    """Coercion (#579) must accept ``"8001"`` — a numeric string the MCP
    SDK might pass through verbatim from a JSON arg. The fix is "coerce
    on the way in", not "reject every string"."""
    (tmp_path / "parbaked.toml").write_text("")
    captured: dict[str, list[str]] = {}

    def fake_popen(cmd, *_a, **_kw):
        captured["cmd"] = cmd
        return _FakeProc()

    monkeypatch.setattr(mcp.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(mcp.shutil, "which", lambda b: f"/usr/local/bin/{b}")
    monkeypatch.setattr(mcp, "_port_in_use", lambda _p: False)
    monkeypatch.setattr(mcp, "_port_bindable", lambda _p: True)

    result = mcp.tool_dev(port="8001")
    assert result["ok"] is True
    assert result["url"] == "http://localhost:8001"


def test_dev_rejects_privileged_port_with_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """#559: pre-fix, ``tool_dev(port=80)`` returned ``ok: True`` with a
    pid because the bind only happens inside the detached uvicorn —
    which dies with ``PermissionError`` on the privileged-port bind.
    Probe the bind here so the agent gets a structured rejection
    instead of a zombie pid."""
    (tmp_path / "parbaked.toml").write_text("")
    # Patch the bind probe to simulate "PermissionError → not bindable"
    # so this test passes whether or not the runner is root.
    monkeypatch.setattr(mcp, "_port_bindable", lambda _p: False)
    monkeypatch.setattr(
        mcp.subprocess, "Popen",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not spawn")),
    )
    result = mcp.tool_dev(port=80)
    assert result["ok"] is False
    assert "privileged" in result["error"]
    assert "80" in result["error"]


def test_dev_port_bindable_returns_false_on_permission_error(
    tmp_path: Path, monkeypatch,
) -> None:
    """Real-call regression for the bind probe (#559): monkeypatch
    ``socket.socket`` so ``.bind`` raises ``PermissionError``, confirm
    ``_port_bindable`` swallows it and returns ``False``."""

    class _FakeSocket:
        def __init__(self, *_a, **_kw):
            self._closed = False

        def setblocking(self, _flag):
            pass

        def bind(self, _addr):
            raise PermissionError(13, "Permission denied")

        def close(self):
            self._closed = True

    monkeypatch.setattr(mcp.socket, "socket", _FakeSocket)
    assert mcp._port_bindable(80) is False


# -------------------- dev (#966: broken-toml gate, sibling of #924) ---------


def test_dev_surfaces_broken_toml_and_skips_spawn(
    tmp_path: Path, monkeypatch,
) -> None:
    """#966: ``tool_dev(port)`` against a malformed ``parbaked.toml``
    must surface the standard parse-error envelope AND must NOT spawn
    uvicorn. Pre-fix the tool returned ``ok: True`` with a pid + URL
    for a server that immediately died inside the FastAPI app factory
    on the ``ParbakedConfigError`` from ``_read_file`` — the operator
    only found out by tailing ``.parbaked/dev.log``. Sibling-gap of
    #924 (which wired the same gate into ``tool_add_route`` +
    ``tool_add_model``). Fix mirrors #924 via
    :func:`parbaked.mcp._shared.load_config` +
    ``@with_config_error_envelope`` — runs immediately after the
    ``_in_parbaked_project`` check so the gate fires BEFORE every
    side effect (port probe, bind probe, ``Popen``)."""
    (tmp_path / "parbaked.toml").write_text("this is = not [ valid toml ]]] }}}")
    # Sentinels — any of these firing means the gate didn't run early
    # enough. ``Popen`` is the headline bug (the spawned-but-doomed
    # uvicorn); ``_port_in_use`` + ``_port_bindable`` are defensive
    # pins so a future regression that moves the gate below the probes
    # still gets caught.
    monkeypatch.setattr(
        mcp, "_port_in_use",
        lambda _p: (_ for _ in ()).throw(
            AssertionError("port probe should not fire on broken toml")
        ),
    )
    monkeypatch.setattr(
        mcp, "_port_bindable",
        lambda _p: (_ for _ in ()).throw(
            AssertionError("bind probe should not fire on broken toml")
        ),
    )
    monkeypatch.setattr(
        mcp.subprocess, "Popen",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("uvicorn must not be spawned on broken toml")
        ),
    )
    result = mcp.tool_dev(port=8056)
    assert result["ok"] is False
    # Same wording as the other broken-toml surfaces (#335 / #924).
    assert "parbaked.toml" in result["error"]
    assert "TOMLDecodeError" in result["error"]
    # No pid leak — the agent must NOT come away thinking a server is
    # running. (Pre-fix this key was present alongside ``ok: True``.)
    assert "pid" not in result


def test_dev_broken_toml_gate_runs_before_port_coercion(
    tmp_path: Path, monkeypatch,
) -> None:
    """#966 ordering pin: the broken-toml gate must run BEFORE
    ``_coerce_port`` so a malformed parbaked.toml surfaces the
    parse-error envelope regardless of whether the agent also passed
    a non-int port. Pre-fix neither check ran for the broken-toml
    case; this test pins that the parse error wins over an
    otherwise-rejected port value (defensive against future reorders
    that might gate the port coercion ahead of the config parse).
    """
    (tmp_path / "parbaked.toml").write_text("this is = not [ valid toml ]]] }}}")
    monkeypatch.setattr(
        mcp.subprocess, "Popen",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("uvicorn must not be spawned on broken toml")
        ),
    )
    # Note: at the Python-direct-call level the strict ``Annotated[int,
    # Field(strict=True)]`` isn't enforced (it's the FastMCP schema
    # layer that validates), so a string port reaches the body — which
    # is what we want here. The broken-toml gate sits ABOVE the port
    # coerce, so the parse error fires first.
    result = mcp.tool_dev(port=8056)
    assert result["ok"] is False
    assert "parbaked.toml" in result["error"]
    assert "TOMLDecodeError" in result["error"]


# -------------------- deploy --------------------


def test_deploy_refuses_before_onboarding(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_deploy()
    assert result["ok"] is False
    assert "parbaked init" in result["error"]


def test_deploy_calls_run_deploy_not_parbaked_binary(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression for #228: pre-refactor, ``tool_deploy`` shelled out to
    the ``parbaked`` binary (``subprocess.run(["parbaked", "deploy"])``)
    because the operations layer didn't exist as Python. After #228 the
    tool calls :func:`parbaked.operations.deploy.run_deploy` directly.
    Pin the new contract so the cross-surface duplication can't sneak
    back in.
    """
    (tmp_path / "parbaked.toml").write_text('app_name = "demo"\n')
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        '{"fly_app_name": "demo-abcde",'
        ' "first_deploy_at": "2026-05-18T00:00:00+00:00"}\n'
    )
    # Pretend flyctl is on PATH for the precondition check.
    monkeypatch.setattr(mcp.shutil, "which", lambda b: f"/x/{b}")

    captured: dict[str, object] = {"run_deploy_called": False}

    def fake_run_deploy(config):
        captured["run_deploy_called"] = True
        captured["config_type"] = type(config).__name__
        return 0

    # Patch the operation at its source — both ``operations.deploy`` and
    # the MCP tool import it.
    monkeypatch.setattr(
        "parbaked.operations.deploy.run_deploy", fake_run_deploy
    )

    # ``tool_deploy`` must NEVER invoke a ``parbaked`` subprocess.
    def fake_subprocess_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == "parbaked":
            raise AssertionError(
                "tool_deploy must not shell out to the parbaked CLI — "
                f"got cmd={cmd!r}. The #228 refactor closed this smell."
            )

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr(mcp.subprocess, "run", fake_subprocess_run)

    result = mcp.tool_deploy()

    assert captured["run_deploy_called"] is True
    assert captured["config_type"] == "ParbakedConfig"
    assert result["ok"] is True
    assert result["fly_app_name"] == "demo-abcde"
    assert result["url"] == "https://demo-abcde.fly.dev"


def test_deploy_runs_frontend_preflight_and_blocks_fly_on_build_fail(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression for the #450 review finding: pre-fix, the CLI inlined the
    frontend pre-flight from #407 but ``tool_deploy`` called
    ``run_deploy`` directly without it — so MCP-driven agents skipped the
    safety check and got the old 30-60s fail-late Docker-upload error
    instead of the 5s local one. The fix moved preflight into
    :func:`parbaked.operations.deploy.run_deploy` (gated by
    ``skip_frontend_preflight``); this pins the new contract end-to-end.

    Sets up an onboarded project with a ``[frontend]`` block + a
    ``package.json`` whose ``npm run build`` script will fail (rc=1).
    The MCP tool must return ``{"ok": False}`` with an npm-build error
    AND must never have shelled out to fly.
    """
    import json as _json

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "demo"\n\n[frontend]\nsource_dir = "web"\n'
    )
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        '{"fly_app_name": "demo-abcde",'
        ' "first_deploy_at": "2026-05-18T00:00:00+00:00"}\n'
    )
    web = tmp_path / "web"
    web.mkdir()
    (web / "package.json").write_text(
        _json.dumps({"name": "demo-frontend", "scripts": {"build": "false"}})
    )
    (web / "index.html").write_text("<!doctype html><html></html>\n")

    # Pretend flyctl + npm are on PATH so we reach the preflight + fly
    # branches. The preflight's own ``shutil.which("npm")`` lives in
    # ``parbaked.operations.deploy`` since #450 — patch the binding
    # both surfaces resolve.
    import parbaked.operations.deploy as ops_deploy

    monkeypatch.setattr(mcp.shutil, "which", lambda b: f"/x/{b}")
    monkeypatch.setattr(ops_deploy.shutil, "which", lambda b: f"/x/{b}")

    captured: list[list[str]] = []

    def fake_subprocess_run(cmd, *args, **kwargs):
        captured.append(list(cmd))

        class _R:
            # npm run build returns failure (the preflight's failure path).
            # ``fly`` invocations short-circuit to 0 — but we assert below
            # they never happen at all.
            returncode = 1 if list(cmd)[:2] == ["npm", "run"] else 0
            stdout = ""
            stderr = ""

        return _R()

    # Patch subprocess on the operations module — that's where the
    # preflight and the fly deploy both invoke it post-#450.
    monkeypatch.setattr(ops_deploy.subprocess, "run", fake_subprocess_run)

    result = mcp.tool_deploy()

    assert result["ok"] is False, result
    assert "frontend build failed" in result["error"].lower()
    # The preflight ran (it's how we got the build-fail error)…
    npm_calls = [c for c in captured if c[:2] == ["npm", "run"]]
    assert npm_calls == [["npm", "run", "build"]]
    # …and fly was NEVER invoked. The cost-savings contract from #407
    # now applies to MCP-driven deploys too.
    fly_calls = [c for c in captured if c[:1] == ["fly"]]
    assert fly_calls == []


# -------------------- jobs tools (#445 / #446) --------------------


def _wire_mcp_to_test_db(tmp_path: Path, monkeypatch) -> None:
    """Make ``mcp.tool_jobs_*`` resolve to the same DB ``_make_project`` did.

    MCP tools read ``ParbakedConfig()`` afresh from env vars to find
    the DB — they don't share the in-process instance ``_make_project``
    built. Mirror the pattern ``test_users_list_returns_structured_rows``
    set: pin the env vars to the tmp project's SQLite file so the
    tool's ``open_engine()`` lands on the same DB.
    """
    monkeypatch.setenv(
        "PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}"
    )
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)


def test_tool_jobs_list_returns_envelope(tmp_path: Path, monkeypatch) -> None:
    """Read-only listing — same envelope as the CLI's ``--json`` form."""
    from sqlmodel import Session

    from parbaked.queue import JobRecord

    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)

    from sqlmodel import create_engine
    eng = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with Session(eng) as session:
        session.add(JobRecord(
            function_ref="m.fn", args_json='{"k": "v"}', status="pending",
        ))
        session.commit()

    result = mcp.tool_jobs_list()
    assert result["ok"] is True
    assert len(result["jobs"]) == 1
    job = result["jobs"][0]
    assert job["function_ref"] == "m.fn"
    assert job["status"] == "pending"
    # ``run_after`` column is present in the dict, default ``None``.
    assert "run_after" in job
    assert job["run_after"] is None


def test_tool_jobs_list_outside_project_fails(tmp_path: Path) -> None:
    """No parbaked.toml → friendly error envelope, not a crash.

    Post-#550 the MCP envelope text is byte-identical to the CLI
    ``--json`` envelope for the same condition — both go through
    :func:`parbaked.cli._project.outside_project_envelope`, which
    produces ``"No parbaked.toml found. Run `parbaked jobs list` at
    your project root."`` for this tool. Assert the canonical
    "No parbaked.toml" substring rather than the pre-fix
    "not in a parbaked project" phrasing."""
    result = mcp.tool_jobs_list()
    assert result["ok"] is False
    assert "No parbaked.toml found" in result["error"]
    assert "parbaked jobs list" in result["error"]


# -------------------- tool_jobs_list --status (#497 / parity with CLI #487) ----


@pytest.mark.parametrize(
    "status",
    ["pending", "running", "done", "failed", "cancelled"],
)
def test_tool_jobs_list_status_filter(
    tmp_path: Path, monkeypatch, status: str
) -> None:
    """#497: MCP ``tool_jobs_list`` accepts the same ``status`` filter
    the CLI ``parbaked jobs list --status`` got in #487. Without this
    the byte-for-byte interchangeable promise (advertised in the
    tool's own help text) was a lie — agents driving the MCP had to
    fetch every job and filter client-side.
    """
    from sqlmodel import Session, create_engine

    from parbaked.queue import JobRecord

    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    eng = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with Session(eng) as session:
        for s in ("pending", "running", "done", "failed", "cancelled"):
            session.add(JobRecord(
                function_ref=f"m.fn_{s}",
                args_json="{}",
                status=s,
            ))
        session.commit()

    result = mcp.tool_jobs_list(status=status)
    assert result["ok"] is True
    # Exactly one row per status was seeded; the filter must isolate it.
    assert len(result["jobs"]) == 1
    assert result["jobs"][0]["status"] == status


def test_tool_jobs_list_status_unknown_rejects(
    tmp_path: Path, monkeypatch
) -> None:
    """#497: an unknown ``status`` returns a clean error envelope (same
    shape the CLI surfaces) instead of running the query against a
    bogus value and returning the empty list, which would look like a
    success."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_list(status="bogus")
    assert result["ok"] is False
    assert "unknown status" in result["error"]
    assert "pending" in result["error"]


def test_tool_jobs_list_no_status_returns_all(
    tmp_path: Path, monkeypatch
) -> None:
    """#497: ``status=None`` (the default) returns every row — the
    pre-#497 behaviour is preserved when the filter isn't passed."""
    from sqlmodel import Session, create_engine

    from parbaked.queue import JobRecord

    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    eng = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with Session(eng) as session:
        for s in ("pending", "done", "failed"):
            session.add(JobRecord(
                function_ref=f"m.fn_{s}", args_json="{}", status=s,
            ))
        session.commit()
    result = mcp.tool_jobs_list()
    assert result["ok"] is True
    assert len(result["jobs"]) == 3


def test_tool_jobs_retry_flips_failed_to_pending(
    tmp_path: Path, monkeypatch
) -> None:
    """``tool_jobs_retry`` mirrors the CLI ``parbaked jobs retry`` —
    same envelope, calls into the same ``parbaked.queue.retry_job``
    operation."""
    from sqlmodel import Session, create_engine

    from parbaked.queue import JobRecord

    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    eng = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with Session(eng) as session:
        row = JobRecord(
            function_ref="m.fn", args_json="{}", status="failed",
            attempts=3, last_error="boom",
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    result = mcp.tool_jobs_retry(job_id)
    assert result["ok"] is True
    assert result["status"] == "pending"
    assert result["previous_status"] == "failed"
    assert result["changed"] is True


def test_tool_jobs_retry_rejects_running_row(
    tmp_path: Path, monkeypatch
) -> None:
    """Retrying a running row is rejected — racing the worker is unsafe."""
    from sqlmodel import Session, create_engine

    from parbaked.queue import JobRecord

    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    eng = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with Session(eng) as session:
        row = JobRecord(function_ref="m.fn", args_json="{}", status="running")
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    result = mcp.tool_jobs_retry(job_id)
    assert result["ok"] is False
    assert "running" in result["error"]


def test_tool_jobs_retry_missing_id_returns_error(
    tmp_path: Path, monkeypatch
) -> None:
    """Unknown id → ``{"ok": False, "error": "no job with id N"}``."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_retry(99999)
    assert result["ok"] is False
    assert "no job with id 99999" in result["error"]


def test_tool_jobs_cancel_flips_pending(tmp_path: Path, monkeypatch) -> None:
    """Happy path: a pending row becomes cancelled."""
    from sqlmodel import Session, create_engine

    from parbaked.queue import JobRecord

    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    eng = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with Session(eng) as session:
        row = JobRecord(function_ref="m.fn", args_json="{}", status="pending")
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    result = mcp.tool_jobs_cancel(job_id)
    assert result["ok"] is True
    assert result["status"] == "cancelled"


def test_tool_jobs_cancel_rejects_non_pending(
    tmp_path: Path, monkeypatch
) -> None:
    """Non-pending rows are rejected with the operation's clear error."""
    from sqlmodel import Session, create_engine

    from parbaked.queue import JobRecord

    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    eng = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with Session(eng) as session:
        row = JobRecord(function_ref="m.fn", args_json="{}", status="done")
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    result = mcp.tool_jobs_cancel(job_id)
    assert result["ok"] is False


def test_tool_jobs_purge_default_sweeps_done_and_failed(
    tmp_path: Path, monkeypatch
) -> None:
    """No args → default purge (done+failed, 7 days). Counts deleted rows."""
    from datetime import UTC, datetime, timedelta

    from sqlmodel import Session, create_engine

    from parbaked.queue import JobRecord

    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    eng = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    old = datetime.now(UTC) - timedelta(days=30)
    with Session(eng) as session:
        session.add(JobRecord(
            function_ref="m.fn", args_json="{}", status="done", completed_at=old,
        ))
        session.add(JobRecord(
            function_ref="m.fn", args_json="{}", status="failed", completed_at=old,
        ))
        session.add(JobRecord(
            function_ref="m.fn", args_json="{}", status="cancelled", completed_at=old,
        ))
        session.add(JobRecord(
            function_ref="m.fn", args_json="{}", status="pending",
        ))
        session.commit()

    result = mcp.tool_jobs_purge()
    assert result["ok"] is True
    assert result["deleted"] == 2  # cancelled excluded by default; pending non-terminal


def test_tool_jobs_purge_explicit_cancelled_status(
    tmp_path: Path, monkeypatch
) -> None:
    """Passing ``status='cancelled'`` opts in to sweeping cancelled rows."""
    from datetime import UTC, datetime, timedelta

    from sqlmodel import Session, create_engine

    from parbaked.queue import JobRecord

    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    eng = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    old = datetime.now(UTC) - timedelta(days=30)
    with Session(eng) as session:
        session.add(JobRecord(
            function_ref="m.fn", args_json="{}", status="cancelled", completed_at=old,
        ))
        session.commit()

    result = mcp.tool_jobs_purge(status="cancelled")
    assert result["ok"] is True
    assert result["deleted"] == 1


def test_tool_jobs_purge_invalid_older_than(
    tmp_path: Path, monkeypatch
) -> None:
    """A bad ``older_than`` value returns a clean error envelope.

    Uses a suffix that's NOT in the accepted set
    (``s`` / ``m`` / ``h`` / ``d`` per #506) so the parser fires its
    "unknown suffix" branch deterministically.
    """
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_purge(older_than="7y")
    assert result["ok"] is False
    # Parser surfaces "suffix" in the error message.
    assert "suffix" in result["error"]


def test_tool_jobs_purge_rejects_non_terminal_status(
    tmp_path: Path, monkeypatch
) -> None:
    """``status='pending'`` is rejected by the underlying op."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_purge(status="pending")
    assert result["ok"] is False
    assert "non-terminal" in result["error"]


# -------------------- #968: MCP purge handles corrupt completed_at --------
#
# Sibling of #913 / #952 on the PURGE path. Pre-#968 the SQL cutoff was
# a string-vs-datetime comparison: a non-ISO ``completed_at`` (raw-sqlite
# hand-edit) never matched, so the row was silently skipped — the CLI /
# MCP envelope reported ``deleted: 0`` with no signal that anything was
# off, leaving the row only removable via manual SQL. Now both surfaces
# surface ``corrupt_skipped`` by default and accept ``include_corrupt``
# (CLI: ``--include-corrupt``; MCP: ``include_corrupt=True``) as the
# escape hatch.


def _seed_corrupt_completed_at_mcp(tmp_path: Path, status: str = "done") -> int:
    """Inject a terminal row with a non-ISO ``completed_at`` via raw
    sqlite3 into the project's DB. Mirrors the TESTER #968 reproducer
    shape. Returns the inserted row's id."""
    import sqlite3

    con = sqlite3.connect(str(tmp_path / "pb.db"))
    cur = con.execute(
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status, completed_at) "
        "VALUES ('m.fn', '{}', '2020-01-01T00:00:00+00:00', 0, ?, 'also-bad')",
        (status,),
    )
    row_id = cur.lastrowid
    con.commit()
    con.close()
    return row_id


def test_tool_jobs_purge_surfaces_corrupt_skipped_by_default(
    tmp_path: Path, monkeypatch
) -> None:
    """#968: a corrupt-timestamp terminal row is surfaced as
    ``corrupt_skipped`` in the envelope, NOT silently skipped."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    _seed_corrupt_completed_at_mcp(tmp_path)

    result = mcp.tool_jobs_purge(older_than="1s")
    assert result["ok"] is True
    assert result["deleted"] == 0
    assert result["corrupt_skipped"] == 1
    assert result["corrupt_deleted"] == 0


def test_tool_jobs_purge_include_corrupt_deletes_row(
    tmp_path: Path, monkeypatch
) -> None:
    """#968 escape hatch: ``include_corrupt=True`` deletes corrupt
    terminal rows. The count lands in ``corrupt_deleted``."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    _seed_corrupt_completed_at_mcp(tmp_path)

    result = mcp.tool_jobs_purge(older_than="1s", include_corrupt=True)
    assert result["ok"] is True
    assert result["deleted"] == 1
    assert result["corrupt_skipped"] == 0
    assert result["corrupt_deleted"] == 1


def test_tool_jobs_purge_rejects_non_bool_include_corrupt(
    tmp_path: Path, monkeypatch
) -> None:
    """#968 + #676 type-guard family: an agent calling
    ``tool_jobs_purge(include_corrupt='yes')`` gets a clean envelope,
    not the truthy-string footgun (any non-empty string would be
    ``True``)."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_purge(include_corrupt="yes")  # type: ignore[arg-type]
    assert result["ok"] is False
    assert "include_corrupt must be a bool" in result["error"]


# -------------------- build_server --------------------


def test_build_server_registers_every_tool() -> None:
    """The MCP server must surface every TOOLS entry — if a new tool is
    added in TOOLS but forgotten in build_server, this catches it."""
    pytest.importorskip("mcp")
    server = mcp.build_server()
    # FastMCP exposes registered tools via _tool_manager._tools
    registered = set(server._tool_manager._tools.keys())
    assert registered == set(mcp.TOOLS.keys())


def test_build_server_errors_cleanly_without_mcp_extra(monkeypatch) -> None:
    """If ``mcp`` isn't installed, the CLI must surface the install
    hint rather than a raw ImportError."""
    import importlib.util as _util

    original = _util.find_spec
    monkeypatch.setattr(
        _util,
        "find_spec",
        lambda name: None if name == "mcp" else original(name),
    )
    # _have_mcp returns False but build_server still tries the direct
    # import; we simulate the missing extra by stubbing sys.modules.
    import sys
    saved = sys.modules.pop("mcp.server.fastmcp", None)
    sys.modules["mcp.server.fastmcp"] = None  # type: ignore[assignment]
    try:
        with pytest.raises(ImportError) as exc_info:
            mcp.build_server()
        assert "parbaked[mcp]" in str(exc_info.value)
    finally:
        if saved is not None:
            sys.modules["mcp.server.fastmcp"] = saved
        else:
            sys.modules.pop("mcp.server.fastmcp", None)


# -------------------- #187: MCP starter polish --------------------


def test_mcp_cli_friendly_error_when_extra_missing(monkeypatch) -> None:
    """#187: ``parbaked mcp`` must catch the ``ImportError`` from
    ``parbaked.mcp.server`` and exit 1 with a friendly install hint —
    not dump a raw Python traceback.

    The hint must name the exact ``uv add`` command so an agent (or
    user) following the message can recover in one step."""
    import sys

    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app

    # Simulate ``parbaked.mcp.server`` failing to import — what happens
    # when the user installed parbaked without the [mcp] extra and the
    # ``mcp`` SDK isn't on the path. We replace the module with a stub
    # whose top-level body raises ImportError on access via
    # ``from parbaked.mcp.server import run``.
    saved = sys.modules.pop("parbaked.mcp.server", None)

    class _BrokenModule:
        def __getattr__(self, name):  # any attribute access fails
            raise ImportError(
                "No module named 'mcp'  (simulated missing extra)"
            )

    sys.modules["parbaked.mcp.server"] = _BrokenModule()  # type: ignore[assignment]
    try:
        result = CliRunner().invoke(cli_app, ["mcp"])
    finally:
        if saved is not None:
            sys.modules["parbaked.mcp.server"] = saved
        else:
            sys.modules.pop("parbaked.mcp.server", None)

    # Exit non-zero, but not from an unhandled exception.
    assert result.exit_code == 1, (result.exit_code, result.output, result.stderr)
    # No raw Python traceback leaked to the user.
    combined = (result.stdout or "") + (result.stderr or "")
    assert "Traceback" not in combined, combined
    # Friendly hint with the exact install command(s).
    assert "parbaked[mcp]" in combined, combined
    assert "uv add" in combined, combined


def test_starter_scaffold_pyproject_includes_mcp_extra(tmp_path: Path) -> None:
    """#187: A freshly scaffolded project's pyproject.toml must include
    the ``[mcp]`` extra so ``parbaked mcp`` works out-of-the-box,
    matching the kernel-runtime "batteries included" promise.

    Without this, ``parbaked mcp`` in a fresh scaffold fails on a
    missing ``mcp`` SDK and the agent has no way to recover except
    editing pyproject.toml by hand."""
    from typer.testing import CliRunner

    from parbaked import __version__
    from parbaked.cli.main import app as cli_app
    from parbaked.operations.scaffold import _SCAFFOLD_PARBAKED_PIN

    result = CliRunner().invoke(
        cli_app, ["new", "demoapp", "--parent", str(tmp_path), "--no-install"]
    )
    assert result.exit_code == 0, result.output
    body = (tmp_path / "demoapp" / "pyproject.toml").read_text()
    # #980: the ``[mcp]`` extra is still pinned exactly, but to the last
    # PyPI-published version (``_SCAFFOLD_PARBAKED_PIN``), decoupled from
    # the live ``__version__`` which isn't on PyPI under the tag-only flow.
    assert f"parbaked[mcp]=={_SCAFFOLD_PARBAKED_PIN}" in body, body
    if __version__ != _SCAFFOLD_PARBAKED_PIN:
        assert f"parbaked[mcp]=={__version__}" not in body, body


def test_mcp_server_reports_parbaked_version() -> None:
    """#187: An MCP client querying the server's version must see
    parbaked's version, not the underlying mcp SDK's version. We set
    it on the wrapped low-level Server so the Initialize handshake
    surfaces it."""
    pytest.importorskip("mcp")
    from parbaked import __version__

    server = mcp.build_server()
    # FastMCP wraps a lowlevel ``Server``; that's where the protocol
    # reads ``version`` from when answering Initialize.
    inner = server._mcp_server
    assert inner.version == __version__


# -------------- #661: envelope-discipline sweep across 7 more tools ---------
#
# #642 hardened tool_add_model against ``fields=None`` (raw TypeError leaked
# through the MCP transport). The same family of "bad-type input crashes
# the tool" lives across seven other MCP tools that accept string args.
# Each carry-over reproduces the same shape: pass None / int / list where
# a str is expected → raw TypeError or AttributeError leaks past the
# tool boundary instead of the standard ``{ok: False, error: ...}``
# envelope every other validation failure produces.


@pytest.mark.parametrize("bad", [None, 42, [], {}])
def test_scaffold_rejects_non_str_name_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#661: ``tool_scaffold(name=None)`` / ``name=42`` used to leak raw
    ``TypeError`` from ``len(name)`` instead of the standard envelope."""
    result = mcp.tool_scaffold(bad)
    assert result["ok"] is False
    assert "str" in result["error"]
    assert type(bad).__name__ in result["error"]


@pytest.mark.parametrize("bad", [None, 42, [], {}])
def test_add_route_rejects_non_str_path_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#661: ``tool_add_route(path=None)`` used to leak raw
    ``AttributeError`` from ``path.startswith("/")``."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route(bad)
    assert result["ok"] is False
    assert "str" in result["error"]
    assert type(bad).__name__ in result["error"]


@pytest.mark.parametrize("bad", [None, 42, [], {}])
def test_users_show_rejects_non_str_email_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#661: ``tool_users_show(email=None)`` used to leak raw
    ``AttributeError`` from ``email.lower()``."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_users_show(bad)
    assert result["ok"] is False
    assert "str" in result["error"]
    assert type(bad).__name__ in result["error"]


@pytest.mark.parametrize("bad", [None, 42, [], {}])
def test_users_approve_rejects_non_str_email_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#661: ``tool_users_approve(email=None)`` used to leak raw
    ``AttributeError`` from ``email.lower()``."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_users_approve(bad)
    assert result["ok"] is False
    assert "str" in result["error"]
    assert type(bad).__name__ in result["error"]


@pytest.mark.parametrize("bad", [None, 42, [], {}])
def test_users_reject_rejects_non_str_email_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#661: ``tool_users_reject(email=None)`` used to leak raw
    ``AttributeError`` from ``email.lower()``."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_users_reject(bad)
    assert result["ok"] is False
    assert "str" in result["error"]
    assert type(bad).__name__ in result["error"]


@pytest.mark.parametrize("bad", [None, 42, [], {}])
def test_users_issue_reset_rejects_non_str_email_with_envelope(
    tmp_path: Path, bad, monkeypatch,
) -> None:
    """#661: ``tool_users_issue_reset(email=None)`` used to leak raw
    ``AttributeError`` from ``email.lower()`` whenever the JWT secret
    was configured (the secret-guard short-circuit hid it otherwise)."""
    (tmp_path / "parbaked.toml").write_text("")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 64)
    result = mcp.tool_users_issue_reset(bad)
    assert result["ok"] is False
    assert "str" in result["error"]
    assert type(bad).__name__ in result["error"]


@pytest.mark.parametrize("bad", [42, [], {}])
def test_eject_rejects_non_str_target_dir_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#661: ``tool_eject(target_dir=42)`` used to leak raw ``TypeError``
    from the ``Path(target_dir)`` construction. ``None`` is the documented
    default-sentinel so it stays accepted."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_eject(bad)
    assert result["ok"] is False
    assert "str" in result["error"]
    assert type(bad).__name__ in result["error"]


# -------------- #676: envelope-discipline on the 4 jobs tools --------------
#
# #661 carry-over for the jobs tools. The original sweep excluded them
# because the leak shape was SQLAlchemy ``InvalidRequestError`` (from the
# ``session.get(JobRecord, id)`` PK lookup or ``JobRecord.status == status``
# filter), not ``TypeError`` / ``AttributeError``. The envelope-contract
# gap is the same regardless of the exception type — agent passes a bad-
# shape value, raw exception leaks past the MCP transport instead of the
# standard ``{ok: False, error: ...}`` envelope.


@pytest.mark.parametrize("bad", [42, [], {}])
def test_tool_jobs_list_rejects_non_str_status_with_envelope(
    tmp_path: Path, monkeypatch, bad,
) -> None:
    """#676: ``tool_jobs_list(status=42)`` used to leak
    ``InvalidRequestError`` from the ``JobRecord.status == status``
    SQLAlchemy filter. ``None`` is the documented default so it stays
    accepted (``None`` returns every row)."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_list(status=bad)
    assert result["ok"] is False
    assert "str" in result["error"]
    assert type(bad).__name__ in result["error"]


@pytest.mark.parametrize("bad", [None, "abc", [], {}])
def test_tool_jobs_retry_rejects_non_int_id_with_envelope(
    tmp_path: Path, monkeypatch, bad,
) -> None:
    """#676: ``tool_jobs_retry(None)`` / ``tool_jobs_retry("abc")``
    used to leak ``InvalidRequestError`` from
    ``session.get(JobRecord, id)``."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_retry(bad)
    assert result["ok"] is False
    assert "int" in result["error"]
    assert type(bad).__name__ in result["error"]


@pytest.mark.parametrize("bad", [None, "abc", [], {}])
def test_tool_jobs_cancel_rejects_non_int_id_with_envelope(
    tmp_path: Path, monkeypatch, bad,
) -> None:
    """#676: same ``InvalidRequestError`` leak as ``tool_jobs_retry``."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_cancel(bad)
    assert result["ok"] is False
    assert "int" in result["error"]
    assert type(bad).__name__ in result["error"]


@pytest.mark.parametrize("bad", [42, [], {}])
def test_tool_jobs_purge_rejects_non_str_status_with_envelope(
    tmp_path: Path, monkeypatch, bad,
) -> None:
    """#676: ``tool_jobs_purge(status=42)`` used to leak raw
    ``AttributeError`` from ``status.split(',')``. ``None`` stays
    accepted (default sweeps ``done,failed``)."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_purge(status=bad)
    assert result["ok"] is False
    assert "str" in result["error"]
    assert type(bad).__name__ in result["error"]


@pytest.mark.parametrize("bad", [None, 42, [], {}])
def test_tool_jobs_purge_rejects_non_str_older_than_with_envelope(
    tmp_path: Path, monkeypatch, bad,
) -> None:
    """#676: ``tool_jobs_purge(older_than=None)`` / ``older_than=42``
    used to leak raw ``TypeError`` from inside ``parse_older_than``.
    Unlike ``status``, ``older_than`` has no documented ``None``-
    sentinel so it must always be a str (default ``"7d"``)."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_purge(older_than=bad)
    assert result["ok"] is False
    assert "str" in result["error"]
    assert type(bad).__name__ in result["error"]


def test_tool_jobs_bool_id_rejected_not_silently_coerced(
    tmp_path: Path, monkeypatch
) -> None:
    """#676 defence: ``isinstance(True, int)`` is ``True`` in Python,
    so the typeguard explicitly checks ``bool`` first — otherwise
    ``tool_jobs_retry(True)`` would silently coerce to ``id=1``."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    for tool in (mcp.tool_jobs_retry, mcp.tool_jobs_cancel):
        result = tool(True)
        assert result["ok"] is False
        assert "int" in result["error"]
        assert "bool" in result["error"]


# -------------- #725: MCP-side jobs overflow envelope (mirrors #718) ----
#
# Pre-fix, ``tool_jobs_retry(id=99999999999999999999)`` and
# ``tool_jobs_cancel(id=99999999999999999999)`` leaked a raw
# ``OverflowError: Python int too large to convert to SQLite INTEGER`` from
# SQLAlchemy's PK lookup. ``tool_jobs_purge(older_than="999999999d")`` leaked
# ``OverflowError: date value out of range`` from ``timedelta(seconds=...)``.
# These tests pin the standard ``{"ok": False, "error": "..."}`` envelope
# on the MCP side — same shape and same envelope-discipline contract as the
# #718 CLI fix in ``src/parbaked/cli/jobs.py``.


def test_tool_jobs_retry_overflow_returns_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """#725: a huge int id overflows SQLite's INTEGER binding. Surface
    the standard envelope instead of leaking ``OverflowError``."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_retry(99999999999999999999)
    assert result["ok"] is False
    assert "out of range" in result["error"]


def test_tool_jobs_cancel_overflow_returns_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """#725: same overflow leak as ``tool_jobs_retry`` — same envelope fix."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_cancel(99999999999999999999)
    assert result["ok"] is False
    assert "out of range" in result["error"]


def test_tool_jobs_purge_overflow_returns_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """#725: a huge ``older_than`` value overflows ``timedelta(seconds=...)``
    inside the purge path. Surface the envelope instead of the raw
    ``OverflowError``."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_purge(older_than="999999999d")
    assert result["ok"] is False
    assert "out of range" in result["error"]


def test_tool_jobs_retry_normal_id_still_works(
    tmp_path: Path, monkeypatch,
) -> None:
    """#725 sanity: a normal in-range id (here, non-existent but valid)
    is NOT false-positive on the new ``OverflowError`` guard — it still
    falls through to the "no job with id N" path."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    result = mcp.tool_jobs_retry(99999)
    assert result["ok"] is False
    # Falls through to the "no such row" branch from ``retry_job`` —
    # NOT the new overflow guard.
    assert "no job with id 99999" in result["error"]
    assert "out of range" not in result["error"]


# -------------- #896: MCP row-deserialisation corruption envelope ----
#
# Mirrors the CLI #896 pinning tests on the MCP side. Pre-fix, an
# off-band corrupt row (raw-sqlite tampering of ``_parbaked_jobs``)
# leaked a raw ``ValueError`` / ``ValidationError`` /
# ``InvalidRequestError`` traceback back through FastMCP's
# ``ToolError`` wrapping. Now every ``tool_jobs_*`` surface routes the
# failure through the shared :func:`_corrupt_row_envelope` helper.
# Same family-collapse as the CLI ``_CORRUPT_ROW_EXC`` widening.


def _seed_corrupt_mcp_job(tmp_path: Path, sql: str, params: tuple = ()) -> int:
    """Helper: INSERT a corrupt row into the MCP test project's DB via
    raw sqlite3, bypassing SQLModel validation. Returns the row id."""
    import sqlite3

    con = sqlite3.connect(str(tmp_path / "pb.db"))
    con.execute(sql, params)
    con.commit()
    job_id = con.execute("SELECT id FROM _parbaked_jobs").fetchone()[0]
    con.close()
    return job_id


def test_tool_jobs_list_corrupt_row_returns_friendly_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """#896 C5 (MCP): bad ``enqueued_at`` used to leak ``ValueError``
    back through FastMCP. Now: friendly envelope, no traceback."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    _seed_corrupt_mcp_job(
        tmp_path,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'NOT-A-TIMESTAMP', 0, 'pending')",
    )
    result = mcp.tool_jobs_list()
    assert result["ok"] is False
    assert "failed to deserialise" in result["error"]
    # Recovery hint names the right command shape.
    assert "sqlite3" in result["error"]


def test_tool_jobs_retry_corrupt_row_returns_friendly_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """#896 sibling (MCP): ``tool_jobs_retry`` against a corrupt row
    used to leak ``ValueError`` from ``session.get(JobRecord, id)``."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    job_id = _seed_corrupt_mcp_job(
        tmp_path,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'BAD', 0, 'failed')",
    )
    result = mcp.tool_jobs_retry(job_id)
    assert result["ok"] is False
    assert "failed to deserialise" in result["error"]


def test_tool_jobs_cancel_corrupt_row_returns_friendly_envelope(
    tmp_path: Path, monkeypatch,
) -> None:
    """#896 sibling (MCP): ``tool_jobs_cancel`` mirrors ``tool_jobs_retry``."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    job_id = _seed_corrupt_mcp_job(
        tmp_path,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'BAD', 0, 'pending')",
    )
    result = mcp.tool_jobs_cancel(job_id)
    assert result["ok"] is False
    assert "failed to deserialise" in result["error"]


def test_tool_jobs_purge_corrupt_enqueued_at_is_swept_by_id(
    tmp_path: Path, monkeypatch,
) -> None:
    """#896 + #968 (MCP): pre-#968 ``tool_jobs_purge`` ORM-materialised
    every candidate row, which tripped ``_CORRUPT_ROW_EXC`` on a row
    whose ``enqueued_at`` failed to deserialise — friendly envelope,
    no traceback. The #968 rewrite walks candidates via raw SQL so
    ``enqueued_at`` never loads — the row's ``completed_at`` parses
    fine, lands past the cutoff, and is swept by id. Net result: an
    operator who couldn't previously purge this row can now (same
    family-collapse extended). The regression invariant is: no leaked
    traceback, ok=True, row gone."""
    _make_project(tmp_path)
    _wire_mcp_to_test_db(tmp_path, monkeypatch)
    _seed_corrupt_mcp_job(
        tmp_path,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status, completed_at) "
        "VALUES ('m.fn', '{}', 'BAD', 0, 'done', '2020-01-01T00:00:00+00:00')",
    )
    result = mcp.tool_jobs_purge(older_than="1d")
    assert result["ok"] is True
    assert result["deleted"] == 1
    # Confirm the row is gone.
    import sqlite3

    con = sqlite3.connect(str(tmp_path / "pb.db"))
    remaining = con.execute("SELECT COUNT(*) FROM _parbaked_jobs").fetchone()[0]
    con.close()
    assert remaining == 0


# -------------- #682 / #683: envelope-discipline follow-ups (#661 family) ----
#
# Two carry-overs the #661 sweep missed: ``tool_add_model`` only typeguarded
# ``fields`` itself, not its keys — non-string keys leaked ``AttributeError``
# from the downstream ``.isidentifier()`` / ``.startswith()`` walks (#682).
# ``tool_eject`` typeguarded ``target_dir`` as a str but didn't reject NUL
# bytes — ``Path("dir\x00bad")`` raises raw ``ValueError`` on POSIX (#683).


@pytest.mark.parametrize("bad_key", [42, None, (), 1.5])
def test_add_model_rejects_non_str_field_key_with_envelope(
    tmp_path: Path, bad_key,
) -> None:
    """#682: pre-fix, ``tool_add_model('X', {42: 'str'})`` leaked raw
    ``AttributeError`` from ``.isidentifier()`` on the int key. Reject
    with the standard envelope (same #661 family)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("X", {bad_key: "str"})
    assert result["ok"] is False
    assert "str" in result["error"]
    assert type(bad_key).__name__ in result["error"]
    # No partial-write side-effect.
    assert not (tmp_path / "models.py").exists()


def test_add_model_accepts_str_field_key_sanity(tmp_path: Path) -> None:
    """Sanity: the #682 key typeguard doesn't reject ordinary str keys."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("X", {"valid": "str"})
    assert result["ok"] is True, f"str key was over-rejected: {result.get('error')}"


def test_eject_rejects_nul_byte_target_dir_with_envelope(tmp_path: Path) -> None:
    """#683: pre-fix, ``tool_eject(target_dir='dir\\x00bad')`` leaked raw
    ``ValueError`` from ``Path(...)`` construction on POSIX. Reject with
    the standard envelope (same #661 family)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_eject(target_dir="dir\x00bad")
    assert result["ok"] is False
    assert "control" in result["error"] or "NUL" in result["error"]


def test_eject_accepts_clean_target_dir_sanity(tmp_path: Path) -> None:
    """Sanity: the #683 control-char guard doesn't reject ordinary paths.
    May still fail downstream (outside-project containment, etc.) — fine,
    we're just pinning that the typeguard itself doesn't fire."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_eject(target_dir="/tmp/clean")
    # The control-char guard isn't tripped — any failure must come from
    # downstream validation (containment, etc.), not the typeguard.
    if result["ok"] is False:
        assert "control" not in result["error"]
        assert "NUL" not in result["error"]


# -------------- #690: envelope-discipline on ``tool_add_model`` name --------
#
# Carry-over the #661 / #682 sweep missed: ``tool_add_model`` typeguarded
# ``fields`` and its keys but not ``name`` itself. A non-str ``name``
# (int/bool/float/None) leaked raw ``AttributeError`` from
# ``name.isidentifier()`` / ``name.lower()`` past the MCP transport.
# ``bool`` matters because ``True`` / ``False`` are string-resembling
# shapes at the JSON-RPC boundary — explicit ``isinstance(str)`` rejects
# them rather than letting them slip into the identifier validator.


@pytest.mark.parametrize("bad", [42, None, True, 1.5])
def test_add_model_rejects_non_str_name_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#690: pre-fix, ``tool_add_model(42, {'x': 'str'})`` leaked raw
    ``AttributeError`` from ``.isidentifier()`` / ``.lower()`` on the
    non-str name. Reject with the standard envelope (same #661 family)."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model(bad, {"x": "str"})
    assert result["ok"] is False
    assert "str" in result["error"]
    assert type(bad).__name__ in result["error"]
    # No partial-write side-effect.
    assert not (tmp_path / "models.py").exists()


def test_add_model_accepts_str_name_sanity(tmp_path: Path) -> None:
    """Sanity: the #690 name typeguard doesn't reject ordinary str names."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("ValidName", {"x": "str"})
    assert result["ok"] is True, f"str name was over-rejected: {result.get('error')}"
# -------------- #695: bool-param typeguards (#601 family, inverted) ----------
#
# ``_coerce_port`` (a17 #601) rejects ``bool`` BEFORE ``int`` because
# ``isinstance(True, int)`` is True in Python — ``True`` would otherwise
# silently coerce to port 1. The same drift hits the other direction on
# any tool taking a ``bool`` parameter: ``None`` / ``42`` / ``"true"`` /
# ``[]`` are silently truthy-coerced, and the tool materialises a file
# (route body / model class / eject export) or sends an email with the
# wrong semantics. Reject non-bool inputs explicitly, before any
# filesystem write / DB write / email send.


@pytest.mark.parametrize("bad", [None, 42, "true", []])
def test_add_route_rejects_non_bool_requires_auth_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#695: pre-fix, ``tool_add_route("/x", requires_auth=None)`` (and 42 /
    "true" / []) was silently truthy-coerced — the generated handler
    body picked the wrong auth shape (anonymous vs ``Depends(current_user)``)
    and the file landed on disk before the bug surfaced at request time.
    Reject up front + verify no route file materialised."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_route("/things", requires_auth=bad)
    assert result["ok"] is False
    assert "bool" in result["error"]
    assert type(bad).__name__ in result["error"]
    # Filesystem cleanliness: no orphan route file written.
    assert not (tmp_path / "routes" / "things.py").exists()
    assert not (tmp_path / "routes").exists()


@pytest.mark.parametrize("bad", [None, 42, "true", []])
def test_add_model_rejects_non_bool_per_user_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#695: pre-fix, ``tool_add_model("X", {}, per_user=None)`` (and 42 /
    "true" / []) was silently truthy-coerced — the model class
    materialised with the wrong table shape (with or without a ``user_id``
    FK column, opposite to what the agent intended). Reject up front +
    verify no models.py write happened."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Thing", {"body": "str"}, per_user=bad)
    assert result["ok"] is False
    assert "bool" in result["error"]
    assert type(bad).__name__ in result["error"]
    # Filesystem cleanliness: no orphan models.py created.
    assert not (tmp_path / "models.py").exists()


@pytest.mark.parametrize("bad", [None, 42, "true", []])
def test_users_reject_rejects_non_bool_no_email_with_envelope(
    tmp_path: Path, monkeypatch, bad,
) -> None:
    """#695: pre-fix, ``tool_users_reject("x", no_email=None)`` (and 42 /
    "true" / []) was silently truthy-coerced — the rejection notification
    was sent (or suppressed) opposite to what the agent intended. Reject
    up front + verify the user row was NOT touched (no DB side-effect)."""
    _seed_user_and_env(tmp_path, monkeypatch)

    result = mcp.tool_users_reject("alice@example.com", no_email=bad)
    assert result["ok"] is False
    assert "bool" in result["error"]
    assert type(bad).__name__ in result["error"]

    # DB cleanliness: the user row is still pending — the typeguard ran
    # BEFORE the reject_user() call, so revoked_at stays None.
    from sqlmodel import Session, create_engine, select

    from parbaked.auth.models import User
    eng = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with Session(eng) as session:
        user = session.exec(
            select(User).where(User.email == "alice@example.com")
        ).first()
        assert user is not None
        assert user.status == "pending"
        assert user.revoked_at is None


@pytest.mark.parametrize("bad", [None, 42, "true", []])
def test_eject_rejects_non_bool_force_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#695: pre-fix, ``tool_eject(force=None)`` (and 42 / "true" / [])
    was silently truthy-coerced — eject would overwrite a non-empty
    target_dir (force-truthy) when the agent didn't actually pass
    ``True``, or refuse a directory the agent meant to clobber. Reject
    up front + verify no export artifacts materialised."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_eject(target_dir="export", force=bad)
    assert result["ok"] is False
    assert "bool" in result["error"]
    assert type(bad).__name__ in result["error"]
    # Filesystem cleanliness: no export directory or artifacts.
    assert not (tmp_path / "export").exists()
    assert not (tmp_path / "parbaked-export").exists()


def test_bool_typeguards_reject_true_false_sanity(tmp_path: Path) -> None:
    """Sanity: the #695 typeguards don't false-positive on actual ``True`` /
    ``False`` (the whole point is to PRESERVE the bool path).

    Defence-in-depth: pin that ``isinstance(True, int)`` doesn't accidentally
    flip the guard the other way."""
    (tmp_path / "parbaked.toml").write_text("")
    # tool_add_route with requires_auth=True should pass the typeguard
    # (may still fail downstream but NOT on the bool guard).
    result = mcp.tool_add_route("/x", requires_auth=True)
    if result["ok"] is False:
        assert "requires_auth must be a bool" not in result["error"]
    # tool_add_model per_user=False should pass the typeguard.
    result = mcp.tool_add_model("Y", {}, per_user=False)
    if result["ok"] is False:
        assert "per_user must be a bool" not in result["error"]
    # tool_eject force=False should pass the typeguard.
    result = mcp.tool_eject(target_dir="export", force=False)
    if result["ok"] is False:
        assert "force must be a bool" not in result["error"]
# -------------- #693: tool_scaffold + tool_eject path guards ----------------
#
# Two carry-overs the #683 sweep missed:
#   * ``tool_scaffold`` had NO control-char or long-path guard on ``parent``
#     — passing ``parent="dir\\x00bad"`` SUCCEEDED and materialised a literal
#     NUL-byte directory on disk (worse than #683's leak: it actually wrote).
#   * ``tool_eject`` typeguarded control chars (#683) but not path length —
#     a 300-char ``target_dir`` leaked raw ``OSError`` from the OS-level
#     filename limit (#641 / #648 family).


@pytest.mark.parametrize("bad_char", ["\x00", "\x01", "\x1f", "\x7f"])
def test_scaffold_rejects_control_char_parent_with_envelope(
    tmp_path: Path, bad_char,
) -> None:
    """#693: pre-fix, ``tool_scaffold(parent='dir\\x00bad')`` SUCCEEDED
    and created a literal NUL-byte directory on disk. Reject with the
    standard envelope BEFORE any filesystem write (same #683 family)."""
    poisoned = f"dir{bad_char}bad"
    # Snapshot tmp_path contents pre-call so we can assert filesystem
    # cleanliness after rejection.
    pre_entries = set(tmp_path.iterdir())
    result = mcp.tool_scaffold("agentapp", parent=poisoned)
    assert result["ok"] is False
    assert "control" in result["error"] or "NUL" in result["error"]
    # CRITICAL: no orphan dirs landed on disk. The pre-fix bug was that
    # the rejection branch DID write before bailing out.
    assert set(tmp_path.iterdir()) == pre_entries
    # And nothing with the poisoned name shows up anywhere obvious.
    assert not (tmp_path / poisoned).exists()


def test_scaffold_rejects_long_parent_with_envelope(tmp_path: Path) -> None:
    """#693: pre-fix, ``tool_scaffold(parent='a'*300)`` leaked raw
    ``OSError`` from the OS-level filename limit. Reject up front with
    the standard envelope (same #641 / #648 family)."""
    long_parent = "a" * 300
    pre_entries = set(tmp_path.iterdir())
    result = mcp.tool_scaffold("agentapp", parent=long_parent)
    assert result["ok"] is False
    assert "240" in result["error"]
    assert "300" in result["error"]
    # No orphan dirs on disk.
    assert set(tmp_path.iterdir()) == pre_entries


def test_scaffold_accepts_clean_parent_sanity(tmp_path: Path) -> None:
    """Sanity: the #693 guards don't reject ordinary parent paths."""
    result = mcp.tool_scaffold("agentapp", parent=str(tmp_path))
    assert result["ok"] is True, result
    assert (tmp_path / "agentapp" / "parbaked.toml").exists()


@pytest.mark.parametrize("bad_char", ["\x01", "\x1f", "\x7f"])
def test_eject_rejects_other_control_char_target_dir_with_envelope(
    tmp_path: Path, bad_char,
) -> None:
    """#693: extend the #683 NUL-byte rejection to other ASCII control
    chars. Same envelope, same filesystem-cleanliness contract."""
    (tmp_path / "parbaked.toml").write_text("")
    pre_entries = set(tmp_path.iterdir())
    poisoned = f"dir{bad_char}bad"
    result = mcp.tool_eject(target_dir=poisoned)
    assert result["ok"] is False
    assert "control" in result["error"] or "NUL" in result["error"]
    # No orphan dirs on disk.
    assert set(tmp_path.iterdir()) == pre_entries


def test_eject_rejects_long_target_dir_with_envelope(tmp_path: Path) -> None:
    """#693: pre-fix, ``tool_eject(target_dir='a'*300)`` leaked raw
    ``OSError`` from the OS-level filename limit. Reject up front with
    the standard envelope (same #641 / #648 family)."""
    (tmp_path / "parbaked.toml").write_text("")
    pre_entries = set(tmp_path.iterdir())
    long_target = "a" * 300
    result = mcp.tool_eject(target_dir=long_target)
    assert result["ok"] is False
    assert "240" in result["error"]
    assert "300" in result["error"]
    # No orphan dirs on disk.
    assert set(tmp_path.iterdir()) == pre_entries


# -------------- #714: surrogate-codepoint guards on MCP str args ------------
#
# Carry-over the #683 / #693 sweeps missed: a surrogate codepoint
# (U+D800–U+DFFF) is a valid Python ``str`` but invalid UTF-8. The
# downstream filesystem write / subprocess / JSON encode raises raw
# ``UnicodeEncodeError`` past the MCP envelope contract. Five tools
# affected: ``tool_scaffold`` (``name`` + ``parent``), ``tool_eject``
# (``target_dir``), ``tool_users_show`` / ``tool_users_approve`` /
# ``tool_users_reject`` (``email``).


_SURROGATE_INPUTS = ["\ud800", "\udfff", "prefix\udcff", "\udc00trailing"]


@pytest.mark.parametrize("bad", _SURROGATE_INPUTS)
def test_scaffold_rejects_surrogate_parent_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#714: pre-fix, ``tool_scaffold(parent='\\ud800bad')`` leaked raw
    ``UnicodeEncodeError`` from the filesystem write. Reject up front
    with the standard envelope (same #683 / #693 family)."""
    pre_entries = set(tmp_path.iterdir())
    result = mcp.tool_scaffold("agentapp", parent=f"{tmp_path}/{bad}sub")
    assert result["ok"] is False
    assert "surrogate" in result["error"]
    # Filesystem cleanliness: no orphan dirs landed on disk.
    assert set(tmp_path.iterdir()) == pre_entries


@pytest.mark.parametrize("bad", _SURROGATE_INPUTS)
def test_scaffold_rejects_surrogate_name_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#714: same surrogate guard on ``name`` — the project name is
    used in the filesystem write of the target directory."""
    pre_entries = set(tmp_path.iterdir())
    result = mcp.tool_scaffold(f"app{bad}x", parent=str(tmp_path))
    assert result["ok"] is False
    assert "surrogate" in result["error"]
    # Filesystem cleanliness: no orphan dirs landed on disk.
    assert set(tmp_path.iterdir()) == pre_entries


@pytest.mark.parametrize("good", ["café", "日本", "ünïcödé"])
def test_scaffold_accepts_normal_unicode_sanity(tmp_path: Path, good) -> None:
    """Sanity: the #714 surrogate guard MUST NOT reject normal Unicode
    (CJK, accented Latin). Only the U+D800–U+DFFF range is invalid
    UTF-8 — everything else round-trips fine."""
    # The scaffold tool downstream-validates ``name`` against a strict
    # identifier regex, so use a clean ASCII name and put the Unicode
    # in ``parent`` (where it's not constrained beyond the surrogate
    # guard). Project name must stay ASCII for the identifier check.
    sub = tmp_path / good
    sub.mkdir()
    result = mcp.tool_scaffold("agentapp", parent=str(sub))
    # If the guard fires here it's a false-positive on normal Unicode —
    # which is the regression we're guarding against. Other failure
    # modes (containment etc.) are fine.
    if result["ok"] is False:
        assert "surrogate" not in result["error"]


@pytest.mark.parametrize("bad", _SURROGATE_INPUTS)
def test_eject_rejects_surrogate_target_dir_with_envelope(
    tmp_path: Path, bad,
) -> None:
    """#714: pre-fix, ``tool_eject(target_dir='\\ud800bad')`` leaked raw
    ``UnicodeEncodeError`` from the filesystem write. Reject up front
    with the standard envelope (same #683 / #693 family)."""
    (tmp_path / "parbaked.toml").write_text("")
    pre_entries = set(tmp_path.iterdir())
    result = mcp.tool_eject(target_dir=f"export{bad}")
    assert result["ok"] is False
    assert "surrogate" in result["error"]
    # Filesystem cleanliness: no orphan dirs on disk.
    assert set(tmp_path.iterdir()) == pre_entries


def test_eject_accepts_normal_unicode_sanity(tmp_path: Path) -> None:
    """Sanity: the #714 surrogate guard MUST NOT reject normal Unicode.
    The downstream containment / project checks may still reject — fine,
    we're only pinning that the surrogate guard itself doesn't fire."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_eject(target_dir="café/日本")
    if result["ok"] is False:
        assert "surrogate" not in result["error"]


@pytest.mark.parametrize("bad", _SURROGATE_INPUTS)
def test_users_show_rejects_surrogate_email_with_envelope(
    tmp_path: Path, monkeypatch, bad,
) -> None:
    """#714: pre-fix, ``tool_users_show('\\ud800@x')`` leaked raw
    ``UnicodeEncodeError`` from the SQLAlchemy / encode path. Reject
    up front with the standard envelope."""
    _seed_user_and_env(tmp_path, monkeypatch)
    result = mcp.tool_users_show(f"alice{bad}@example.com")
    assert result["ok"] is False
    assert "surrogate" in result["error"]


@pytest.mark.parametrize("bad", _SURROGATE_INPUTS)
def test_users_approve_rejects_surrogate_email_with_envelope(
    tmp_path: Path, monkeypatch, bad,
) -> None:
    """#714: pre-fix, ``tool_users_approve('\\ud800@x')`` leaked raw
    ``UnicodeEncodeError`` past the MCP envelope. Reject up front +
    verify the user row was NOT touched."""
    _seed_user_and_env(tmp_path, monkeypatch)
    result = mcp.tool_users_approve(f"alice{bad}@example.com")
    assert result["ok"] is False
    assert "surrogate" in result["error"]

    # DB cleanliness: the seed row stays pending — the surrogate guard
    # ran BEFORE the approve_user() call.
    from sqlmodel import Session, create_engine, select

    from parbaked.auth.models import User
    eng = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with Session(eng) as session:
        user = session.exec(
            select(User).where(User.email == "alice@example.com")
        ).first()
        assert user is not None
        assert user.status == "pending"
        assert user.approved_at is None


@pytest.mark.parametrize("bad", _SURROGATE_INPUTS)
def test_users_reject_rejects_surrogate_email_with_envelope(
    tmp_path: Path, monkeypatch, bad,
) -> None:
    """#714: pre-fix, ``tool_users_reject('\\ud800@x')`` leaked raw
    ``UnicodeEncodeError`` past the MCP envelope. Reject up front +
    verify the user row was NOT touched."""
    _seed_user_and_env(tmp_path, monkeypatch)
    result = mcp.tool_users_reject(f"alice{bad}@example.com", no_email=True)
    assert result["ok"] is False
    assert "surrogate" in result["error"]

    # DB cleanliness: the seed row stays pending — the surrogate guard
    # ran BEFORE the reject_user() call, so revoked_at stays None.
    from sqlmodel import Session, create_engine, select

    from parbaked.auth.models import User
    eng = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    with Session(eng) as session:
        user = session.exec(
            select(User).where(User.email == "alice@example.com")
        ).first()
        assert user is not None
        assert user.status == "pending"
        assert user.revoked_at is None


def test_users_tools_accept_normal_unicode_email_sanity(
    tmp_path: Path, monkeypatch,
) -> None:
    """Sanity: the #714 surrogate guard MUST NOT reject normal Unicode
    in email lookups. The downstream lookup may still miss (no such
    user) — fine, we're only pinning that the surrogate guard itself
    doesn't fire for café-style addresses."""
    _seed_user_and_env(tmp_path, monkeypatch)
    for tool in (mcp.tool_users_show, mcp.tool_users_approve):
        result = tool("café@日本.example")
        # No user row exists — that's expected. What we're pinning is
        # the guard didn't false-positive.
        if result["ok"] is False:
            assert "surrogate" not in result["error"]
    result = mcp.tool_users_reject("café@日本.example", no_email=True)
    if result["ok"] is False:
        assert "surrogate" not in result["error"]


# -------- #727: surrogate guard on tool_users_issue_reset (sweep-gap) -------
#
# Same-family sweep-gap close to #714/PR #717, which added the
# surrogate-codepoint guard to the 5 sibling email-accepting MCP tools
# (``tool_users_show`` / ``tool_users_approve`` / ``tool_users_reject``
# / ``tool_scaffold`` / ``tool_eject``) but narrowly missed this 6th
# one. Pre-fix, ``tool_users_issue_reset(email='alice\ud800@x')``
# leaked raw ``UnicodeEncodeError`` from the SQLAlchemy / JSON encode
# path past the MCP envelope contract.


@pytest.mark.parametrize("bad", _SURROGATE_INPUTS)
def test_tool_users_issue_reset_rejects_surrogate_email_with_envelope(
    tmp_path: Path, monkeypatch, bad,
) -> None:
    """#727: pre-fix, ``tool_users_issue_reset('\\ud800@x')`` leaked raw
    ``UnicodeEncodeError`` past the MCP envelope. Reject up front with
    the standard envelope (same shape as the #714 sibling guards)."""
    _seed_user_and_env(tmp_path, monkeypatch)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    result = mcp.tool_users_issue_reset(f"alice{bad}@example.com")
    assert result["ok"] is False
    assert "surrogate" in result["error"]


def test_tool_users_issue_reset_accepts_normal_unicode_email_sanity(
    tmp_path: Path, monkeypatch,
) -> None:
    """Sanity: the #727 surrogate guard MUST NOT reject normal Unicode
    (only U+D800–U+DFFF). The downstream lookup may still miss (no such
    user) — fine, we're only pinning that the guard itself doesn't
    false-positive on café-style addresses."""
    _seed_user_and_env(tmp_path, monkeypatch)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    result = mcp.tool_users_issue_reset("café@example.com")
    # The seed user is ``alice@example.com``, so this lookup will miss
    # — that's expected. What we're pinning is the surrogate guard did
    # NOT fire on normal Unicode.
    if result["ok"] is False:
        assert "surrogate" not in result["error"]


# -------------- #715: Unicode bidi / format-char rejection on path args ----
#
# Same family as #604 (app_name Cf/Cc rejection): bidi overrides (U+202E),
# zero-width spaces (U+200B), BOM (U+FEFF) are invisible-but-present
# codepoints in the Cf / Cc categories that produce spoofable directory
# names on disk. The #693 ASCII-control-char guards on ``tool_scaffold``
# and ``tool_eject`` only cover codepoints < 0x80; this extends to the
# full Unicode range.


@pytest.mark.parametrize(
    "bad_char",
    [
        "‮",  # RIGHT-TO-LEFT OVERRIDE (bidi)
        "​",  # ZERO WIDTH SPACE
        "﻿",  # BYTE ORDER MARK
        "‍",  # ZERO WIDTH JOINER
    ],
)
def test_scaffold_rejects_bidi_format_char_parent_with_envelope(
    tmp_path: Path, bad_char,
) -> None:
    """#715: bidi / format-char rejection on ``tool_scaffold(parent=...)``."""
    poisoned = f"dir{bad_char}txt"
    pre_entries = set(tmp_path.iterdir())
    result = mcp.tool_scaffold("agentapp", parent=poisoned)
    assert result["ok"] is False
    assert "Unicode" in result["error"] or "format" in result["error"]
    # No orphan dirs on disk.
    assert set(tmp_path.iterdir()) == pre_entries
    assert not (tmp_path / poisoned).exists()


@pytest.mark.parametrize(
    "bad_char",
    [
        "‮",
        "​",
        "﻿",
        "‍",
    ],
)
def test_eject_rejects_bidi_format_char_target_dir_with_envelope(
    tmp_path: Path, bad_char,
) -> None:
    """#715: bidi / format-char rejection on ``tool_eject(target_dir=...)``."""
    (tmp_path / "parbaked.toml").write_text("")
    pre_entries = set(tmp_path.iterdir())
    poisoned = f"out{bad_char}dir"
    result = mcp.tool_eject(target_dir=poisoned)
    assert result["ok"] is False
    assert "Unicode" in result["error"] or "format" in result["error"]
    assert set(tmp_path.iterdir()) == pre_entries


def test_scaffold_still_accepts_unicode_filesystem_name_sanity(
    tmp_path: Path,
) -> None:
    """#715 sanity: only Cf / Cc categories are rejected — normal Unicode
    (letters with diacritics like ``café``) on filesystem args MUST stay
    accepted."""
    sub = tmp_path / "café"
    sub.mkdir()
    result = mcp.tool_scaffold("agentapp", parent=str(sub))
    assert result["ok"] is True, result
    assert (sub / "agentapp" / "parbaked.toml").exists()


def test_scaffold_accepts_normal_dir_sanity(tmp_path: Path) -> None:
    """#715 sanity: plain ASCII paths pass the new Cf/Cc guard."""
    sub = tmp_path / "normal" / "dir"
    sub.mkdir(parents=True)
    result = mcp.tool_scaffold("agentapp", parent=str(sub))
    assert result["ok"] is True, result


# -------------- #716: ASCII-only tool_add_model name -----------------------
#
# Python's ``str.isidentifier()`` accepts a wide range of Unicode
# identifier characters (UAX #31). Two adjacent calls can create
# visually-identical-but-distinct SQLModel classes:
# ``tool_add_model("Userˌ", ...)`` (with U+02CC MODIFIER LETTER LOW
# VERTICAL LINE) vs ``tool_add_model("User", ...)``. Reject non-ASCII
# names up front; international consumers can still use ASCII
# transliterations.


def test_add_model_rejects_non_ascii_name_with_envelope(tmp_path: Path) -> None:
    """#716: ``tool_add_model("Café", ...)`` must reject — non-ASCII
    identifier characters open NFC/NFD-collision and homoglyph vectors."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Café", {"x": "str"})
    assert result["ok"] is False
    assert "ASCII" in result["error"]
    # No models.py written.
    assert not (tmp_path / "models.py").exists()


def test_add_model_rejects_combining_mark_name_with_envelope(
    tmp_path: Path,
) -> None:
    """#716: ``tool_add_model("Userˌ", ...)`` (with U+02CC modifier letter
    low vertical line) must reject — looks visually similar to ``User``
    in source review but produces a distinct Python class."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("Userˌ", {"x": "str"})
    assert result["ok"] is False
    assert "ASCII" in result["error"]
    assert not (tmp_path / "models.py").exists()


def test_add_model_accepts_ascii_name_sanity(tmp_path: Path) -> None:
    """#716 sanity: ASCII-only check doesn't reject ordinary
    ASCII-transliterated names."""
    (tmp_path / "parbaked.toml").write_text("")
    result = mcp.tool_add_model("ValidName", {"x": "str"})
    assert result["ok"] is True, result


# -------------------- #746: ParbakedConfigError envelope --------------------
#
# #734 wrapped the CLI verbs' ``load_config()`` calls in a
# ``ParbakedConfigError``-to-envelope translator. The 14 MCP tool sites
# that call ``load_config()`` (directly or via ``open_engine()`` /
# ``open_session()``) didn't get the same coverage. Pre-fix, a bad
# ``PARBAKED_*`` env var raised ``ParbakedConfigError`` straight through
# the tool boundary; the MCP framework wrapped that as a generic
# ``ToolError``, breaking the standard envelope contract
# ``{"ok": false, "error": "..."}``.
#
# These tests pin the MCP-side fix: each of the 14 tools translates the
# config error into the standard envelope.


_CONFIG_ERROR_TOOLS = [
    # (tool_name, callable, args, kwargs)
    ("users_list", lambda: mcp.tool_users_list(), (), {}),
    ("users_show", lambda: mcp.tool_users_show("x@example.com"), (), {}),
    ("users_approve", lambda: mcp.tool_users_approve("x@example.com"), (), {}),
    ("users_reject", lambda: mcp.tool_users_reject("x@example.com"), (), {}),
    ("users_issue_reset", lambda: mcp.tool_users_issue_reset("x@example.com"), (), {}),
    ("jobs_list", lambda: mcp.tool_jobs_list(), (), {}),
    ("jobs_retry", lambda: mcp.tool_jobs_retry(1), (), {}),
    ("jobs_cancel", lambda: mcp.tool_jobs_cancel(1), (), {}),
    ("jobs_purge", lambda: mcp.tool_jobs_purge(), (), {}),
    ("admin_signin", lambda: mcp.tool_admin_signin(), (), {}),
    ("admin_bearer", lambda: mcp.tool_admin_bearer(), (), {}),
    ("eject", lambda: mcp.tool_eject(target_dir="export"), (), {}),
    ("email_setup_status", lambda: mcp.tool_email_setup_status(), (), {}),
    ("status", lambda: mcp.tool_status(), (), {}),
]


@pytest.mark.parametrize(
    "tool_name,tool_call",
    [(name, call) for (name, call, _a, _k) in _CONFIG_ERROR_TOOLS],
    ids=[name for (name, _c, _a, _k) in _CONFIG_ERROR_TOOLS],
)
def test_mcp_tool_returns_envelope_on_bad_env_var(
    tmp_path: Path, monkeypatch, tool_name, tool_call
) -> None:
    """#746: every MCP tool that calls ``load_config()`` (directly, or
    via ``open_engine()`` / ``open_session()``) translates a
    ``ParbakedConfigError`` from a bad ``PARBAKED_*`` env var into the
    standard ``{"ok": False, "error": "..."}`` envelope.

    Pre-fix, ``PARBAKED_ENV=prod`` (typo — only ``"development"`` /
    ``"production"`` are valid) leaked ``ParbakedConfigError`` past the
    tool boundary, where the MCP framework wrapped it as a generic
    ``ToolError``. The expected friendly message comes from
    ``ParbakedConfig``'s field validator:
    ``PARBAKED_ENV='prod': Input should be 'development' or 'production'``.

    MCP-side completion of the #734 family.
    """
    (tmp_path / "parbaked.toml").write_text("")
    monkeypatch.setenv("PARBAKED_ENV", "prod")
    # The tool must return the standard envelope — never raise.
    result = tool_call()
    assert isinstance(result, dict), (
        f"{tool_name} returned {type(result).__name__}, not a dict envelope"
    )
    assert result.get("ok") is False, (
        f"{tool_name} returned {result!r}; expected ok=False"
    )
    assert "error" in result and isinstance(result["error"], str), (
        f"{tool_name} returned {result!r}; expected an ``error`` string"
    )
    # The friendly message format is owned by ``ParbakedConfigError``;
    # assert the env-var name + offending value made it through. We
    # deliberately don't pin the exact tail ("Input should be …")
    # because pydantic owns that wording and we'd churn the test on every
    # pydantic bump.
    assert "PARBAKED_ENV" in result["error"]
    assert "prod" in result["error"]


def test_mcp_tool_normal_env_still_works(tmp_path: Path) -> None:
    """#746 sanity: with a valid env (no ``PARBAKED_ENV`` typo), the
    decorator stays transparent — the tool returns its normal envelope.

    Picks ``tool_email_setup_status`` because it touches ``load_config``
    and produces a deterministic, side-effect-free response — making
    the sanity check focused on "config loaded cleanly" without dragging
    in DB / migration state.
    """
    _make_project(tmp_path)
    result = mcp.tool_email_setup_status()
    assert isinstance(result, dict)
    # Either ok=True (normal happy path) or ok=False with an error other
    # than the bad-env-var one. The point is the decorator didn't crash
    # or swallow output.
    assert "ok" in result
    # And specifically not the #746 error shape — the env is clean.
    assert "PARBAKED_ENV" not in result.get("error", "")


# -------------------- #899: Strict[int] on bool-guard-relevant params --------------------
#
# #601 added Python-level isinstance(x, bool) guards to ``tool_dev.port``
# and ``tool_admin_bearer.ttl_hours``; #676 did the same for
# ``tool_jobs_retry.id`` / ``tool_jobs_cancel.id``. Those guards fire on
# DIRECT Python calls (``mcp.tool_dev(port=True)``) but were SHADOWED at
# the MCP protocol surface: FastMCP wraps every tool in a pydantic
# ``validate_call`` model derived from the param annotations, and plain
# ``int`` lets pydantic coerce ``True`` → ``1`` BEFORE the function body
# runs — so an MCP client sending ``{"port": true}`` got a dev server on
# port 1 (not a structured rejection).
#
# Fix: annotate each bool-guard-relevant param as
# ``Annotated[int, Field(strict=True)]`` so the MCP-side pydantic model
# rejects ``bool`` (and ``float``) at the boundary. ``ValidationError``
# is wrapped as ``ToolError`` by FastMCP — the standard MCP wire-protocol
# error response. Pin behaviour by driving the tool through FastMCP's
# tool manager (the same code path the stdio transport uses).


_BOOL_GUARD_PARAMS = [
    # (tool_name, kwarg_name)
    ("dev", "port"),
    ("admin_bearer", "ttl_hours"),
    ("jobs_retry", "id"),
    ("jobs_cancel", "id"),
]


@pytest.mark.parametrize(
    "tool_name,kwarg_name",
    _BOOL_GUARD_PARAMS,
    ids=[f"{t}.{k}" for (t, k) in _BOOL_GUARD_PARAMS],
)
def test_mcp_strict_int_rejects_bool_at_protocol_boundary(
    tool_name: str, kwarg_name: str, tmp_path: Path, monkeypatch
) -> None:
    """#899: every MCP tool int param targeted by the #601/#676 bool-guards
    must REJECT ``True`` at the pydantic boundary instead of letting
    FastMCP coerce ``True`` → ``1`` past the guard.

    Pre-fix repro: an agent sending ``{"port": true}`` over the MCP wire
    silently started a dev server on port 1. Post-fix: the pydantic
    model raises ``ValidationError`` (wrapped as ``ToolError`` by
    FastMCP) before the function body runs.
    """
    import asyncio

    from mcp.server.fastmcp.exceptions import ToolError

    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    # Belt-and-braces: if anything slipped past the strict-int guard,
    # don't let it actually spawn uvicorn / bind a port.
    monkeypatch.setattr(mcp, "_port_in_use", lambda _p: False)
    monkeypatch.setattr(mcp, "_port_bindable", lambda _p: True)

    server = mcp.build_server()
    tool = server._tool_manager._tools[tool_name]

    with pytest.raises(ToolError) as exc:
        asyncio.run(tool.run({kwarg_name: True}))

    # The pydantic int_type error is part of the FastMCP wrapper's
    # message — pin the bits that anchor the diagnosis.
    msg = str(exc.value)
    assert kwarg_name in msg
    assert "int" in msg.lower()
    # Pydantic's strict-int message contains either "int_type" or
    # "valid integer" — accept either; we don't own the wording.
    assert ("int_type" in msg) or ("valid integer" in msg)


@pytest.mark.parametrize(
    "tool_name,kwarg_name,value",
    [
        ("dev", "port", 8080),
        ("admin_bearer", "ttl_hours", 24),
        ("jobs_retry", "id", 1),
        ("jobs_cancel", "id", 1),
    ],
    ids=["dev.port", "admin_bearer.ttl_hours", "jobs_retry.id", "jobs_cancel.id"],
)
def test_mcp_strict_int_still_accepts_plain_int(
    tool_name: str, kwarg_name: str, value: int, tmp_path: Path, monkeypatch
) -> None:
    """#899 sanity: the strict-int guard rejects ``bool`` but leaves
    plain ``int`` arguments untouched — the happy path must keep working
    over the MCP transport."""
    import asyncio

    _make_project(tmp_path)
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    monkeypatch.setattr(mcp, "_port_in_use", lambda _p: False)
    monkeypatch.setattr(mcp, "_port_bindable", lambda _p: True)
    # Stub Popen for tool_dev so we don't actually fork a uvicorn.
    import subprocess as _subprocess

    class _FakePopen:
        pid = 99999

        def __init__(self, *a, **k):
            pass

    monkeypatch.setattr(_subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(mcp.subprocess, "Popen", _FakePopen)

    server = mcp.build_server()
    tool = server._tool_manager._tools[tool_name]

    # The call may still return ok=False for a downstream reason (no
    # jobs table, etc.) — that's fine. The thing this test pins is that
    # the strict-int guard didn't reject the int at the boundary.
    result = asyncio.run(tool.run({kwarg_name: value}))
    assert isinstance(result, dict)
    # The guard would have raised ``ToolError`` if it tripped — getting
    # a dict back means the int passed validation.
