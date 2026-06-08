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

import importlib.metadata
import json
from importlib import resources
from pathlib import Path

from parbaked import __version__

# Scaffold pin — DECOUPLED from ``__version__`` on purpose (#980).
#
# parbaked went private + tag-only on 2026-05-29 ([[parbaked-tag-only-private]]):
# we stopped publishing to PyPI, so the live ``__version__`` (now advancing
# a6/a7/… as a git tag) is NOT resolvable by ``uv``/``pip`` from PyPI. The
# scaffolded project's ``pyproject.toml`` gets ``uv run``-resolved against
# PyPI on every ``parbaked dev`` (cli/ops.py), so pinning it to the live
# ``__version__`` makes a freshly-scaffolded app fail with
# ``No solution found … no version of parbaked[mcp]==<live>`` and the dev
# loop never boots (#980 repro).
#
# Fix: pin new scaffolds to the LAST version actually published to PyPI.
# Newly-scaffolded apps run that version until/unless parbaked re-publishes
# — an accepted tradeoff (Sam ruling, #980).
#
# *** WHEN YOU PUBLISH A NEW PyPI RELEASE, BUMP THIS CONSTANT. ***
# It is intentionally NOT ``__version__`` — keep them decoupled until the
# tag-only flow ends.
_SCAFFOLD_PARBAKED_PIN = "1.4.1a5"


def _starter_templates_dir() -> Path:
    """Return the directory containing starter templates (packaged data)."""
    # importlib.resources.files gives a Traversable, but for shutil we
    # need a real Path.
    pkg = resources.files("parbaked.cli.templates")
    return Path(str(pkg / "starter"))


def _is_byte_compiled_artifact(path: Path) -> bool:
    """True if ``path`` is a Python byte-compiled artifact that snuck into
    the templates tree at install or dev time and must be skipped by the
    template walk (#529).

    The template walk reads each file as UTF-8 text and renders it,
    which UnicodeDecodeError's on the binary header of a ``.pyc`` /
    ``.pyo``. Any ``__pycache__`` directory or ``.pyc`` / ``.pyo``
    suffix is excluded — none of those would be a legitimate part of a
    starter template (if a consumer ever genuinely needs a ``.pyc``
    in their scaffold output, ship it as ``.pyc.tpl`` and unstrip the
    suffix; that path also lets us read it as text).

    Triggered in the wild by ``python -m compileall`` over
    site-packages, ``uv pip install --compile-bytecode``, or any LSP
    that auto-imports modules in the package install.
    """
    if path.suffix in (".pyc", ".pyo"):
        return True
    return any(part == "__pycache__" for part in path.parts)


def _parbaked_install_spec() -> str:
    """Return the dependency spec to pin in the scaffolded ``pyproject.toml``.

    Default is ``parbaked[mcp]==<_SCAFFOLD_PARBAKED_PIN>`` — pins the
    scaffolded project to the last parbaked version actually published to
    PyPI, NOT the live ``__version__`` (#980). Under the tag-only flow the
    running ``__version__`` advances past PyPI and is unresolvable by
    ``uv``/``pip``; pinning it would break ``parbaked dev`` (see the
    module-level ``_SCAFFOLD_PARBAKED_PIN`` comment). Pre-#980 this pinned
    ``==__version__`` to match the CLI's own install (#187), which only
    worked while every version was on PyPI.

    When parbaked itself was installed from a git URL (e.g.
    ``uv tool install ... @ git+https://github.com/saml7n/parbaked.git@main``),
    the PyPI pin lies: the CLI has commits that aren't in the named PyPI
    release, but the scaffolded project's venv would pull stale code from
    PyPI and the deployed app diverges from the developer's local install
    (#355). We detect that case via the PEP 610 ``direct_url.json`` that
    pip / uv write alongside the dist-info — if it has a ``vcs_info``
    block we pin to the same git URL + ref instead.

    Editable installs (``dir_info.editable == True``) and plain local-dir
    installs fall back to the PyPI pin — there's no remotely-installable
    spec we can write into the consumer's pyproject for those, and
    silently writing a local path would make the scaffold non-portable.
    """
    try:
        dist = importlib.metadata.distribution("parbaked")
    except importlib.metadata.PackageNotFoundError:
        # Running from a non-installed checkout (unusual, but possible
        # under ``python -m parbaked`` from a source tree). Fall back to
        # the resolvable PyPI pin (#980) — the live ``__version__`` may
        # not be on PyPI under the tag-only flow.
        return f"parbaked[mcp]=={_SCAFFOLD_PARBAKED_PIN}"

    raw = dist.read_text("direct_url.json")
    if raw:
        try:
            info = json.loads(raw)
        except (ValueError, TypeError):
            info = None
        if isinstance(info, dict):
            url = info.get("url")
            vcs = info.get("vcs_info")
            if vcs and isinstance(vcs, dict) and url:
                # Prefer the resolved commit SHA — it's the only ref that
                # can't drift. Fall back to the requested branch / tag if
                # the installer didn't record a commit (older pip), and
                # finally to ``main`` if even that's missing.
                ref = (
                    vcs.get("commit_id")
                    or vcs.get("requested_revision")
                    or "main"
                )
                return f"parbaked[mcp] @ git+{url}@{ref}"

    return f"parbaked[mcp]=={_SCAFFOLD_PARBAKED_PIN}"


def _render_template(content: str, app_name: str) -> str:
    return (
        content.replace("{{APP_NAME}}", app_name)
        .replace("{{PARBAKED_DEP}}", _parbaked_install_spec())
        # ``{{PARBAKED_VERSION}}`` kept for any consumer template that
        # wants the bare version string (e.g. README badges). This is a
        # DEV-VERSION site (#980): it reports *which* parbaked produced
        # the scaffold, not a dependency pin, so it correctly stays on the
        # live ``__version__``. The ``pyproject.toml`` dependency line uses
        # ``{{PARBAKED_DEP}}`` (→ ``_SCAFFOLD_PARBAKED_PIN``, the resolvable
        # PyPI pin per #980; with #355's git-install pinning on top).
        .replace("{{PARBAKED_VERSION}}", __version__)
    )


def scaffold_template_manifest() -> list[Path]:
    """Return the list of scaffold-owned output paths (relative to target).

    Mirrors the rename logic in :func:`scaffold_project` so callers can
    answer "which files would ``parbaked new`` write?" without actually
    writing them. Used by the CLI ``new`` command (#402) to print the
    list of scaffold-owned files about to be overwritten when
    ``--force`` lands on a directory the operator has been working in
    — gives them a chance to ctrl-c before scaffold-owned files like
    ``models.py`` / ``hooks.py`` get reset, while reassuring them that
    user-added files (``my-notes.md``, ``scratch/``, etc.) won't be
    touched.

    Keep in lockstep with :func:`scaffold_project`'s rename maps — both
    walk the same packaged-templates tree.
    """
    src = _starter_templates_dir()
    rename_map = {".tpl": ""}
    renamed_files = {
        "gitignore.tpl": ".gitignore",
        "pyproject.toml.tpl": "pyproject.toml",
        "parbaked.toml.tpl": "parbaked.toml",
    }

    manifest: list[Path] = []
    for src_path in src.rglob("*"):
        if src_path.is_dir():
            continue
        # Skip __pycache__ / .pyc / .pyo artifacts the same way
        # scaffold_project does so the manifest mirrors the actual
        # files written (#529).
        if _is_byte_compiled_artifact(src_path):
            continue
        rel = src_path.relative_to(src)
        if rel.name in renamed_files:
            out_rel = rel.parent / renamed_files[rel.name]
        else:
            out_name = rel.name
            for old, new in rename_map.items():
                if out_name.endswith(old):
                    out_name = out_name[: -len(old)] + new
            out_rel = rel.parent / out_name
        manifest.append(out_rel)
    return manifest


def scaffold_project(target: Path, name: str) -> None:
    """Render the starter templates into ``target`` with ``name`` baked in.

    Walks :func:`_starter_templates_dir`, renaming files per the suffix
    and explicit-rename maps, and calls :func:`_render_template` on each
    file so ``{{APP_NAME}}`` / ``{{PARBAKED_VERSION}}`` placeholders
    resolve.

    **Per-file render, no directory wipe** (#402): each scaffold-owned
    file is written via :meth:`Path.write_text`, which overwrites in
    place. The walk never touches files that aren't in the template
    manifest — user-added files (``my-notes.md``, ``scratch/``,
    custom modules the user dropped in alongside ``models.py``) survive
    untouched. The caller does NOT need to rmtree the target first;
    in fact doing so would be the v1.3.1a3 data-loss bug from #402.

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

    # safety: file-allowlist (scaffold template manifest)
    # Per-file render — overwrites scaffold-owned files in place but
    # never touches anything outside the manifest. Replaces the
    # ``shutil.rmtree(target)`` + recreate dance that wiped user files
    # in #402 (second iteration of the #389 data-loss bug). Convention
    # comment per #397's destructive-call audit rule.
    for src_path in src.rglob("*"):
        if src_path.is_dir():
            continue
        # Skip __pycache__ / .pyc / .pyo — pre-fix a byte-compiled
        # artifact in the packaged templates dir (uv compile-bytecode,
        # python -m compileall, accidental LSP import) crashed the
        # walk with UnicodeDecodeError on ``read_text()`` (#529).
        if _is_byte_compiled_artifact(src_path):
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
