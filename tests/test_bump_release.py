import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bump_release.py"
SCAFFOLD = "src/parbaked/operations/scaffold.py"
SCAFFOLD_TEST = "tests/test_operations_scaffold.py"
DEPENDENCY_BOUNDS_TEST = "tests/test_dependency_bounds.py"
RELEASE_TEST = "tests/test_release_consistency.py"
ORIGINALS = {
    "pyproject.toml": b'[project]\r\nname = "parbaked"\r\nversion = "1.5.0"\r\n',
    "server.json": (
        b'{"version": "1.5.0", "packages": [{"identifier": "parbaked", "version": "1.5.0"}]}\n'
    ),
    "src/parbaked/__init__.py": b'__version__ = "1.5.0"',
    "examples/inline/pyproject.toml": (
        b'[project]\nversion = "0.0.1"\ndependencies = ["parbaked==1.5.0"]\n'
    ),
    "examples/multiline/pyproject.toml": (
        b"[project]\nversion = '0.0.1'\ndependencies = [\n    'parbaked==1.5.0',\n]\n"
    ),
    SCAFFOLD: b'_SCAFFOLD_PARBAKED_PIN = "1.5.0"\n',
}


def run_bump(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-root", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    for name, content in ORIGINALS.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return tmp_path


@pytest.mark.parametrize("version", ["1.6.0", "1.6.0a1", "1.6.0rc1.dev1", "1.5.0.post1"])
def test_bump_updates_version_fields_in_place(checkout: Path, version: str) -> None:
    result = run_bump(checkout, f"v{version}", "--skip-validate")
    assert result.returncode == 0, result.stderr

    for name, content in ORIGINALS.items():
        expected = content if name == SCAFFOLD else content.replace(b"1.5.0", version.encode())
        assert (checkout / name).read_bytes() == expected

    rerun = run_bump(checkout, version, "--skip-validate")
    assert rerun.returncode == 0, rerun.stderr
    assert rerun.stdout == f"Version files already match {version}.\n"


def test_opt_in_updates_scaffold_pin_and_test_expectations(checkout: Path) -> None:
    pins = {
        SCAFFOLD: ORIGINALS[SCAFFOLD],
        SCAFFOLD_TEST: (
            b"    # Hard-pinned to the last PyPI release (1.5.0).\n"
            b'    assert _SCAFFOLD_PARBAKED_PIN == "1.5.0"\n'
        ),
        DEPENDENCY_BOUNDS_TEST: b'    (None, "parbaked[mcp]==1.5.0"),\n',
    }
    (checkout / "tests").mkdir()
    for path, content in pins.items():
        (checkout / path).write_bytes(content)

    result = run_bump(checkout, "1.6.0", "--bump-scaffold-pin", "--skip-validate")

    assert result.returncode == 0, result.stderr
    for path, content in pins.items():
        assert (checkout / path).read_bytes() == content.replace(b"1.5.0", b"1.6.0")


@pytest.mark.parametrize("version", ["1.6.0a1", "1.6.0.post1"])
def test_opt_in_requires_a_stable_version(checkout: Path, version: str) -> None:
    result = run_bump(checkout, version, "--bump-scaffold-pin", "--skip-validate")

    assert result.returncode == 2
    assert "--bump-scaffold-pin requires a stable" in result.stderr
    for name, content in ORIGINALS.items():
        assert (checkout / name).read_bytes() == content


def test_bump_handles_empty_examples_and_manifest_without_package_version(checkout: Path) -> None:
    for path in (checkout / "examples").glob("*/pyproject.toml"):
        path.unlink()
    server = checkout / "server.json"
    server.write_text('{"version": "1.5.0", "packages": [{"identifier": "parbaked"}]}\n')

    result = run_bump(checkout, "1.6.0", "--skip-validate")

    assert result.returncode == 0, result.stderr
    assert server.read_text() == '{"version": "1.6.0", "packages": [{"identifier": "parbaked"}]}\n'


@pytest.mark.parametrize("dry_run", [False, True])
def test_bump_can_assemble_changelog(checkout: Path, dry_run: bool) -> None:
    changelog = checkout / "CHANGELOG.md"
    previous = "# Changelog\n\n## [1.5.0] — 2026-06-01\n\n- Prior release.\n"
    changelog.write_text(previous, encoding="utf-8")
    fragment = checkout / "CHANGELOG.d" / "123.fixed.md"
    fragment.parent.mkdir()
    fragment.write_text("- Keep versions in sync.\n", encoding="utf-8")
    options = ["--dry-run"] if dry_run else ["--skip-validate"]

    result = run_bump(
        checkout,
        "1.6.0",
        "--assemble-changelog",
        "--date",
        "2026-06-15",
        "--summary",
        "Release summary.",
        "--keep-fragments",
        *options,
    )

    assert result.returncode == 0, result.stderr
    entry = "## [1.6.0] — 2026-06-15\n\nRelease summary.\n\n### Fixed\n\n- Keep versions in sync."
    assert fragment.read_text(encoding="utf-8") == "- Keep versions in sync.\n"
    if dry_run:
        assert entry in result.stdout
        assert "Would update pyproject.toml to 1.6.0" in result.stdout
        assert changelog.read_text(encoding="utf-8") == previous
        for name, content in ORIGINALS.items():
            assert (checkout / name).read_bytes() == content
    else:
        assert changelog.read_text(encoding="utf-8") == previous.replace(
            "## [1.5.0]", f"{entry}\n\n## [1.5.0]"
        )


@pytest.mark.parametrize("validator_passes", [True, False])
def test_bump_runs_validation_after_updating(checkout: Path, validator_passes: bool) -> None:
    validator = checkout / "tests" / "test_release_consistency.py"
    validator.parent.mkdir()
    expected = "1.6.0" if validator_passes else "1.5.0"
    validator.write_text(
        "from parbaked import __version__\n"
        "def test_updated_version():\n"
        f"    assert __version__ == {expected!r}\n"
    )

    result = run_bump(checkout, "1.6.0")

    assert result.returncode == (0 if validator_passes else 1), result.stdout + result.stderr
    assert ("1 passed" if validator_passes else "1 failed") in result.stdout


def test_bump_consumes_fragments_only_after_validation_succeeds(checkout: Path) -> None:
    changelog = checkout / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [1.5.0] — 2026-06-01\n", encoding="utf-8")
    fragment = checkout / "CHANGELOG.d" / "123.fixed.md"
    fragment.parent.mkdir()
    fragment.write_text("- Keep versions in sync.\n", encoding="utf-8")
    validator = checkout / "tests" / "test_release_consistency.py"
    validator.parent.mkdir()
    checks = (
        "from pathlib import Path\n"
        "def test_release():\n"
        "    assert '## [1.6.0] — 2026-06-15' in Path('CHANGELOG.md').read_text()\n"
        "    assert Path('CHANGELOG.d/123.fixed.md').is_file()\n"
    )
    validator.write_text(checks + "    assert False\n", encoding="utf-8")
    args = ("1.6.0", "--assemble-changelog", "--date", "2026-06-15")

    failed = run_bump(checkout, *args)

    assert failed.returncode == 1, failed.stdout + failed.stderr
    assert "1 failed" in failed.stdout
    assert fragment.is_file()
    assembled = changelog.read_bytes()
    assert b"## [1.6.0]" in assembled

    validator.write_text(checks, encoding="utf-8")
    retried = run_bump(checkout, *args)

    assert retried.returncode == 0, retried.stdout + retried.stderr
    assert "1 passed" in retried.stdout
    assert not fragment.exists()
    assert changelog.read_bytes() == assembled


@pytest.mark.parametrize(("version", "expected_exit"), [("1.6.0", 1), ("1.6.0a1", 0)])
@pytest.mark.parametrize("pin_test", [SCAFFOLD_TEST, DEPENDENCY_BOUNDS_TEST])
def test_bump_validates_scaffold_pin_tests_only_for_stable_versions(
    checkout: Path, version: str, expected_exit: int, pin_test: str
) -> None:
    tests = checkout / "tests"
    tests.mkdir()
    (tests / "test_release_consistency.py").write_text("def test_consistency(): pass\n")
    (checkout / pin_test).write_text(
        "from parbaked.operations.scaffold import _SCAFFOLD_PARBAKED_PIN\n"
        "def test_scaffold_pin():\n"
        "    assert _SCAFFOLD_PARBAKED_PIN == '0.0.0'\n"
    )

    result = run_bump(checkout, version)

    assert result.returncode == expected_exit, result.stdout + result.stderr
    if expected_exit:
        assert "test_scaffold_pin" in result.stdout
    else:
        assert "1 passed" in result.stdout


@pytest.mark.parametrize(
    "pin_args", [(), ("--bump-scaffold-pin",)], ids=["pre-tag", "post-publish"]
)
def test_stable_bump_passes_real_release_validation(
    tmp_path: Path, pin_args: tuple[str, ...]
) -> None:
    checkout = tmp_path / "checkout"
    if (ROOT / ".git").exists():
        subprocess.run(
            ["git", "clone", "--quiet", "--shared", "--no-checkout", str(ROOT), str(checkout)],
            capture_output=True,
            text=True,
            check=True,
        )
    shutil.copytree(ROOT / "src", checkout / "src", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(ROOT / "CHANGELOG.d", checkout / "CHANGELOG.d")
    checks = (RELEASE_TEST, SCAFFOLD_TEST, DEPENDENCY_BOUNDS_TEST)
    files = (
        "pyproject.toml",
        "server.json",
        "CHANGELOG.md",
        "tests/conftest.py",
        *checks,
        *(path.relative_to(ROOT) for path in (ROOT / "examples").glob("*/pyproject.toml")),
    )
    for name in files:
        path = checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, path)

    assembly_args = ()
    if "\n## [1.6.0] " not in (checkout / "CHANGELOG.md").read_text(encoding="utf-8"):
        (checkout / "CHANGELOG.d/1063-stable-bump-test.changed.md").write_text(
            "- Exercise stable release validation.\n", encoding="utf-8"
        )
        assembly_args = ("--assemble-changelog", "--date", "2026-06-15")
    pin_files = (SCAFFOLD, SCAFFOLD_TEST, DEPENDENCY_BOUNDS_TEST)
    previous_pins = {name: (checkout / name).read_bytes() for name in pin_files}

    result = run_bump(checkout, "1.6.0", *assembly_args, *pin_args)

    assert result.returncode == 0, result.stdout + result.stderr
    for name in checks:
        assert Path(name).name in result.stdout
    if not pin_args:
        assert {name: (checkout / name).read_bytes() for name in pin_files} == previous_pins
    else:
        assert b'_SCAFFOLD_PARBAKED_PIN = "1.6.0"' in (checkout / SCAFFOLD).read_bytes()


def test_bump_rejects_semver_only_prerelease_suffix(checkout: Path) -> None:
    result = run_bump(checkout, "1.6.0-foo", "--skip-validate")

    assert result.returncode == 2
    assert "invalid release version" in result.stderr
    for name, content in ORIGINALS.items():
        assert (checkout / name).read_bytes() == content


@pytest.mark.parametrize(
    ("version", "broken_file", "error"),
    [
        ("not-a-version", None, "invalid release version"),
        ("1.6.0", SCAFFOLD, SCAFFOLD),
        ("1.6.0", "server.json", "server.json"),
    ],
)
def test_bump_rejects_invalid_input_before_editing(
    checkout: Path, version: str, broken_file: str | None, error: str
) -> None:
    if broken_file:
        (checkout / broken_file).unlink()

    options = ["--bump-scaffold-pin"] if broken_file == SCAFFOLD else []
    result = run_bump(checkout, version, "--skip-validate", *options)

    assert result.returncode != 0
    assert error in result.stderr
    for name, content in ORIGINALS.items():
        if name != broken_file:
            assert (checkout / name).read_bytes() == content
