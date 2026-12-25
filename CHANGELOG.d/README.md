# Changelog fragments

Add one Markdown fragment per PR instead of editing `CHANGELOG.md`. Use the
GitHub issue or PR number for the filename (for example, `960.md`):

```markdown
### Added

- Describe the change from the user's point of view (#960).
```

Use one or more of these headings: `Security`, `Added`, `Changed`,
`Deprecated`, `Removed`, `Fixed`, `Tests`. Each section needs at least
one `- ` bullet; indent continuation lines. For a single category, you
can also use a filename like `960.added.md` and omit the heading.

If multiple PRs reference the same issue, give each fragment a distinct slug
after the number. Use letters and digits separated by hyphens, as in
`960-assembler.md` or `960-docs.added.md`.

From the repository root, validate pending fragments (including an empty
queue), preview the release entry, then assemble it at release time:

```sh
python scripts/assemble_changelog.py --check
python scripts/assemble_changelog.py --version X.Y.Z --date YYYY-MM-DD --dry-run
python scripts/assemble_changelog.py --version X.Y.Z --date YYYY-MM-DD
```

Substitute the release version and tag date. If no date is supplied, the
script uses today's UTC date. Use `--summary` to add an introductory paragraph.
The script inserts the new section above the release history in `CHANGELOG.md`
and removes the consumed fragments unless `--keep-fragments` is set. Review
and commit the updated changelog and fragment removals together.

If fragment removal fails, rerun the same assembly command before adding or
editing fragments. The temporary `.CHANGELOG.md.cleanup.json` record lets the
script finish cleanup without rewriting the release entry. Do not commit it.
