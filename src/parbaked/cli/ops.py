"""parbaked dev / tunnel / deploy / logs / secrets.

One cross-platform path for every dev / deploy operation. ``make`` doesn't
ship on Windows by default, so we don't use it anywhere — the same
``parbaked <command>`` works on every supported OS.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import typer


def _require(binary: str, install_hint: str) -> None:
    """Exit with a friendly error if ``binary`` is not on PATH."""
    if shutil.which(binary) is None:
        typer.echo(f"✗ {binary} not found on PATH.", err=True)
        typer.echo(install_hint, err=True)
        raise typer.Exit(1)


def _run(cmd: list[str], *, env: dict[str, str] | None = None) -> int:
    """Run a subprocess inheriting stdio. Returns the exit code.

    Uses ``shell=False`` everywhere — argument values come from the user's
    own typer args, so we want them treated as a single token, not parsed
    by a shell.
    """
    try:
        return subprocess.run(cmd, env=env, check=False).returncode
    except KeyboardInterrupt:
        # Ctrl-C while the subprocess was running. Treat it as a clean exit
        # — the user told the process to stop, no traceback needed.
        return 0


def _user_set_app_url() -> bool:
    """True if the user has configured ``app_url`` anywhere parbaked respects.

    We check env, ``.env``, and ``parbaked.toml`` because pydantic-settings
    will load from all three. If any of them sets ``app_url``, ``parbaked
    dev`` must not clobber it with its localhost-port default — the user
    might be pointing at a cloudflared tunnel, a custom hostname, etc.
    """
    if "PARBAKED_APP_URL" in os.environ:
        return True
    env_file = Path(".env")
    if env_file.exists():
        try:
            for raw in env_file.read_text().splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                # python-dotenv (which pydantic-settings uses) accepts an
                # optional ``export`` prefix. Strip it before key-matching,
                # otherwise an ``export PARBAKED_APP_URL=...`` line would
                # silently get clobbered by our injected default.
                if line.startswith("export "):
                    line = line[len("export "):].lstrip()
                key = line.split("=", 1)[0].strip()
                if key == "PARBAKED_APP_URL":
                    return True
        except OSError:
            pass
    toml_file = Path("parbaked.toml")
    if toml_file.exists():
        try:
            if "app_url" in tomllib.loads(toml_file.read_text()):
                return True
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return False


def _kernel_mode_signals_present() -> bool:
    """True iff the cwd looks like a v0.9+ kernel-runtime project.

    Both signals must be present:

    - ``parbaked.toml`` — config exists, so ``ParbakedConfig`` knows where
      to look
    - ``routes/`` directory — the user has actually moved to convention-
      based routing (vs. a v0.7/v0.8 project that has parbaked.toml from
      ``parbaked new`` but still uses ``main.py`` + ``Parbaked(app)``)

    Requiring both means we never accidentally double-install Parbaked
    on a legacy project that's mid-migration.
    """
    return Path("parbaked.toml").exists() and Path("routes").is_dir()


def dev(
    port: int = typer.Option(8000, "--port", "-p", help="Port to bind"),
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Host interface (default 127.0.0.1; use 0.0.0.0 for LAN access)",
    ),
    app: str | None = typer.Option(
        None,
        "--app",
        help=(
            "ASGI app spec — ``module:variable``. Defaults to "
            "``parbaked.runtime:create_app`` (kernel mode) when "
            "``parbaked.toml`` and ``routes/`` are present; otherwise "
            "falls back to ``main:app`` (legacy library mode)."
        ),
    ),
    reload: bool = typer.Option(
        True, "--reload/--no-reload", help="Auto-reload on source changes (default on)"
    ),
) -> None:
    """Run the app locally with uvicorn auto-reload."""
    # Mode detection. Explicit --app always wins; otherwise we auto-pick
    # kernel runtime when the signals are unambiguous.
    factory = False
    if app is None:
        if _kernel_mode_signals_present():
            app = "parbaked.runtime:create_app"
            factory = True
        else:
            app = "main:app"

    cmd = ["uvicorn", app, "--port", str(port), "--host", host]
    if factory:
        cmd.append("--factory")
    if reload:
        cmd.append("--reload")
        if factory:
            # Default uvicorn reload only watches ``*.py``. Add the TOML
            # so editing parbaked.toml triggers a restart — the config
            # change shows up immediately, not "next time you ctrl-c".
            cmd.extend(["--reload-include", "*.py", "--reload-include", "parbaked.toml"])
    if shutil.which("uvicorn") is None:
        # Almost certainly running under uv — fall back to `uv run uvicorn`.
        if shutil.which("uv") is None:
            _require("uvicorn", "Install with: pip install uvicorn (or use uv)")
        cmd = ["uv", "run", *cmd]
    # Sync app_url to the bind port so the boot banner + magic-link emails
    # point at the actual server. Without this, `parbaked dev --port 8765`
    # would email links pointing at port 8000 (the config default), and the
    # user clicking them in their terminal hits "site can't be reached."
    # Only set when the user hasn't configured app_url elsewhere — never
    # clobber an explicit env / .env / parbaked.toml value.
    env = os.environ.copy()
    if not _user_set_app_url():
        display_host = "localhost" if host in ("127.0.0.1", "0.0.0.0") else host
        env["PARBAKED_APP_URL"] = f"http://{display_host}:{port}"
    raise typer.Exit(_run(cmd, env=env))


def tunnel(
    port: int = typer.Option(8000, "--port", "-p", help="Local port to expose"),
) -> None:
    """Expose http://localhost:<port> via a cloudflared quick tunnel.

    Prints a *.trycloudflare.com URL — set ``PARBAKED_APP_URL`` to it before
    signing up so magic links resolve correctly. The URL is ephemeral and
    dies when you Ctrl-C this command.
    """
    install_hint = (
        "Install cloudflared:\n"
        "  macOS:    brew install cloudflared\n"
        "  Windows:  winget install --id Cloudflare.cloudflared\n"
        "  Linux:    https://github.com/cloudflare/cloudflared/releases"
    )
    _require("cloudflared", install_hint)
    typer.echo(
        "Tunnel starting — copy the trycloudflare.com URL and set "
        "PARBAKED_APP_URL to it."
    )
    raise typer.Exit(
        _run(["cloudflared", "tunnel", "--url", f"http://localhost:{port}"])
    )


def deploy() -> None:
    """Run ``fly deploy``, generating Dockerfile + fly.toml from parbaked.toml.

    v1.0 behaviour (#48): if neither ``Dockerfile`` nor ``fly.toml`` exists at
    project root, parbaked renders both from templates into ``.parbaked/build/``
    (driven by ``parbaked.toml``) and points ``fly deploy`` at them. The
    generated ``fly.toml`` carries the volume mount + env vars for SQLite
    persistence (#59).

    If you have a hand-written ``Dockerfile`` or ``fly.toml`` at project root
    (v0.7-era projects, or post-eject custom setups), parbaked defers to your
    files — never clobbers them.
    """
    _require(
        "fly",
        "Install flyctl: https://fly.io/docs/flyctl/install/ "
        "(or `brew install flyctl` on macOS).",
    )

    from parbaked.cli.deploy_gen import (
        BUILD_DIR,
        ensure_volume,
        generate,
        user_owns_deploy_files,
    )
    from parbaked.config import ParbakedConfig

    if user_owns_deploy_files():
        typer.echo("Using your Dockerfile / fly.toml at project root.")
        raise typer.Exit(_run(["fly", "deploy"]))

    if not Path("parbaked.toml").exists():
        typer.echo(
            "✗ No parbaked.toml and no Dockerfile/fly.toml found. "
            "Run `parbaked new <name>` to scaffold a project.",
            err=True,
        )
        raise typer.Exit(1)

    config = ParbakedConfig()
    dockerfile, fly_toml = generate(BUILD_DIR, config)
    typer.echo(f"Generated {dockerfile}")
    typer.echo(f"Generated {fly_toml}")

    # Ensure the SQLite volume exists. Non-fatal if this fails — fly itself
    # will surface a clearer error when the deploy hits the missing volume.
    if ensure_volume(config):
        typer.echo(f"✓ fly volume parbaked_data ({config.fly_region}) ready")

    raise typer.Exit(_run([
        "fly", "deploy",
        "--config", str(fly_toml),
        "--dockerfile", str(dockerfile),
    ]))


def logs() -> None:
    """Tail fly.io application logs."""
    _require("fly", "Install flyctl: https://fly.io/docs/flyctl/install/")
    raise typer.Exit(_run(["fly", "logs"]))


def secrets(
    env_file: Path = typer.Option(
        Path(".env"), "--env-file", "-e", help="Path to env file (default ./.env)"
    ),
) -> None:
    """Push every line of ``.env`` to fly secrets in one shot.

    Wraps ``fly secrets import`` which reads ``KEY=VALUE`` lines from stdin.
    """
    _require("fly", "Install flyctl: https://fly.io/docs/flyctl/install/")
    if not env_file.exists():
        typer.echo(
            f"✗ {env_file} not found — copy .env.example to .env and fill in your secrets.",
            err=True,
        )
        raise typer.Exit(1)

    typer.echo(f"Pushing {env_file} → fly secrets…")
    # `fly secrets import` reads from stdin
    try:
        with env_file.open("rb") as fh:
            rc = subprocess.run(
                ["fly", "secrets", "import"], stdin=fh, check=False
            ).returncode
    except KeyboardInterrupt:
        rc = 130
    raise typer.Exit(rc)
