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


def dev(
    port: int = typer.Option(8000, "--port", "-p", help="Port to bind"),
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Host interface (default 127.0.0.1; use 0.0.0.0 for LAN access)",
    ),
    reload: bool = typer.Option(
        True, "--reload/--no-reload", help="Auto-reload on source changes (default on)"
    ),
) -> None:
    """Run the app locally with uvicorn auto-reload.

    The kernel runtime (``parbaked.runtime:create_app``) is the only
    supported entry point (#150). The pre-v1.3 ``--app`` override flag
    has been removed — AGENTS.md is explicit that the kernel runtime
    is the supported path, and the override turned out to be a
    vestigial backdoor (its own help text described it as "for unusual
    layouts"). Devs needing custom ASGI plumbing point their own server
    at a 2-line ``wsgi.py`` instead — see AGENTS.md "Advanced".
    """
    # Kernel runtime is the canonical (and only) entry point.
    if not Path("parbaked.toml").exists():
        typer.echo(
            "✗ No parbaked.toml in this directory.\n"
            "  Run `parbaked new <name>` to scaffold a project, "
            "or cd into one.",
            err=True,
        )
        raise typer.Exit(1)
    app = "parbaked.runtime:create_app"

    cmd = ["uvicorn", app, "--port", str(port), "--host", host, "--factory"]
    if reload:
        cmd.append("--reload")
        # Default uvicorn reload only watches ``*.py``. Add the TOML so
        # editing parbaked.toml triggers a restart — the config change
        # shows up immediately, not "next time you ctrl-c".
        cmd.extend(["--reload-include", "*.py", "--reload-include", "parbaked.toml"])
    # Prefer ``uv run uvicorn`` when uv is on PATH. This pins uvicorn +
    # parbaked to the project's pyproject.toml/.venv rather than whatever
    # ``uvicorn`` happens to be first on $PATH — a half-broken system
    # uvicorn (e.g. missing ``click``) used to trip parbaked dev because
    # ``shutil.which("uvicorn")`` resolved to it. ``uv run`` auto-syncs
    # the project venv on first run, so this is also the "post-clone,
    # haven't run uv sync yet" recovery path.
    if shutil.which("uv") is not None:
        cmd = ["uv", "run", *cmd]
    elif shutil.which("uvicorn") is None:
        _require("uvicorn", "Install with: pip install uvicorn (or use uv)")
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

    Sets ``PARBAKED_TRUST_PROXY_HEADERS=true`` for the cloudflared
    subprocess only — but that's a no-op (cloudflared doesn't read parbaked
    env vars). The real point of doing it here is documentation: the
    operator running ``parbaked tunnel`` is implicitly putting cloudflared
    in front of their app, so the parbaked process behind the tunnel
    *should* be started with that env var too. We can't reach across to
    the user's already-running ``parbaked dev`` to flip it, so we surface
    a reminder in the boot banner instead.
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
    typer.echo(
        "  Tip: restart `parbaked dev` with PARBAKED_TRUST_PROXY_HEADERS=true "
        "so audit logs / rate limits see the real client IP through the tunnel."
    )
    env = os.environ.copy()
    env["PARBAKED_TRUST_PROXY_HEADERS"] = "true"
    raise typer.Exit(
        _run(
            ["cloudflared", "tunnel", "--url", f"http://localhost:{port}"],
            env=env,
        )
    )


def _require_onboarded(action: str) -> None:
    """Exit with a friendly pointer at ``parbaked init`` when the project
    hasn't been onboarded to fly.io yet (#193).

    The fly-shelling commands (``deploy`` / ``logs`` / ``push-secrets`` /
    ``destroy``) all need a fly app name. Before ``parbaked init``, there
    is none — and ``flyctl`` returns a cryptic "could not find app" error
    that doesn't mention parbaked at all. The dev's first interaction
    with these commands becomes a fly error instead of a parbaked-flavored
    pointer at the right next step.
    """
    from parbaked.cli.deploy_wizard import already_onboarded

    if already_onboarded():
        return
    typer.echo(
        f"✗ Can't `{action}` — this project hasn't been onboarded to fly.io yet.\n\n"
        "  Run `parbaked init` first — the wizard installs flyctl,\n"
        "  signs you in, claims a unique fly app name, pushes secrets,\n"
        "  and runs the first deploy.\n\n"
        "  After that, `parbaked deploy` is the zero-prompt re-deploy.",
        err=True,
    )
    raise typer.Exit(1)


def deploy() -> None:
    """Run ``fly deploy``, generating Dockerfile + fly.toml from parbaked.toml.

    v1.0 behaviour: if neither ``Dockerfile`` nor ``fly.toml`` exists at
    project root, parbaked renders both from templates into ``.parbaked/build/``
    (driven by ``parbaked.toml``) and points ``fly deploy`` at them. The
    generated ``fly.toml`` carries the volume mount + env vars for SQLite
    persistence.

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
        write_dockerignore_if_missing,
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

    # Precondition (#153): generating from parbaked.toml only works after
    # `parbaked init` has claimed the unique fly app name. Without it,
    # ``deploy_gen.generate`` falls back to ``config.app_name`` and
    # ``fly deploy`` errors with a cryptic "could not find app" that
    # doesn't mention parbaked at all — the dev's first deploy interaction
    # is a fly error and their conclusion is "parbaked deploy is broken."
    _require_onboarded("deploy")

    # Wrap the rest of the deploy in a single ``ValueError`` handler (#193).
    # Both ``ParbakedConfig()`` (unknown toml keys) and
    # ``generate()`` (``frontend.source_dir`` outside project root, #121)
    # raise ``ValueError`` with a friendly message body — but without a
    # catch, typer/Python prints the raw traceback and the friendly text
    # gets buried under stack frames. Mirror the err-echo + Exit(1) UX
    # the rest of this file uses for failure paths.
    try:
        config = ParbakedConfig()
        dockerfile, fly_toml = generate(BUILD_DIR, config)
    except ValueError as exc:
        typer.echo(f"✗ {exc}", err=True)
        raise typer.Exit(1) from None

    typer.echo(f"Generated {dockerfile}")
    typer.echo(f"Generated {fly_toml}")
    # ``.dockerignore`` lands at the build-context root (CWD), not in
    # BUILD_DIR. Only the deploy path needs this — ``eject`` shares
    # ``generate`` but must not touch the project root (#248 Devin).
    if (ignore_path := write_dockerignore_if_missing()) is not None:
        typer.echo(f"Generated {ignore_path}")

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
    # #193: before `parbaked init`, there's no fly app to tail logs from —
    # ``fly logs`` would surface a cryptic "no app specified" error. Point
    # at the right next command instead.
    _require_onboarded("logs")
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
    # #193: before `parbaked init`, there's no fly app to push secrets to.
    # ``fly secrets import`` would error with "no app specified" — point
    # at the right next command instead.
    _require_onboarded("push-secrets")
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


def destroy(
    app: str | None = typer.Option(
        None,
        "--app",
        help=(
            "Override the fly app to destroy. Defaults to the project's "
            "app — read from ``parbaked.toml`` (or ``.parbaked/deploy.json`` "
            "if the wizard wrote one). Use for orphan cleanup when the "
            "project is gone but the fly app is still hanging around."
        ),
    ),
) -> None:
    """Destroy the fly app for this project.

    Closes the lifecycle — ``deploy / logs / secrets / destroy`` all
    via parbaked. No more raw ``flyctl`` for the indie path.

    Requires you to type the app name to confirm. The type-to-confirm
    UX matches what ``fly apps destroy --yes`` skips on purpose — this
    command exists because we want the confirmation, not in spite of it.

    Cleans up ``.parbaked/deploy.json`` after a successful destroy so
    the next ``parbaked deploy`` re-runs the wizard.
    """
    import json as _json

    _require(
        "fly",
        "Install flyctl: https://fly.io/docs/flyctl/install/ "
        "(or `brew install flyctl` on macOS).",
    )

    # #193: when ``--app NAME`` is passed, the user is explicitly cleaning
    # up an orphan fly app whose project may be long gone — the explicit
    # flag IS their override and we skip the onboarding check. Without
    # ``--app`` though, we're operating on the current project; if that
    # project never made it through ``parbaked init``, fly would error
    # with a cryptic "could not find app" rather than the friendly
    # parbaked pointer.
    if app is None:
        _require_onboarded("destroy")

    target = app
    if target is None:
        # Read the project's fly app name from .parbaked/deploy.json
        # first (the wizard's cache), falling back to parbaked.toml's
        # app_name field.
        deploy_state = Path(".parbaked/deploy.json")
        if deploy_state.exists():
            try:
                target = _json.loads(deploy_state.read_text()).get("fly_app_name")
            except (OSError, _json.JSONDecodeError):
                target = None
        if target is None and Path("parbaked.toml").exists():
            try:
                target = tomllib.loads(Path("parbaked.toml").read_text()).get("app_name")
            except (OSError, tomllib.TOMLDecodeError):
                target = None

    if not target:
        typer.echo(
            "✗ Couldn't determine the fly app to destroy. Pass --app NAME, "
            "or run from a parbaked project directory.",
            err=True,
        )
        raise typer.Exit(1)

    typer.echo("")
    typer.echo(f"  ⚠  This will permanently destroy: {target}")
    typer.echo("     All machines, volumes, secrets, and the app will be gone.")
    typer.echo("     This cannot be undone. fly does NOT keep backups.")
    typer.echo("")
    confirmation = typer.prompt(f"  Type the app name ({target}) to confirm")
    if confirmation.strip() != target:
        typer.echo("✗ Confirmation didn't match. Nothing destroyed.", err=True)
        raise typer.Exit(1)

    rc = subprocess.run(
        ["fly", "apps", "destroy", target, "--yes"],
        check=False,
    ).returncode
    if rc != 0:
        typer.echo("✗ fly apps destroy failed — see above for fly's output.", err=True)
        raise typer.Exit(rc)

    # Clear the wizard's onboarding cache so the next `parbaked deploy`
    # re-runs the wizard (otherwise it'd point at the now-gone app).
    state_path = Path(".parbaked/deploy.json")
    if state_path.exists():
        state_path.unlink()
    typer.echo(f"✓ destroyed fly app `{target}`")
