"""parbaked CLI.

Commands:

- ``parbaked new <name>`` — scaffold a complete runnable PoC (FastAPI +
  Jinja templates + Parbaked, ready for ``parbaked dev``).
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
    help="A par-baked starter for FastAPI PoC apps.",
    add_completion=False,
    no_args_is_help=True,
)
app.add_typer(users_app, name="users", help="Inspect and manage users.")
app.add_typer(admin_app, name="admin", help="Admin operations.")
app.add_typer(email_app, name="email", help="Set up real email delivery.")

# Cross-platform dev / deploy entry points — one path for every platform.
app.command(name="dev", help="Run the app locally with uvicorn auto-reload.")(ops.dev)
app.command(name="tunnel", help="Expose localhost via a cloudflared quick tunnel.")(ops.tunnel)
app.command(name="deploy", help="Run `fly deploy`.")(ops.deploy)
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
    output directory. See #60 for the full design.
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
    return content.replace("{{APP_NAME}}", app_name)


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
            "wizard (#82): install flyctl, sign in, claim the app, push "
            "secrets, deploy. Use ``parbaked init`` from an existing project."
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
) -> None:
    """Scaffold a complete runnable PoC under PARENT/NAME.

    Creates a FastAPI app with parbaked already wired up, Jinja signup/login/dashboard
    templates, and pyproject.toml. After running:

        cd NAME && parbaked dev

    you'll have a working signup + admin approval flow at http://localhost:8000.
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

    if deploy and not skip_onboarding:
        # Hand off to the onboarding wizard from inside the new project
        # dir so .parbaked/deploy.json + the generated build files land
        # next to parbaked.toml.
        import os as _os

        from parbaked.cli.deploy_wizard import run_wizard
        prev_cwd = Path.cwd()
        try:
            _os.chdir(target)
            run_wizard(name, open_browser=open_browser)
        finally:
            _os.chdir(prev_cwd)
        return

    typer.echo("")
    typer.echo("Next:")
    typer.echo(f"  cd {name}")
    typer.echo("  parbaked dev")
    typer.echo("")
    typer.echo("Open http://localhost:8000/auth/admin and sign in as `admin`")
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
    """Walk through the first-run fly.io onboarding wizard (#82).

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

    import re

    from parbaked.cli.deploy_wizard import run_wizard
    from parbaked.config import ParbakedConfig

    config = ParbakedConfig()
    # fly app names accept lowercase, digits, dashes only. The default
    # "My App" wouldn't pass — sanitize, and prompt if the result is the
    # default placeholder ("my-app") so the user picks a real name.
    candidate = re.sub(r"[^a-z0-9-]+", "-", config.app_name.lower()).strip("-")
    if not candidate or candidate == "my-app":
        candidate = typer.prompt(
            "fly app name (lowercase letters/digits/dashes, globally unique)"
        )
    run_wizard(candidate, open_browser=open_browser)


@app.command()
def mcp() -> None:
    """Run the parbaked MCP server (AI tool surface, #81).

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
