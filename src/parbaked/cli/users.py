"""parbaked users <sub-command> — inspect and manage users from the shell.

Useful when:
- An agent is debugging "user X can't log in" — they `parbaked users show X` to
  inspect lifecycle state without needing the admin dashboard.
- You want to manually approve someone without clicking through the UI.
- You want to scan the user list (e.g. for a beta).
"""

from __future__ import annotations

import contextlib as _contextlib
import json as _json
import sys as _sys
from uuid import UUID as _UUID

import typer
from rich.markup import escape as _rich_escape
from rich.table import Table
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from parbaked.auth.models import User
from parbaked.auth.service import revoke_user_sessions
from parbaked.cli._console import (
    console,
    credential_console,
    error,
    get_verbosity,
    info,
    stderr_console,
)
from parbaked.cli._db import load_config, make_email_transport, open_session

# #998: the guard body moved to ``parbaked.cli._email_guard`` so the
# ``email test`` verb (the 5th email-arg CLI entrypoint, which #965
# missed) consumes the same normalize → validate → reject sequence
# instead of re-implementing it. Re-exported under the original name —
# the #965 parity test pins this symbol. #1001: the guard now RETURNS
# the whitespace-normalized email; call sites rebind so the validated
# value is the looked-up value.
from parbaked.cli._email_guard import (
    reject_invalid_email_shape as _reject_invalid_email_shape,
)
from parbaked.cli._project import NoDoubleSuggestionGroup, require_in_project
from parbaked.email.templates import Templates
from parbaked.hooks import load_consumer_hooks as _load_consumer_hooks
from parbaked.operations.api_keys import (
    ApiKeyLimitExceededError,
    ApiKeyNotFoundError,
    api_key_view_dict,
    create_api_key,
    list_api_keys,
    revoke_all_user_api_keys,
    revoke_api_key,
)
from parbaked.operations.users import (
    ApproveOutcome,
    InviteLinkNotFoundError,
    RejectOutcome,
    approve_user,
    create_invite_link,
    reject_user,
    revoke_invite_link,
)

# #1009: user projections are shared (one as_utc-coercing owner) —
# see ``parbaked.operations.users``; the admin API + MCP consume the
# same two functions.
from parbaked.operations.users import (
    user_list_item_dict as _user_list_item_dict,
)
from parbaked.operations.users import (
    user_view_dict as _user_view_dict,
)

users_app = typer.Typer(
    help="Inspect and manage users.",
    no_args_is_help=True,
    # ``-h`` mirrors ``--help`` on this group too (#318 partial).
    context_settings={"help_option_names": ["-h", "--help"]},
    # Suppress the doubled "Did you mean X?" on subgroup-level typos
    # (``parbaked users lst`` was printing the suggestion twice) —
    # see :class:`parbaked.cli._project.NoDoubleSuggestionGroup` for
    # the full root-cause analysis. #557.
    cls=NoDoubleSuggestionGroup,
)


def _translate_no_such_table(exc: OperationalError, *, as_json: bool) -> None:
    """Translate the "users table doesn't exist yet" SQLAlchemy error
    into the standard friendly hint — same shape ``parbaked jobs
    list`` uses for ``_parbaked_jobs``. Without this, an agent running
    any ``users`` subcommand against a freshly scaffolded but
    never-booted project would burn a context window on a 60-line
    SQLAlchemy traceback instead of the single-line "run `parbaked
    dev` once" hint.

    Originally added to ``users list`` only (#500); extended to
    ``show``, ``approve``, ``reject``, ``issue-reset`` after tester
    caught the gap on #514.

    Raises ``typer.Exit(1)`` on a "no such table" error. Re-raises
    other OperationalErrors as-is (those signal real DB problems the
    operator should see).
    """
    if "no such table" not in str(exc).lower():
        raise exc
    msg = "users table not initialized — run `parbaked dev` once to apply migrations."
    if as_json:
        print(_json.dumps({"ok": False, "error": msg}), file=_sys.stderr)
        raise typer.Exit(1) from exc
    error(msg)
    raise typer.Exit(1) from exc


def _find_user(session, email: str, *, as_json: bool = False) -> User:
    # Emails are stored lower-cased at signup (#164) — lower-case the
    # argument so `parbaked users show Foo@x.com` resolves the same row
    # the user would log in with.
    try:
        user = session.exec(select(User).where(User.email == email.lower())).first()
    except OperationalError as exc:
        # Translate the never-booted-DB error before we surface a
        # confusing "no user" message — pre-#514 a fresh project
        # leaked a raw traceback instead of the friendly hint.
        _translate_no_such_table(exc, as_json=as_json)
        # _translate_no_such_table raises on no-such-table; if we got
        # here the error is something else — re-raise via fallthrough
        # (mypy / ty sees the raise but Python's flow analysis doesn't,
        # hence the `raise exc` on the next line is dead-but-defensive).
        raise exc
    if user is None:
        if as_json:
            print(
                _json.dumps({"ok": False, "error": f"no user with email {email!r}"}),
                file=_sys.stderr,
            )
            raise typer.Exit(1)
        error(f"no user with email {email!r}")
        raise typer.Exit(1)
    return user


@users_app.command("list")
def list_users(
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON structure the MCP `users_list` tool returns.",
    ),
) -> None:
    """Print every user with status + verification + signup time.

    Default output is a rich table. ``--json`` emits the exact list of
    user dicts the MCP ``tool_users_list`` returns (id, email, name,
    status, email_verified, created_at) so shell pipelines and agents
    that don't speak MCP get the same structural data — pipe through
    ``jq``. ANSI styling is suppressed in JSON mode.

    Run outside a parbaked project (no ``parbaked.toml`` in cwd) →
    the standard "No parbaked.toml found" error rather than a raw
    SQLAlchemy traceback.
    """
    require_in_project("users list", as_json=as_json)
    from parbaked.operations.users import list_users as _list_users

    session = next(open_session(as_json=as_json))
    # Translate the "users table doesn't exist yet" SQLAlchemy error
    # into the standard friendly hint — see :func:`_translate_no_such_table`
    # for the rationale (#500). Extended to every ``users`` subcommand
    # via the shared helper after tester filed #514.
    try:
        rows = _list_users(session)
    except OperationalError as exc:
        _translate_no_such_table(exc, as_json=as_json)
    if as_json:
        # Match ``tool_users_list``'s envelope shape exactly:
        # ``{"ok": true, "users": [...]}`` — same key, same per-row
        # field names, same value types. The CLI and MCP surfaces are
        # byte-for-byte interchangeable so a consumer's ``jq`` query
        # works against either. Use ``print`` rather than
        # ``console.print`` so rich's terminal-width line-wrapping
        # doesn't insert newlines mid-string and break
        # ``parbaked users list --json | jq`` on narrow terminals / CI.
        payload = {
            "ok": True,
            "users": [
                # #1009: shared as_utc-coercing projection — see
                # ``parbaked.operations.users.user_list_item_dict``.
                _user_list_item_dict(u)
                for u in rows
            ],
        }
        print(_json.dumps(payload, indent=2))
        return
    if not rows:
        info("(no users yet)")
        return
    # Rich table for legibility — colour-codes status, right-aligns the
    # signup date, and lets terminals reflow gracefully. Falls back to
    # plain ASCII automatically when stdout is piped (the CliRunner used
    # by tests captures non-TTY output, so substring assertions like
    # ``"alice@example.com" in output`` keep working).
    table = Table(
        title=None,
        header_style="bold",
        show_lines=False,
        # Padding keeps individual cells from running together when
        # rich falls back to ASCII borders (pipe characters) in non-TTY mode.
        pad_edge=False,
    )
    table.add_column("V", width=1, justify="center")
    table.add_column("STATUS", style="cyan")
    table.add_column("EMAIL")
    table.add_column("NAME")
    table.add_column("SIGNED UP")
    for u in rows:
        verified = "[green]✓[/green]" if u.email_verified_at else " "
        # Colour the status so "active" / "pending" / "rejected" are
        # visually distinct at a glance — same intent as the old plain
        # text, just easier to scan.
        status_value = u.status.value
        if status_value == "active":
            status_cell = f"[green]{status_value}[/green]"
        elif status_value == "rejected":
            status_cell = f"[red]{status_value}[/red]"
        else:
            status_cell = f"[yellow]{status_value}[/yellow]"
        signup = u.created_at.strftime("%Y-%m-%d %H:%M")
        # Rich parses cell values as markup by default — a user name like
        # ``[red]Evil[/red]`` would be rendered as styled "Evil" rather
        # than the literal string. Escape user-supplied fields so the
        # display matches what's actually in the DB (#221 Devin).
        table.add_row(
            verified,
            status_cell,
            _rich_escape(u.email),
            _rich_escape(u.name[:25]),
            signup,
        )
    console.print(table)


@users_app.command("show")
def show_user(
    email: str = typer.Argument(..., help="Email of the user to look up"),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON structure the MCP `users_show` tool returns.",
    ),
) -> None:
    """Print full details for a single user.

    Default output is human-readable key/value rows. ``--json`` emits
    the exact dict the MCP ``tool_users_show`` returns — same field
    names, same value types — so the two surfaces are interchangeable.
    On user-not-found ``--json`` writes the same envelope shape the MCP
    ``tool_users_show`` does on error
    (``{"ok": false, "error": "no user with email <x>"}``) to stderr
    with exit 1, keeping stdout empty so
    ``parbaked users show X --json | jq`` doesn't parse human prose by
    accident. A consumer branching on ``payload["ok"]`` works against
    both surfaces.

    Run outside a parbaked project (no ``parbaked.toml`` in cwd) →
    the standard "No parbaked.toml found" error rather than a raw
    SQLAlchemy traceback. Critically, the guard fires BEFORE
    ``open_session()`` is called — without that ordering, SQLAlchemy
    would create a 0-byte ``parbaked.db`` in cwd as a side-effect of
    the engine init, leaving a dropping behind in whatever directory
    the agent happened to invoke from.
    """
    # #498: guard before any DB work so an outside-project invocation
    # doesn't leak a 0-byte ``parbaked.db`` into cwd.
    require_in_project("users show", as_json=as_json)
    # #965: email-shape guard up front so a malformed argv returns the
    # canonical ``invalid email format`` envelope rather than reaching
    # the DB lookup and masquerading as ``no user with email '...'``.
    # Mirrors ``tool_users_show`` via the shared helper.
    email = _reject_invalid_email_shape(email, as_json=as_json)
    session = next(open_session(as_json=as_json))
    # In --json mode we must NOT let _find_user's rich ✗-prefixed
    # stderr leak — replace the human error with a JSON object on
    # stderr and exit 1, matching ``tool_users_show``'s error envelope
    # (`{"ok": false, "error": "no user with email ..."}`).
    if as_json:
        try:
            user = session.exec(select(User).where(User.email == email.lower())).first()
        except OperationalError as exc:
            # Never-booted DB — surface the standard friendly hint
            # instead of a raw SQLAlchemy traceback (#514).
            _translate_no_such_table(exc, as_json=True)
        if user is None:
            # ``{email!r}`` wraps the email in single quotes —
            # matches the wording every sibling ``users`` subcommand
            # uses via :func:`_find_user` (#556). Pre-fix the
            # missing-email JSON envelope said ``no user with email
            # x@y.com`` while ``approve`` / ``reject`` /
            # ``issue-reset`` said ``no user with email 'x@y.com'`` —
            # agents matching on the error substring would diverge
            # depending on which subcommand they hit. Now all five
            # subcommands' missing-user envelopes are textually
            # consistent.
            print(
                _json.dumps({"ok": False, "error": f"no user with email {email!r}"}),
                file=_sys.stderr,
            )
            raise typer.Exit(1)
        payload = {
            "ok": True,
            "user": {
                # #1009: shared as_utc-coercing projection — see
                # ``parbaked.operations.users.user_view_dict``.
                **_user_view_dict(user),
            },
        }
        print(_json.dumps(payload, indent=2))
        return

    user = _find_user(session, email, as_json=as_json)
    # Plain key/value rows — the value can be a user-supplied display
    # name with rich-markup-looking characters, so disable markup parsing
    # to render them verbatim.
    for label, value in (
        ("id", user.id),
        ("email", user.email),
        ("name", user.name),
        ("status", user.status.value),
        ("verified", user.email_verified_at or "(not yet)"),
        ("created", user.created_at),
        ("approved", user.approved_at or "(not yet)"),
    ):
        console.print(f"{label + ':':14s}{value}", markup=False, highlight=False)


@users_app.command("approve")
def approve(
    email: str = typer.Argument(..., help="Email of the user to approve"),
    no_email: bool = typer.Option(False, "--no-email", help="Skip the welcome email"),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON envelope the MCP `tool_users_approve` tool returns.",
    ),
) -> None:
    """Flip a user to active. Sends them the welcome email by default.

    ``--json`` emits the same envelope ``tool_users_approve`` returns —
    ``{"ok": true, "email": ..., "status": "active", "changed": bool}`` —
    so the CLI and MCP surfaces are byte-for-byte interchangeable for
    consumers that ``jq`` either. Under ``--json``, any console-email
    output the dashboard-only transport would otherwise write to stdout
    is redirected to stderr so ``parbaked users approve <id> --json |
    jq`` sees pure JSON on stdout (issue 627). The email side-effect
    still happens — it just lands on stderr.

    Run outside a parbaked project (no ``parbaked.toml`` in cwd) →
    the standard "No parbaked.toml found" error rather than a raw
    SQLAlchemy traceback + a stray ``parbaked.db`` left in cwd.
    """
    # #498: guard before any DB work — see ``users show`` for the
    # 0-byte-db-leak rationale.
    require_in_project("users approve", as_json=as_json)
    # #965: email-shape guard up front (mirrors ``tool_users_approve``
    # via the shared helper). Pre-fix, ``parbaked users approve
    # not-an-email`` reached the DB and surfaced ``no user with email
    # 'not-an-email'`` instead of the canonical ``invalid email
    # format`` envelope.
    email = _reject_invalid_email_shape(email, as_json=as_json)
    from parbaked.cli.ops import resolved_localhost_base_url

    config = load_config(as_json=as_json)
    # CLI-issued welcome email URL must match what a sibling
    # ``parbaked dev`` is bound to (#491). In-process emails get this
    # for free — the auth/admin route handlers thread the live
    # ``request.base_url`` into the template — but the CLI runs
    # outside any FastAPI request, so without this override the
    # ``config.app_url`` default of ``http://localhost:8000`` lands
    # in the welcome email body. The user clicks "sign in" and hits
    # connection-refused if the dev server is on a different port
    # (e.g. 8907). ``resolved_localhost_base_url`` walks the same
    # precedence chain ``parbaked tunnel`` and
    # ``parbaked users issue-reset`` already use:
    #
    #   1. explicit ``PARBAKED_APP_URL`` env / ``.env`` /
    #      ``parbaked.toml`` — never override; the operator's been
    #      explicit somewhere parbaked respects.
    #   2. ``.parbaked/dev_port`` written by a running
    #      ``parbaked dev`` — substitute its actual port into the
    #      localhost URL.
    #   3. ``config.app_url`` default — the pre-#491 behaviour.
    #
    # We mutate ``config.app_url`` in place rather than threading a
    # URL parameter through ``approve_user`` because the latter
    # builds the login URL deep in the service layer
    # (``f"{config.app_url.rstrip('/')}{config.login_path}"``) and
    # every other URL-minting path (verify, password-reset, admin
    # signin) shares that same idiom. Mutating the config here keeps
    # the service layer untouched and the override scoped to this
    # single command invocation — the CLI process exits right after,
    # so there's no risk of bleeding the override into a long-lived
    # ``config`` reused across requests.
    config.app_url = resolved_localhost_base_url(config)
    transport = make_email_transport(config)
    session = next(open_session(as_json=as_json))
    user = _find_user(session, email, as_json=as_json)

    # ``--no-email`` swaps in a do-nothing transport; otherwise we wrap the
    # real transport so we can tell the operator whether the send actually
    # landed (``safe_send`` swallows the exception inside ``approve_user``).
    recorder = _RecordingEmail(_NullEmail() if no_email else transport)
    # #627: in ``--json`` mode the dashboard-only console transport would
    # otherwise dump the 2KB+ rendered email body to stdout BEFORE we
    # emit the JSON envelope, breaking ``| jq`` pipelines. Redirect any
    # stdout writes from inside the service call to stderr so the email
    # side-effect (operator-visible log surface) is preserved without
    # polluting the JSON channel. Same ``--json`` discipline as
    # #514 / #515 / #555.
    _stdout_guard: _contextlib.AbstractContextManager = (
        _contextlib.redirect_stdout(_sys.stderr)
        if as_json or get_verbosity() == "quiet"
        else _contextlib.nullcontext()
    )
    # Install the CLI engine as the active Parbaked surface so a
    # consumer ``on_approve`` hook that reaches for ``session_scope()``
    # (the #636 contract) actually gets a session instead of
    # RuntimeError. #663.
    from parbaked.runtime import _cli_active_scope

    try:
        with _stdout_guard, _cli_active_scope(session.bind):
            outcome = approve_user(
                user,
                session,
                config=config,
                email=recorder,
                templates=Templates(),
                hooks=_load_consumer_hooks(),
                via="cli",
            )
            changed = outcome is ApproveOutcome.approved
    except OperationalError as exc:
        _translate_no_such_table(exc, as_json=as_json)
    if outcome is ApproveOutcome.erased:
        msg = f"cannot approve erased account {user.email}"
        if as_json:
            print(_json.dumps({"ok": False, "error": msg}), file=_sys.stderr)
        else:
            error(msg)
        raise typer.Exit(1)
    if as_json:
        # Match ``tool_users_approve``'s envelope byte-for-byte: ok,
        # canonical email (lower-cased), status, changed. CLI / MCP
        # parity per #515.
        print(
            _json.dumps(
                {
                    "ok": True,
                    "email": user.email,
                    "status": "active",
                    "changed": changed,
                }
            )
        )
        return
    if not changed:
        # ``·`` bullet has no color semantic — render as plain info.
        info(f"  · {user.email} is already active")
        return
    # Mirror the pre-rich format so test assertions like
    # ``"✓ approved alice@example.com" in result.output`` still match —
    # the helper prepends "✓ ", we just add the leading two-space indent.
    console.print(f"  [green]✓[/green] approved {user.email}")
    if no_email:
        return
    if recorder.sent:
        console.print(f"  [green]✓[/green] welcome email sent to {user.email}")
    else:
        stderr_console.print(
            f"  [yellow]⚠[/yellow] welcome email failed for {user.email} — see log"
        )


@users_app.command("invite")
def invite(
    email: str | None = typer.Argument(None, help="Restrict the invite to this email address."),
    expires_hours: int | None = typer.Option(
        None, "--expires-hours", help="Override the invite lifetime in hours."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit the invite as JSON."),
) -> None:
    """Create a one-use pre-approved signup link to share privately."""
    require_in_project("users invite", as_json=as_json)
    if email is not None:
        email = _reject_invalid_email_shape(email, as_json=as_json)
    from parbaked.cli.ops import resolved_localhost_base_url

    config = load_config(as_json=as_json)
    config = config.model_copy(update={"app_url": resolved_localhost_base_url(config)})
    try:
        for session in open_session(as_json=as_json):
            result = create_invite_link(session, config, email=email, expiry_hours=expires_hours)
    except OperationalError as exc:
        _translate_no_such_table(exc, as_json=as_json)
    except (RuntimeError, ValueError) as exc:
        if as_json:
            print(_json.dumps({"ok": False, "error": str(exc)}), file=_sys.stderr)
        else:
            error(str(exc))
        raise typer.Exit(1) from exc

    if as_json:
        payload = {key: result[key] for key in ("jti", "email", "invite_url", "expires_at")}
        print(_json.dumps({"ok": True, **payload}))
    else:
        credential_console.print(result["invite_url"], soft_wrap=True, markup=False)
        info(f"Invite ID: {result['jti']}")
        info(
            f"Expires at {result['expires_at']}. "
            "Share this link privately; it can only be used once."
        )


@users_app.command("revoke-invite")
def revoke_invite(
    jti: str = typer.Argument(..., help="Invite ID returned when the link was created."),
    as_json: bool = typer.Option(False, "--json", help="Emit the revocation result as JSON."),
) -> None:
    """Revoke an unused signup link."""
    require_in_project("users revoke-invite", as_json=as_json)
    try:
        for session in open_session(as_json=as_json):
            result = revoke_invite_link(session, jti=jti)
    except OperationalError as exc:
        _translate_no_such_table(exc, as_json=as_json)
    except (InviteLinkNotFoundError, ValueError) as exc:
        if as_json:
            print(_json.dumps({"ok": False, "error": str(exc)}), file=_sys.stderr)
        else:
            error(str(exc))
        raise typer.Exit(1) from exc

    if as_json:
        print(_json.dumps({"ok": True, **result}))
    else:
        info(f"Invite {result['jti']} revoked.")


@users_app.command("unlock")
def unlock(
    email: str = typer.Argument(..., help="Email of the user to unlock"),
    as_json: bool = typer.Option(False, "--json", help="Emit a JSON result."),
) -> None:
    """Clear a user's password login lockout and failed attempts."""
    require_in_project("users unlock", as_json=as_json)
    email = _reject_invalid_email_shape(email, as_json=as_json)
    with _contextlib.closing(open_session(as_json=as_json)) as sessions:
        session = next(sessions)
        user = _find_user(session, email, as_json=as_json)
        user.failed_login_attempts = 0
        user.locked_until = None
        session.commit()
    if as_json:
        print(_json.dumps({"ok": True, "email": email.lower()}))
    else:
        info(f"Unlocked {email.lower()}.")


@users_app.command("revoke-sessions")
def revoke_sessions(
    email: str = typer.Argument(..., help="Email of the user whose sessions to revoke"),
    as_json: bool = typer.Option(False, "--json", help="Emit a JSON result."),
) -> None:
    """Revoke every session for a user without changing their password."""
    require_in_project("users revoke-sessions", as_json=as_json)
    email = _reject_invalid_email_shape(email, as_json=as_json)
    with _contextlib.closing(open_session(as_json=as_json)) as sessions:
        session = next(sessions)
        user = _find_user(session, email, as_json=as_json)
        revoke_user_sessions(user)
        revoke_all_user_api_keys(session, user.id, now=user.revoked_at, commit=False)
        session.commit()
    if as_json:
        print(_json.dumps({"ok": True, "email": email.lower()}))
    else:
        info(f"Revoked sessions for {email.lower()}.")


@users_app.command("issue-reset")
def issue_reset(
    email: str = typer.Argument(..., help="Email of the user needing a reset"),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON envelope the MCP `tool_users_issue_reset` tool returns.",
    ),
) -> None:
    """Mint a one-shot password-reset link and print it to stdout.

    The intended path for dashboard-only deploys: a user can't
    reach ``/auth/forgot-password`` because no email transport is
    configured, so the admin runs this command and shares the URL
    out-of-band (Slack, in-person, etc).

    Works in email-enabled mode too — useful for "I see in the logs
    that the reset email bounced; let me hand them a link directly."

    ``--json`` emits the same envelope ``tool_users_issue_reset``
    returns — ``{"ok": true, "email": ..., "url": ...,
    "valid_for_hours": N, [warning]}`` — so the CLI and MCP surfaces
    are byte-for-byte interchangeable.

    Run outside a parbaked project (no ``parbaked.toml`` in cwd) →
    the standard "No parbaked.toml found" error rather than a raw
    SQLAlchemy traceback + a stray ``parbaked.db`` left in cwd.
    """
    # #498: guard before any DB work — same rationale as ``users show``.
    require_in_project("users issue-reset", as_json=as_json)
    # #965: email-shape guard up front (mirrors ``tool_users_issue_reset``
    # via the shared helper) so a malformed argv returns the canonical
    # ``invalid email format`` envelope rather than the misleading ``no
    # user with email`` miss.
    email = _reject_invalid_email_shape(email, as_json=as_json)
    from parbaked.auth.tokens import create_password_reset_token
    from parbaked.cli.ops import (
        _read_dev_port,
        _user_set_app_url,
        resolved_localhost_base_url,
    )

    config = load_config(as_json=as_json)
    session = next(open_session(as_json=as_json))
    user = _find_user(session, email, as_json=as_json)

    # #662: ``create_password_reset_token`` raises ``RuntimeError`` when
    # no JWT / approval-token secret is configured. Pre-fix, ``--json``
    # leaked a raw traceback instead of an envelope — same family as
    # #627 / #643. Surface the error message via the standard envelope
    # contract (success on stdout, error on stderr, exit 1).
    try:
        reset_token = create_password_reset_token(
            user.id,
            user.password_hash,
            config,
            email=user.email,
            email_changed_at=user.email_changed_at,
        )
    except (RuntimeError, ValueError) as exc:
        if as_json:
            print(
                _json.dumps({"ok": False, "error": str(exc)}),
                file=_sys.stderr,
            )
            raise typer.Exit(1) from exc
        error(str(exc))
        raise typer.Exit(1) from exc
    # ``resolved_localhost_base_url`` first prefers an explicit user-set
    # ``app_url``, then a sibling ``parbaked dev``'s actual bound port
    # via ``.parbaked/dev_port`` (#333) — covers the
    # ``parbaked dev --port 8765`` case automatically. Only warn when
    # NEITHER an explicit ``app_url`` nor a running dev is detectable
    # (the operator's link target is genuinely ambiguous then).
    base_url = resolved_localhost_base_url(config)
    reset_url = f"{base_url}/auth/reset/{reset_token}"
    hours = config.password_reset_expiry_hours
    ambiguous = not _user_set_app_url() and _read_dev_port() is None

    if as_json:
        # Match ``tool_users_issue_reset``'s envelope byte-for-byte
        # (#515): ok, email, url, valid_for_hours, optional warning.
        envelope: dict = {
            "ok": True,
            "email": user.email,
            "url": reset_url,
            "valid_for_hours": hours,
        }
        if ambiguous:
            envelope["warning"] = (
                f"Generated reset URL for {base_url}. If your dev server "
                "is on a different host/port, set "
                "PARBAKED_APP_URL=http://localhost:<port> before this command."
            )
        print(_json.dumps(envelope))
        return

    if ambiguous:
        # Yellow ! prefix — same intent as the old typer.secho yellow.
        stderr_console.print(
            f"[yellow]  ! Generating reset URL for {base_url}. If your dev server is "
            f"running on a different host/port, set "
            f"PARBAKED_APP_URL=http://localhost:<port> before this command.[/yellow]"
        )

    info(f"One-shot reset link for {user.email}:")
    info("")
    # ``soft_wrap=True`` so the long token-bearing URL prints on one line
    # even when the captured stream pretends to be 80 cols wide — same
    # CI gotcha as the admin-signin URL above (#221).
    credential_console.print(f"    [cyan]{reset_url}[/cyan]", soft_wrap=True)
    info("")
    hour_unit = "hour" if hours == 1 else "hours"
    info(
        f"Valid for {hours} {hour_unit}. "
        "Share it via a channel you trust — anyone who clicks it can set "
        f"a new password for {user.email}."
    )


@users_app.command("reject")
def reject(
    email: str = typer.Argument(..., help="Email of the user to reject"),
    no_email: bool = typer.Option(False, "--no-email", help="Skip the rejection email"),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON envelope the MCP `tool_users_reject` tool returns.",
    ),
) -> None:
    """Flip a user to rejected.

    ``--json`` emits the same envelope ``tool_users_reject`` returns —
    ``{"ok": true, "email": ..., "status": "rejected", "changed": bool}`` —
    so the CLI and MCP surfaces are byte-for-byte interchangeable. Under
    ``--json``, any console-email output the dashboard-only transport
    would otherwise write to stdout is redirected to stderr so
    ``parbaked users reject <id> --json | jq`` sees pure JSON on
    stdout (issue 627). The email side-effect still happens — it just
    lands on stderr.

    Run outside a parbaked project (no ``parbaked.toml`` in cwd) →
    the standard "No parbaked.toml found" error rather than a raw
    SQLAlchemy traceback + a stray ``parbaked.db`` left in cwd.
    """
    # #498: guard before any DB work — same rationale as ``users show``.
    require_in_project("users reject", as_json=as_json)
    # #965: email-shape guard up front (mirrors ``tool_users_reject``
    # via the shared helper) so a malformed argv returns the canonical
    # ``invalid email format`` envelope rather than the misleading ``no
    # user with email`` miss.
    email = _reject_invalid_email_shape(email, as_json=as_json)
    from parbaked.cli.ops import resolved_localhost_base_url

    config = load_config(as_json=as_json)
    # Same dev-port-aware app_url override the ``approve`` command
    # applies (#491). The rejection email is the other CLI-issued
    # transactional mail that the tester's report flagged could
    # diverge from in-process emails on a non-default dev port.
    # Even though the rejection template doesn't currently include a
    # "sign in" link, the templates.user_rejected helper still
    # passes ``config`` (and therefore ``config.app_url``) through,
    # and any future addition of a self-service URL there would
    # silently regress the same fix unless we set the override at
    # the same boundary on both surfaces. Cheap to apply
    # symmetrically; bug-prone to apply on approve only.
    config.app_url = resolved_localhost_base_url(config)
    transport = make_email_transport(config)
    session = next(open_session(as_json=as_json))
    user = _find_user(session, email, as_json=as_json)

    recorder = _RecordingEmail(_NullEmail() if no_email else transport)
    # #627: same stdout-guard rationale as ``approve`` above — the
    # console transport would otherwise dump the rendered rejection
    # email body to stdout BEFORE the JSON envelope and break
    # ``parbaked users reject ... --json | jq``.
    _stdout_guard: _contextlib.AbstractContextManager = (
        _contextlib.redirect_stdout(_sys.stderr)
        if as_json or get_verbosity() == "quiet"
        else _contextlib.nullcontext()
    )
    # Same #663 scope as ``approve`` — without it a consumer
    # ``on_reject`` hook calling ``session_scope()`` would hit
    # "no active instance" on the CLI path.
    from parbaked.runtime import _cli_active_scope

    try:
        with _stdout_guard, _cli_active_scope(session.bind):
            outcome = reject_user(
                user,
                session,
                config=config,
                email=recorder,
                templates=Templates(),
                hooks=_load_consumer_hooks(),
                via="cli",
            )
            changed = outcome is RejectOutcome.rejected
    except OperationalError as exc:
        _translate_no_such_table(exc, as_json=as_json)
    if as_json:
        # Match ``tool_users_reject``'s envelope. CLI / MCP parity per #515.
        print(
            _json.dumps(
                {
                    "ok": True,
                    "email": user.email,
                    "status": "rejected",
                    "changed": changed,
                }
            )
        )
        return
    if not changed:
        info(f"  · {user.email} is already rejected")
        return
    console.print(f"  [green]✓[/green] rejected {user.email}")
    if no_email:
        return
    if recorder.sent:
        console.print(f"  [green]✓[/green] rejection email sent to {user.email}")
    else:
        stderr_console.print(
            f"  [yellow]⚠[/yellow] rejection email failed for {user.email} — see log"
        )


class _NullEmail:
    """``--no-email`` plumbing — accepts ``send(...)`` and does nothing."""

    def send(self, message):  # noqa: ARG002 — protocol stub
        return None


class _RecordingEmail:
    """Wraps a transport; sets ``self.sent`` only if the underlying send
    succeeded. Lets the CLI report accurately even though ``safe_send`` in
    ``approve_user`` / ``reject_user`` swallows the exception.
    """

    def __init__(self, inner) -> None:
        self.inner = inner
        self.sent = False

    def send(self, message) -> None:
        self.inner.send(message)  # may raise → safe_send catches; sent stays False
        self.sent = True


api_keys_app = typer.Typer(
    help="Create, list, and revoke per-user API keys.",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    cls=NoDoubleSuggestionGroup,
)
users_app.add_typer(api_keys_app, name="api-keys")


@api_keys_app.command("create")
def api_keys_create(
    email: str = typer.Argument(..., help="Email of the active user."),
    name: str = typer.Option(..., "--name", "-n", help="Human-readable label for the key."),
    scope: list[str] | None = typer.Option(
        None, "--scope", "-s", help="Grant a scope (repeatable)."
    ),
    expires_days: int | None = typer.Option(
        None, "--expires-days", help="Optional key lifetime in days."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit the created key as JSON."),
) -> None:
    """Create a scoped API key for an active user and print it once."""
    require_in_project("users api-keys create", as_json=as_json)
    email = _reject_invalid_email_shape(email, as_json=as_json)
    config = load_config(as_json=as_json)
    try:
        with _contextlib.closing(open_session(as_json=as_json)) as sessions:
            session = next(sessions)
            user = _find_user(session, email, as_json=as_json)
            user_email = user.email
            api_key, raw_key = create_api_key(
                session,
                user,
                name=name,
                scopes=scope or [],
                expires_in_days=expires_days,
                config=config,
                via="cli",
            )
            view = api_key_view_dict(api_key, raw_key=raw_key)
    except OperationalError as exc:
        _translate_no_such_table(exc, as_json=as_json)
    except (ApiKeyLimitExceededError, ValueError) as exc:
        if as_json:
            print(_json.dumps({"ok": False, "error": str(exc)}), file=_sys.stderr)
        else:
            error(str(exc))
        raise typer.Exit(1) from exc

    if as_json:
        print(_json.dumps({"ok": True, "email": user_email, "api_key": view}))
        return
    credential_console.print(raw_key, soft_wrap=True, markup=False)
    info(f"Key ID: {view['id']}")
    info(f"Scopes: {', '.join(view['scopes']) if view['scopes'] else '(none)'}")
    if view["expires_at"]:
        info(f"Expires at: {view['expires_at']}")
    info("Save this key now; it cannot be shown again.")


@api_keys_app.command("list")
def api_keys_list(
    email: str = typer.Argument(..., help="Email of the user."),
    include_revoked: bool = typer.Option(False, "--include-revoked", help="Include revoked keys."),
    as_json: bool = typer.Option(False, "--json", help="Emit the key list as JSON."),
) -> None:
    """List API keys belonging to a user."""
    require_in_project("users api-keys list", as_json=as_json)
    email = _reject_invalid_email_shape(email, as_json=as_json)
    try:
        with _contextlib.closing(open_session(as_json=as_json)) as sessions:
            session = next(sessions)
            user = _find_user(session, email, as_json=as_json)
            user_email = user.email
            rows = list_api_keys(session, user.id, include_revoked=include_revoked)
            keys = [api_key_view_dict(row) for row in rows]
    except OperationalError as exc:
        _translate_no_such_table(exc, as_json=as_json)

    if as_json:
        print(_json.dumps({"ok": True, "email": user_email, "keys": keys, "count": len(keys)}))
        return
    if not keys:
        info(f"No API keys for {user_email}.")
        return
    table = Table(title=f"API keys for {_rich_escape(user_email)}")
    table.add_column("ID")
    table.add_column("Name")
    table.add_column("Prefix")
    table.add_column("Scopes")
    table.add_column("Active")
    table.add_column("Expires")
    for item in keys:
        table.add_row(
            item["id"],
            _rich_escape(item["name"]),
            item["key_prefix"],
            ", ".join(item["scopes"]) or "-",
            "yes" if item["active"] else "no",
            item["expires_at"] or "never",
        )
    console.print(table)


@api_keys_app.command("revoke")
def api_keys_revoke(
    email: str = typer.Argument(..., help="Email of the user."),
    key_id: str | None = typer.Argument(None, help="UUID of the API key to revoke."),
    revoke_all: bool = typer.Option(
        False, "--all", help="Revoke all active API keys for this user."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit the revocation result as JSON."),
) -> None:
    """Revoke one API key by ID, or all active keys for a user with --all."""
    require_in_project("users api-keys revoke", as_json=as_json)
    email = _reject_invalid_email_shape(email, as_json=as_json)
    if revoke_all and key_id is not None:
        msg = "Pass either a key ID or --all, not both."
        if as_json:
            print(_json.dumps({"ok": False, "error": msg}), file=_sys.stderr)
        else:
            error(msg)
        raise typer.Exit(1)
    if not revoke_all and key_id is None:
        msg = "Specify a key ID to revoke, or pass --all."
        if as_json:
            print(_json.dumps({"ok": False, "error": msg}), file=_sys.stderr)
        else:
            error(msg)
        raise typer.Exit(1)

    parsed_id: _UUID | None = None
    if key_id is not None:
        try:
            parsed_id = _UUID(key_id.strip())
        except ValueError as exc:
            msg = f"Invalid API key ID: {key_id!r}"
            if as_json:
                print(_json.dumps({"ok": False, "error": msg}), file=_sys.stderr)
            else:
                error(msg)
            raise typer.Exit(1) from exc

    config = load_config(as_json=as_json)
    try:
        with _contextlib.closing(open_session(as_json=as_json)) as sessions:
            session = next(sessions)
            user = _find_user(session, email, as_json=as_json)
            user_email = user.email
            if revoke_all:
                revoked_count = revoke_all_user_api_keys(session, user.id)
                if as_json:
                    print(
                        _json.dumps(
                            {
                                "ok": True,
                                "email": user_email,
                                "revoked_count": revoked_count,
                            }
                        )
                    )
                else:
                    info(f"Revoked {revoked_count} API key(s) for {user_email}.")
                return
            assert parsed_id is not None
            api_key, changed = revoke_api_key(
                session,
                key_id=parsed_id,
                user_id=user.id,
                config=config,
                via="cli",
            )
            view = api_key_view_dict(api_key)
    except OperationalError as exc:
        _translate_no_such_table(exc, as_json=as_json)
    except ApiKeyNotFoundError as exc:
        if as_json:
            print(_json.dumps({"ok": False, "error": str(exc)}), file=_sys.stderr)
        else:
            error(str(exc))
        raise typer.Exit(1) from exc

    if as_json:
        print(
            _json.dumps(
                {
                    "ok": True,
                    "email": user_email,
                    "id": view["id"],
                    "revoked": True,
                    "already_revoked": not changed,
                    "revoked_at": view["revoked_at"],
                }
            )
        )
        return
    if not changed:
        info(f"API key {view['id']} is already revoked.")
    else:
        info(f"Revoked API key {view['id']} ({view['key_prefix']}) for {user_email}.")
