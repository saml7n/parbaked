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

import json
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

from parbaked import __version__

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = REPO_ROOT / "pyproject.toml"
CHANGELOG = REPO_ROOT / "CHANGELOG.md"
SERVER_JSON = REPO_ROOT / "server.json"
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
            drifted.append(f"{pyproject.relative_to(REPO_ROOT)} has no parbaked== pin")
            continue
        if pinned[0] != expected:
            drifted.append(
                f"{pyproject.relative_to(REPO_ROOT)} pins {pinned[0]!r}, expected {expected!r}"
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
            f"__version__ {__version__!r} is a pre-release — CHANGELOG heading not required."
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
        str(p.relative_to(REPO_ROOT)) for p in (REPO_ROOT / "examples").glob("*/pyproject.toml")
    }

    extraneous = changed - allowed
    assert not extraneous, (
        f"Post-release {__version__} has unexpected diffs vs parent "
        f"stable tag {parent}:\n  "
        + "\n  ".join(sorted(extraneous))
        + f"\n\nPEP 440 post-releases must be metadata-only off the "
        f"parent stable. Cut from a hotfix branch off {parent}, NOT "
        f"off main. See feedback_post_releases_branch_off_tag.md and "
        f"#441."
    )


# Stable and PEP 440 post-release tags: ``v1.4.0`` -> (1, 4, 0, 0),
# ``v1.3.2.post2`` -> (1, 3, 2, 2). Pre-release tags (a/b/rc/dev) do not match.
_STABLE_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:\.post(\d+))?$")
_VERSION_PREFIX_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:\.post(\d+))?")


def _parse_stable_tag(tag: str) -> tuple[int, int, int, int] | None:
    m = _STABLE_TAG_RE.match(tag.strip())
    if not m:
        return None
    return (
        int(m.group(1)),
        int(m.group(2)),
        int(m.group(3)),
        int(m.group(4)) if m.group(4) is not None else 0,
    )


def _candidate_prior_stable_tags(tags: list[str], current_version: str) -> list[str]:
    """Return prior stable/post-release tags ordered newest-first.

    Excludes ``v<current_version>`` and any tag >= the current version tuple.
    For a new minor line, the newest candidate is from a previous line.
    """
    m = _VERSION_PREFIX_RE.match(current_version)
    if not m:
        return []
    cur_major, cur_minor, cur_patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    cur_post = int(m.group(4)) if m.group(4) is not None else 0
    cur_is_prerelease = _is_prerelease(current_version)
    current_tag = f"v{current_version}"

    parsed: list[tuple[tuple[int, int, int, int], str]] = []
    for tag in tags:
        if tag == current_tag:
            continue
        key = _parse_stable_tag(tag)
        if key is None:
            continue
        if not cur_is_prerelease and key >= (cur_major, cur_minor, cur_patch, cur_post):
            continue
        if cur_is_prerelease and key >= (cur_major, cur_minor, cur_patch, 0):
            continue
        parsed.append((key, tag))

    parsed.sort(key=lambda item: item[0], reverse=True)

    return [tag for _, tag in parsed]


def _check_server_json_lockstep(
    current: dict[str, Any],
    prior: dict[str, Any],
    prior_tag: str,
) -> list[str]:
    """Compare ``packages[0]`` invariants between current and prior ``server.json``."""
    cur_pkgs = current.get("packages") or []
    prior_pkgs = prior.get("packages") or []
    if not cur_pkgs or not prior_pkgs:
        return [
            f"server.json packages[0] missing (prior {prior_tag}: "
            f"{len(prior_pkgs)} pkg(s), current: {len(cur_pkgs)} pkg(s))."
        ]

    cur_pkg = cur_pkgs[0]
    prior_pkg = prior_pkgs[0]
    drifts: list[str] = []
    for field in ("identifier", "registryType", "runtimeArguments"):
        cur_val = cur_pkg.get(field)
        prior_val = prior_pkg.get(field)
        if cur_val != prior_val:
            drifts.append(
                f"server.json packages[0].{field} drifted vs {prior_tag}: "
                f"prior={prior_val!r}, current={cur_val!r}. "
                f"If intentional, cherry-pick/sync the change across release lines."
            )
    return drifts


def test_server_json_lockstep_with_prior_stable_tag() -> None:
    """``server.json`` registry metadata (``packages[0].identifier``,
    ``registryType``, ``runtimeArguments``) must stay in lockstep with the
    most recent prior stable tag that ships ``server.json`` (#461).
    """
    try:
        tag_result = subprocess.run(
            ["git", "tag", "--list", "v*"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as exc:
        pytest.skip(f"Could not list git tags for server.json lockstep check: {exc}")

    tags = [line.strip() for line in tag_result.stdout.splitlines() if line.strip()]
    candidates = _candidate_prior_stable_tags(tags, __version__)
    if not candidates:
        pytest.skip(
            f"No prior stable baseline tag for {__version__!r} "
            "(initial release or shallow clone without prior tags)."
        )

    prior_tag: str | None = None
    prior_data: dict[str, Any] | None = None
    for tag in candidates:
        try:
            show = subprocess.run(
                ["git", "show", f"{tag}:server.json"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pytest.skip(f"git show timed out or unavailable while inspecting {tag}")
        if show.returncode == 0:
            prior_tag = tag
            prior_data = json.loads(show.stdout)
            break

    if prior_tag is None or prior_data is None:
        pytest.skip("No prior stable tag contains server.json")

    assert SERVER_JSON.is_file(), (
        f"server.json is missing in current checkout, but prior stable tag "
        f"{prior_tag} ships server.json. Restore server.json or sync the "
        f"removal across release lines."
    )

    current_data = json.loads(SERVER_JSON.read_text())
    drifts = _check_server_json_lockstep(current_data, prior_data, prior_tag)
    assert not drifts, "\n".join(drifts)


def test_candidate_prior_stable_tags_handles_post_releases_and_bootstrap() -> None:
    tags = ["v1.3.2", "v1.3.2.post1", "v1.3.2.post2", "v1.4.0a1", "v1.4.0", "v1.4.1"]
    assert _candidate_prior_stable_tags(tags, "1.4.1") == [
        "v1.4.0",
        "v1.3.2.post2",
        "v1.3.2.post1",
        "v1.3.2",
    ]
    assert _candidate_prior_stable_tags(tags, "1.4.0") == [
        "v1.3.2.post2",
        "v1.3.2.post1",
        "v1.3.2",
    ]
    assert _candidate_prior_stable_tags(["v1.3.2", "v1.3.2.post2"], "1.3.3") == [
        "v1.3.2.post2",
        "v1.3.2",
    ]
    assert _candidate_prior_stable_tags(tags, "1.4.0.post2")[0] == "v1.4.0"
    assert _candidate_prior_stable_tags([], "1.4.0") == []
    assert _candidate_prior_stable_tags(["v1.4.0a1", "v1.4.0", "v1.4.1"], "1.4.0") == []


@pytest.mark.parametrize(
    ("current", "latest_prior"),
    [
        ("1.4.0", "v1.3.2"),
        ("1.5.0", "v1.4.1"),
        ("1.6.0", "v1.5.0"),
        ("1.6.0rc2", "v1.5.0"),
        ("1.7.0", "v1.6.0"),
    ],
)
def test_candidate_prior_stable_tags_falls_back_across_minor_lines(
    current: str, latest_prior: str
) -> None:
    tags = ["v1.6.0", "v1.3.2", "v1.5.0", "v1.4.1", "v1.6.0rc1", "v1.7.0a1"]
    assert _candidate_prior_stable_tags(tags, current)[0] == latest_prior


def test_check_server_json_lockstep_reports_drift() -> None:
    baseline = {
        "packages": [
            {
                "registryType": "pypi",
                "identifier": "parbaked",
                "runtimeArguments": [
                    {"type": "positional", "value": "mcp", "valueHint": "subcommand"}
                ],
            }
        ]
    }
    assert _check_server_json_lockstep(baseline, baseline, "v1.4.0") == []

    drifted = {
        "packages": [
            {
                "registryType": "npm",
                "identifier": "parbaked-mcp",
                "runtimeArguments": [{"type": "positional", "value": "serve"}],
            }
        ]
    }
    drifts = _check_server_json_lockstep(drifted, baseline, "v1.4.0")
    assert len(drifts) == 3
    assert any("identifier" in d and "v1.4.0" in d and "cherry-pick" in d for d in drifts)
    assert any("registryType" in d and "pypi" in d and "npm" in d for d in drifts)
    assert any("runtimeArguments" in d for d in drifts)
