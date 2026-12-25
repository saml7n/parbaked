"""Validate pending changelog fragments and assemble a release entry."""

import argparse
import os
import re
import stat
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path

CATEGORIES = ("Security", "Added", "Changed", "Deprecated", "Removed", "Fixed", "Tests")
CATEGORY_NAMES = {category.lower(): category for category in CATEGORIES}
FRAGMENT_NAME = re.compile(r"[0-9]+(?:-[0-9a-zA-Z]+)*(?:\.([a-zA-Z]+))?\.md")
RELEASE_HEADING = re.compile(r"^## \[([^\]\r\n]+)\][^\r\n]*", re.MULTILINE)
RELEASE_VERSION = re.compile(
    r"[0-9]+\.[0-9]+\.[0-9]+"
    r"(?:(?:[ab]|rc)[0-9]+|-[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?"
    r"(?:\.post[0-9]+)?(?:\.dev[0-9]+)?"
    r"(?:\+[0-9a-zA-Z-]+(?:[._-][0-9a-zA-Z-]+)*)?"
)
BULLET = re.compile(r"-[ \t]+\S")


def parse_fragment(path: Path, sections: dict[str, list[str]]) -> None:
    match = FRAGMENT_NAME.fullmatch(path.name)
    if not match:
        raise ValueError(f"{path}: expected <issue-or-pr>[-<slug>][.<category>].md")

    suffix = match[1]
    category = None
    if suffix:
        category = CATEGORY_NAMES.get(suffix.lower())
        if category is None:
            raise ValueError(f"{path}: unknown category {suffix!r}")

    lines: list[str] = []

    def finish_section() -> None:
        if category is None or not lines:
            raise ValueError(f"{path}: expected a bullet list for {category or 'a category'}")
        sections[category].append("\n".join(lines).rstrip("\n"))

    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.startswith("### "):
            if suffix:
                raise ValueError(
                    f"{path}:{number}: omit headings when the filename names a category"
                )
            if category is not None:
                finish_section()
            heading = line[4:].strip()
            if heading not in CATEGORIES:
                raise ValueError(f"{path}:{number}: unknown category {heading!r}")
            category = heading
            lines = []
        elif line.strip():
            if category is None:
                raise ValueError(f"{path}:{number}: expected a category heading")
            if not (BULLET.match(line) or (lines and line[0].isspace())):
                raise ValueError(
                    f"{path}:{number}: expected a '- ' bullet or indented continuation"
                )
            lines.append(line)
        elif lines:
            lines.append("")

    finish_section()


def load_fragments(directory: Path) -> tuple[list[Path], dict[str, list[str]]]:
    paths = sorted(
        path
        for path in directory.iterdir()
        if path.suffix == ".md"
        and not path.name.startswith(".")
        and path.name != "README.md"
        and path.is_file()
    )
    sections: dict[str, list[str]] = {category: [] for category in CATEGORIES}
    for path in paths:
        parse_fragment(path, sections)
    return paths, sections


def assemble(
    changelog: str, version: str, released: date, summary: str, sections: dict[str, list[str]]
) -> tuple[str, str]:
    headings = list(RELEASE_HEADING.finditer(changelog))
    if any(heading[1] == version for heading in headings):
        raise ValueError(f"release {version} already exists")
    if not headings:
        raise ValueError("changelog has no existing '## [version]' heading")

    offset = headings[0].start()
    for index, heading in enumerate(headings):
        if heading[1] == "Unreleased":
            offset = headings[index + 1].start() if index + 1 < len(headings) else len(changelog)
            if changelog[heading.end() : offset].strip():
                raise ValueError("move [Unreleased] notes into CHANGELOG.d/ before assembling")

    lines = [f"## [{version}] — {released.isoformat()}"]
    if summary:
        lines.extend(("", summary))
    for category, fragments in sections.items():
        if fragments:
            lines.extend(("", f"### {category}", "", *fragments))
    entry = "\n".join(lines) + "\n"
    newline = "\r\n" if "\r\n" in changelog else "\n"
    preamble = changelog[:offset]
    if offset == len(changelog):
        if not preamble.endswith(newline):
            preamble += newline
        if not preamble.endswith(newline * 2):
            preamble += newline
    return entry, preamble + (entry + "\n").replace("\n", newline) + changelog[offset:]


def write_changelog(path: Path, changelog: str) -> None:
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(changelog.encode("utf-8"))
        temp_path.chmod(stat.S_IMODE(path.stat().st_mode))
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="validate fragments without assembling"
    )
    parser.add_argument("--version", help="release version (optional leading v)")
    parser.add_argument("--date", help="tag date in YYYY-MM-DD format (defaults to today UTC)")
    parser.add_argument("--summary", default="", help="optional introductory paragraph")
    parser.add_argument("--changelog", type=Path, default=Path("CHANGELOG.md"))
    parser.add_argument("--fragments-dir", type=Path, default=Path("CHANGELOG.d"))
    parser.add_argument(
        "--dry-run", action="store_true", help="print the new entry without writing"
    )
    parser.add_argument("--keep-fragments", action="store_true", help="do not delete fragments")
    args = parser.parse_args()

    try:
        paths, sections = load_fragments(args.fragments_dir)
        if args.check:
            print(f"Validated {len(paths)} changelog fragment(s).")
            return
        if not args.version:
            raise ValueError("--version is required unless --check is used")
        version = args.version.removeprefix("v")
        if not RELEASE_VERSION.fullmatch(version):
            raise ValueError(
                f"invalid release version {args.version!r}: expected MAJOR.MINOR.PATCH"
            )
        if not paths:
            raise ValueError(f"{args.fragments_dir}: no fragments to assemble")
        released = datetime.now(UTC).date()
        if args.date is not None:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", args.date):
                raise ValueError("--date must use YYYY-MM-DD")
            released = date.fromisoformat(args.date)

        summary = " ".join(line.strip() for line in args.summary.splitlines() if line.strip())
        changelog = args.changelog.read_bytes().decode("utf-8")
        entry, updated = assemble(changelog, version, released, summary, sections)
        if args.dry_run:
            print(entry, end="")
            return
        write_changelog(args.changelog, updated)
        if not args.keep_fragments:
            for path in paths:
                path.unlink()
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
