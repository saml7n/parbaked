"""Shell-completion eager option callbacks (#426 split).

Pre-#426 these lived inline in ``cli/main.py``: the root callback wires
``--install-completion`` and ``--show-completion`` as eager option
callbacks that have to fire BEFORE any subcommand parsing. The named
``parbaked completions <shell>`` subcommand still lives in
``cli/completions.py`` (#318 partial) — this module exists for the
*eager-callback* halves of the same #392 detection logic.

Why we replace typer's built-in callbacks (#392): typer's detection
relies on ``shellingham``, which on many setups can't see the parent
shell (``$SHELL=/bin/zsh`` is set but the process tree doesn't reveal
it) and falls back to ``None`` — so the flags print the infamous
``Shell None is not supported.`` error from #392. Our callbacks read
``$SHELL`` directly, basename it (``/bin/zsh`` → ``zsh``), and map to
the canonical ``bash`` / ``zsh`` / ``fish`` / ``powershell`` keys that
typer's script generator accepts. On unrecognised / missing ``$SHELL``
we print a friendly error pointing at ``parbaked completions <shell>``
(the dedicated subcommand added in #381) rather than leaking typer's
internal ``None``.
"""

from __future__ import annotations

import os

import typer

from parbaked.cli._console import error
from parbaked.cli.completions import _VALID_SHELLS

# Shell-basename mapping (#392). ``$SHELL`` on macOS / Linux is a full
# path like ``/bin/zsh`` or ``/usr/local/bin/fish``; typer's script
# generator only accepts the bare names. ``pwsh`` (PowerShell Core's
# Linux/macOS binary) is deliberately omitted: typer's
# ``install_powershell`` shells out to a literal ``[shell, ...]``
# subprocess, so mapping ``pwsh`` → ``"powershell"`` would crash with
# ``FileNotFoundError`` on boxes where the binary is named ``pwsh``
# (Devin caught the regression — #392, PR #399). Users running
# PowerShell Core can still invoke
# ``parbaked completions powershell > $PROFILE`` explicitly.
_SHELL_BASENAME_TO_CANONICAL: dict[str, str] = {
    "bash": "bash",
    "zsh": "zsh",
    "fish": "fish",
    "powershell": "powershell",
}


def _detect_shell_from_env() -> str | None:
    """Return the canonical shell name parsed from ``$SHELL``, or ``None``.

    ``$SHELL`` on macOS / Linux is the user's login shell as a full
    path (e.g. ``/bin/zsh``, ``/usr/local/bin/fish``). We take the
    basename and map it through ``_SHELL_BASENAME_TO_CANONICAL`` — so
    ``/bin/zsh`` becomes ``zsh`` (the key typer's script generator
    accepts). Returns ``None`` when ``$SHELL`` is unset, empty, or
    points at a shell we don't generate scripts for (e.g. ``csh``,
    ``tcsh``, ``ksh``) so the caller can print a friendly error
    instead of leaking ``None`` into the output the way typer's
    built-in detection did in #392.
    """
    raw = os.environ.get("SHELL", "").strip()
    if not raw:
        return None
    basename = os.path.basename(raw).lower()
    return _SHELL_BASENAME_TO_CANONICAL.get(basename)


def _shell_detection_error() -> str:
    """Friendly error for ``--install-completion`` / ``--show-completion``
    when we can't auto-detect the user's shell from ``$SHELL`` (#392).

    Points the user at the dedicated ``parbaked completions <shell>``
    subcommand added in #381 — which takes the shell name explicitly
    and so works regardless of environment.
    """
    return (
        "Cannot auto-detect your shell from $SHELL. "
        "Run `parbaked completions <shell>` with your shell name "
        f"({', '.join(_VALID_SHELLS)}) — see `parbaked completions --help`."
    )


def _show_completion_callback(value: bool) -> None:
    """Print the shell completion script for the user's current shell.

    Replaces typer's built-in ``show_callback`` (#392). Reads
    ``$SHELL`` via :func:`_detect_shell_from_env` instead of relying
    on ``shellingham`` (which silently returns ``None`` in many
    sandboxed / nested-shell environments and produces the
    ``Shell  not supported`` error from the bug report).

    Delegates the actual script generation to typer's
    ``get_completion_script`` so the output is byte-for-byte
    identical to ``parbaked completions <shell>``.
    """
    if not value:
        return
    shell = _detect_shell_from_env()
    if shell is None:
        error(_shell_detection_error())
        raise typer.Exit(1)
    from typer.completion import get_completion_script

    script = get_completion_script(
        prog_name="parbaked",
        complete_var="_PARBAKED_COMPLETE",
        shell=shell,
    )
    typer.echo(script)
    raise typer.Exit(0)


def _install_completion_callback(value: bool) -> None:
    """Install the shell completion script for the user's current shell.

    Replaces typer's built-in ``install_callback`` (#392). Same
    detection path as :func:`_show_completion_callback`: read
    ``$SHELL``, basename, canonicalise. On unrecognised shell we
    print a friendly error pointing at
    ``parbaked completions <shell>`` rather than leaking typer's
    ``Shell None is not supported`` error.

    The actual install (write completion script + append source line
    to the user's rc-file) is delegated to typer's
    ``_completion_shared.install`` so we share install logic with the
    upstream — only the shell-detection layer differs.
    """
    if not value:
        return
    shell = _detect_shell_from_env()
    if shell is None:
        error(_shell_detection_error())
        raise typer.Exit(1)
    # typer's ``install()`` knows where each shell's rc file lives and
    # how to source the completion script. We pass the canonicalised
    # shell name so its internal dispatch ("if shell == 'bash': …")
    # works.
    from typer._completion_shared import install

    installed_shell, installed_path = install(
        shell=shell,
        prog_name="parbaked",
        complete_var="_PARBAKED_COMPLETE",
    )
    typer.secho(
        f"{installed_shell} completion installed in {installed_path}",
        fg=typer.colors.GREEN,
    )
    typer.echo("Completion will take effect once you restart the terminal")
    raise typer.Exit(0)
