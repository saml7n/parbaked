"""Boot banner reports what got autoloaded (#306).

Without these assertions, a consumer who dropped a ``hooks.py`` or
``routes/webhooks/foo.py`` couldn't tell from the banner whether
parbaked picked it up — they'd see the regular green box, assume
everything's fine, and spend five minutes chasing a phantom wiring bug.

The "Discovered:" block shows up only when at least one of
``models.py`` / ``hooks.py`` / ``routes/*.py`` contributed something;
the no-overrides ``parbaked new`` flow keeps the banner as compact as
before.
"""

from __future__ import annotations

import os
import sys
import textwrap
from io import StringIO
from pathlib import Path

import pytest
from sqlmodel import SQLModel

from parbaked import runtime
from parbaked.email import ConsoleEmail

# Mirror tests/test_hooks_autoload.py — strip leaked consumer-side
# SQLModel registrations so each test sees a clean metadata.
_PARBAKED_TABLES = {
    "users",
    "_parbaked_schema_version",
    "_parbaked_admin_signin_nonce",
    "_parbaked_admin_revocations",
    "_parbaked_jobs",
}


def _clear_consumer_tables() -> None:
    for name in list(SQLModel.metadata.tables):
        if name not in _PARBAKED_TABLES:
            SQLModel.metadata.remove(SQLModel.metadata.tables[name])


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    for cached in ("parbaked_consumer_hooks", "hooks", "models"):
        sys.modules.pop(cached, None)
    runtime._reset_for_tests()
    _clear_consumer_tables()
    yield
    for cached in ("parbaked_consumer_hooks", "hooks", "models"):
        sys.modules.pop(cached, None)
    _clear_consumer_tables()
    runtime._reset_for_tests()


def _banner_lines(out: str) -> list[str]:
    lines = out.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("╔"))
    end = next(i for i, line in enumerate(lines) if line.startswith("╚"))
    return lines[start : end + 1]


def _build(tmp_path: Path):
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=True,
    )


# -------------------- absent block --------------------


def test_banner_omits_discovered_block_with_no_overrides(
    tmp_path: Path, capsys
) -> None:
    """Fresh project, no ``models.py`` / ``hooks.py`` / ``routes/`` →
    the "Discovered:" block is omitted entirely. We don't want to
    spend banner real estate on empty rows for the common case (#306
    "If nothing autoloaded, omit the section entirely")."""
    _build(tmp_path)
    out = capsys.readouterr().out
    assert "Discovered:" not in out, (
        "Banner emitted Discovered: section with nothing autoloaded — "
        "the no-overrides case should stay as compact as before."
    )


def test_banner_omits_discovered_block_when_routes_dir_empty(
    tmp_path: Path, capsys
) -> None:
    """``routes/`` exists but has no usable route files → still
    suppress the block. An empty directory is the same shape as no
    directory at all from the consumer's POV."""
    (tmp_path / "routes").mkdir()
    _build(tmp_path)
    out = capsys.readouterr().out
    assert "Discovered:" not in out


# -------------------- block contents --------------------


def test_banner_lists_consumer_models(tmp_path: Path, capsys) -> None:
    """A ``models.py`` declaring a SQLModel table → "Discovered:" block
    surfaces it. Collapses the "did my model autoload" debug loop."""
    (tmp_path / "models.py").write_text(textwrap.dedent("""
        from sqlmodel import Field, SQLModel

        class Note(SQLModel, table=True):
            id: int | None = Field(default=None, primary_key=True)
            title: str
    """))
    _build(tmp_path)
    out = capsys.readouterr().out
    assert "Discovered:" in out
    assert "models" in out
    # The table name appears so the consumer sees their declaration, not
    # just a count.
    assert "note" in out.lower() or "Note" in out


def test_banner_lists_hooks(tmp_path: Path, capsys) -> None:
    """A ``hooks.py`` exposing recognised hook names → "Discovered:"
    block names them. Collapses the "did my hook actually wire up?"
    debug loop from #306."""
    (tmp_path / "hooks.py").write_text(textwrap.dedent("""
        def on_signup(user):
            return None

        def on_delete(user):
            return None
    """))
    _build(tmp_path)
    out = capsys.readouterr().out
    assert "Discovered:" in out
    assert "hooks" in out
    assert "on_signup" in out
    assert "on_delete" in out


def test_banner_reports_routes_with_subdir_breakdown(
    tmp_path: Path, capsys
) -> None:
    """Routes split across ``routes/api/`` and ``routes/webhooks/`` →
    each subdirectory shows up in the breakdown with its count, so a
    consumer can confirm ``routes/webhooks/foo.py`` got mounted (the
    third failure mode in #306)."""
    api_dir = tmp_path / "routes" / "api"
    api_dir.mkdir(parents=True)
    (api_dir / "users.py").write_text(textwrap.dedent("""
        from fastapi import APIRouter
        router = APIRouter()

        @router.get("")
        def list_users():
            return []
    """))
    webhooks_dir = tmp_path / "routes" / "webhooks"
    webhooks_dir.mkdir(parents=True)
    (webhooks_dir / "github.py").write_text(textwrap.dedent("""
        from fastapi import APIRouter
        router = APIRouter()

        @router.post("")
        def gh():
            return {"ok": True}
    """))
    _build(tmp_path)
    out = capsys.readouterr().out
    assert "Discovered:" in out
    assert "routes" in out
    # Both subdirs surface in the breakdown — this is the load-bearing
    # assertion for issue #306 failure mode 3.
    assert "/api" in out
    assert "/webhooks" in out


def test_banner_box_stays_rectangular_with_discovered_block(
    tmp_path: Path, capsys
) -> None:
    """Adding the Discovered: rows must not break the box border —
    same width invariant as test_banner_width.py."""
    (tmp_path / "hooks.py").write_text("def on_signup(user):\n    return None\n")
    (tmp_path / "models.py").write_text(textwrap.dedent("""
        from sqlmodel import Field, SQLModel

        class Tag(SQLModel, table=True):
            id: int | None = Field(default=None, primary_key=True)
            name: str
    """))
    _build(tmp_path)
    out = capsys.readouterr().out
    box = _banner_lines(out)
    widths = {len(line) for line in box}
    assert len(widths) == 1, (
        f"banner box is jagged with Discovered: block: {widths=}\n"
        + "\n".join(box)
    )


def test_banner_routes_breakdown_accounts_for_flat_files(
    tmp_path: Path, capsys
) -> None:
    """4B-LOW2 (a31 LOWs) — when both subdir files
    (``routes/api/x.py``) and flat files (``routes/pin.py``) are
    mounted, the displayed total and the per-bucket breakdown must
    agree. Pre-fix, the banner filtered ``""`` (flat) out of the
    breakdown so the count and the listed parts disagreed: banner
    said ``"4 (/api × 3)"`` while ``/pin`` was actually mounted but
    invisible to anyone scanning the boot output. Closes that gap by
    surfacing the flat bucket as ``/ × N`` when it co-exists with
    non-root buckets."""
    api_dir = tmp_path / "routes" / "api"
    api_dir.mkdir(parents=True)
    for name in ("users", "links", "items"):
        (api_dir / f"{name}.py").write_text(textwrap.dedent("""
            from fastapi import APIRouter
            router = APIRouter()

            @router.get("")
            def handler():
                return []
        """))
    # Flat file directly under routes/ — the bucket pre-fix dropped.
    (tmp_path / "routes" / "pin.py").write_text(textwrap.dedent("""
        from fastapi import APIRouter
        router = APIRouter()

        @router.get("")
        def pin():
            return {"ok": True}
    """))
    _build(tmp_path)
    out = capsys.readouterr().out
    assert "Discovered:" in out
    # Total reads as 4.
    assert "4" in out
    # Both bucket shapes must surface so the count + breakdown agree.
    assert "/api" in out
    # The fix renders the flat-bucket as ``/`` in the parts list. The
    # presence of "/" alongside "/api × 3" is the load-bearing
    # assertion — pre-fix, the breakdown was just "(/api × 3)" with
    # ``/pin`` silently absent. Match strictly on the banner-box's
    # routes row (the ``║`` border tokens are unique to the banner;
    # log lines have no border).
    routes_line = next(
        line for line in out.splitlines()
        if line.startswith("║") and "routes" in line and "(" in line
    )
    # ``/ × 1`` (with spaces) is the documented shape. Don't pin the
    # exact unicode multiplication sign in case it ever switches —
    # match on the "/ ×" sub-token only.
    assert "/ ×" in routes_line, (
        f"flat-bucket missing from breakdown: {routes_line!r}"
    )


def test_banner_routes_breakdown_all_flat_still_compact(
    tmp_path: Path, capsys
) -> None:
    """Sanity — the 4B-LOW2 fix preserves the original suppression
    when ALL routes are flat (``routes/index.py`` +
    ``routes/dashboard.py``). The original comment in the banner
    builder calls out that ``"5 (/ × 5)"`` is noise and should stay
    suppressed; pin that intention so a future refactor doesn't
    over-correct."""
    routes_dir = tmp_path / "routes"
    routes_dir.mkdir()
    # Use non-``index`` filenames so the flat-bucket prefix isn't ``""``
    # (FastAPI rejects prefix=""+path="" at mount time). Both files
    # still bucket under ``""`` in the breakdown — that's what the
    # all-flat case looks like in practice.
    for name in ("dashboard", "settings"):
        (routes_dir / f"{name}.py").write_text(textwrap.dedent("""
            from fastapi import APIRouter
            router = APIRouter()

            @router.get("")
            def handler():
                return {}
        """))
    _build(tmp_path)
    out = capsys.readouterr().out
    # Count appears.
    assert "Discovered:" in out
    routes_line = next(
        line for line in out.splitlines()
        if line.startswith("║") and "routes" in line
    )
    # All-flat case suppresses the breakdown — no parentheses on the
    # routes line.
    assert "(" not in routes_line, (
        f"all-flat case should stay compact (no breakdown), got: {routes_line!r}"
    )
