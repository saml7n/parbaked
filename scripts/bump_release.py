"""Update lockstep release versions and validate the result."""

import argparse
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from assemble_changelog import write_text_atomically

ROOT = Path(__file__).resolve().parents[1]
INIT = Path("src/parbaked/__init__.py")
SCAFFOLD = Path("src/parbaked/operations/scaffold.py")
SCAFFOLD_TEST = Path("tests/test_operations_scaffold.py")
DEPENDENCY_BOUNDS_TEST = Path("tests/test_dependency_bounds.py")
STABLE_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
RELEASE_VERSION = re.compile(
    STABLE_VERSION.pattern + r"(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?"
)
PROJECT_VERSION = re.compile(
    r"(^[ \t]*\[project\][ \t]*(?:#[^\r\n]*)?\r?\n(?:(?![ \t]*\[)[^\r\n]*\r?\n)*?"
    r"""[ \t]*version[ \t]*=[ \t]*["'])[^"'\r\n]+(?=["'])""",
    re.MULTILINE,
)
EXAMPLE_PIN = re.compile(r"""(["']parbaked==)[^"'\r\n]+(?=["'])""")
SERVER_VERSION = re.compile(r'("version"\s*:\s*)"[^"\\]*"')
SCAFFOLD_ASSERTION = re.compile(
    r"""(^[ \t]*assert[ \t]+_SCAFFOLD_PARBAKED_PIN[ \t]*==[ \t]*["'])[^"'\r\n]+(?=["'])""",
    re.MULTILINE,
)
DEPENDENCY_BOUNDS_PIN = re.compile(
    r"""(^[ \t]*\(None,[ \t]*["']parbaked\[mcp\]==)[^"'\r\n]+(?=["'])""",
    re.MULTILINE,
)


def assignment(name: str) -> re.Pattern[str]:
    return re.compile(rf"""(^{name}[ \t]*=[ \t]*["'])[^"'\r\n]+(?=["'])""", re.MULTILINE)


def replace_version(
    path: Path, content: str, pattern: re.Pattern[str], replacement: str, count: int = 1
) -> str:
    updated, matches = pattern.subn(lambda match: match[1] + replacement, content)
    if matches != count:
        raise ValueError(f"{path}: expected {count} version field(s), found {matches}")
    return updated


def update_server(path: Path, content: str, version: str) -> str:
    expected = json.loads(content)
    if not isinstance(expected, dict) or not isinstance(expected.get("version"), str):
        raise ValueError(f"{path}: expected a top-level version string")
    expected["version"] = version
    count = 1
    packages = expected.get("packages", [])
    if not isinstance(packages, list) or (packages and not isinstance(packages[0], dict)):
        raise ValueError(f"{path}: expected an array of packages")
    if packages and "version" in packages[0]:
        packages[0]["version"] = version
        count += 1
    updated = replace_version(path, content, SERVER_VERSION, json.dumps(version), count)
    if json.loads(updated) != expected:
        raise ValueError(f"{path}: version fields do not match the MCP manifest layout")
    return updated


def plan_updates(root: Path, version: str, *, bump_scaffold_pin: bool) -> dict[Path, str]:
    examples = root / "examples"
    targets = {
        Path("pyproject.toml"): PROJECT_VERSION,
        Path("server.json"): SERVER_VERSION,
        INIT: assignment("__version__"),
        **{
            path.relative_to(root): EXAMPLE_PIN
            for example in sorted(examples.iterdir())
            if (path := example / "pyproject.toml").is_file()
        },
    }
    if bump_scaffold_pin:
        targets[SCAFFOLD] = assignment("_SCAFFOLD_PARBAKED_PIN")
        targets[SCAFFOLD_TEST] = SCAFFOLD_ASSERTION
        targets[DEPENDENCY_BOUNDS_TEST] = DEPENDENCY_BOUNDS_PIN

    updates = {}
    for path, pattern in targets.items():
        content = (root / path).read_bytes().decode("utf-8")
        updated = (
            update_server(path, content, version)
            if path == Path("server.json")
            else replace_version(path, content, pattern, version)
        )
        if path == SCAFFOLD_TEST:
            updated = re.sub(
                rf"(#[^\r\n]*last PyPI release \(){STABLE_VERSION.pattern}(?=\))",
                rf"\g<1>{version}",
                updated,
            )
        if updated != content:
            updates[path] = updated
    return updates


def assemble_changelog(args: argparse.Namespace, version: str, *, keep_fragments: bool) -> None:
    command = [
        sys.executable,
        str(Path(__file__).with_name("assemble_changelog.py").resolve()),
        "--version",
        version,
    ]
    if args.date is not None:
        command.extend(["--date", args.date])
    if args.summary is not None:
        command.extend(["--summary", args.summary])
    if keep_fragments:
        command.append("--keep-fragments")
    if args.dry_run:
        command.append("--dry-run")
    subprocess.run(command, cwd=args.repo_root, check=True)


def validate_release(root: Path, version: str) -> None:
    tests = ["tests/test_release_consistency.py"]
    if STABLE_VERSION.fullmatch(version):
        tests.extend(
            str(path) for path in (SCAFFOLD_TEST, DEPENDENCY_BOUNDS_TEST) if (root / path).is_file()
        )
    subprocess.run(
        [sys.executable, "-m", "pytest", "-o", "pythonpath=src", *tests],
        cwd=root,
        check=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="The scaffold pin stays on the last PyPI-published version by default.",
    )
    parser.add_argument("version", help="release version (optional leading v)")
    parser.add_argument("--repo-root", default=ROOT, type=Path, help="checkout to update")
    parser.add_argument("--dry-run", action="store_true", help="preview without writing")
    parser.add_argument("--assemble-changelog", action="store_true", help="assemble fragments")
    parser.add_argument(
        "--date", help="changelog release date (YYYY-MM-DD); specify it for retries across days"
    )
    parser.add_argument("--summary", help="optional changelog summary")
    parser.add_argument("--keep-fragments", action="store_true", help="keep assembled fragments")
    parser.add_argument(
        "--bump-scaffold-pin",
        action="store_true",
        help="also update the scaffold pin and its test expectations after publishing to PyPI",
    )
    parser.add_argument(
        "--skip-validate", action="store_true", help="skip release validation tests"
    )
    args = parser.parse_args()
    version = args.version.removeprefix("v")
    if not RELEASE_VERSION.fullmatch(version):
        parser.error(
            f"invalid release version {args.version!r}: expected a PEP 440 "
            "MAJOR.MINOR.PATCH with optional pre/post/dev suffixes"
        )
    if args.bump_scaffold_pin and not STABLE_VERSION.fullmatch(version):
        parser.error("--bump-scaffold-pin requires a stable MAJOR.MINOR.PATCH version")
    if not args.assemble_changelog and (
        args.date is not None or args.summary is not None or args.keep_fragments
    ):
        parser.error("--date, --summary and --keep-fragments require --assemble-changelog")

    validate = not args.dry_run and not args.skip_validate
    defer_cleanup = args.assemble_changelog and validate and not args.keep_fragments
    if defer_cleanup and args.date is None:
        args.date = datetime.now(UTC).date().isoformat()

    try:
        updates = plan_updates(args.repo_root, version, bump_scaffold_pin=args.bump_scaffold_pin)
        if args.assemble_changelog:
            assemble_changelog(args, version, keep_fragments=args.keep_fragments or defer_cleanup)
        for path, updated in updates.items():
            if not args.dry_run:
                write_text_atomically(args.repo_root / path, updated)
            action = "Would update" if args.dry_run else "Updated"
            print(f"{action} {path} to {version}", flush=True)
        if not updates:
            print(f"Version files already match {version}.", flush=True)
        if validate:
            validate_release(args.repo_root, version)
        if defer_cleanup:
            assemble_changelog(args, version, keep_fragments=False)
    except subprocess.CalledProcessError as exc:
        parser.exit(exc.returncode)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
