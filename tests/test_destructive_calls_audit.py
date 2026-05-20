"""Audit rule: every destructive filesystem call in ``src/parbaked/cli/``
or ``src/parbaked/operations/`` must have a ``# safety: ...`` comment
within the 3 lines above it.

Motivated by the #389 / #402 data-loss-class bug pattern. The bug
lives in the *absence* of a guard, not in the presence of bad code,
so a static reviewer (human or Devin) reading the diff doesn't
necessarily flag it. Force the author to write the safety argument
next to the call so a future reader can verify it.

See #397 for the convention. Categories of guard the author should
name in the comment:

* ``sentinel`` — only deletes if a known marker file is present
  (e.g. ``parbaked.toml`` for ``new --force`` (#290)).
* ``lifetime`` — only deletes files this command created in its
  own lifetime (e.g. ``.parbaked/dev_port``, tempfiles).
* ``user-confirm`` — only deletes after a ``typer.prompt`` /
  ``typer.confirm`` that requires the operator to type the
  target's name.
* ``sandbox`` — only deletes within a tmp dir we own
  (``tempfile.TemporaryDirectory()`` context).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

# ``(module, attr)`` pairs we want to flag when seen as
# ``<module>.<attr>(...)`` calls. Path-method calls are handled
# separately because the receiver is a ``Path`` instance, not a
# module name we can match statically.
DESTRUCTIVE_MODULE_CALLS: set[tuple[str, str]] = {
    ("shutil", "rmtree"),
    ("shutil", "move"),
    ("os", "unlink"),
    ("os", "remove"),
}

# Attribute names that, when called on anything other than the ``os``
# module (handled above), we treat as destructive. ``Path.unlink``
# and ``Path.rmdir`` are the common ones. Some false positives are
# expected — e.g. an unrelated class with an ``unlink`` method —
# and the ``# safety:`` comment convention accommodates them
# (annotate with ``# safety: not-a-path``).
PATH_DESTRUCTIVE_METHODS: set[str] = {"unlink", "rmtree", "rmdir"}

WATCHED_DIRS: tuple[str, ...] = (
    "src/parbaked/cli",
    "src/parbaked/operations",
)

SAFETY_COMMENT_PREFIX = "# safety:"


def _has_safety_comment_above(source_lines: list[str], lineno: int) -> bool:
    """Return True if a ``# safety: ...`` comment appears within the
    3 lines above ``lineno`` (1-indexed). Allows blank lines and
    other comments between the safety line and the call so a multi-
    line explanation block can wrap the destructive operation.
    """
    # ``lineno`` is 1-indexed; ``source_lines[lineno - 1]`` is the
    # call itself. Walk the three lines above it.
    start = max(0, lineno - 4)
    end = lineno - 1
    return any(
        raw.strip().startswith(SAFETY_COMMENT_PREFIX)
        for raw in source_lines[start:end]
    )


def _iter_destructive_calls(
    tree: ast.AST,
) -> list[tuple[int, str]]:
    """Yield ``(lineno, description)`` for every destructive call in
    ``tree`` that the audit cares about.
    """
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue

        # ``<module>.<attr>(...)`` — match the explicit module pairs.
        if isinstance(func.value, ast.Name):
            pair = (func.value.id, func.attr)
            if pair in DESTRUCTIVE_MODULE_CALLS:
                hits.append((node.lineno, f"{pair[0]}.{pair[1]}()"))
                continue
            # No ``os.*`` skip-branch — an earlier draft suppressed any
            # ``os.<attr>`` call when ``<attr>`` was in
            # ``PATH_DESTRUCTIVE_METHODS``, but that silently bypassed
            # ``os.rmdir`` (not in ``DESTRUCTIVE_MODULE_CALLS`` because
            # it only deletes empty dirs, but still worth auditing). The
            # ``continue`` above already prevents double-reporting for
            # ``os.unlink`` / ``os.remove``; anything else under ``os.*``
            # falls through to the generic check (Devin caught this —
            # #397 review).

        # ``<expr>.<attr>(...)`` where ``<attr>`` looks like a
        # destructive path method.
        if func.attr in PATH_DESTRUCTIVE_METHODS:
            hits.append((node.lineno, f".{func.attr}()"))
    return hits


@pytest.mark.parametrize("watched_dir", WATCHED_DIRS)
def test_destructive_calls_have_safety_comment(watched_dir: str) -> None:
    """Every destructive filesystem op in CLI / operations modules
    must have a ``# safety: ...`` comment naming the guard
    (sentinel / lifetime / user-confirm / sandbox).
    """
    repo_root = Path(__file__).parent.parent
    target_dir = repo_root / watched_dir
    assert target_dir.is_dir(), (
        f"Watched directory {watched_dir!r} not found at {target_dir} "
        "— refactor moved the code? Update WATCHED_DIRS in this test."
    )

    violations: list[str] = []
    for py_file in sorted(target_dir.rglob("*.py")):
        source = py_file.read_text()
        source_lines = source.splitlines()
        tree = ast.parse(source, filename=str(py_file))
        for lineno, label in _iter_destructive_calls(tree):
            if not _has_safety_comment_above(source_lines, lineno):
                rel = py_file.relative_to(repo_root)
                violations.append(
                    f"{rel}:{lineno} {label} lacks a `# safety: ...` "
                    f"comment within 3 lines above"
                )

    assert not violations, (
        "Destructive filesystem calls without a safety comment:\n"
        + "\n".join(violations)
        + "\n\nAdd a `# safety: ...` comment within 3 lines above each, "
        "naming the guard (sentinel / lifetime / user-confirm / "
        "sandbox). See #397 / #389 / #402 for the convention and "
        "the motivating data-loss incidents."
    )


# --------------------------------------------------------------------
# Self-tests for the audit helpers — make sure the check itself
# isn't over-broad (catches a call without a comment) or over-narrow
# (misses one within range).
# --------------------------------------------------------------------


def test_audit_flags_unannotated_call(tmp_path: Path) -> None:
    """The audit's AST walk must flag an ``unlink()`` with no
    ``# safety:`` line within 3 lines above.
    """
    src = (
        "from pathlib import Path\n"
        "def go(p: Path) -> None:\n"
        "    p.unlink()\n"
    )
    tree = ast.parse(src)
    hits = _iter_destructive_calls(tree)
    assert hits == [(3, ".unlink()")]
    assert not _has_safety_comment_above(src.splitlines(), hits[0][0])


def test_audit_accepts_annotated_call() -> None:
    """A call with a ``# safety:`` line within the 3 lines above
    must pass the check.
    """
    src = (
        "from pathlib import Path\n"
        "def go(p: Path) -> None:\n"
        "    # safety: lifetime — tempfile we created above\n"
        "    p.unlink()\n"
    )
    lines = src.splitlines()
    tree = ast.parse(src)
    hits = _iter_destructive_calls(tree)
    assert hits == [(4, ".unlink()")]
    assert _has_safety_comment_above(lines, hits[0][0])


def test_audit_flags_shutil_rmtree() -> None:
    """``shutil.rmtree`` is the canonical #389 hazard — must be
    caught by the module-call branch.
    """
    src = (
        "import shutil\n"
        "def go(d):\n"
        "    shutil.rmtree(d)\n"
    )
    tree = ast.parse(src)
    hits = _iter_destructive_calls(tree)
    assert hits == [(3, "shutil.rmtree()")]


def test_audit_ignores_safety_comment_too_far_above() -> None:
    """A ``# safety:`` line 4+ lines above the call doesn't count
    — the convention is the comment stays next to the call so
    a future refactor doesn't separate them.
    """
    src_lines = [
        "from pathlib import Path",  # 1
        "# safety: lifetime",  # 2
        "x = 1",  # 3
        "y = 2",  # 4
        "z = 3",  # 5
        "Path('/tmp/x').unlink()",  # 6
    ]
    assert not _has_safety_comment_above(src_lines, lineno=6)
