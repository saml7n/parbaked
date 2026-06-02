"""``parbaked version`` + root ``--version`` callback (#426 split).

Pre-#426 lived inline in ``cli/main.py``. ``main.py`` re-exports
:func:`version` + :func:`_version_callback` so legacy import paths
continue to resolve.

``_version_callback`` is the eager option callback wired into the root
``--version`` / ``-V`` flag — it fires before any subcommand parsing
(``parbaked --version`` works without a project on disk, a DB, or any
other subcommand context).
"""

from __future__ import annotations

import typer

from parbaked import __version__
from parbaked.cli._console import console


def _version_callback(value: bool) -> None:
    """Print the parbaked version and exit when ``--version`` / ``-V`` is passed.

    Wired as an eager typer ``Option`` callback so it fires before any
    subcommand parsing — ``parbaked --version`` shouldn't require a
    project on disk, a DB, or any other context the subcommands assume.

    The existing ``parbaked version`` subcommand stays (it's free to grow
    extra context like python version / install path later); this flag
    just prints the bare version string for parity with ``git``,
    ``python``, ``uv``, ``ruff``, etc. (#317).
    """
    if value:
        typer.echo(f"parbaked {__version__}")
        raise typer.Exit()


def version(
    as_json: bool = typer.Option(
        False,
        "--json",
        help=(
            "Emit a structured JSON envelope with parbaked version, "
            "python version, and install path — useful for CI / agents "
            "that want to verify the install without parsing the "
            "human-readable string."
        ),
    ),
) -> None:
    """Print the installed parbaked version.

    Default output is ``parbaked <v>`` — byte-identical to
    ``parbaked --version`` / ``parbaked -V`` so an agent that parses
    one and an agent that parses the other get the same string.
    Pre-parity the subcommand emitted the bare version with no prefix,
    which broke prefix-stripping parsers that exercised both surfaces.
    ``--json`` emits a structured envelope (``{"ok": true,
    "parbaked_version": "...", "python_version": "...", "install_path":
    "..."}``) for symmetry with ``parbaked status --json`` /
    ``email setup status --json`` / ``deploy status --json`` so shell
    pipelines and agents that don't speak MCP can verify the install
    structurally rather than parsing the unstructured text.
    """
    if as_json:
        import json as _json
        import platform as _platform
        from pathlib import Path as _Path

        # ``install_path`` is the parbaked package directory on disk —
        # the natural answer to "where did this CLI come from?" that
        # ``uv tool install`` users and CI scripts ask. Resolved via
        # the loaded module's ``__file__`` so it tracks editable
        # installs / tool-installs / system installs equally.
        import parbaked as _parbaked

        install_path = (
            str(_Path(_parbaked.__file__).resolve().parent)
            if getattr(_parbaked, "__file__", None)
            else None
        )
        payload = {
            "ok": True,
            "parbaked_version": __version__,
            "python_version": _platform.python_version(),
            "install_path": install_path,
        }
        # Plain ``print`` rather than ``console.print`` so rich's
        # terminal-width line-wrapping doesn't break
        # ``parbaked version --json | jq`` on narrow terminals / CI.
        print(_json.dumps(payload, indent=2))
        return

    # ``markup=False`` so any future version string containing brackets
    # round-trips verbatim. Output is ``parbaked <v>`` (with prefix) to
    # match ``--version`` / ``-V`` — agents parsing both surfaces get
    # the same string (#967).
    console.print(f"parbaked {__version__}", markup=False, highlight=False)
