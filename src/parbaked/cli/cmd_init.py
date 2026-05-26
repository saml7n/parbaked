"""``parbaked init`` — first-run fly.io onboarding wizard (#426 split).

Pre-#426 lived inline in ``cli/main.py``. Moved here as part of the
1322-LOC → 80-LOC ``main.py`` reshuffle; ``main.py`` re-exports
:func:`init` so existing test imports keep resolving.
"""

from __future__ import annotations

from pathlib import Path

import typer

from parbaked.cli._console import error


def init(
    open_browser: bool = typer.Option(
        False,
        "--open",
        help="Open the live URL in the browser once the deploy completes.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help=(
            "Skip the pre-create and pre-deploy confirmation prompts. "
            "Non-interactive callers (CI, agent automations) pass this "
            "when the user has already consented on a different surface. "
            "Default is to prompt y/N (default N) before claiming the "
            "fly app (#932) and again before the spend-money "
            "``fly deploy`` step (#490)."
        ),
    ),
) -> None:
    """Walk through the first-run fly.io onboarding wizard.

    Run this from inside an existing parbaked project that wasn't
    scaffolded with ``parbaked new --deploy``. The wizard detects
    flyctl, drives ``fly auth`` / ``fly launch``, pushes secrets, and
    deploys. After the first successful run, ``parbaked deploy`` is the
    one-shot redeploy command — no prompts.

    Two y/N confirmation prompts fire on a fresh project:

      * ``Create fly app '<name>'? [y/N]`` (#932) — before any
        flyctl side-effect. Decline exits cleanly with no fly app
        claimed and no secrets pushed.
      * ``Deploy to fly.io now? [y/N]`` (#490) — before
        ``fly deploy`` builds the docker image, creates the paid
        volume, and launches the machine. Decline exits cleanly;
        the already-claimed fly app and secrets stay in place so
        ``parbaked deploy`` can resume.

    Pass ``--yes`` to skip both prompts — that's the non-interactive
    escape hatch for CI and agent automations that have explicit
    consent elsewhere.
    """
    if not Path("parbaked.toml").exists():
        error("No parbaked.toml found. Run `parbaked init` at your project root.")
        raise typer.Exit(1)

    # #768 / #755 Lift 2: pre-flight config through the shared envelope
    # helper. Pre-fix, ``init`` constructed ``ParbakedConfig()`` directly —
    # a typo like ``PARBAKED_ENV=prod`` leaked a raw pydantic
    # ``ValidationError`` traceback (the ``cli_entry`` top-level catch
    # only handles ``ParbakedConfigError``, not ``ValidationError``).
    # Route through ``_load_config_or_envelope`` so the same friendly
    # ``PARBAKED_<UPPER>='val': reason`` envelope every other CLI verb
    # produces also covers ``init``. Same family as #734 / #745 / #746.
    from parbaked.cli._db import _load_config_or_envelope
    from parbaked.cli.deploy_wizard import pick_fly_app_name, run_wizard

    config = _load_config_or_envelope(as_json=False)
    # First init: build a globally-unique fly app name from app_name +
    # 5-char random suffix. Subsequent inits (state file present) re-use
    # the cached name so the redeploy targets the same app.
    candidate = pick_fly_app_name(config.app_name)
    run_wizard(candidate, open_browser=open_browser, yes=yes)
