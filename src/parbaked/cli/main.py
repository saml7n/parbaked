"""parbaked CLI.

Commands:

- ``parbaked new <name>`` — scaffold a kernel-runtime PoC (parbaked.toml +
  routes/ + models.py + vanilla-JS web/index.html, ready for ``parbaked dev``).
- ``parbaked dev`` / ``tunnel`` / ``deploy`` / ``logs`` / ``secrets`` — dev
  and deploy entry points.
- ``parbaked version`` — print the installed version.
"""

from __future__ import annotations

import shutil
from importlib import resources
from pathlib import Path

import typer

from parbaked import __version__
from parbaked.cli import ops
from parbaked.cli.admin import admin_app
from parbaked.cli.email import email_app
from parbaked.cli.users import users_app

app = typer.Typer(
    name="parbaked",
    help="Signup + admin approval + fly.io deploy for indie FastAPI PoCs. Agent-friendly.",
    add_completion=False,
    no_args_is_help=True,
)
app.add_typer(users_app, name="users", help="Inspect and manage users.")
app.add_typer(
    admin_app,
    name="admin",
    help="Manage the admin password, invite admins, run pending DB migrations.",
)
app.add_typer(email_app, name="email", help="Set up real email delivery.")

# Cross-platform dev / deploy entry points — one path for every platform.
app.command(name="dev", help="Run the app locally with uvicorn auto-reload.")(ops.dev)
app.command(name="tunnel", help="Expose localhost via a cloudflared quick tunnel.")(ops.tunnel)
app.command(name="deploy")(ops.deploy)
app.command(name="logs", help="Tail `fly logs`.")(ops.logs)
app.command(name="secrets", help="Push .env entries to fly secrets.")(ops.secrets)
app.command(name="destroy", help="Permanently destroy this project's fly.io app.")(ops.destroy)


@app.command(name="eject", help="Export parbaked data + deploy files (off-board).")
def eject_cmd(
    output: Path = typer.Option(
        Path("parbaked-export"),
        "--output", "-o",
        help="Directory to write the export into. Overwrites if it exists.",
    ),
) -> None:
    """Produce a self-contained export the operator can take anywhere.

    Writes schema.sql + data/*.csv + Dockerfile + fly.toml + .env.example
    + MANIFEST.md. The MANIFEST points at the Data Format Guarantees
    doc — the contract every byte in the export is built against.

    Idempotent — running ``parbaked eject`` again replaces the prior
    output directory.
    """
    from parbaked.cli.eject import eject as _eject
    from parbaked.config import ParbakedConfig

    if not Path("parbaked.toml").exists():
        typer.echo(
            "✗ No parbaked.toml found. parbaked eject must run at the project root.",
            err=True,
        )
        raise typer.Exit(1)

    config = ParbakedConfig()
    out = _eject(output, config=config)
    typer.echo(f"✓ exported parbaked data to {out}")
    typer.echo("")
    typer.echo("Read MANIFEST.md inside for the file map + format details.")


def _starter_templates_dir() -> Path:
    """Return the directory containing starter templates (packaged data)."""
    # importlib.resources.files gives a Traversable, but for shutil we need a real Path.
    pkg = resources.files("parbaked.cli.templates")
    return Path(str(pkg / "starter"))


def _render_template(content: str, app_name: str) -> str:
    return content.replace("{{APP_NAME}}", app_name).replace(
        "{{PARBAKED_VERSION}}", __version__
    )


def _bootstrap_project_venv(target: Path) -> None:
    """Run ``uv sync`` in the freshly-scaffolded project so the first
    ``parbaked dev`` is instant and pins exactly the parbaked the CLI
    came from (via the ``parbaked=={{PARBAKED_VERSION}}`` line written
    into ``pyproject.toml``).

    Also runs ``uv lock`` to materialise ``uv.lock`` next to
    ``pyproject.toml``. The generated Dockerfile (#158) does
    ``uv pip install --frozen`` against the lockfile, so projects need
    to *ship* with one — otherwise the first ``parbaked deploy`` would
    silently float versions and reintroduce the "deploy broke on a
    Tuesday because a transitive dep cut a release" footgun.

    Silent when ``uv`` isn't on PATH — the user clearly installed
    parbaked some other way; we surface a hint they can run later.
    """
    import subprocess as _sp

    if shutil.which("uv") is None:
        typer.echo(
            "ℹ uv not found on PATH — skipping ``uv sync``. "
            "Run ``uv sync`` (or ``pip install -e .``) "
            f"in {target} before ``parbaked dev``."
        )
        return
    typer.echo("Installing project dependencies (uv sync)…")
    rc = _sp.run(["uv", "sync"], cwd=target, check=False).returncode
    if rc != 0:
        # Non-fatal — the scaffold is still on disk, the user can rerun.
        typer.echo(
            "⚠ uv sync failed. Scaffold is in place; "
            f"run ``uv sync`` manually in {target} before ``parbaked dev``."
        )
        return
    # Belt-and-braces: ``uv sync`` already writes uv.lock on a fresh
    # project, but explicit ``uv lock`` makes the contract obvious and
    # is a no-op when the lock is already in sync. Failure here is
    # non-fatal — the project still works, just without a pinned lock.
    if not (target / "uv.lock").exists():
        _sp.run(["uv", "lock"], cwd=target, check=False)
    typer.echo("✓ dependencies installed")


def _validate_app_name(name: str) -> None:
    if not name:
        raise typer.BadParameter("Project name required")
    if "/" in name or "\\" in name or name.startswith("."):
        raise typer.BadParameter("Project name must be a single directory name")


@app.command()
def new(
    name: str = typer.Argument(..., help="Project name (becomes the directory)"),
    parent: Path = typer.Option(
        Path("."), "--parent", "-p", help="Parent directory for the new project"
    ),
    force: bool = typer.Option(
        False, "--force", "-f", help="Overwrite an existing directory of the same name"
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
        help="With ``--deploy``: scaffold only, don't run the wizard.",
    ),
    open_browser: bool = typer.Option(
        False,
        "--open",
        help="With ``--deploy``: open the live URL when deploy completes.",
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
    _validate_app_name(name)
    target = (parent / name).resolve()
    if target.exists() and not force:
        typer.echo(f"✗ {target} already exists. Use --force to overwrite.", err=True)
        raise typer.Exit(1)

    src = _starter_templates_dir()
    if not src.exists():
        typer.echo(
            f"✗ Starter templates not found at {src}. parbaked install is broken?",
            err=True,
        )
        raise typer.Exit(1)

    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)

    # Walk the templates, rendering and renaming as we go.
    rename_map = {".tpl": ""}  # strip .tpl suffix
    renamed_files = {
        "gitignore.tpl": ".gitignore",
        "pyproject.toml.tpl": "pyproject.toml",
        "parbaked.toml.tpl": "parbaked.toml",
    }

    for src_path in src.rglob("*"):
        if src_path.is_dir():
            continue
        rel = src_path.relative_to(src)

        # Explicit renames first
        if rel.name in renamed_files:
            out_rel = rel.parent / renamed_files[rel.name]
        else:
            # Generic .tpl stripping
            out_name = rel.name
            for old, new in rename_map.items():
                if out_name.endswith(old):
                    out_name = out_name[: -len(old)] + new
            out_rel = rel.parent / out_name

        out_path = target / out_rel
        out_path.parent.mkdir(parents=True, exist_ok=True)

        content = src_path.read_text()
        rendered = _render_template(content, name)
        out_path.write_text(rendered)

    typer.echo(f"✓ created {target}")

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
            run_wizard(pick_fly_app_name(name), open_browser=open_browser)
        finally:
            _os.chdir(prev_cwd)
        return

    typer.echo("")
    typer.echo("Next:")
    typer.echo(f"  cd {name}")
    typer.echo("  parbaked dev")
    typer.echo("")
    typer.echo("Open http://localhost:8000/auth/admin and sign in")
    typer.echo("with the password from the terminal banner.")
    typer.echo("")
    typer.echo("Add routes in routes/. Add SQLModel tables in models.py.")
    typer.echo("Ship to fly.io when ready: `parbaked init` walks you through it.")


@app.command()
def init(
    open_browser: bool = typer.Option(
        False,
        "--open",
        help="Open the live URL in the browser once the deploy completes.",
    ),
) -> None:
    """Walk through the first-run fly.io onboarding wizard.

    Run this from inside an existing parbaked project that wasn't
    scaffolded with ``parbaked new --deploy``. The wizard detects
    flyctl, drives ``fly auth`` / ``fly launch``, pushes secrets, and
    deploys. After the first successful run, ``parbaked deploy`` is the
    one-shot redeploy command — no prompts.
    """
    if not Path("parbaked.toml").exists():
        typer.echo(
            "✗ No parbaked.toml found. Run `parbaked init` at your project root.",
            err=True,
        )
        raise typer.Exit(1)

    from parbaked.cli.deploy_wizard import pick_fly_app_name, run_wizard
    from parbaked.config import ParbakedConfig

    config = ParbakedConfig()
    # First init: build a globally-unique fly app name from app_name +
    # 5-char random suffix. Subsequent inits (state file present) re-use
    # the cached name so the redeploy targets the same app.
    candidate = pick_fly_app_name(config.app_name)
    run_wizard(candidate, open_browser=open_browser)


@app.command()
def mcp() -> None:
    """Run the parbaked MCP server (AI tool surface).

    Speaks the Model Context Protocol over stdio so AI agents (Claude
    Desktop, Cursor, Codex, etc.) can scaffold, develop, and deploy a
    parbaked project as tool calls. Requires the ``mcp`` extra::

        pip install 'parbaked[mcp]'

    See AGENTS.md for the Claude Desktop config snippet.
    """
    try:
        from parbaked.mcp.server import run as _run
    except ImportError as exc:
        typer.echo(f"✗ {exc}", err=True)
        raise typer.Exit(1) from None
    _run()


@app.command()
def version() -> None:
    """Print the installed parbaked version."""
    typer.echo(__version__)


if __name__ == "__main__":
    app()
