"""First-run fly.io onboarding wizard (#82, v1.1).

Drives the path from "I just scaffolded a parbaked app" to "live URL on
fly.io" with as few decision points as possible. Detects flyctl, drives
``fly auth``, runs ``fly launch``, pushes secrets, calls
``parbaked deploy``. Caches state to ``.parbaked/deploy.json`` so the
wizard never re-fires — subsequent ``parbaked deploy`` runs go straight
to the deploy step.

The whole module assumes the indie / vibe-coder persona: each step has
one clear next action, no docs URLs to chase, no toggles. Power users
pass ``--skip-onboarding`` and the wizard is a no-op.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import sys
import webbrowser
from datetime import UTC, datetime
from pathlib import Path

import typer

STATE_DIR = Path(".parbaked")
STATE_FILE = STATE_DIR / "deploy.json"

_INSTALL_HINTS = {
    "darwin": "brew install flyctl",
    "win32": "winget install --id=Fly.io.flyctl",
    "linux": "curl -L https://fly.io/install.sh | sh",
}


def _install_hint() -> str:
    """OS-specific one-liner for installing flyctl."""
    return _INSTALL_HINTS.get(sys.platform, "https://fly.io/docs/flyctl/install/")


def _flyctl_present() -> bool:
    return shutil.which("fly") is not None


def _logged_in() -> bool:
    """True if ``fly auth whoami`` returns 0 (a valid session)."""
    try:
        r = subprocess.run(
            ["fly", "auth", "whoami"],
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError):
        return False
    return r.returncode == 0


def _fly_app_exists(name: str) -> bool:
    """True if ``fly status`` finds an app with this name."""
    try:
        r = subprocess.run(
            ["fly", "status", "--app", name],
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError):
        return False
    return r.returncode == 0


def _load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(data, indent=2) + "\n")


def already_onboarded() -> bool:
    """``True`` if the wizard has run to completion at least once.

    ``parbaked deploy`` checks this and short-circuits the wizard so the
    second-and-onwards deploy is zero-prompt.
    """
    return bool(_load_state().get("fly_app_name"))


def _step_install_flyctl() -> None:
    if _flyctl_present():
        typer.echo("✓ flyctl detected")
        return
    typer.echo("✗ flyctl is required but not on PATH.", err=True)
    typer.echo("", err=True)
    typer.echo("Install it with:", err=True)
    typer.echo(f"  {_install_hint()}", err=True)
    typer.echo("", err=True)
    typer.echo("Then re-run `parbaked init` (or `parbaked new <name> --deploy`).", err=True)
    raise typer.Exit(1)


def _step_login() -> None:
    if _logged_in():
        typer.echo("✓ fly.io session active")
        return
    typer.echo("Not signed in to fly.io. Opening the browser for `fly auth signup`…")
    # Try signup first; fly.io routes existing users into login from the same
    # URL, so this works whether the user has an account or not.
    rc = subprocess.run(["fly", "auth", "signup"], check=False).returncode
    if rc != 0 or not _logged_in():
        typer.echo("✗ fly auth didn't complete. Re-run when you're signed in.", err=True)
        raise typer.Exit(1)
    typer.echo("✓ signed in")


def _step_launch(app_name: str) -> None:
    """Claim the fly app name via ``fly apps create``.

    Was previously ``fly launch --copy-config --no-deploy``, but launch
    writes a fresh ``fly.toml`` at the project root if it doesn't find
    one to copy. That file then short-circuits ``parbaked deploy``'s
    own deploy-target generator (``user_owns_deploy_files()`` returns
    True), and the resulting bare ``fly deploy`` fails because the
    launch-generated fly.toml has no ``[build]`` section + there's no
    Dockerfile at root. Caught on real-fly e2e against the user's
    account.

    ``fly apps create`` just claims the name in the user's personal
    org and stops there. No filesystem side-effects, no fly.toml
    generation — leaves the field clear for parbaked's own generator
    (which writes to ``.parbaked/build/``).
    """
    if _fly_app_exists(app_name):
        typer.echo(f"✓ fly app `{app_name}` already exists")
        return

    typer.echo(f"Claiming fly app `{app_name}`…")
    rc = subprocess.run(
        ["fly", "apps", "create", "--name", app_name],
        check=False,
    ).returncode
    if rc != 0:
        typer.echo("✗ fly apps create failed — see above for fly's output.", err=True)
        raise typer.Exit(1)
    typer.echo(f"✓ fly app `{app_name}` claimed")


def _step_push_secrets(app_name: str) -> None:
    """Push every ``PARBAKED_*`` line in ``.env`` to fly secrets.

    Secrets are required for production-safe boot — without them
    parbaked's auto-generation lands per-machine, sessions reset on
    every restart, etc. Skipping is the wrong default in the wizard
    context (vibe-coder doesn't know this yet); we push proactively.
    """
    env_file = Path(".env")
    if not env_file.exists():
        typer.echo("ℹ no .env to push (secrets will be auto-generated on first boot)")
        return

    typer.echo(f"Pushing {env_file} to fly secrets…")
    try:
        with env_file.open("rb") as fh:
            rc = subprocess.run(
                ["fly", "secrets", "import", "--app", app_name],
                stdin=fh,
                check=False,
            ).returncode
    except KeyboardInterrupt:
        rc = 130
    if rc != 0:
        typer.echo("⚠ fly secrets import failed — continuing without it.", err=True)
        return
    typer.echo("✓ secrets pushed")


def _step_deploy(app_name: str) -> None:
    """Hand off to the regular `parbaked deploy` code path."""
    typer.echo("Deploying… (this can take a couple of minutes)")
    from parbaked.cli.ops import deploy
    try:
        deploy()
    except typer.Exit as exc:
        if exc.exit_code != 0:
            raise


def _print_post_deploy_banner(app_name: str) -> None:
    url = f"https://{app_name}.fly.dev"
    typer.echo("")
    typer.echo("─" * 60)
    typer.echo(f"  Live at:  {url}")
    typer.echo(f"  Admin:    {url}/auth/admin")
    typer.echo(f"  Sign up:  POST {url}/auth/signup")
    typer.echo("")
    typer.echo("  Tail logs:    parbaked logs")
    typer.echo("  Re-deploy:    parbaked deploy")
    typer.echo("─" * 60)


def run_wizard(
    app_name: str,
    *,
    open_browser: bool = False,
) -> None:
    """Drive the full first-run flow. Caches state on success.

    Raises ``typer.Exit`` with a non-zero code on any failure step;
    the calling CLI command should propagate that exit code.
    """
    typer.echo("Setting up your first fly.io deploy…")
    typer.echo("")
    _step_install_flyctl()
    _step_login()
    _step_launch(app_name)
    _step_push_secrets(app_name)
    _step_deploy(app_name)

    _save_state({
        "fly_app_name": app_name,
        "first_deploy_at": datetime.now(UTC).isoformat(),
    })
    _print_post_deploy_banner(app_name)
    if open_browser:
        with contextlib.suppress(Exception):
            webbrowser.open(f"https://{app_name}.fly.dev")
