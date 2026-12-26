"""parbaked CLI.

Commands:

- ``parbaked new <name>`` — scaffold a kernel-runtime PoC (parbaked.toml +
  routes/ + models.py + vanilla-JS web/index.html, ready for ``parbaked dev``).
- ``parbaked dev`` / ``tunnel`` / ``deploy`` / ``logs`` /
  ``push-secrets`` — dev and deploy entry points.
- ``parbaked status`` — print a one-screen summary of the current project.
- ``parbaked version`` — print the installed version.

#426 layout note — what used to be one 1322-LOC ``main.py`` is now this
thin registration shell. Each command lives in its own ``cmd_*.py``
under :mod:`parbaked.cli`; the 3 argv-level pre-typer guards live in
``_argv_guards.py``; the shell-completion eager-option callbacks live
in ``_shell_completion.py``. This file re-exports every previously
top-level name (``_validate_app_name``, ``_argv_check_verbosity_mutex``,
``_ensure_utf8_stdout``, the command functions themselves, …) so
existing import paths — ``from parbaked.cli.main import X`` and
``cli_main.X`` monkeypatches in the test suite — keep resolving
byte-identically.

``shutil`` is imported at module scope (not just inside helpers)
because the test suite patches ``cli_main.shutil.rmtree`` /
``cli_main.shutil.which`` directly; the underlying ``shutil`` module
is the same object both here and inside ``cli.cmd_new``, so the patch
lands where ``_bootstrap_project_venv`` reads it. Mirrors #760's mcp/
server.py split.
"""

from __future__ import annotations

import contextlib
import shutil  # noqa: F401 — test monkeypatch surface (cli_main.shutil.rmtree/which)
import sys

import typer
from pydantic import ValidationError
from sqlalchemy.exc import NoSuchModuleError

from parbaked.cli import ops
from parbaked.cli._console import set_verbosity
from parbaked.cli._project import NoDoubleSuggestionGroup
from parbaked.cli.admin import admin_app
from parbaked.cli.completions import completions as _completions
from parbaked.cli.email import email_app
from parbaked.cli.jobs import jobs_app
from parbaked.cli.maintenance import maintenance_app
from parbaked.cli.users import users_app
from parbaked.exceptions import ParbakedConfigError


def _ensure_utf8_stdout() -> None:
    """Reconfigure stdout/stderr to UTF-8 on legacy Windows consoles.

    The parbaked CLI prints Unicode glyphs (``✓``, ``✗``, ``⚠``, ``→``)
    throughout its output. On Windows consoles that default to
    ``cp1252`` these characters cause ``UnicodeEncodeError`` at write
    time. Calling ``reconfigure(encoding="utf-8", errors="replace")``
    on Python 3.7+ flips the stream to UTF-8 in place, fixes the crash,
    and is a no-op on macOS/Linux where stdout is already UTF-8.

    Wrapped in a defensive try/except because ``reconfigure`` is only
    available on real ``TextIOWrapper`` streams — if stdout has been
    redirected to e.g. a ``StringIO`` (in tests) the attribute is
    missing, and we simply leave the stream as-is.

    See issue #192.
    """
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower()
        if encoding.replace("-", "") in {"utf8", ""}:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        # If reconfigure raises (rare — e.g. a detached console), give up
        # silently rather than crash the CLI before it has even started.
        with contextlib.suppress(OSError, ValueError):
            reconfigure(encoding="utf-8", errors="replace")


_ensure_utf8_stdout()


# ``context_settings={"help_option_names": [...]}`` makes ``-h`` an alias
# for ``--help`` at every level — the de-facto Unix convention every dev
# tool a vibe-coder reaches for already honours (git, docker, fly, uv,
# gh, ruff). Typer/click ships this for free; we just had to enable it
# (#318 partial).
#
# ``add_completion=False`` because we replace typer's built-in
# ``--install-completion`` / ``--show-completion`` callbacks with our
# own (#392 — see :mod:`parbaked.cli._shell_completion`).
_HELP_OPTION_NAMES = ["-h", "--help"]


app = typer.Typer(
    name="parbaked",
    help="Signup + admin approval + fly.io deploy for indie FastAPI PoCs. Agent-friendly.",
    add_completion=False,
    no_args_is_help=True,
    context_settings={"help_option_names": _HELP_OPTION_NAMES},
    cls=NoDoubleSuggestionGroup,
)


# --------------------------------------------------------------------- imports
# Per-command modules — each ``cmd_*.py`` owns one verb's function body
# + its private helpers. They're re-exported here so the legacy
# ``from parbaked.cli.main import X`` import path keeps working
# byte-identically for tests and external callers (#426).
from parbaked.cli._argv_guards import (  # noqa: E402
    _argv_check_new_path_args,
    _argv_check_verbosity_mutex,
    _argv_has_json_flag,
    _argv_hint_leading_hyphen_name,
)
from parbaked.cli._shell_completion import (  # noqa: E402
    _SHELL_BASENAME_TO_CANONICAL,  # noqa: F401 — back-compat re-export
    _detect_shell_from_env,  # noqa: F401 — back-compat re-export
    _install_completion_callback,
    _shell_detection_error,  # noqa: F401 — back-compat re-export
    _show_completion_callback,
)
from parbaked.cli.cmd_backup import backup, restore  # noqa: E402
from parbaked.cli.cmd_deploy_status import (  # noqa: E402
    _deploy_callback,  # noqa: F401 — back-compat re-export
    deploy_app,
    deploy_status,  # noqa: F401 — back-compat re-export
)
from parbaked.cli.cmd_doctor import doctor  # noqa: E402
from parbaked.cli.cmd_eject import eject_cmd  # noqa: E402
from parbaked.cli.cmd_init import init  # noqa: E402
from parbaked.cli.cmd_mcp import mcp  # noqa: E402
from parbaked.cli.cmd_new import (  # noqa: E402
    _APP_NAME_RE,  # noqa: F401 — back-compat re-export
    _bootstrap_project_venv,  # noqa: F401 — back-compat re-export
    _validate_app_name,  # noqa: F401 — back-compat re-export
    _validate_path_arg,  # noqa: F401 — back-compat re-export
    new,
)
from parbaked.cli.cmd_secrets_alias import secrets_alias  # noqa: E402
from parbaked.cli.cmd_seed import seed  # noqa: E402
from parbaked.cli.cmd_status import status  # noqa: E402
from parbaked.cli.cmd_version import _version_callback, version  # noqa: E402


@app.callback()
def _root_callback(
    version: bool = typer.Option(  # noqa: ARG001 — consumed by the callback
        None,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show the parbaked version and exit.",
    ),
    install_completion: bool = typer.Option(  # noqa: ARG001 — eager callback
        False,
        "--install-completion",
        callback=_install_completion_callback,
        is_eager=True,
        help=(
            "Install shell tab-completion for parbaked. Auto-detects the "
            "shell from $SHELL (bash, zsh, fish, powershell). If "
            "detection fails, use `parbaked completions <shell>` instead."
        ),
    ),
    show_completion: bool = typer.Option(  # noqa: ARG001 — eager callback
        False,
        "--show-completion",
        callback=_show_completion_callback,
        is_eager=True,
        help=(
            "Print the shell completion script to stdout. Auto-detects "
            "the shell from $SHELL (bash, zsh, fish, powershell). If "
            "detection fails, use `parbaked completions <shell>` instead."
        ),
    ),
    quiet: bool = typer.Option(
        False,
        "--quiet",
        "-q",
        help=(
            "Suppress INFO-level CLI output; only WARN/ERROR survive. "
            "On long-running commands (`dev`, `tunnel`, `logs`) also "
            "skips the boot banner and passes `--log-level=warning` to "
            "the uvicorn child. Mutually exclusive with --verbose."
        ),
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help=(
            "Emit DEBUG-level CLI output for diagnosing obscure issues. "
            "On `dev` also passes `--log-level=debug` to uvicorn and "
            "bumps the `parbaked.runtime` logger to DEBUG. Mutually "
            "exclusive with --quiet."
        ),
    ),
) -> None:
    """Top-level options for ``parbaked``.

    Registers ``--version`` / ``-V`` (#317) and the
    ``--quiet`` / ``-q`` / ``--verbose`` / ``-v`` verbosity pair
    (#318 partial) as root-level flags. Subcommands are dispatched
    as before — the verbosity sentinel lives on a module-level
    singleton in ``parbaked.cli._console`` so individual subcommand
    signatures don't need to grow a parameter.
    """
    # Mutually exclusive — ``parbaked -q -v anything`` is a usage error.
    # Note (#942): the argv-level guard ``_argv_check_verbosity_mutex``
    # in :mod:`parbaked.cli._argv_guards` runs first inside
    # :func:`cli_entry` and emits the canonical ``✗ ...`` (or JSON
    # envelope under ``--json``) before typer ever dispatches, so this
    # branch is unreachable for the normal console-script path. It
    # stays defensively here for embedded callers that invoke ``app()``
    # directly (skipping ``cli_entry``); the ``typer.BadParameter``
    # rendering is acceptable on that diagnostic-only fallback.
    if quiet and verbose:
        raise typer.BadParameter("--quiet/-q and --verbose/-v are mutually exclusive.")
    if quiet:
        set_verbosity("quiet")
    elif verbose:
        set_verbosity("verbose")
    else:
        # Explicit reset to ``"normal"`` rather than "leave whatever the
        # last call set". The verbosity sentinel lives at module scope
        # so a long-running Python process (tests, REPL, embedded
        # ``app()`` invocations) that ran ``parbaked -q ...`` first and
        # ``parbaked ...`` second would otherwise carry the quiet state
        # forward into the second call. Pre-#318 behaviour was "every
        # invocation prints normally" — preserve that exactly.
        set_verbosity("normal")


# --------------------------------------------------------------------- registration
# Top-level commands are registered in user-journey order:
# scaffold → run → onboard → ship → operate → wind down. Typer renders
# `--help` in definition order, so this order is what users see.
app.command()(new)
# `dev` runs the kernel runtime via uvicorn. Defined in ops.py so it can
# share helpers with the other ops commands.
app.command(name="dev", help="Run the app locally with uvicorn auto-reload.")(ops.dev)
app.command()(init)
app.add_typer(deploy_app, name="deploy")
app.command(name="logs", help="Tail `fly logs`.")(ops.logs)
app.command(
    name="push-secrets",
    help="Push .env entries to fly secrets (one-way local → fly).",
)(ops.secrets)
# Deprecation alias for the old `parbaked secrets` name — kept hidden
# from --help so tutorials migrate, but still functional for one
# release so any existing scripts / docs that call ``parbaked secrets``
# keep working. Emits a deprecation notice on stderr so the user
# notices the rename.
app.command(
    name="secrets",
    hidden=True,
    help="Deprecated alias for `parbaked push-secrets`.",
)(secrets_alias)
app.command(name="tunnel", help="Expose localhost via a cloudflared quick tunnel.")(ops.tunnel)
app.command(name="destroy", help="Permanently destroy this project's fly.io app.")(ops.destroy)
app.command(name="eject", help="Export parbaked data + deploy files (off-board).")(eject_cmd)
app.command()(status)
app.command()(doctor)
app.command()(backup)
app.command()(restore)
app.command()(seed)

# Subcommand groups: scoped by domain, ordered after the top-level
# verbs so users see the journey commands first.
app.add_typer(users_app, name="users", help="Inspect and manage users.")
app.add_typer(
    admin_app,
    name="admin",
    help="Manage the admin password and run pending DB migrations.",
)
app.add_typer(email_app, name="email", help="Set up real email delivery.")
app.add_typer(
    jobs_app,
    name="jobs",
    help="Inspect the durable job queue.",
)
app.add_typer(maintenance_app, name="maintenance", help="Control maintenance mode.")

app.command()(mcp)
app.command()(version)

# ``parbaked completions <shell>`` — named verb mirroring the
# ``docker completion`` / ``gh completion`` / ``fly completion``
# convention every Unix CLI ships (#318 partial). Wraps the same typer
# engine as the ``--show-completion`` flag from #376, just under a
# discoverable subcommand name. Defined in cli/completions.py so the
# main module stays under the implicit budget.
app.command(name="completions")(_completions)


def cli_entry() -> None:
    """Console-script entry point — wraps ``app()`` with pre-flight guards.

    The ``parbaked`` console script (see ``pyproject.toml``) points
    here rather than at ``app`` directly, so we can run argv-level
    guards before typer/click starts dispatching:

    - :func:`_argv_check_verbosity_mutex` (#401) — enforce
      ``--quiet`` / ``--verbose`` mutex before any eager option
      callback (``--version`` / ``--install-completion`` /
      ``--show-completion``) gets a chance to short-circuit
      ``raise typer.Exit(...)`` past the root callback's mutex check.
    - :func:`_argv_hint_leading_hyphen_name` (#393 part 3) — emit
      the project-name rules error for ``parbaked new -<bareword>``
      before typer's parser misreads the leading-hyphen token as a
      short flag and crashes with ``No such option '-l'``.
    - :func:`_argv_check_new_path_args` (#736) — reject NUL bytes
      / ASCII control chars / surrogate codepoints / Cf|Cc category
      chars in ``name`` / ``--parent`` BEFORE typer's argv-handling
      strips at the NUL (which would silently truncate the project
      name and scaffold a malformed directory).

    Also wraps ``app()`` in a top-level ``ParbakedConfigError`` catch
    (#678) so a malformed ``parbaked.toml`` (e.g. empty ``jwt_secret``
    in production) surfaces as a clean error line + exit 1 — or the
    ``{"ok": false, "error": "..."}`` envelope on stderr when
    ``--json`` is present — instead of a Rich-formatted traceback.
    Same envelope-discipline family as #538 / #662. Most CLI verbs
    construct ``ParbakedConfig()`` lazily (``parbaked status``,
    ``parbaked users list``, etc.), so without the catch every verb
    that touches config would need its own try/except — the dispatch-
    level wrap covers them uniformly.
    """
    _argv_check_verbosity_mutex()
    _argv_hint_leading_hyphen_name()
    _argv_check_new_path_args()
    try:
        app()
    except ParbakedConfigError as exc:
        msg = str(exc)
        if _argv_has_json_flag():
            import json as _json

            print(_json.dumps({"ok": False, "error": msg}), file=sys.stderr)
        else:
            from parbaked.cli._console import error

            error(msg)
        sys.exit(1)
    except (ValidationError, NoSuchModuleError) as exc:
        # #755 Lift 2 / #767 belt-and-braces: every CLI verb that touches
        # ``ParbakedConfig`` now goes through ``_load_config_or_envelope``
        # which translates ``ValidationError`` /
        # ``NoSuchModuleError`` into the friendly envelope at the
        # construction site — but a future verb that constructs the
        # config directly (or an MCP-imported codepath we missed during
        # the audit) would still leak a raw 50-line pydantic /
        # sqlalchemy traceback past the envelope contract. Run the same
        # translator one more time at the top-level catch so the surface
        # stays envelope-shaped end-to-end.
        from parbaked.cli._db import (
            _format_no_such_module,
            _format_validation_error,
        )

        if isinstance(exc, ValidationError):
            msg = _format_validation_error(exc)
        else:
            msg = _format_no_such_module(exc)
        if _argv_has_json_flag():
            import json as _json

            print(_json.dumps({"ok": False, "error": msg}), file=sys.stderr)
        else:
            from parbaked.cli._console import error

            error(msg)
        sys.exit(1)


if __name__ == "__main__":
    cli_entry()
