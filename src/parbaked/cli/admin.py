"""parbaked admin <sub-command> — manage the admin password / dashboard."""

from __future__ import annotations

import contextlib
import json
import os
import secrets as _secrets
from pathlib import Path

import typer

from parbaked.cli._console import credential_console, error, info, success
from parbaked.cli._project import NoDoubleSuggestionGroup, require_in_project

# ``-h`` mirrors ``--help`` at every subcommand level (#318 partial) —
# Typer/click doesn't automatically propagate the root ``context_settings``
# to sub-Typer groups, so each group repeats the same opt-in.
admin_app = typer.Typer(
    help="Manage the admin password and run pending DB migrations.",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    # Suppress the doubled "Did you mean X?" on subgroup-level typos
    # (#557) — see :class:`parbaked.cli._project.NoDoubleSuggestionGroup`.
    cls=NoDoubleSuggestionGroup,
)


@admin_app.command("reset-password")
def reset_password(
    secrets_file: Path = typer.Option(
        Path(".parbaked.json"),
        "--secrets-file",
        help="Path to the secrets JSON file (default: ./.parbaked.json)",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help=(
            "Emit a structured JSON envelope on stdout instead of the "
            'human banner — ``{"ok": true, "secrets_file": "..."}`` '
            'on success, ``{"ok": false, "error": "..."}`` on '
            "failure. The new password is NEVER included in either "
            "surface."
        ),
    ),
) -> None:
    """Generate a new admin password and write it to .parbaked.json.

    The new password is NEVER printed to stdout — printing would leak
    it to terminal scrollback, tmux/screen capture buffers,
    asciinema/script recordings, and pair-programming screenshots.
    Read it back from the secrets file when you need it:

        jq -r .admin_password .parbaked.json

    This matches how ``parbaked init`` handles the auto-generated
    admin password: write to ``.parbaked.json`` (0600), print only
    the path. ``parbaked status`` lists secret *names* but never
    *values* for the same reason — admin tooling exists to prevent
    secrets-in-terminal-output, not to commit it.

    ``--json`` emits ``{"ok": true, "secrets_file": "<path>"}`` on
    stdout so scripts and agents can branch on the result without
    parsing the human banner — same envelope every other config-
    touching ``admin``/``users``/``jobs``/``email`` verb already
    honours. The password value is intentionally never included in
    either text or JSON output: agents read it back from the secrets
    file via ``jq -r .admin_password .parbaked.json`` when they need
    it, same as a human operator would.
    """
    # Project-context guard (#390, #501): without this, running the
    # command outside a parbaked project silently writes
    # ``.parbaked.json`` into the operator's cwd — leaking a fresh admin
    # password into whatever directory they happened to be in (e.g.
    # ``/tmp``) while the real project keeps the old password. Mirror
    # the same guard every other long-running command uses (``dev``,
    # ``init``, ``deploy``, ``status``, ``admin migrate``, …) with the
    # shared ``require_in_project`` helper so the remediation hint
    # self-references the command the user actually typed.
    #
    # In ``--json`` mode the guard's text-banner exit would still
    # surface a raw ``✗`` line — pass ``as_json=True`` so the shared
    # ``require_in_project`` helper emits the canonical
    # ``{"ok": false, "error": "..."}`` envelope to stderr instead
    # (same shape ``admin signin --json``, ``admin migrate --json``,
    # ``users show --json``, etc. already produce — #538 / #550).
    require_in_project("admin reset-password", as_json=as_json)

    # #767 SECURITY (a24 regression fix): pre-flight ``ParbakedConfig`` BEFORE
    # we read/write the secrets file. Pre-fix, ``reset_password`` never
    # validated config at all — a typo like ``PARBAKED_ENV=prod`` (only
    # ``"dev"`` / ``"production"`` are valid) silently rotated the admin
    # password against the wrong env config and the operator never saw an
    # error. The argv-pre-typer mechanism added in PR #763 honoured ``--json``
    # early but bypassed ``load_config()`` entirely — so this verb shipped
    # without the standard envelope discipline every other config-touching
    # verb has. ``_load_config_or_envelope`` surfaces the friendly
    # ``PARBAKED_<UPPER>='val': reason`` envelope + ``typer.Exit(1)`` with
    # the secrets file untouched. Same #755 Lift 2 family — every CLI verb
    # that touches ``.parbaked.json`` / DB / config now goes through the
    # same helper. We don't actually USE the returned config — just take
    # the validation gate.
    from parbaked.cli._db import _load_config_or_envelope

    _load_config_or_envelope(as_json=as_json)

    data: dict = {}
    if secrets_file.exists():
        try:
            data = json.loads(secrets_file.read_text())
        except json.JSONDecodeError:
            msg = (
                f"{secrets_file} is corrupt — refusing to overwrite. "
                "Delete it manually or pass --secrets-file pointing elsewhere."
            )
            if as_json:
                import sys as _sys

                print(
                    json.dumps({"ok": False, "error": msg}),
                    file=_sys.stderr,
                )
                raise typer.Exit(1) from None
            error(msg)
            raise typer.Exit(1) from None

    new_password = _secrets.token_urlsafe(18)
    data["admin_password"] = new_password
    fd = os.open(secrets_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        with contextlib.suppress(OSError):
            os.chmod(secrets_file, 0o600)
        handle.write(json.dumps(data, indent=2) + "\n")

    # Do NOT print ``new_password`` here, ever — neither in the human
    # banner nor in the JSON envelope. The whole point of #337 was that
    # we used to. The user (and the agent) reads it back from the
    # secrets file. Mirror that contract in the ``--json`` surface
    # exactly — the envelope returns the *path*, never the value.
    if as_json:
        payload = {
            "ok": True,
            "secrets_file": str(secrets_file.resolve()),
        }
        print(json.dumps(payload, indent=2))
        return

    success(f"New admin password written to {secrets_file.resolve()}")
    info(f"Read it with:  jq -r .admin_password {secrets_file}")
    info("Restart your app (or set PARBAKED_ADMIN_PASSWORD) for the change to take effect.")


@admin_app.command("signin")
def signin(
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON envelope the MCP `tool_admin_signin` returns.",
    ),
) -> None:
    """Print a one-time admin sign-in URL — break-glass recovery.

    Mints a short-lived ``parbaked-admin-signin`` token using the
    project's local JWT secret and prints the URL. Visiting it sets
    the admin session cookie and lands on the dashboard.

    Two intended uses:

    - **Local dev** with a real ``admin_email`` set but no Resend
      transport — the magic link normally prints to stdout, but if
      you've lost the terminal you can re-mint one here.
    - **Production recovery** when the admin inbox is unreachable
      (DNS broke, Resend bouncing, you lost access). Shell into the
      machine — ``fly ssh console -C "parbaked admin signin"`` —
      print a URL, click it, you're in. Shell access IS the recovery
      path; there is no shadow password.

    The token uses the configured secret so it's verifiable by the
    running app without any additional state. It also embeds the
    current per-admin signin nonce from the project's DB (#205); the
    first verify of the printed URL rotates that nonce, invalidating
    the URL for any future replay. Re-running ``parbaked admin
    signin`` mints a fresh URL bound to the same nonce — outstanding
    URLs minted earlier this session still work UNTIL one of them is
    used, at which point all peers are invalidated together.

    ``--json`` emits the exact ``{"ok": true, "url": "...",
    "valid_minutes": 15}`` envelope ``tool_admin_signin`` returns —
    same keys, same value types — so the CLI and MCP surfaces are
    byte-for-byte interchangeable (#555). On outside-project / no-
    secret / never-booted-DB the envelope is the same
    ``{"ok": false, "error": "..."}`` shape ``tool_admin_signin``
    returns, mirrored to stderr with exit 1, stdout empty so
    ``parbaked admin signin --json | jq`` doesn't parse a human
    banner by accident. ANSI styling is suppressed in JSON mode.
    """
    if as_json:
        import json as _json
        import sys as _sys

        # Delegate to the canonical MCP tool implementation so the CLI
        # JSON surface and the MCP tool surface stay lockstep — same
        # keys, same value types, byte-for-byte interchangeable. Same
        # delegation pattern ``status --json`` / ``deploy status
        # --json`` / ``email status --json`` already follow.
        #
        # Pre-validate via ``load_config(as_json=True)`` so an invalid
        # ``PARBAKED_*`` env var surfaces as the standard ``{"ok": false,
        # "error": "..."}`` envelope on stdout rather than a raw
        # pydantic / sqlalchemy traceback leaking through the MCP tool's
        # own ``load_config()`` call (#734).
        from parbaked.cli._db import load_config as _load_config_for_json

        _load_config_for_json(as_json=True)
        from parbaked.mcp.server import tool_admin_signin as _tool_admin_signin

        payload = _tool_admin_signin()
        if not payload.get("ok"):
            # Error envelope (``{"ok": false, "error": "..."}``) —
            # outside-project, missing secret, never-booted DB.
            # Mirrored to stderr per the precedent set by
            # ``users show --json`` (#380): error payload to stderr,
            # stdout empty, exit 1, so a consumer branching on
            # ``payload["ok"]`` against either surface works.
            print(_json.dumps(payload), file=_sys.stderr)
            raise typer.Exit(1)
        print(_json.dumps(payload, indent=2))
        return

    # Project-context guard (#501): without this, ``admin signin``
    # runs the JWT-secret check BEFORE confirming a parbaked project
    # exists in cwd — so an operator in the wrong directory sees a
    # misleading "set PARBAKED_JWT_SECRET" message instead of "you're
    # not in a parbaked project." Match the shape every other
    # project-scoped command uses via the shared
    # ``require_in_project`` helper.
    require_in_project("admin signin")
    from sqlmodel import Session

    from parbaked.auth.tokens import create_admin_signin_token
    from parbaked.cli._db import load_config, open_engine
    from parbaked.cli.ops import resolved_localhost_base_url

    config = load_config(as_json=False)
    if not config.effective_approval_secret():
        error(
            "No JWT / approval-token secret configured. Set "
            "PARBAKED_JWT_SECRET (or PARBAKED_APPROVAL_TOKEN_SECRET) "
            "and try again."
        )
        raise typer.Exit(1)

    engine = open_engine(as_json=False)
    with Session(engine) as session:
        token = create_admin_signin_token(config, session)
    # ``resolved_localhost_base_url`` honours an explicit user-set
    # ``app_url`` (env / .env / parbaked.toml), and otherwise falls back
    # to the port a sibling ``parbaked dev`` is bound to via
    # ``.parbaked/dev_port`` (#333) — fixes the regression where
    # ``parbaked dev --port 8765`` + ``parbaked admin signin`` produced
    # a link at ``localhost:8000`` that 404'd.
    base = resolved_localhost_base_url(config)
    url = f"{base}/auth/admin/signin/{token}"
    info("One-time admin sign-in URL (valid 15 minutes):")
    info("")
    # Use ``soft_wrap=True`` so the long URL prints on a single line even
    # if the captured stream pretends to be 80 columns wide — without it,
    # rich line-wraps the URL mid-token and consumers can't copy/paste
    # the link in one go (and regex-extracting it from the captured
    # output breaks). #221 CI gotcha.
    credential_console.print(f"    [cyan]{url}[/cyan]", soft_wrap=True)
    info("")
    info("Open it in your browser to land directly in the dashboard.")


@admin_app.command("migrate")
def migrate(
    as_json: bool = typer.Option(
        False,
        "--json",
        help=(
            "Emit a structured JSON envelope on stdout instead of the "
            'human banner — same ``{"ok": true, ...}`` / ``{"ok": '
            'false, "error": "..."}`` shape the other ``--json`` '
            "commands use."
        ),
    ),
) -> None:
    """Run pending schema migrations against parbaked's DB.

    Normally migrations run automatically on boot — this command is the
    explicit-step escape hatch for operators who set
    ``auto_migrate = false`` in parbaked.toml.

    Refuses to run outside a parbaked project — without this check,
    ``load_config()``'s defaults silently created
    ``sqlite:///./parbaked.db`` in cwd and reported "schema is up to
    date" against an empty new DB. Tester caught the gap.

    ``--json`` emits ``{"ok": true, "status": <str>, "from_version":
    <int>, "to_version": <int>, "applied": <int>, "schema_version":
    <int>, "database_url": "<...>"}`` on stdout so scripts and agents can
    branch on the result without parsing the human banner. ``status`` is
    ``"migrated"`` when forward steps actually ran (with ``applied`` > 0
    and ``from_version`` < ``to_version``) and ``"up_to_date"`` when the
    DB was already current (``applied`` == 0) — so a deploy script can
    tell "the schema changed" from "nothing to do". ``schema_version``
    is retained (== ``to_version``) for back-compat. Outside-project /
    load errors emit the standard ``{"ok": false, "error": "..."}``
    envelope to stderr with exit 1 — same shape every other ``--json``
    command on this CLI uses (``status --json``, ``admin signin --json``,
    …). ANSI styling is suppressed in JSON mode.
    """
    if as_json:
        import json as _json
        import sys as _sys

        from parbaked.cli._project import outside_project_envelope

        if not Path("parbaked.toml").exists():
            print(
                _json.dumps(outside_project_envelope("admin migrate")),
                file=_sys.stderr,
            )
            raise typer.Exit(1)

        from sqlalchemy.exc import IntegrityError, OperationalError

        from parbaked.cli._db import hold_restore_lock, load_config, open_engine
        from parbaked.migrations import (
            LATEST_VERSION,
            MigrationStateCorrupt,
            apply_migrations,
        )

        try:
            config = load_config(as_json=True)
            engine = open_engine(as_json=True)
            with hold_restore_lock(engine):
                result = apply_migrations(engine)
        except typer.Exit:
            # ``load_config``/``open_engine`` with ``as_json=True`` already
            # printed the standard ``{"ok": false, "error": "..."}``
            # envelope to stdout and is exiting non-zero — let it through
            # rather than double-printing a generic envelope (#734).
            raise
        except MigrationStateCorrupt as exc:
            # #807 STABLE-BLOCKER — ``_parbaked_schema_version`` corruption
            # (multi-row, future-version, unknown-version). The exception
            # message carries the recovery steps; surface it as the
            # standard ``--json`` envelope rather than a raw traceback so
            # agents and scripts can parse + act on the failure. Same
            # envelope shape every other ``--json`` verb produces; exit
            # 1 to match the contract.
            print(
                _json.dumps({"ok": False, "error": f"schema_version corruption: {exc}"}),
                file=_sys.stderr,
            )
            raise typer.Exit(1) from exc
        except (OperationalError, IntegrityError) as exc:
            # #808 MED — concurrent ``parbaked admin migrate --json``
            # races. The second invocation hits SQLite's writer lock
            # (``OperationalError: database is locked``) or, if the
            # first finished mid-stamp, an ``IntegrityError`` on the
            # schema-version UPSERT. Pre-fix, ``str(exc)`` leaked the
            # raw SQLAlchemy ``(sqlite3.OperationalError) ...
            # [SQL: ...]`` text past the ``--json`` contract — agents
            # parsing the envelope blew up on the embedded SQL fragment.
            # Translate to a friendly envelope: same ``{"ok": false,
            # "error": "..."}`` shape every other ``--json`` verb
            # produces, exit 1, stderr per the documented contract.
            friendly = (
                "another `parbaked admin migrate` appears to be running "
                "against the same database (lock contention). Wait for "
                "it to finish, then re-run."
            )
            print(
                _json.dumps({"ok": False, "error": friendly}),
                file=_sys.stderr,
            )
            raise typer.Exit(1) from exc
        except Exception as exc:  # noqa: BLE001 — surface anything as an envelope
            print(
                _json.dumps({"ok": False, "error": str(exc)}),
                file=_sys.stderr,
            )
            raise typer.Exit(1) from exc

        latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
        # #982 — derive the status string from the before/after delta the
        # runner reports rather than hardcoding ``up_to_date``. A genuine
        # forward migration (e.g. 6→11) now reports ``migrated`` with the
        # version delta + applied count; an already-current DB keeps
        # ``up_to_date`` with ``applied: 0``. ``schema_version`` (==
        # ``to_version``) is retained for back-compat.
        payload = {
            "ok": True,
            "status": "migrated" if result.migrated else "up_to_date",
            "from_version": int(result.from_version),
            "to_version": int(result.to_version),
            "applied": int(result.applied),
            "schema_version": int(latest),
            "database_url": config.database_url,
        }
        print(_json.dumps(payload, indent=2))
        return

    require_in_project("admin migrate")

    from parbaked.cli._db import hold_restore_lock, load_config, open_engine
    from parbaked.migrations import MigrationStateCorrupt, apply_migrations

    # ``load_config()`` so the log line shows the same URL ``open_engine`` is
    # about to use (the helper resolves identically — they both call
    # ``load_config().database_url`` under the hood). Going through
    # ``open_engine`` keeps the sqlite ``check_same_thread`` dance in one
    # place (#188 item 2).
    config = load_config(as_json=False)
    engine = open_engine(as_json=False)
    info(f"Running migrations against {config.database_url}…")
    try:
        with hold_restore_lock(engine):
            result = apply_migrations(engine)
    except MigrationStateCorrupt as exc:
        # #807 STABLE-BLOCKER — surface the friendly error + recovery
        # steps that the exception message already carries, NOT a raw
        # Python traceback. Mirrors the ``--json`` branch above.
        error(f"schema_version corruption: {exc}")
        raise typer.Exit(1) from exc
    # #982 — mirror the ``--json`` distinction in the human banner so the
    # operator can tell "applied N steps" from "already current" instead
    # of always seeing "schema is up to date".
    if result.migrated:
        steps = "step" if result.applied == 1 else "steps"
        success(
            f"applied {result.applied} migration {steps} "
            f"(schema {result.from_version} → {result.to_version})"
        )
    else:
        success("schema is up to date")
