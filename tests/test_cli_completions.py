"""Tests for #933: ``parbaked completions <invalid-shell>`` exits 1.

Pre-#933 the completions subcommand exited 2 on an unsupported shell
(#752 deliberately aligned it with typer's ``BadParameter`` convention
on the theory that the shell name was just another argv value). #933
reverses that read: the argument PARSES fine as a string — the
rejection happens AFTER parse, on a semantic allow-list check, which
puts it in the same RC=1 class as #380 "no such user" / #604 invalid
identifier shape / every other post-parse domain rejection across the
parbaked CLI. RC=2 is reserved for argv-shape failures
(``typer.BadParameter`` / argparse-level errors).

Tests cover:

- the rejection case (invalid shell name → exit 1)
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


def test_completions_invalid_shell_exits_1() -> None:
    """``parbaked completions tcsh`` (or any non-supported shell)
    must exit 1, not 2 (#933 — reverses #752).

    Exit 1 is parbaked's convention for post-parse domain rejections
    (#380 "no such user", #604 / #716 identifier shape) — the shell
    name parses cleanly as a string; the rejection is on the explicit
    allow-list check, semantically equivalent to "no such user". Exit
    2 stays reserved for argv-shape failures (``typer.BadParameter`` /
    argparse-level errors)."""
    result = runner.invoke(cli_app, ["completions", "tcsh"])
    assert result.exit_code == 1, result.output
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
