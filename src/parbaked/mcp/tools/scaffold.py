"""``tool_scaffold`` + ``tool_eject`` — project lifecycle bookends (#760 split).

Pre-#760 these lived inside the 3K-LOC ``parbaked.mcp.server`` alongside
every other tool. The split moves the definitions here; ``server.py``
re-exports both functions so ``from parbaked.mcp.server import
tool_scaffold`` / ``tool_eject`` still resolves for any external caller.

Scaffold (start of project life) and eject (off-boarding export) live
in the same file because they're symmetric: one materialises a new
parbaked project tree, the other materialises a self-contained
non-parbaked export of the same tree. Both apply the same
``validate_path_arg`` discipline to their destination directory.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from parbaked.cli._paths import validate_path_arg
from parbaked.mcp._shared import with_config_error_envelope


def tool_scaffold(name: str, parent: str = ".") -> dict[str, Any]:
    """``parbaked new`` over RPC. Creates a kernel-style project tree.

    Reuses ``_validate_app_name`` (#155) so agent-driven scaffolds get
    the same conservative-safe-everywhere subset as the CLI: lowercase,
    leading letter, letters/digits/hyphens only, no trailing hyphen.
    Returns a structured ``{"ok": False, "error": ...}`` on a bad
    name rather than raising — agents handle JSON, not Python
    exceptions.
    """
    import typer as _typer

    from parbaked.cli.main import _validate_app_name
    from parbaked.operations.scaffold import scaffold_project

    # #661: type-guard ``name`` up front. Pre-fix, ``tool_scaffold(None)``
    # / ``tool_scaffold(42)`` leaked raw ``TypeError`` from ``len(name)``
    # instead of the standard envelope (same #642 family).
    if not isinstance(name, str):
        return {
            "ok": False,
            "error": f"name must be a str, got {type(name).__name__}",
        }
    if not isinstance(parent, str):
        return {
            "ok": False,
            "error": f"parent must be a str, got {type(parent).__name__}",
        }
    # #693 / #714 / #715 / #648: path-arg + length guards on ``parent``
    # BEFORE any filesystem write. Lifted to ``validate_path_arg`` in
    # #755 Lift 1 — the shared helper covers NUL / control chars
    # (#683), surrogate codepoints (#714), Unicode Cf/Cc (#715), and
    # the 240-char total-length cap (#648). Pre-fix, ``tool_scaffold
    # (parent="dir\\x00bad")`` succeeded and materialised a literal
    # NUL-byte directory on disk; ``parent="a"*300`` leaked raw
    # ``OSError`` from the OS-level filename limit. Empty ``parent``
    # is still allowed here (the default ``"."`` already means "cwd")
    # — skip the shared helper's empty rejection by short-circuiting
    # before the call.
    if parent != "":
        reason = validate_path_arg(parent, "parent", max_total_len=240)
        if reason is not None:
            return {"ok": False, "error": reason}
    # #714: same surrogate + Unicode-category + control-char guards
    # on ``name`` — the project name is also used in filesystem
    # writes (the target directory + template renders). Length cap
    # for ``name`` lives below in the explicit 64-char check (the
    # PyPI/uv package-name limit is tighter than the 240-char path cap).
    reason = validate_path_arg(name, "name")
    if reason is not None:
        return {"ok": False, "error": reason}
    # Cap project name length up front (#580). Pre-fix, a 200-char name
    # passed every regex check and produced a directory tree no one
    # would want to maintain; matches the conservative PyPI/uv
    # package-name limit (64 chars).
    if len(name) > 64:
        return {
            "ok": False,
            "error": (
                f"project name must be <= 64 characters (got {len(name)})"
            ),
            "name": name,
        }
    try:
        _validate_app_name(name)
    except _typer.BadParameter as exc:
        return {"ok": False, "error": str(exc), "name": name}
    parent_path = Path(parent).expanduser().resolve()
    cwd = Path.cwd().resolve()
    if not (parent_path == cwd or parent_path.is_relative_to(cwd)):
        return {
            "ok": False,
            "error": "scaffold parent must be inside the current working directory",
        }
    target = parent_path / name
    if target.exists():
        return {
            "ok": False,
            "error": f"directory {target} already exists",
            "path": str(target),
        }

    target.mkdir(parents=True)
    # Shared with the CLI ``new`` command (#188 item 3, #228) — one
    # implementation of the rename map / .tpl stripping / template render
    # lives in ``parbaked.operations.scaffold.scaffold_project``.
    scaffold_project(target, name)

    return {
        "ok": True,
        "path": str(target),
        "next": [
            f"cd {target}",
            "parbaked dev",
            "open http://localhost:8000/auth/admin (login: admin, password in terminal)",
        ],
    }


@with_config_error_envelope
def tool_eject(
    target_dir: str | None = None,
    *,
    force: bool = False,
    standalone: bool = False,
) -> dict[str, Any]:
    """Run ``parbaked eject`` and return the produced artifact list (#280).

    Mirrors the CLI command — calls :func:`parbaked.eject` (lifted to
    the public surface per #229) to produce a self-contained
    off-boarding export: schema.sql + data/*.csv + Dockerfile +
    fly.toml + .env.example + MANIFEST.md. Set ``standalone=True``
    to include a runtime that does not require parbaked.

    ``target_dir`` defaults to ``./parbaked-export`` (the same default
    the CLI uses). The path must stay inside cwd — defence-in-depth
    from #285. Same containment discipline as ``tool_scaffold`` (#152).

    Eject refuses to write into a non-empty directory unless either
    (a) the directory already contains a prior parbaked-export
    MANIFEST.md, or (b) ``force=True`` is passed. Eject does NOT
    ``shutil.rmtree`` the target — files are overwritten by name, so
    unrelated artifacts in the target survive (#290).

    Returns ``{"ok": True, "target": "<abs path>", "files": [...],
    "skipped_tables": [...], "warnings": [...]}`` on success,
    ``{"ok": False, "error": "..."}`` on a refused overwrite.
    ``files`` lists the export's artifacts —
    schema/Dockerfile/fly.toml/.env.example/MANIFEST.md plus each
    data CSV. The agent can then read MANIFEST.md or the CSVs
    directly if it wants to verify the dump shape.

    ``skipped_tables`` (#931) names any consumer tables declared in
    ``models.py`` but missing from the live DB. Pre-#931 those names
    only surfaced via ``logger.warning`` on stderr — the envelope's
    ``ok: True`` gave agents no structured signal that any consumer
    data had been silently skipped, so an agent driving an
    off-boarding flow would proceed thinking the export was complete.
    A clean eject has ``skipped_tables: []`` and ``warnings: []``; a
    partial eject names exactly which tables were skipped.

    ``warnings`` is the human-readable string form of every soft
    degradation that landed in the export — same membership as
    ``skipped_tables`` for the consumer-table case, plus the
    ``Consumer tables not exported`` autoload-failure path,
    symlink-skipped consumer code files / directories, orphan-index
    skips, and stale-CSV cleanup escapes.
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project('eject')
    # #661: type-guard ``target_dir`` up front. Pre-fix, a non-str /
    # non-None argument leaked raw ``TypeError`` from the ``Path(...)``
    # construction instead of the standard envelope (same #642 family).
    if target_dir is not None and not isinstance(target_dir, str):
        return {
            "ok": False,
            "error": (
                f"target_dir must be a str or None, got "
                f"{type(target_dir).__name__}"
            ),
        }
    # #683 / #714 / #715 / #693: path-arg + length guards on
    # ``target_dir`` BEFORE any filesystem write. Lifted to
    # ``validate_path_arg`` in #755 Lift 1 — the shared helper
    # covers NUL / control chars (#683), surrogate codepoints
    # (#714), Unicode Cf/Cc (#715), and the 240-char total-length
    # cap (#641 / #648). Pre-#755 these rules were duplicated
    # inline; #765 was the empirical surface drift (text-mode
    # ``parbaked eject --output`` applied a subset of the guards
    # JSON-mode applied via this tool).
    #
    # Skip when ``target_dir`` is ``None`` (CLI default) or empty
    # string — empty ``target_dir`` is intentionally permitted to
    # fall through to the cwd-rejection branch below (the #280 /
    # #290 contract treats empty as "."), so we preserve that
    # legacy semantic and let the explicit cwd-equality check own
    # the rejection wording.
    if target_dir not in (None, ""):
        reason = validate_path_arg(
            target_dir, "target_dir", max_total_len=240,
        )
        if reason is not None:
            return {"ok": False, "error": reason}
    # #695: type-guard ``force`` BEFORE the eject export below. Pre-fix,
    # ``tool_eject(force=None)`` (and 42 / "true" / []) was silently
    # truthy-coerced — eject would overwrite a non-empty target_dir
    # (force-truthy) when the agent didn't actually pass ``True``, or
    # refuse a directory the agent meant to clobber. Same #601 family
    # as ``_coerce_port``.
    if not isinstance(force, bool):
        return {
            "ok": False,
            "error": f"force must be a bool, got {type(force).__name__}",
        }
    if not isinstance(standalone, bool):
        return {
            "ok": False,
            "error": f"standalone must be a bool, got {type(standalone).__name__}",
        }

    from parbaked.cli._db import load_config
    from parbaked.eject import DEFAULT_OUTPUT
    from parbaked.eject import eject as _eject
    from parbaked.exceptions import EjectError

    target_path = (
        DEFAULT_OUTPUT if target_dir is None else Path(target_dir).expanduser()
    )

    # Resolve through cwd so a relative path lands inside the project,
    # an absolute path is honoured, and the containment check below
    # can reason against the resolved form. Resolve the parent because
    # the target itself may not exist yet on first call.
    target_abs = (
        target_path
        if target_path.is_absolute()
        else (Path.cwd() / target_path)
    ).resolve()
    cwd = Path.cwd().resolve()
    # Containment stays as defence-in-depth even though eject no longer
    # rmtree's the target (#290): an agent invoking ``tool_eject`` with
    # ``target_dir="."`` and ``force=True`` would otherwise scatter
    # schema.sql / Dockerfile / fly.toml / .env.example / MANIFEST.md
    # into the project root, clobbering live files. The scaffold tool's
    # containment check intentionally allows ``parent == cwd`` because
    # scaffold creates a subdirectory; eject's contract is different.
    # (#280 Devin — critical-vector belt; #290 — refuse-or-overwrite is
    # the braces.)
    # #935: branch the rejection message — pre-fix, an OUTSIDE-cwd
    # target (``/tmp/outside``) got the same "pointing at cwd"
    # wording as a target==cwd hit, which was actively misleading.
    # Same rejection envelope shape, but the human prose now matches
    # which arm of the predicate fired.
    if target_abs == cwd:
        return {
            "ok": False,
            "error": (
                "eject target_dir must be a STRICT subdirectory of the "
                "current working directory — pointing at cwd itself would "
                "scatter export files across the project tree."
            ),
        }
    if not target_abs.is_relative_to(cwd):
        return {
            "ok": False,
            "error": (
                "eject target_dir must be a STRICT subdirectory of the "
                "current working directory — the resolved target "
                f"({target_abs}) is outside the current working directory "
                f"({cwd})."
            ),
        }

    config = load_config()
    # #931: collect skipped consumer-table names + soft-degradation
    # warnings via out-parameter lists so the envelope below can
    # surface partial-success explicitly. Pre-#931 the eject helper
    # emitted ``logger.warning`` on stderr — useful for a human
    # running ``parbaked eject``, invisible to an agent reading the
    # MCP JSON envelope (which is the entire reason an agent would
    # call this tool over the CLI). ``ok: True`` with a non-empty
    # ``skipped_tables`` is the canonical partial-success signal.
    skipped_tables: list[str] = []
    warnings: list[str] = []
    try:
        out = _eject(
            target_abs,
            config=config,
            force=force,
            standalone=standalone,
            skipped_tables_out=skipped_tables,
            warnings_out=warnings,
        )
    except EjectError as exc:
        return {"ok": False, "error": str(exc)}

    # List the artifacts written so the agent can read / iterate without
    # an extra directory walk. Sort for determinism — the agent shouldn't
    # have to assume any particular ordering, but stable output makes
    # the tool predictable.
    files = sorted(
        str(p.relative_to(out))
        for p in out.rglob("*")
        if p.is_file()
    )
    return {
        "ok": True,
        "target": str(out),
        "files": files,
        # #931: always present, always lists — even a clean eject
        # returns ``[]`` for both keys so callers can branch on
        # ``payload["skipped_tables"]`` without a ``.get(...)``
        # dance. ``skipped_tables`` is the structured signal
        # (consumer table names); ``warnings`` is the human prose.
        "skipped_tables": sorted(skipped_tables),
        "warnings": warnings,
    }
