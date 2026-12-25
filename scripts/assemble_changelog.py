"""Validate pending changelog fragments and assemble a release entry."""

import argparse
import json
import os
import re
import stat
import tempfile
from datetime import UTC, date, datetime
from hashlib import sha256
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


def parse_fragment(path: Path, sections: dict[str, list[str]]) -> str:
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

    data = path.read_bytes()
    for number, line in enumerate(data.decode("utf-8").splitlines(), 1):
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
    return sha256(data).hexdigest()


def load_fragments(directory: Path) -> tuple[dict[Path, str], dict[str, list[str]]]:
    paths = sorted(
        path
        for path in directory.iterdir()
        if path.suffix == ".md"
        and not path.name.startswith(".")
        and path.name != "README.md"
        and path.is_file()
    )
    sections: dict[str, list[str]] = {category: [] for category in CATEGORIES}
    return {path: parse_fragment(path, sections) for path in paths}, sections


def release_entry(
    version: str, released: date, summary: str, sections: dict[str, list[str]]
) -> str:
    lines = [f"## [{version}] — {released.isoformat()}"]
    if summary:
        lines.extend(("", summary))
    for category, fragments in sections.items():
        if fragments:
            lines.extend(("", f"### {category}", "", *fragments))
    return "\n".join(lines) + "\n"


def assemble(changelog: str, version: str, entry: str, *, retry: bool) -> str | None:
    headings = list(RELEASE_HEADING.finditer(changelog))
    if not headings:
        raise ValueError("changelog has no existing '## [version]' heading")

    offset = headings[0].start()
    existing_sections = []
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(changelog)
        if heading[1] == "Unreleased":
            offset = end
            if changelog[heading.end() : offset].strip():
                raise ValueError("move [Unreleased] notes into CHANGELOG.d/ before assembling")
        elif heading[1] == version:
            existing_sections.append(changelog[heading.start() : end])

    if existing_sections:
        if len(existing_sections) == 1:
            existing = existing_sections[0].replace("\r\n", "\n").rstrip("\n")
            if existing == entry.rstrip("\n"):
                return None
        raise ValueError(f"release {version} already exists with different contents")
    if retry:
        raise ValueError(f"release {version} is missing from the changelog; cannot resume cleanup")
    newline = "\r\n" if "\r\n" in changelog else "\n"
    preamble = changelog[:offset]
    if offset == len(changelog):
        if not preamble.endswith(newline):
            preamble += newline
        if not preamble.endswith(newline * 2):
            preamble += newline
    return preamble + (entry + "\n").replace("\n", newline) + changelog[offset:]


def write_text_atomically(path: Path, content: str) -> None:
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(content.encode("utf-8"))
        if path.exists():
            temp_path.chmod(stat.S_IMODE(path.stat().st_mode))
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def resume_cleanup(
    path: Path, release: dict[str, str | None], fragments: dict[str, str]
) -> str | None:
    if not path.exists():
        return None
    saved = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(saved, dict):
        raise ValueError(f"{path}: invalid changelog cleanup record")
    entry = saved.get("entry")
    original_fragments = saved.get("fragments")
    if not isinstance(entry, str) or not isinstance(original_fragments, dict):
        raise ValueError(f"{path}: invalid changelog cleanup record")
    if saved.get("release") != release or not fragments.items() <= original_fragments.items():
        raise ValueError(
            f"{path}: pending cleanup does not match the release arguments or fragments"
        )
    return entry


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
        fragments, sections = load_fragments(args.fragments_dir)
        if args.check:
            print(f"Validated {len(fragments)} changelog fragment(s).")
            return
        if not args.version:
            raise ValueError("--version is required unless --check is used")
        version = args.version.removeprefix("v")
        if not RELEASE_VERSION.fullmatch(version):
            raise ValueError(
                f"invalid release version {args.version!r}: expected MAJOR.MINOR.PATCH"
            )
        released = datetime.now(UTC).date()
        if args.date is not None:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", args.date):
                raise ValueError("--date must use YYYY-MM-DD")
            released = date.fromisoformat(args.date)

        summary = " ".join(line.strip() for line in args.summary.splitlines() if line.strip())
        record = args.changelog.with_name(f".{args.changelog.name}.cleanup.json")
        release = {
            "version": version,
            "date": args.date,
            "summary": summary,
            "fragments_dir": str(args.fragments_dir.resolve()),
        }
        inventory = {path.name: digest for path, digest in fragments.items()}
        saved_entry = resume_cleanup(record, release, inventory)
        if not fragments and saved_entry is None:
            raise ValueError(f"{args.fragments_dir}: no fragments to assemble")
        entry = (
            saved_entry
            if saved_entry is not None
            else release_entry(version, released, summary, sections)
        )
        changelog = args.changelog.read_bytes().decode("utf-8")
        updated = assemble(changelog, version, entry, retry=saved_entry is not None)
        if args.dry_run:
            print(entry, end="")
            return
        if updated is not None:
            write_text_atomically(args.changelog, updated)
        if not args.keep_fragments:
            if saved_entry is None:
                write_text_atomically(
                    record, json.dumps({"release": release, "entry": entry, "fragments": inventory})
                )
            for path in fragments:
                path.unlink()
            record.unlink()
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
