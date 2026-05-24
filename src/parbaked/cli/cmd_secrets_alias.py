"""Deprecated ``parbaked secrets`` alias (#426 split).

Pre-#426 lived inline in ``cli/main.py``. The rename is verb-first:
``push-secrets`` is honest about being one-way local → fly, ``secrets``
reads like a subcommand group (compare ``parbaked users``) that doesn't
exist. Kept hidden so the rename actually lands in tab-completion +
``--help``.
"""

from __future__ import annotations

from pathlib import Path

import typer

from parbaked.cli import ops
from parbaked.cli._console import warn


def secrets_alias(
    env_file: Path = typer.Option(
        Path(".env"), "--env-file", "-e", help="Path to env file (default ./.env)"
    ),
) -> None:
    """Forward to ``parbaked push-secrets`` after printing a deprecation
    notice on stderr.

    The rename is verb-first : ``push-secrets`` is honest about
    being one-way local → fly, ``secrets`` reads like a subcommand
    group (compare ``parbaked users``) that doesn't exist. Kept hidden
    so the rename actually lands in tab-completion + ``--help``.
    """
    warn("`parbaked secrets` is deprecated — use `parbaked push-secrets` instead.")
    ops.secrets(env_file=env_file)
