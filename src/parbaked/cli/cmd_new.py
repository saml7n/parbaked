"""``parbaked new`` — scaffold a kernel-runtime PoC (#426 split).

Pre-#426 ``new`` lived inline in the 1322-LOC ``cli/main.py`` alongside
every other command. The split moves the command + its private helpers
(``_validate_app_name``, ``_validate_path_arg``, ``_bootstrap_project_venv``,
``_APP_NAME_RE``) here; ``cli/main.py`` re-exports each name so existing
import paths — ``from parbaked.cli.main import _validate_app_name``
(``tests/test_cli_ops.py``, ``parbaked.mcp.tools.scaffold``), ``cli_main.shutil``
monkeypatches in ``tests/test_cli_new.py`` — keep resolving byte-identically.

``shutil`` is imported here (not just in main.py) because the test suite
patches ``cli_main.shutil.rmtree`` / ``cli_main.shutil.which`` and the
``_bootstrap_project_venv`` body that consumes those names lives in this
file. Both modules share the same ``shutil`` object, so the patch lands
where the code reads.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import typer

from parbaked.cli._console import error, info, success, warn
from parbaked.cli._paths import validate_path_arg
from parbaked.operations.scaffold import (
    _starter_templates_dir,
    scaffold_project,
    scaffold_template_manifest,
)

# Conservative-safe-everywhere subset . Names must work as:
#  - a directory name on every supported FS
#  - a fly.io app name (lowercase, hyphen-separated, leading letter,
#    no trailing hyphen — fly's exact rules)
#  - a shell argument that is NEVER parseable as a flag (no leading "-")
#  - a Python model name fragment via MCP scaffolds (lowercase tokens)
#  - a Docker image tag fragment (no dots, no spaces, no uppercase)
_APP_NAME_RE = re.compile(r"[a-z][a-z0-9-]*[a-z0-9]")


def _validate_path_arg(value: str, field: str) -> str | None:
    """CLI-side path-arg guards (#755 Lift 1: delegates to the shared helper).

    Returns ``None`` if ``value`` is clean; otherwise returns the
    human-readable rejection reason for the caller to surface via
    ``error(...)`` + ``typer.Exit(2)``. Thin wrapper around
    :func:`parbaked.cli._paths.validate_path_arg` — kept as a module-
    local name so internal callers (including the argv pre-flight in
    :func:`_argv_check_new_path_args`) stay unchanged. The CLI sites
    skip the optional length caps; route-shaped sites (MCP
    ``tool_add_route``) pass them via the shared helper directly.

    Family: #683 (NUL / control chars), #693 (``tool_scaffold``), #714
    (surrogate codepoints), #715 (Unicode Cf/Cc), #736 (``new
    --parent``), #744 (``eject --output``), #765 (text/JSON parity).
    """
    # Pre-existing CLI behaviour treated empty string as "not set"
    # (Typer never produced an empty for these args) — preserve that
    # by skipping the empty-rejection branch the shared helper would
    # otherwise apply.
    if value == "":
        return None
    return validate_path_arg(value, field)


def _validate_app_name(name: str) -> None:
    """Reject names that would break fly / Dockerfile / shell tooling .

    The pre-v1.3 check only blocked path traversal (``..``, ``/``, leading
    ``.``) which let through names like ``"with space"`` (breaks the
    Dockerfile + shell tooling) and ``"-leadinghyphen"`` (parsed as a
    flag by ``cd``, ``git``, ``fly``). We tighten to the
    conservative-safe-everywhere subset: lowercase, leading letter,
    letters/digits/hyphens only, no trailing hyphen. Length must be
    ≥ 2 (the regex requires both a leading letter AND a trailing
    letter/digit) so single-character names also get rejected — fly
    refuses them anyway.

    Also re-used by the MCP ``tool_scaffold`` path so the same rules
    apply whether a human or an agent runs the scaffold.
    """
    if not name:
        raise typer.BadParameter("Project name required")
    if not _APP_NAME_RE.fullmatch(name):
        raise typer.BadParameter(
            "Project name must be lowercase, start with a letter, "
            "use only letters/digits/hyphens, no trailing hyphen."
        )


def _bootstrap_project_venv(target: Path) -> None:
    """Run ``uv sync`` in the freshly-scaffolded project so the first
    ``parbaked dev`` is instant and pins parbaked to a PyPI-resolvable
    version (via the ``parbaked[mcp]==<_SCAFFOLD_PARBAKED_PIN>`` line
    written into ``pyproject.toml`` — decoupled from the live
    ``__version__`` under the tag-only flow, #980).

    Also runs ``uv lock`` to materialise ``uv.lock`` next to
    ``pyproject.toml``. The generated Dockerfile does
    ``uv sync --frozen`` against the lockfile, so projects need
    to *ship* with one — otherwise the first ``parbaked deploy`` would
    silently float versions and reintroduce the "deploy broke on a
    Tuesday because a transitive dep cut a release" footgun.

    Silent when ``uv`` isn't on PATH — the user clearly installed
    parbaked some other way; we surface a hint they can run later.
    """
    import subprocess as _sp

    if shutil.which("uv") is None:
        info(
            "ℹ uv not found on PATH — skipping ``uv sync``. "
            "Run ``uv sync`` (or ``pip install -e .``) "
            f"in {target} before ``parbaked dev``."
        )
        return
    info("Installing project dependencies (uv sync)…")
    rc = _sp.run(["uv", "sync"], cwd=target, check=False).returncode
    if rc != 0:
        # Non-fatal — the scaffold is still on disk, the user can rerun.
        warn(
            "uv sync failed. Scaffold is in place; "
            f"run ``uv sync`` manually in {target} before ``parbaked dev``."
        )
        return
    # Belt-and-braces: ``uv sync`` already writes uv.lock on a fresh
    # project, but explicit ``uv lock`` makes the contract obvious and
    # is a no-op when the lock is already in sync. Failure here is
    # non-fatal — the project still works, just without a pinned lock.
    if not (target / "uv.lock").exists():
        _sp.run(["uv", "lock"], cwd=target, check=False)
    success("dependencies installed")


def new(
    name: str = typer.Argument(..., help="Project name (becomes the directory)"),
    parent: str = typer.Option(
        ".", "--parent", "-p", help="Parent directory for the new project"
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help=(
            "Overwrite scaffold-owned files in an existing parbaked "
            "scaffold (parbaked.toml + the rest of the template manifest). "
            "Files the user added that aren't in the template manifest "
            "(notes, scratch dirs, custom modules) are preserved — "
            "``--force`` is non-destructive at the directory level. "
            "Only honoured when the target contains a ``parbaked.toml`` "
            "sentinel; refused on directories with non-scaffold files."
        ),
    ),
    deploy: bool = typer.Option(
        False,
        "--deploy",
        help=(
            "After scaffolding, walk through the first-run fly.io onboarding "
            "wizard: install flyctl, sign in, claim the app, push secrets, "
            "deploy. Use ``parbaked init`` from an existing project."
        ),
    ),
    skip_onboarding: bool = typer.Option(
        False,
        "--skip-onboarding",
        help=(
            "Requires ``--deploy``. Scaffolds the project but skips the "
            "deploy wizard. Passing this without ``--deploy`` is a usage "
            "error and exits non-zero."
        ),
    ),
    open_browser: bool = typer.Option(
        False,
        "--open",
        help="With ``--deploy``: open the live URL when deploy completes.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help=(
            "With ``--deploy``: skip both the pre-create and "
            "pre-deploy confirmation prompts. Default is y/N "
            "(default N) before ``fly apps create`` and again before "
            "``fly deploy`` runs. Pass for non-interactive flows where "
            "consent is explicit elsewhere."
        ),
    ),
    no_install: bool = typer.Option(
        False,
        "--no-install",
        help=(
            "Don't run ``uv sync`` after scaffolding. Useful for offline "
            "scaffolds or CI scenarios where you'll install separately."
        ),
    ),
) -> None:
    """Scaffold a complete runnable PoC under PARENT/NAME.

    Creates a kernel-runtime project with ``parbaked.toml``, ``routes/``,
    ``models.py``, a vanilla-JS ``web/index.html`` placeholder, and
    ``pyproject.toml``. After running:

        cd NAME && parbaked dev

    working signup + admin approval at http://localhost:8000.
    """
    # #736: control-char + surrogate guards on ``name`` + ``--parent``,
    # mirroring ``tool_scaffold`` (#693 / #714 / #715). The bulk of the
    # NUL-byte case is caught earlier by ``_argv_check_new_path_args``
    # (raw-argv scan, since Typer strips at NUL before this body runs),
    # but the in-body check is the belt-and-braces for CliRunner /
    # programmatic invocation paths that don't go through the
    # ``cli_entry`` argv-scan layer.
    #
    # ``parent`` is typed as ``str`` (not ``Path``) so this validator
    # runs BEFORE click's ``Path`` type-cast calls ``os.stat`` — which
    # raises raw ``ValueError('embedded null character in path')`` on
    # a NUL-containing string, past the friendly-error envelope.
    for field, value in (("name", name), ("--parent", parent)):
        reason = _validate_path_arg(value, field)
        if reason is not None:
            error(reason)
            raise typer.Exit(2)
    _validate_app_name(name)
    parent_path = Path(parent)
    # ``--skip-onboarding`` only makes sense in tandem with ``--deploy`` —
    # without the deploy wizard there's nothing to skip. Typer can't express
    # this conditional in its option declarations, so we validate at command
    # entry. Without this guard, ``parbaked new myapp --skip-onboarding``
    # silently behaved as if the flag weren't there (#178/3).
    if skip_onboarding and not deploy:
        raise typer.BadParameter(
            "--skip-onboarding requires --deploy (the flag suppresses the "
            "post-scaffold deploy wizard; without --deploy there's no wizard "
            "to skip)."
        )
    target = (parent_path / name).resolve()
    # Sentinel-or-force gating (#389), mirroring eject's #290 model;
    # extended in #402 to be non-destructive at the directory level.
    #
    # Three accepted shapes for the target directory:
    #
    #   1. target doesn't exist OR exists-but-empty → proceed without any
    #      destructive call (scaffold writes directly into the path).
    #   2. target exists, has files, AND contains a ``parbaked.toml``
    #      sentinel → the path is owned by a previous parbaked scaffold.
    #      ``--force`` overwrites the scaffold-owned files in place
    #      (parbaked.toml, models.py, hooks.py, routes/_example.py,
    #      web/index.html, pyproject.toml, README.md, .gitignore,
    #      .env.example) and leaves everything else alone. Files the
    #      user has added — ``my-notes.md``, ``scratch/``, custom
    #      modules — survive (#402).
    #   3. target exists, has files, but no ``parbaked.toml`` → refuse
    #      loudly regardless of ``--force``. The path holds the user's
    #      own work, not a prior scaffold (#389 guard).
    #
    # ``--force`` without the sentinel is the wrong-tool moment from
    # #389: the operator typoed the project name into a directory that
    # already had work in it. Refuse and point them at manual cleanup.
    #
    # ``--force`` with the sentinel is the wrong-tool moment from #402:
    # the operator wants to refresh the scaffold but has been editing
    # files in the project. The #396 fix kept ``shutil.rmtree(target)``
    # for this branch, which wiped any user-added files outside the
    # template manifest. #402 drops the rmtree entirely — per-file
    # render means anything outside the manifest survives. The operator
    # can still ``rm -rf <dir>`` manually if they want a clean slate;
    # ``--force`` no longer does the rm for them.
    if target.exists():
        if not target.is_dir():
            error(f"{target} exists but is not a directory.")
            raise typer.Exit(1)
        is_empty = next(target.iterdir(), None) is None
        if not is_empty:
            sentinel_present = (target / "parbaked.toml").is_file()
            if not force and sentinel_present:
                # Prior scaffold present — ``--force`` is a real recovery
                # path, so tell the user about it.
                error(f"{target} already exists. Use --force to overwrite.")
                raise typer.Exit(1)
            if not force:
                # Non-scaffold user files — pointing the user at ``--force``
                # would send them into a retry loop, because the
                # sentinel-or-force check below also refuses. Tell them
                # the correct recovery directly.
                error(
                    f"{target} already exists and is not a parbaked scaffold "
                    "(no parbaked.toml). Delete it manually if you're sure, "
                    "or pick a different --parent / app name."
                )
                raise typer.Exit(1)
            if not sentinel_present:
                # ``--force`` was set, but the directory holds non-scaffold
                # files. Refuse rather than overwrite (#389).
                error(
                    f"Refusing to --force on {target}: contains files that "
                    "aren't from a parbaked scaffold (no parbaked.toml). "
                    "Delete it manually if you're sure."
                )
                raise typer.Exit(1)
            # ``--force`` + sentinel present + non-empty: this is the
            # #402 case. Print the list of scaffold-owned files we're
            # about to overwrite — gives the operator a chance to
            # ctrl-c before models.py / hooks.py get reset, while
            # reassuring them that user-added files (notes, scratch
            # dirs, custom modules) won't be touched. The list comes
            # from the template manifest — same source the per-file
            # render below uses, so the INFO line and the actual
            # overwrites can't drift.
            manifest_paths = [
                str(p) for p in scaffold_template_manifest()
                if (target / p).exists()
            ]
            if manifest_paths:
                info(
                    f"Overwriting scaffold files in {target}: "
                    + ", ".join(sorted(manifest_paths))
                )

    src = _starter_templates_dir()
    if not src.exists():
        error(f"Starter templates not found at {src}. parbaked install is broken?")
        raise typer.Exit(1)

    # #753: pre-flight stat on ``--parent`` so we can distinguish
    # the three common failure modes (ENOENT / EACCES / EROFS) BEFORE
    # ``mkdir(parents=True)`` falls into the #736 catch and surfaces
    # the wrong message. The triggering bug: ``parbaked new myapp
    # --parent /does/not/exist`` ran mkdir, hit EROFS on macOS's
    # read-only ``/`` (because parents=True walked up and hit the
    # root), and the operator saw "Read-only file system" — a
    # completely misleading hint when the real fix is "the parent
    # directory you named doesn't exist". Distinguish the three by
    # stat-ing the resolved parent path first; the existing #736
    # OSError catch on mkdir below stays as the catch-all for
    # everything else (mid-path EACCES, ENOSPC, EMLINK, …).
    #
    # ``parent_path`` is what the user typed (``parent_path = Path(parent)``
    # above). We stat the raw form so the error message echoes the
    # operator's literal ``--parent`` value rather than the
    # ``.resolve()``-normalised one — easier to act on at a glance.
    import errno as _errno

    if parent_path != Path("."):
        # Skip the stat when ``--parent`` defaults to ``.`` (the cwd
        # always exists and is writable in any realistic invocation;
        # stat-ing it just adds a syscall to the common path). Any
        # explicit ``--parent`` value flows through the distinguisher.
        try:
            parent_path.stat()
        except FileNotFoundError as exc:
            error(f"--parent {parent!r} does not exist")
            raise typer.Exit(1) from exc
        except PermissionError as exc:
            error(f"--parent {parent!r} is not writable (permission denied)")
            raise typer.Exit(1) from exc
        except OSError as exc:
            # EROFS / ENOTDIR / ELOOP / etc. — surface the platform
            # strerror but lead with the friendly ``--parent ...``
            # prefix so the operator knows which arg the OS is
            # complaining about. EROFS in particular is the one the
            # #753 brief calls out by name; the others share the
            # same envelope.
            if exc.errno == _errno.EROFS:
                error(f"--parent {parent!r} is on a read-only filesystem")
            else:
                reason = exc.strerror or str(exc)
                error(f"--parent {parent!r}: {reason}")
            raise typer.Exit(1) from exc

    # No rmtree (#402). The per-file render in ``scaffold_project``
    # below overwrites scaffold-owned files in place and never touches
    # anything outside the template manifest, so user-added files
    # survive ``--force`` against a prior scaffold. Empty / non-existent
    # targets just need the directory; ``mkdir(parents=True,
    # exist_ok=True)`` is idempotent and non-destructive.
    #
    # #736: wrap the mkdir in ``except OSError`` so a read-only ``/``,
    # a permission-denied ``/usr``, or a vanishing ``/zz/nonexistent``
    # surfaces as the friendly ``✗ cannot create ...`` line + exit 1
    # instead of a Rich-formatted ``PermissionError`` / ``OSError``
    # traceback. ``PermissionError`` / ``IsADirectoryError`` /
    # ``FileNotFoundError`` are all ``OSError`` subclasses — one catch
    # covers them. The #753 distinguisher above already classifies the
    # common ``--parent``-pointing-at-bad-path cases; this catch
    # handles everything that slips past (mid-path failure during the
    # mkdir walk, target ``name`` colliding with a regular file
    # somewhere along the path, …).
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # ``exc.strerror`` is the human-readable reason ("Read-only
        # file system", "Permission denied"); fall back to ``str(exc)``
        # if the platform omits it.
        reason = exc.strerror or str(exc)
        error(f"cannot create {str(target)!r}: {reason}")
        raise typer.Exit(1) from exc

    # Template walk (#188 item 3, #228) — shared with mcp.tool_scaffold via
    # ``parbaked.operations.scaffold.scaffold_project``.
    scaffold_project(target, name)

    success(f"created {target}")

    if not no_install:
        _bootstrap_project_venv(target)

    if deploy and not skip_onboarding:
        # Hand off to the onboarding wizard from inside the new project
        # dir so .parbaked/deploy.json + the generated build files land
        # next to parbaked.toml.
        import os as _os

        from parbaked.cli.deploy_wizard import pick_fly_app_name, run_wizard
        prev_cwd = Path.cwd()
        try:
            _os.chdir(target)
            run_wizard(
                pick_fly_app_name(name),
                open_browser=open_browser,
                yes=yes,
            )
        finally:
            _os.chdir(prev_cwd)
        return

    info("")
    info("[bold]Next:[/bold]")
    info(f"  cd {name}")
    info("  parbaked dev")
    info("")
    info("Open [cyan]http://localhost:8000/auth/admin[/cyan] and sign in")
    info("with the password from the terminal banner.")
    info("")
    info("Add routes in routes/. Add SQLModel tables in models.py.")
    info("Replacing [cyan]web/[/cyan]? See AGENTS.md → \"Replacing the starter\" (#316).")
    info("Ship to fly.io when ready: `parbaked init` walks you through it.")
