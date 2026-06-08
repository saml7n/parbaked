"""Four-file lockstep release-consistency check (#322).

The v1.3.0a7 incident shipped a release where ``parbaked.__version__``
moved but ``examples/*/pyproject.toml`` and the CHANGELOG didn't. The
release commit went direct to ``main`` with no PR, so the per-PR
``test_examples.py`` lockstep check never fired. Branch protection
(#367) now blocks direct pushes, but the deeper fix is to harden the
lockstep contract itself: a single test that fails the moment any of
the four version-bearing sources drifts.

Four sources must agree on the version string for every release:

1. ``pyproject.toml`` ``version = "X"``
2. ``src/parbaked/__init__.py`` ``__version__ = "X"`` (imported live via
   ``parbaked.__version__``).
3. Every ``examples/*/pyproject.toml`` pinning ``parbaked==X``.
4. ``CHANGELOG.md`` carrying a ``## [X] —`` heading.

Check 4 is skipped for pre-release / dev versions (``a``, ``b``, ``rc``,
``dev``): mid-cycle alpha bumps don't always get their own CHANGELOG
heading.
"""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

import pytest

from parbaked import __version__

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = REPO_ROOT / "pyproject.toml"
CHANGELOG = REPO_ROOT / "CHANGELOG.md"
EXAMPLES_DIR = REPO_ROOT / "examples"

# Versions with these substrings are pre-release / dev — they're allowed
# to ship without a CHANGELOG heading.
_PRERELEASE_RE = re.compile(r"(a|b|rc|dev)\d*", re.IGNORECASE)

# PEP 440 post-release: ``X.Y.Z.postN``. Used by
# ``test_post_release_has_no_behavioural_diff_vs_parent_stable`` to derive
# the parent stable tag (``1.3.2.post1`` → ``v1.3.2``) — see #441 and
# feedback_post_releases_branch_off_tag.md for the motivating incident.
_POST_RE = re.compile(r"^(\d+\.\d+\.\d+)\.post\d+$")


def _parent_stable_tag(version: str) -> str | None:
    """Return the parent stable tag for a post-release version
    (``1.3.2.post1`` → ``v1.3.2``), or None if ``version`` is not a
    PEP 440 post-release."""
    m = _POST_RE.match(version)
    return f"v{m.group(1)}" if m else None


def _is_prerelease(version: str) -> bool:
    """Match PEP 440-style pre-release tails: ``1.3.0a7``, ``2.0.0b1``,
    ``1.5.0rc2``, ``0.9.0.dev3`` all return True; ``1.3.0`` returns False."""
    # Strip the leading ``MAJOR.MINOR.PATCH`` prefix; anything left over
    # that contains an a/b/rc/dev marker is a pre-release.
    tail = re.sub(r"^\d+\.\d+\.\d+", "", version)
    return bool(_PRERELEASE_RE.search(tail))


def _iter_example_pyprojects() -> list[Path]:
    return sorted(
        child / "pyproject.toml"
        for child in EXAMPLES_DIR.iterdir()
        if child.is_dir() and (child / "pyproject.toml").is_file()
    )


def test_pyproject_version_matches_dunder_version() -> None:
    """``pyproject.toml`` ``version`` and ``parbaked.__version__`` must
    agree — they're the same package and pip resolves on the former."""
    data = tomllib.loads(PYPROJECT.read_text())
    declared = data["project"]["version"]
    assert declared == __version__, (
        f"pyproject.toml version {declared!r} != parbaked.__version__ "
        f"{__version__!r} — bump them together."
    )


def test_examples_pin_current_version() -> None:
    """Every ``examples/*/pyproject.toml`` must pin
    ``parbaked==<__version__>``. Duplicates ``test_examples.py``'s
    per-example assertion but in a single flat list so a drifted release
    fails one test, not six.

    These in-tree examples are dev-repo fixtures bumped in lockstep with
    each release (a DEV-VERSION pin — "this release's version"). NOTE:
    post-#980 the user-visible scaffolder no longer mirrors this — it pins
    the last *PyPI-published* version (``_SCAFFOLD_PARBAKED_PIN``) so a
    freshly-scaffolded app resolves under the tag-only flow. The examples
    are validated via local-build-from-tag, so tracking ``__version__``
    here stays correct."""
    expected = f"parbaked=={__version__}"
    drifted: list[str] = []
    for pyproject in _iter_example_pyprojects():
        data = tomllib.loads(pyproject.read_text())
        deps = data.get("project", {}).get("dependencies", [])
        pinned = [d for d in deps if d.startswith("parbaked==")]
        if not pinned:
            drifted.append(
                f"{pyproject.relative_to(REPO_ROOT)} has no parbaked== pin"
            )
            continue
        if pinned[0] != expected:
            drifted.append(
                f"{pyproject.relative_to(REPO_ROOT)} pins {pinned[0]!r}, "
                f"expected {expected!r}"
            )
    assert not drifted, "examples drifted from __version__:\n  " + "\n  ".join(drifted)


def test_changelog_has_heading_for_current_version() -> None:
    """``CHANGELOG.md`` must contain a ``## [<__version__>] —`` heading
    for the live version. Skipped for pre-releases — those don't always
    get their own heading.

    The heading is the en-dash form ``## [1.3.0] — 2026-05-19`` used by
    every existing release section; the regex matches both ``—`` (em
    dash) and ``-`` (ASCII hyphen) so a future author with a different
    keyboard doesn't fail the check on a typographic mismatch."""
    if _is_prerelease(__version__):
        pytest.skip(
            f"__version__ {__version__!r} is a pre-release — CHANGELOG "
            "heading not required."
        )
    text = CHANGELOG.read_text()
    pattern = re.compile(
        rf"^##\s+\[{re.escape(__version__)}\]\s+[—-]\s+",
        re.MULTILINE,
    )
    assert pattern.search(text), (
        f"CHANGELOG.md is missing a ## [{__version__}] — <date> heading. "
        "Add the release section before tagging."
    )


def test_post_release_has_no_behavioural_diff_vs_parent_stable() -> None:
    """PEP 440 post-releases must be metadata-only off the parent stable
    tag. Diff the current commit against ``v<parent>`` and assert every
    changed file is in the allowlist (version metadata, classifiers,
    CHANGELOG entry, README marker, server.json — all things that affect
    the wheel's metadata-rendered surface but not its behaviour).

    Any file outside the allowlist is a contamination signal — the
    post-release was cut from the wrong base. See
    ``feedback_post_releases_branch_off_tag.md`` and the v1.3.2.post1
    near-miss for the motivating incident. Mechanical PEP 440
    enforcement; pairs with the workflow_dispatch tag-creation gate
    tracked separately in #375.

    Skipped for stable, alpha, beta, rc, and dev versions — only fires
    on ``X.Y.Z.postN``.
    """
    parent = _parent_stable_tag(__version__)
    if parent is None:
        pytest.skip(f"{__version__} is not a post-release; nothing to check")

    # ``git diff --name-only <parent> HEAD`` — files changed since the
    # parent stable tag.
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", parent, "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    except subprocess.CalledProcessError as exc:
        pytest.skip(
            f"Couldn't diff against {parent} (tag not fetched locally? "
            f"shallow clone?): {exc.stderr}"
        )
    except subprocess.TimeoutExpired:
        # ``TimeoutExpired`` is NOT a subclass of ``CalledProcessError``
        # (they're siblings under ``SubprocessError``). Without this
        # branch a hanging ``git diff`` (credential prompt, NFS stall,
        # etc.) would raise instead of skipping like the other
        # environmental-failure paths. Devin caught the gap — #441 review.
        pytest.skip(
            "git diff timed out after 10s — likely an environmental hang "
            "(credential prompt, slow FS); skipping rather than failing."
        )
    except FileNotFoundError:
        pytest.skip("git binary not available — running outside a checkout")

    changed = {line for line in result.stdout.splitlines() if line.strip()}
    if not changed:
        return  # no diff — trivially passes

    allowed = {
        "pyproject.toml",
        "src/parbaked/__init__.py",
        "CHANGELOG.md",
        "README.md",
        "server.json",
    }
    # examples/*/pyproject.toml — six per repo, all version-pin-only files.
    allowed |= {
        str(p.relative_to(REPO_ROOT))
        for p in (REPO_ROOT / "examples").glob("*/pyproject.toml")
    }

    extraneous = changed - allowed
    assert not extraneous, (
        f"Post-release {__version__} has unexpected diffs vs parent "
        f"stable tag {parent}:\n  " + "\n  ".join(sorted(extraneous))
        + f"\n\nPEP 440 post-releases must be metadata-only off the "
        f"parent stable. Cut from a hotfix branch off {parent}, NOT "
        f"off main. See feedback_post_releases_branch_off_tag.md and "
        f"#441."
    )
