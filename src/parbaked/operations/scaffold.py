"""Project-scaffolding operation (#228).

Walks the packaged starter templates and renders them into a target
directory. Shared by the CLI ``parbaked new`` command and the MCP
``tool_scaffold`` tool — pre-#228 the CLI had the canonical
implementation and MCP imported a private helper from
``parbaked.cli.main``. After #228 both surfaces import from here.

The caller is responsible for everything around the walk: validating
the project name, deciding whether the target directory already exists,
creating ``target`` itself, printing banners, and any post-scaffold
work (deploy wizard, ``uv sync``). This function only renders the tree.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path

from parbaked import __version__


def _starter_templates_dir() -> Path:
    """Return the directory containing starter templates (packaged data)."""
    # importlib.resources.files gives a Traversable, but for shutil we
    # need a real Path.
    pkg = resources.files("parbaked.cli.templates")
    return Path(str(pkg / "starter"))


def _render_template(content: str, app_name: str) -> str:
    return content.replace("{{APP_NAME}}", app_name).replace(
        "{{PARBAKED_VERSION}}", __version__
    )


def scaffold_project(target: Path, name: str) -> None:
    """Render the starter templates into ``target`` with ``name`` baked in.

    Walks :func:`_starter_templates_dir`, renaming files per the suffix
    and explicit-rename maps, and calls :func:`_render_template` on each
    file so ``{{APP_NAME}}`` / ``{{PARBAKED_VERSION}}`` placeholders
    resolve.

    Extracted in #228 so the MCP ``tool_scaffold`` path and the CLI
    ``new`` command share one implementation of the walk (previously
    each surface had its own near-identical copy at
    ``cli/main.py:_scaffold_into``; that helper now wraps this).
    """
    src = _starter_templates_dir()

    # ``rename_map`` strips the ``.tpl`` suffix from every templated
    # file by default; ``renamed_files`` overrides that for the handful
    # of files where the on-disk name differs from a simple suffix strip
    # (``gitignore.tpl`` → ``.gitignore``, etc.) because git, pip, and
    # toml parsers all key off the exact filename.
    rename_map = {".tpl": ""}
    renamed_files = {
        "gitignore.tpl": ".gitignore",
        "pyproject.toml.tpl": "pyproject.toml",
        "parbaked.toml.tpl": "parbaked.toml",
    }

    for src_path in src.rglob("*"):
        if src_path.is_dir():
            continue
        rel = src_path.relative_to(src)

        # Explicit renames first.
        if rel.name in renamed_files:
            out_rel = rel.parent / renamed_files[rel.name]
        else:
            # Generic .tpl stripping.
            out_name = rel.name
            for old, new in rename_map.items():
                if out_name.endswith(old):
                    out_name = out_name[: -len(old)] + new
            out_rel = rel.parent / out_name

        out_path = target / out_rel
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(_render_template(src_path.read_text(), name))
