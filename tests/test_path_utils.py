"""Direct tests for ``parbaked._path_utils`` (#428 review).

The consolidation in #428 lifted ``sys.path`` mutation out of
``_autoload_consumer_models`` and ``_autoload_consumer_hooks`` into a
shared helper. Until this file, the helper's two invariants —
idempotency and pre-membership resolve — were only exercised
transitively through autoload tests. Lock them down here.
"""

from __future__ import annotations

import sys
from pathlib import Path

from parbaked._path_utils import ensure_project_root_importable


def test_idempotent_two_calls_leave_one_entry(tmp_path: Path) -> None:
    """Two consecutive calls with the same root must leave exactly one
    entry on ``sys.path``. Hooks-side already had a regression test for
    this (test_hooks_autoload_does_not_duplicate_sys_path_entry); this
    locks the contract at the helper itself."""
    root_str = str(tmp_path.resolve())
    sys.path[:] = [p for p in sys.path if p != root_str]
    try:
        added1 = ensure_project_root_importable(tmp_path)
        added2 = ensure_project_root_importable(tmp_path)
        assert added1 is True
        assert added2 is False
        assert sys.path.count(root_str) == 1
    finally:
        sys.path[:] = [p for p in sys.path if p != root_str]


def test_relative_path_resolves_before_membership_check(
    monkeypatch, tmp_path: Path
) -> None:
    """``Path(".")`` must be resolved to its absolute form *before* the
    ``sys.path`` membership check, or the same cwd would read as
    "missing" and get inserted a second time on every reload (the
    explicit reason the helper docstring documents the resolve)."""
    monkeypatch.chdir(tmp_path)
    cwd_resolved = str(tmp_path.resolve())
    sys.path[:] = [p for p in sys.path if p != cwd_resolved]
    sys.path.insert(0, cwd_resolved)
    try:
        added = ensure_project_root_importable(Path("."))
        assert added is False, (
            "Path('.') was inserted as a duplicate of the resolved cwd — "
            "membership check ran before resolve."
        )
        assert sys.path.count(cwd_resolved) == 1
    finally:
        sys.path[:] = [p for p in sys.path if p != cwd_resolved]
