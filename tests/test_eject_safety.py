"""``parbaked eject`` refuses to rmtree user-supplied paths (#290).

The previous eject ran ``shutil.rmtree(output_dir)`` before populating
the export tree. Issue #290 closed the design: eject now refuses to
write into a non-empty directory unless either the directory already
contains a prior ``MANIFEST.md`` with the parbaked-export sentinel, or
the caller passes ``force=True``. Critically, eject NEVER rmtrees the
target — files are overwritten by name and unrelated artifacts survive.

This file pins the full matrix (dir state × sentinel × force) plus the
"no rmtree" invariant. Two complementary techniques:

  - Some tests seed a ``SAFETY_CANARY.txt`` in the output dir and assert
    it survives after the eject — proves no recursive delete ran.
  - Some tests patch ``shutil.rmtree`` to a no-op + spy and assert the
    spy was never called — proves the implementation didn't sneak one
    in via a different code path.
"""

from __future__ import annotations

import os
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from sqlmodel import SQLModel

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.eject import (
    _PARBAKED_OWNED_TABLES,
    MANIFEST_SENTINEL,
    eject,
)
from parbaked.email import ConsoleEmail
from parbaked.exceptions import EjectError, ParbakedError
from parbaked.mcp import server as mcp


def _clear_consumer_tables() -> None:
    """Drop any consumer SQLModel registrations leaked in by a prior test."""
    for name in list(SQLModel.metadata.tables):
        if name not in _PARBAKED_OWNED_TABLES:
            SQLModel.metadata.remove(SQLModel.metadata.tables[name])


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)
    _clear_consumer_tables()
    yield
    _clear_consumer_tables()


def _seed_db(tmp_path: Path) -> ParbakedConfig:
    """Stand up parbaked once so the DB exists, sign up one user, return
    the config. Mirrors ``tests/test_eject.py::_seed_db``."""
    app = FastAPI()
    db_path = tmp_path / "parbaked.db"
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{db_path}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    from fastapi.testclient import TestClient

    client = TestClient(app)
    client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "longenoughpassword",
        },
    )
    return pb.config


# -------------------- the sentinel itself --------------------


def test_manifest_first_line_is_the_documented_sentinel(tmp_path: Path) -> None:
    """The sentinel is the gate that distinguishes "this is a prior
    parbaked-export, safe to overwrite" from "this is some random
    user-supplied directory, refuse." Pin its shape so a future
    refactor can't quietly rename the manifest header and break the
    re-eject happy path."""
    config = _seed_db(tmp_path)
    out = eject(tmp_path / "export", config=config)
    manifest = (out / "MANIFEST.md").read_text()
    first_line = manifest.splitlines()[0]
    assert first_line == MANIFEST_SENTINEL, (
        f"MANIFEST.md first line drifted from the sentinel: {first_line!r}"
    )
    assert MANIFEST_SENTINEL.startswith("# parbaked-export"), (
        "sentinel constant itself must start with '# parbaked-export' so "
        "the gate's prefix match keeps working across version bumps"
    )


# -------------------- matrix: dir state × sentinel × force --------------------


def test_nonexistent_dir_proceeds_without_force(tmp_path: Path) -> None:
    """Cell 1: ``output_dir`` doesn't exist → eject mkdirs + proceeds.

    The most common case (fresh export, first run). No friction.
    """
    config = _seed_db(tmp_path)
    out = tmp_path / "brand-new"
    assert not out.exists()
    result = eject(out, config=config, force=False)
    assert result == out.resolve()
    assert (out / "MANIFEST.md").exists()


def test_empty_dir_proceeds_without_force(tmp_path: Path) -> None:
    """Cell 2: ``output_dir`` exists and is empty → eject proceeds.

    Caller pointed at a holding directory they pre-created. No
    risk of clobbering anything.
    """
    config = _seed_db(tmp_path)
    out = tmp_path / "holding"
    out.mkdir()
    assert next(out.iterdir(), None) is None
    result = eject(out, config=config, force=False)
    assert result == out.resolve()
    assert (out / "MANIFEST.md").exists()


def test_nonempty_dir_without_sentinel_without_force_refuses(tmp_path: Path) -> None:
    """Cell 3: ``output_dir`` exists, non-empty, no sentinel, no
    ``force`` → raise ``EjectError``. The user-pointed-at-the-wrong-dir
    case the rmtree footgun used to silently destroy."""
    config = _seed_db(tmp_path)
    out = tmp_path / "user-stuff"
    out.mkdir()
    canary = out / "SAFETY_CANARY.txt"
    canary.write_text("important user content")

    with pytest.raises(EjectError) as exc_info:
        eject(out, config=config, force=False)

    # The error message must point at the two ways out — #502 made the
    # CLI flag the primary suggestion (CLI users hit this most often)
    # with the Python kwarg as a parenthetical for API callers. Pre-fix
    # the message led with ``Use force=True`` which CLI users sometimes
    # retried as ``--force=True`` (hallucinating Python kwarg syntax).
    msg = str(exc_info.value)
    assert "--force" in msg
    assert "parbaked-export" in msg or "MANIFEST" in msg

    # The canary survives — no rmtree, no individual delete.
    assert canary.exists()
    assert canary.read_text() == "important user content"


def test_nonempty_dir_error_message_leads_with_cli_flag(tmp_path: Path) -> None:
    """#502: the eject error for a non-empty output dir must lead with
    ``--force`` (the CLI flag) rather than ``Use force=True`` (the
    Python kwarg name). Pre-fix the wording bled the Python API into
    CLI-only context: an agent reading "Use force=True" on a CLI
    invocation would retry as ``parbaked eject --force=True`` or
    hallucinate Python kwarg syntax for the next call. The Python
    kwarg is mentioned in a parenthetical so the API surface still
    surfaces both shapes.
    """
    config = _seed_db(tmp_path)
    out = tmp_path / "user-stuff"
    out.mkdir()
    (out / "x.txt").write_text("stuff")

    with pytest.raises(EjectError) as exc_info:
        eject(out, config=config, force=False)

    msg = str(exc_info.value)
    # CLI flag is the leading remediation — appears in the message
    # body (not buried after a parenthetical).
    assert "--force" in msg
    # Must NOT lead with the old "Use force=True" phrasing.
    assert "Use force=True" not in msg


def test_nonempty_dir_without_sentinel_with_force_proceeds(tmp_path: Path) -> None:
    """Cell 4: ``output_dir`` exists, non-empty, no sentinel,
    ``force=True`` → eject proceeds, but still no rmtree. Unrelated
    files survive — files only get overwritten by name."""
    config = _seed_db(tmp_path)
    out = tmp_path / "user-stuff"
    out.mkdir()
    canary = out / "SAFETY_CANARY.txt"
    canary.write_text("important user content")

    eject(out, config=config, force=True)

    assert (out / "MANIFEST.md").exists()
    # The canary still exists — eject overwrites by name, never wipes.
    assert canary.exists(), (
        "force=True must not imply rmtree — unrelated files survive (#290)"
    )
    assert canary.read_text() == "important user content"


def test_nonempty_dir_with_sentinel_without_force_proceeds(tmp_path: Path) -> None:
    """Cell 5: prior parbaked-export with valid sentinel → re-eject
    works without ``--force``. This is the legitimate idempotent
    re-export case — the CLI's default behaviour against
    ``parbaked-export/`` depends on it.

    Also pins that stale CSVs (tables in the prior manifest but not in
    the new export) get cleaned by the bounded sweep.
    """
    config = _seed_db(tmp_path)
    out = tmp_path / "export"

    # First eject — produces the sentinel manifest.
    eject(out, config=config, force=False)
    assert (out / "MANIFEST.md").exists()

    # Plant a stale CSV under data/ — eject should clean it on the
    # second run iff it appears in the prior MANIFEST's table list.
    # We simulate by appending a phantom table reference to the manifest
    # so the bounded sweep will treat ``data/old_table.csv`` as stale.
    manifest_path = out / "MANIFEST.md"
    body = manifest_path.read_text()
    manifest_path.write_text(body + "\n- ``data/old_table.csv`` — 0 row(s)\n")
    stale_csv = out / "data" / "old_table.csv"
    stale_csv.write_text("phantom,csv\n")

    # Also plant a non-CSV sidecar at the export root — the bounded
    # sweep must not touch it.
    sidecar = out / "DEPLOY_NOTES.md"
    sidecar.write_text("hand-written notes")

    # And a non-listed CSV under data/ that the sweep MUST NOT delete
    # (it isn't in the prior MANIFEST's table list).
    unlisted = out / "data" / "operator_backup.csv"
    unlisted.write_text("ad-hoc,backup\n")

    # Re-eject. No --force needed because sentinel is present.
    eject(out, config=config, force=False)

    # Listed stale CSV is gone (bounded sweep).
    assert not stale_csv.exists(), (
        "stale CSV listed in the prior MANIFEST must be cleaned"
    )
    # Non-listed CSV survives — sweep is bounded to the prior manifest.
    assert unlisted.exists(), (
        "unlisted CSVs under data/ must NOT be deleted by the bounded sweep"
    )
    # Sidecar at the root survives — sweep never leaves data/.
    assert sidecar.exists()
    assert sidecar.read_text() == "hand-written notes"


def test_nonempty_dir_with_sentinel_with_force_proceeds(tmp_path: Path) -> None:
    """Cell 6: prior parbaked-export AND ``force=True`` → proceeds.
    Force is a no-op when sentinel is already present, but it must not
    fail."""
    config = _seed_db(tmp_path)
    out = tmp_path / "export"
    eject(out, config=config, force=False)

    canary = out / "SIDECAR.txt"
    canary.write_text("user note")

    eject(out, config=config, force=True)

    assert (out / "MANIFEST.md").exists()
    assert canary.exists()
    assert canary.read_text() == "user note"


# -------------------- the "no rmtree" invariant --------------------


def test_eject_module_does_not_import_shutil() -> None:
    """The strongest form of the "no rmtree" invariant: the eject module
    itself doesn't even import ``shutil``. If a future refactor adds
    ``import shutil`` back, that's a smell to investigate — eject's
    file operations are bounded enough that the stdlib's
    ``pathlib.Path.unlink`` / ``mkdir`` / ``write_text`` cover
    everything we need, no recursive-delete primitive required (#290).
    """
    import parbaked.eject as eject_mod

    assert not hasattr(eject_mod, "shutil"), (
        "parbaked.eject must not import shutil (the rmtree primitive is "
        "the #290 footgun) — found shutil at module level"
    )


def test_eject_never_calls_shutil_rmtree(tmp_path: Path) -> None:
    """Belt-and-braces: even though the module no longer imports
    ``shutil``, patch ``shutil.rmtree`` at the stdlib level and assert
    nothing eject calls reaches into it across the matrix. Catches
    anything sneaky a transitive call site might do."""
    import shutil as _shutil

    config = _seed_db(tmp_path)

    scenarios = [
        ("nonexistent-no-force", lambda p: None, {"force": False}),
        ("empty-no-force", lambda p: p.mkdir(), {"force": False}),
        (
            "prior-sentinel-no-force",
            lambda p: eject(p, config=config, force=False),
            {"force": False},
        ),
        (
            "nonempty-no-sentinel-force",
            lambda p: (p.mkdir(), (p / "canary.txt").write_text("x")),
            {"force": True},
        ),
    ]

    for desc, setup, kwargs in scenarios:
        out = tmp_path / f"export-{desc}"
        setup(out)
        with patch.object(_shutil, "rmtree") as spy:
            eject(out, config=config, **kwargs)
            assert not spy.called, (
                f"shutil.rmtree was called during scenario {desc!r}: "
                f"call_args_list={spy.call_args_list}"
            )


# -------------------- exception class --------------------


def test_eject_error_is_a_parbaked_error_subclass() -> None:
    """``EjectError`` must subclass the public ``ParbakedError`` base so
    consumers can ``except ParbakedError`` and catch eject failures
    alongside other parbaked-business-logic errors (#221 hierarchy)."""
    assert issubclass(EjectError, ParbakedError)


def test_eject_error_is_not_a_value_error() -> None:
    """Deliberate departure from ``ParbakedConfigError`` /
    ``ParbakedDeployError`` — eject historically never raised
    ``ValueError`` so we're not inheriting from it. Pin that contract."""
    assert not issubclass(EjectError, ValueError)


# -------------------- MCP surface --------------------


def _make_mcp_project(tmp_path: Path) -> None:
    """Mirror ``test_mcp_server._make_project`` so the MCP test seeds
    the same shape: parbaked.toml + initialized DB."""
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


def test_mcp_tool_eject_refuses_nonempty_dir_without_force(
    tmp_path: Path, monkeypatch
) -> None:
    """The MCP tool surfaces the gate as a structured error, not an
    exception. The agent sees ``{"ok": False, "error": "..."}`` and
    can route to ``force=True`` deliberately rather than crash."""
    _make_mcp_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    target = tmp_path / "user-stuff"
    target.mkdir()
    canary = target / "SAFETY_CANARY.txt"
    canary.write_text("important")

    result = mcp.tool_eject(target_dir="user-stuff")
    assert result["ok"] is False
    assert "error" in result
    assert "force" in result["error"].lower() or "parbaked-export" in result["error"]
    # Canary survives — the MCP refusal never invoked rmtree.
    assert canary.exists()
    assert canary.read_text() == "important"


def test_mcp_tool_eject_with_force_proceeds_on_nonempty_dir(
    tmp_path: Path, monkeypatch
) -> None:
    """The MCP tool exposes ``force=True`` and forwards it to the
    domain function. Same "files overwritten by name, sidecars
    survive" semantics as the Python API."""
    _make_mcp_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    target = tmp_path / "user-stuff"
    target.mkdir()
    canary = target / "SAFETY_CANARY.txt"
    canary.write_text("important")

    result = mcp.tool_eject(target_dir="user-stuff", force=True)
    assert result["ok"] is True
    target_abs = Path(result["target"])
    assert (target_abs / "MANIFEST.md").exists()
    # Canary survives — force=True does NOT imply rmtree.
    assert canary.exists()
    assert canary.read_text() == "important"
