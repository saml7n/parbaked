"""Tests for #752: ``parbaked completions <invalid-shell>`` exits 2.

Pre-fix, ``parbaked completions notashell`` exited with code 1. The
rest of the parbaked CLI uses exit 2 for argv-rejection cases (port
range #391, host shape #735, path arg #736) — the completions
subcommand was the odd one out. #752 aligns it.

Tests cover:

- the rejection case (invalid shell name → exit 2)
- a sanity check that valid shells still exit 0 (so the validator
  doesn't accidentally over-reject)

The full grid of valid shells is already covered in
``test_cli.py::test_completions_*_prints_*_script`` — we only need
one sanity test here to guard against the exit-code change
accidentally breaking the happy path.
"""

from __future__ import annotations

from typer.testing import CliRunner

from parbaked.cli.main import app as cli_app

runner = CliRunner()


def test_completions_invalid_shell_exits_2() -> None:
    """``parbaked completions tcsh`` (or any non-supported shell)
    must exit 2, not 1 (#752).

    Exit 2 is Typer / Click's convention for argv-error: the value
    handed on the command line wasn't accepted. ``typer.BadParameter``
    raises exit 2 natively; the completions subcommand validates the
    shell name itself (so it can list the valid choices) and now
    matches that convention via ``typer.Exit(2)``."""
    result = runner.invoke(cli_app, ["completions", "tcsh"])
    assert result.exit_code == 2, result.output
    # The friendly-error envelope ("Unsupported shell: ..." + the
    # list of valid choices) is still emitted — the exit code change
    # is the only behavioural change.
    combined = result.output + (result.stderr if result.stderr_bytes else "")
    assert "tcsh" in combined
    for valid in ("bash", "zsh", "fish", "powershell"):
        assert valid in combined, f"missing valid shell {valid!r} in error: {combined!r}"


def test_completions_valid_shell_exits_0() -> None:
    """Sanity: a valid shell name still exits 0 (#752).

    Guards against the exit-code refactor accidentally swallowing
    the happy-path return. We don't re-test the script-content
    grid here (``test_cli.py`` covers that for all four supported
    shells); just confirm the validator lets a real value through."""
    result = runner.invoke(cli_app, ["completions", "bash"])
    assert result.exit_code == 0, result.output
    # The script body lands on stdout — pick a load-bearing token
    # from typer's bash template that would be the first thing to
    # disappear if the wrapper regressed.
    assert "_PARBAKED_COMPLETE" in result.output
