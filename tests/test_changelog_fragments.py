import os
import runpy
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "assemble_changelog.py"
PREAMBLE = "# Changelog\n\nThis is the version history.\n\n"
HISTORY = "## [1.4.1] — 2026-12-25\n\n### Fixed\n\n- Earlier fix.\n"


def run_assembler(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], cwd=cwd, capture_output=True, text=True, check=False
    )


@pytest.fixture
def release_files(tmp_path):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(PREAMBLE + HISTORY, encoding="utf-8")
    fragments = tmp_path / "CHANGELOG.d"
    fragments.mkdir()
    return changelog, fragments


def test_assembly_preserves_history_orders_categories_and_consumes_fragments(
    tmp_path, release_files
):
    changelog, fragments = release_files
    (fragments / "README.md").write_text("Not a fragment", encoding="utf-8")
    (fragments / ".hidden.md").write_text("Not a fragment", encoding="utf-8")
    (fragments / "50.md").write_text(
        "### Tests\n\n- Coverage.\n\n### Security\n\n- Protection.\n", encoding="utf-8"
    )
    (fragments / "42.fixed.md").write_text("- Later fix.\n", encoding="utf-8")
    (fragments / "17.md").write_text(
        "### Fixed\n\n- Earlier fix\n  with detail.\n\n### Added\n\n- Feature.\n",
        encoding="utf-8",
    )

    result = run_assembler(
        tmp_path,
        "--version",
        "v1.5.0a1",
        "--date",
        "2026-12-26",
        "--summary",
        "Release highlights.",
    )

    assert result.returncode == 0, result.stderr
    assert changelog.read_text(encoding="utf-8") == (
        PREAMBLE + "## [1.5.0a1] — 2026-12-26\n\nRelease highlights.\n\n"
        "### Security\n\n- Protection.\n\n### Added\n\n- Feature.\n\n"
        "### Fixed\n\n- Earlier fix\n  with detail.\n- Later fix.\n\n"
        "### Tests\n\n- Coverage.\n\n" + HISTORY
    )
    assert {path.name for path in fragments.iterdir()} == {"README.md", ".hidden.md"}


def test_dry_run_supports_custom_paths_and_does_not_write(tmp_path):
    changelog = tmp_path / "history.md"
    changelog.write_text(PREAMBLE + HISTORY, encoding="utf-8")
    fragments = tmp_path / "pending"
    fragments.mkdir()
    fragment = fragments / "12.changed.md"
    fragment.write_text("- Change.\n", encoding="utf-8")

    result = run_assembler(
        tmp_path,
        "--changelog",
        changelog.name,
        "--fragments-dir",
        fragments.name,
        "--version",
        "1.5.0",
        "--date",
        "2026-12-26",
        "--dry-run",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "## [1.5.0] — 2026-12-26\n\n### Changed\n\n- Change.\n"
    assert changelog.read_text(encoding="utf-8") == PREAMBLE + HISTORY
    assert fragment.read_text(encoding="utf-8") == "- Change.\n"


def test_issue_slugs_allow_multiple_fragments_for_one_issue(tmp_path, release_files):
    _, fragments = release_files
    (fragments / "960-a.md").write_text("### Added\n\n- First.\n", encoding="utf-8")
    (fragments / "960-b.md").write_text("### Added\n\n- Second.\n", encoding="utf-8")
    (fragments / "960-extra-docs.added.md").write_text("- Third.\n", encoding="utf-8")

    result = run_assembler(tmp_path, "--version", "1.5.0", "--dry-run")

    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith("### Added\n\n- First.\n- Second.\n- Third.\n")


def test_keep_fragments_defaults_to_utc_date_and_preserves_crlf(tmp_path, release_files):
    changelog, fragments = release_files
    original = (PREAMBLE + HISTORY).replace("\n", "\r\n").encode()
    changelog.write_bytes(original)
    fragment = fragments / "12.deprecated.md"
    fragment.write_text("- Old option.\n", encoding="utf-8")

    before = datetime.now(UTC).date()
    result = run_assembler(tmp_path, "--version", "1.5.0", "--keep-fragments")
    after = datetime.now(UTC).date()

    assert result.returncode == 0, result.stderr
    assert fragment.is_file()
    assert changelog.read_bytes() in {
        PREAMBLE.replace("\n", "\r\n").encode()
        + f"## [1.5.0] — {day}\r\n\r\n### Deprecated\r\n\r\n- Old option.\r\n\r\n".encode()
        + HISTORY.replace("\n", "\r\n").encode()
        for day in (before, after)
    }


@pytest.mark.parametrize("populate", [True, False])
def test_check_validates_with_no_version_or_changelog(tmp_path, release_files, populate):
    changelog, fragments = release_files
    changelog.unlink()
    if populate:
        (fragments / "12.removed.md").write_text("- Old option.\n", encoding="utf-8")
    result = run_assembler(tmp_path, "--check")

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"Validated {int(populate)} changelog fragment(s).\n"
    assert not changelog.exists()
    assert len(list(fragments.iterdir())) == int(populate)


@pytest.mark.parametrize(
    ("name", "content", "error"),
    [
        ("12.md", "", "expected a bullet list"),
        ("12.md", "### Added\n\n### Fixed\n\n- Fix.\n", "expected a bullet list for Added"),
        ("12.md", "- Note.\n", "expected a category heading"),
        ("12.md", "### Added\n\nUnbulleted note.\n", "expected a '- ' bullet"),
        ("12.md", "### Notes\n\n- Note.\n", "unknown category 'Notes'"),
        ("12.notes.md", "- Note.\n", "unknown category 'notes'"),
        ("12.fixed.md", "### Added\n\n- Note.\n", "omit headings"),
        ("notes.md", "- Note.\n", "expected <issue-or-pr>[-<slug>][.<category>].md"),
    ],
)
def test_check_rejects_invalid_fragments(tmp_path, release_files, name, content, error):
    changelog, fragments = release_files
    fragment = fragments / name
    fragment.write_text(content, encoding="utf-8")

    result = run_assembler(tmp_path, "--check")

    assert result.returncode != 0
    assert name in result.stderr
    assert error in result.stderr
    assert changelog.read_text(encoding="utf-8") == PREAMBLE + HISTORY
    assert fragment.read_text(encoding="utf-8") == content


def test_assembly_requires_fragments(tmp_path, release_files):
    changelog, _ = release_files
    result = run_assembler(tmp_path, "--version", "1.5.0")

    assert result.returncode != 0
    assert "no fragments to assemble" in result.stderr
    assert changelog.read_text(encoding="utf-8") == PREAMBLE + HISTORY


@pytest.mark.parametrize("version", ["1.5.0a1", "1.5.0-rc.1", "1.5.0.post1.dev2+build.3"])
def test_release_version_allows_suffixes(tmp_path, release_files, version):
    _, fragments = release_files
    (fragments / "12.fixed.md").write_text("- Fix.\n", encoding="utf-8")

    result = run_assembler(tmp_path, "--version", version, "--dry-run")

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(f"## [{version}] — ")


def test_incomplete_release_version_is_rejected_without_writing(tmp_path, release_files):
    changelog, fragments = release_files
    fragment = fragments / "12.fixed.md"
    fragment.write_text("- Fix.\n", encoding="utf-8")

    result = run_assembler(tmp_path, "--version", "1.5")

    assert result.returncode != 0
    assert "expected MAJOR.MINOR.PATCH" in result.stderr
    assert changelog.read_text(encoding="utf-8") == PREAMBLE + HISTORY
    assert fragment.is_file()


def test_assembly_validates_every_fragment_before_writing(tmp_path, release_files):
    changelog, fragments = release_files
    (fragments / "12.fixed.md").write_text("- Fix.\n", encoding="utf-8")
    (fragments / "13.added.md").write_text("", encoding="utf-8")

    result = run_assembler(tmp_path, "--version", "1.5.0")

    assert result.returncode != 0
    assert "13.added.md" in result.stderr
    assert changelog.read_text(encoding="utf-8") == PREAMBLE + HISTORY
    assert {path.name for path in fragments.iterdir()} == {"12.fixed.md", "13.added.md"}


def test_failed_changelog_write_leaves_history_and_fragments_intact(
    tmp_path, release_files, monkeypatch, capsys
):
    changelog, fragments = release_files
    fragment = fragments / "12.fixed.md"
    fragment.write_text("- Fix.\n", encoding="utf-8")
    named_tempfile = tempfile.NamedTemporaryFile

    @contextmanager
    def failing_tempfile(*args, **kwargs):
        with named_tempfile(*args, **kwargs) as temp_file:
            write = temp_file.write

            def write_then_fail(data):
                write(data[:10])
                raise OSError("simulated write failure")

            temp_file.write = write_then_fail
            yield temp_file

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", failing_tempfile)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--version", "1.5.0"])
    with pytest.raises(SystemExit, match="1"):
        runpy.run_path(str(SCRIPT), run_name="__main__")

    assert "simulated write failure" in capsys.readouterr().err
    assert changelog.read_text(encoding="utf-8") == PREAMBLE + HISTORY
    assert fragment.read_text(encoding="utf-8") == "- Fix.\n"
    assert set(tmp_path.iterdir()) == {changelog, fragments}


def test_nonempty_unreleased_section_blocks_assembly(tmp_path, release_files):
    changelog, fragments = release_files
    original = PREAMBLE + "## [Unreleased]\n\n### Changed\n\n- Pending note.\n\n" + HISTORY
    changelog.write_text(original, encoding="utf-8")
    fragment = fragments / "12.fixed.md"
    fragment.write_text("- Fix.\n", encoding="utf-8")

    result = run_assembler(tmp_path, "--version", "1.5.0")

    assert result.returncode != 0
    assert "move [Unreleased] notes into CHANGELOG.d/" in result.stderr
    assert changelog.read_text(encoding="utf-8") == original
    assert fragment.is_file()


@pytest.mark.parametrize("history", [HISTORY, ""])
def test_release_is_inserted_after_empty_unreleased_section(tmp_path, release_files, history):
    changelog, fragments = release_files
    heading = "## [Unreleased]"
    changelog.write_text(
        PREAMBLE + heading + ("\n\n" + history if history else ""), encoding="utf-8"
    )
    (fragments / "12.fixed.md").write_text("- Fix.\n", encoding="utf-8")

    result = run_assembler(tmp_path, "--version", "1.5.0", "--date", "2026-12-26")

    assert result.returncode == 0, result.stderr
    assert changelog.read_text(encoding="utf-8") == (
        PREAMBLE + heading + "\n\n## [1.5.0] — 2026-12-26\n\n### Fixed\n\n- Fix.\n\n" + history
    )


def test_duplicate_release_is_rejected_without_writing(tmp_path, release_files):
    changelog, fragments = release_files
    fragment = fragments / "12.fixed.md"
    fragment.write_text("- Fix.\n", encoding="utf-8")

    result = run_assembler(tmp_path, "--version", "v1.4.1")

    assert result.returncode != 0
    assert "release 1.4.1 already exists" in result.stderr
    assert changelog.read_text(encoding="utf-8") == PREAMBLE + HISTORY
    assert fragment.is_file()


@pytest.mark.parametrize("change", [None, "fragment", "section"])
def test_retry_after_second_fragment_unlink_fails(
    tmp_path, release_files, monkeypatch, capsys, change
):
    changelog, fragments = release_files
    first = fragments / "12.fixed.md"
    second = fragments / "13.fixed.md"
    first.write_text("- First fix.\n", encoding="utf-8")
    second.write_text("- Second fix.\n", encoding="utf-8")
    unlink = Path.unlink
    record = tmp_path / ".CHANGELOG.md.cleanup.json"
    fail_once = True

    def interrupted_unlink(path, *args, **kwargs):
        nonlocal fail_once
        if path == Path("CHANGELOG.d") / second.name and fail_once:
            fail_once = False
            raise OSError("simulated second unlink failure")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", interrupted_unlink)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--version", "1.5.0", "--date", "2026-12-26"])
    with pytest.raises(SystemExit, match="1"):
        runpy.run_path(str(SCRIPT), run_name="__main__")

    assert "simulated second unlink failure" in capsys.readouterr().err
    written = changelog.read_bytes()
    assert b"- First fix.\n- Second fix.\n" in written
    assert not first.exists()
    assert second.is_file()
    assert record.is_file()

    def unexpected_write(*args, **kwargs):
        pytest.fail("retry attempted to replace a file")

    monkeypatch.setattr(os, "replace", unexpected_write)
    if change == "fragment":
        second.write_text("- Changed fix.\n", encoding="utf-8")
        expected_error = "pending cleanup does not match"
    elif change == "section":
        changelog.write_bytes(written.replace(b"- First fix.", b"- Edited fix."))
        expected_error = "release 1.5.0 already exists with different contents"

    if change is not None:
        with pytest.raises(SystemExit, match="1"):
            runpy.run_path(str(SCRIPT), run_name="__main__")
        assert expected_error in capsys.readouterr().err
        assert second.is_file()
        assert record.is_file()
        return

    runpy.run_path(str(SCRIPT), run_name="__main__")

    assert not second.exists()
    assert not record.exists()
    assert changelog.read_bytes() == written


def test_identical_existing_release_can_consume_fragments(tmp_path, release_files):
    changelog, fragments = release_files
    fragment = fragments / "12.fixed.md"
    fragment.write_text("- Earlier fix.\n", encoding="utf-8")
    args = ("--version", "1.4.1", "--date", "2026-12-25")

    result = run_assembler(tmp_path, *args)

    assert result.returncode == 0, result.stderr
    assert not fragment.exists()
    assert changelog.read_text(encoding="utf-8") == PREAMBLE + HISTORY


def test_repo_fragments_are_valid():
    result = run_assembler(ROOT, "--check")
    assert result.returncode == 0, result.stderr
