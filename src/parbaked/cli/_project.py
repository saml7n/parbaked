r"""Shared "not in a parbaked project" guard for every project-scoped CLI command.

Pre-#499 the same guard was open-coded in five places — ``cli/jobs.py``,
``cli/users.py``, inline in ``cli/admin.py``, ``cli/email.py``,
``cli/ops.py``. Worse, the duplicates had drifted: some printed
``"Run \`parbaked status\`"`` regardless of which subcommand the user
actually typed, others self-referenced correctly, one
(``admin reset-password``) used a different phrasing entirely (``"in
this directory"`` instead of ``"found"``), and one (``admin signin``)
didn't have the guard at all and ran the JWT-secret check first.

Centralising the message lets every project-scoped command name the
action the user actually typed in the remediation hint — so an agent
reading the error knows ``parbaked jobs purge`` is the command to
re-run from the project root, not ``parbaked status``.

#550 extends the single-source-of-truth contract to the MCP envelope:
``outside_project_error`` is the single function that produces the
canonical "outside-project" string, used by both the CLI guard helper
:func:`require_in_project` and the MCP envelope helper
:func:`outside_project_envelope`. Pre-#550 the MCP envelope said
``"not in a parbaked project (no parbaked.toml)"`` while the CLI said
``"No parbaked.toml found. Run \`parbaked X\` at your project root."``
— same condition, two different strings, depending on which surface
the agent ran. Now both surfaces emit byte-identical text for the
same ``cmd_name``.
"""

from __future__ import annotations

import json as _json
import sys as _sys
from pathlib import Path

import typer
import typer.core

from parbaked.cli._console import error


# Custom Typer group class that strips click's redundant "Did you mean
# one of: ..." parenthetical from typo subcommand errors (#557).
#
# typer/click ship two complementary "Did you mean?" engines:
#
#   1. ``click.exceptions.NoSuchCommand.format_message`` appends
#      ``" (Did you mean one of: 'a', 'b'?)"`` based on the parent
#      ``UsageError.possibilities`` list.
#   2. ``typer.core.TyperGroup.resolve_command`` catches the same
#      ``NoSuchCommand`` and rewrites ``e.message`` to prepend
#      ``" Did you mean 'a', 'b'?"`` — same suggestion, slightly
#      friendlier wording, no parentheses.
#
# Because typer rewrites ``e.message`` BEFORE click's
# ``format_message`` reads ``self.possibilities``, both suggestions
# end up in the rendered error:
#
#   ``No such command 'usrers'. Did you mean 'users'? (Did you mean one of: 'users'?)``
#
# The doubling adds zero information and just makes the error wider
# than necessary. The fix is to clear ``e.possibilities`` after the
# parent ``resolve_command`` raises, so click's ``format_message`` has
# nothing to append — leaving only typer's already-rewritten message
# (which we prefer for the cleaner phrasing).
#
# Applied at the root ``app`` and every subcommand group
# (``users_app``, ``admin_app``, ``email_app``, ``jobs_app``,
# ``deploy_app``) so the suggestion-doubling is suppressed regardless
# of where in the command tree the typo lands. Lives in this module
# rather than ``cli.main`` because every sub-Typer module
# (``users.py``, ``admin.py``, ``email.py``, ``jobs.py``) already
# imports from ``cli._project`` for :func:`require_in_project`, so
# they can share the class without circular imports.
class NoDoubleSuggestionGroup(typer.core.TyperGroup):
    """``TyperGroup`` that suppresses click's redundant
    ``(Did you mean one of: ...)`` parenthetical (#557).

    See module-level comment above for the full rationale. The
    behavioural change is scoped to ``resolve_command`` — when the
    parent raises ``NoSuchCommand`` and typer adds its own ``Did you
    mean X?`` to ``e.message``, we clear ``e.possibilities`` so
    click's ``format_message`` doesn't tack on the same suggestion in
    parenthesised form. Subclassing rather than monkey-patching keeps
    the change scoped to parbaked's CLI — other typer apps in the
    same Python process (tests instantiating their own ``Typer()``)
    keep the stock behaviour.
    """

    def resolve_command(self, ctx, args):
        try:
            return super().resolve_command(ctx, args)
        except Exception as exc:
            # Typer's parent ``resolve_command`` already wove the
            # suggestion into ``exc.message``; clear the click-built
            # possibilities so ``format_message`` doesn't append the
            # parenthesised duplicate. ``getattr`` because non-
            # ``NoSuchCommand`` exceptions (BadParameter, etc.) lack
            # the attribute — we leave those untouched.
            if hasattr(exc, "possibilities"):
                exc.possibilities = None
            raise


def outside_project_error(cmd_name: str) -> str:
    """Return the canonical "no parbaked.toml in cwd" error string.

    Single source of truth for the "outside-project" wording used by
    every CLI subcommand and the matching MCP envelope (#550). The
    ``cmd_name`` is the bare command shape (e.g. ``"users list"``,
    ``"jobs purge"``, ``"admin signin"``, ``"eject"``) — the
    remediation hint then reads
    ``Run `parbaked <cmd_name>` at your project root``, so an agent
    reading the error knows the exact command to re-run.

    Returns the bare string; callers wrap it in the human or JSON
    envelope appropriate to their surface (CLI ``error()`` line,
    ``{"ok": false, "error": ...}`` dict for ``--json`` / MCP).
    """
    return f"No parbaked.toml found. Run `parbaked {cmd_name}` at your project root."


def outside_project_envelope(cmd_name: str) -> dict[str, object]:
    """Return the canonical ``{"ok": false, "error": "..."}`` envelope
    for the "outside-project" condition (#550).

    Used by MCP tool functions so the MCP envelope and the CLI
    ``--json`` envelope are byte-identical for the same ``cmd_name``.
    Pre-#550 MCP tools hard-coded
    ``"not in a parbaked project (no parbaked.toml)"`` inline while
    the CLI helper produced the more useful self-referencing form;
    centralising here makes the two surfaces drift-free by
    construction.
    """
    return {"ok": False, "error": outside_project_error(cmd_name)}


def require_in_project(cmd_name: str, *, as_json: bool = False) -> None:
    """Raise the standard "not in a parbaked project" error if cwd has
    no ``parbaked.toml``.

    ``cmd_name`` is the bare command shape (e.g. ``"users list"``,
    ``"jobs purge"``, ``"admin signin"``) — the remediation hint then
    reads ``Run `parbaked <cmd_name>` at your project root``. Without
    this, an agent following the hint would re-run ``parbaked status``
    regardless of which subcommand they actually typed (#499).

    ``as_json=True`` emits the same ``{"ok": false, "error": "..."}``
    envelope the MCP tool surface returns. **The envelope goes to
    STDERR, not stdout**, matching the documented
    ``parbaked users show --json`` / ``parbaked status --json``
    contract: stdout stays empty so a downstream ``| jq`` pipeline
    doesn't accidentally parse an error envelope as if it were the
    success envelope it was expecting. Pre-#510 review the helper
    wrote to stdout, silently regressing that contract; the tester
    caught it before merge. The dual-stream split is the same shape
    every error path of every project-scoped CLI command follows.

    The error string itself comes from :func:`outside_project_error`
    so the CLI and MCP surfaces stay byte-identical (#550).
    """
    if Path("parbaked.toml").exists():
        return
    msg = outside_project_error(cmd_name)
    if as_json:
        print(_json.dumps({"ok": False, "error": msg}), file=_sys.stderr)
        raise typer.Exit(1)
    error(msg)
    raise typer.Exit(1)
