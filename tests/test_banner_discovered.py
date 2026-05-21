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
