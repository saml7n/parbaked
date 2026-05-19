"""parbaked users <sub-command> — inspect and manage users from the shell.

Useful when:
- An agent is debugging "user X can't log in" — they `parbaked users show X` to
  inspect lifecycle state without needing the admin dashboard.
- You want to manually approve someone without clicking through the UI.
- You want to scan the user list (e.g. for a beta).
"""

from __future__ import annotations

import typer
from sqlmodel import select

from parbaked.auth.models import User
from parbaked.auth.service import approve_user, reject_user
from parbaked.cli._db import load_config, make_email_transport, open_session
from parbaked.email.templates import Templates
from parbaked.hooks import Hooks

users_app = typer.Typer(help="Inspect and manage users.", no_args_is_help=True)


def _find_user(session, email: str) -> User:
    # Emails are stored lower-cased at signup (#164) — lower-case the
    # argument so `parbaked users show Foo@x.com` resolves the same row
    # the user would log in with.
    user = session.exec(select(User).where(User.email == email.lower())).first()
    if user is None:
        typer.echo(f"✗ no user with email {email!r}", err=True)
        raise typer.Exit(1)
    return user


@users_app.command("list")
def list_users() -> None:
    """Print every user with status + verification + signup time."""
    from parbaked.operations.users import list_users as _list_users

    session = next(open_session())
    rows = _list_users(session)
    if not rows:
        typer.echo("(no users yet)")
        return
    typer.echo(f"{'V':1s} {'STATUS':9s} {'EMAIL':40s} {'NAME':25s} SIGNED UP")
    for u in rows:
        verified = "✓" if u.email_verified_at else " "
        signup = u.created_at.strftime("%Y-%m-%d %H:%M")
        typer.echo(
            f"{verified} {u.status.value:9s} {u.email:40s} {u.name[:25]:25s} {signup}"
        )


@users_app.command("show")
def show_user(email: str = typer.Argument(..., help="Email of the user to look up")) -> None:
    """Print full details for a single user."""
    session = next(open_session())
    user = _find_user(session, email)
    typer.echo(f"id:           {user.id}")
    typer.echo(f"email:        {user.email}")
    typer.echo(f"name:         {user.name}")
    typer.echo(f"status:       {user.status.value}")
    typer.echo(f"verified:     {user.email_verified_at or '(not yet)'}")
    typer.echo(f"created:      {user.created_at}")
    typer.echo(f"approved:     {user.approved_at or '(not yet)'}")


@users_app.command("approve")
def approve(
    email: str = typer.Argument(..., help="Email of the user to approve"),
    no_email: bool = typer.Option(
        False, "--no-email", help="Skip the welcome email"
    ),
) -> None:
    """Flip a user to active. Sends them the welcome email by default."""
    config = load_config()
    transport = make_email_transport(config)
    session = next(open_session())
    user = _find_user(session, email)

    # ``--no-email`` swaps in a do-nothing transport; otherwise we wrap the
    # real transport so we can tell the operator whether the send actually
    # landed (``safe_send`` swallows the exception inside ``approve_user``).
    recorder = _RecordingEmail(_NullEmail() if no_email else transport)
    changed = approve_user(
        user, session,
        config=config, email=recorder,
        templates=Templates(), hooks=Hooks(), via="cli",
    )
    if not changed:
        typer.echo(f"  · {user.email} is already active")
        return
    typer.echo(f"  ✓ approved {user.email}")
    if no_email:
        return
    if recorder.sent:
        typer.echo(f"  ✓ welcome email sent to {user.email}")
    else:
        typer.echo(f"  ⚠ welcome email failed for {user.email} — see log", err=True)


@users_app.command("issue-reset")
def issue_reset(
    email: str = typer.Argument(..., help="Email of the user needing a reset"),
) -> None:
    """Mint a one-shot password-reset link and print it to stdout.

    The intended path for dashboard-only deploys: a user can't
    reach ``/auth/forgot-password`` because no email transport is
    configured, so the admin runs this command and shares the URL
    out-of-band (Slack, in-person, etc).

    Works in email-enabled mode too — useful for "I see in the logs
    that the reset email bounced; let me hand them a link directly."
    """
    from parbaked.auth.tokens import create_password_reset_token
    from parbaked.cli.ops import _user_set_app_url

    config = load_config()
    session = next(open_session())
    user = _find_user(session, email)

    reset_token = create_password_reset_token(user.id, user.password_hash, config)
    base_url = config.app_url.rstrip("/")
    reset_url = f"{base_url}/auth/reset/{reset_token}"

    # ``parbaked dev --port N`` sets ``PARBAKED_APP_URL`` on the uvicorn
    # child process, but this CLI invocation runs in a separate shell
    # whose env doesn't carry the override. If the operator runs
    # ``parbaked dev --port 8765`` in one terminal and ``parbaked users
    # issue-reset`` in another, the link printed here points at
    # ``http://localhost:8000`` (the default) and 404s. We can't sniff
    # the dev server's port, so warn loudly when the operator hasn't
    # set ``app_url`` anywhere — env, ``.env``, or ``parbaked.toml``
    # all count (``_user_set_app_url`` checks all three).
    if not _user_set_app_url():
        typer.secho(
            f"  ! Generating reset URL for {base_url}. If your dev server is "
            f"running on a different host/port, set "
            f"PARBAKED_APP_URL=http://localhost:<port> before this command.",
            fg=typer.colors.YELLOW,
            err=True,
        )

    typer.echo(f"One-shot reset link for {user.email}:")
    typer.echo("")
    typer.echo(f"    {reset_url}")
    typer.echo("")
    hours = config.password_reset_expiry_hours
    hour_unit = "hour" if hours == 1 else "hours"
    typer.echo(
        f"Valid for {hours} {hour_unit}. "
        "Share it via a channel you trust — anyone who clicks it can set "
        f"a new password for {user.email}."
    )


@users_app.command("reject")
def reject(
    email: str = typer.Argument(..., help="Email of the user to reject"),
    no_email: bool = typer.Option(False, "--no-email", help="Skip the rejection email"),
) -> None:
    """Flip a user to rejected."""
    config = load_config()
    transport = make_email_transport(config)
    session = next(open_session())
    user = _find_user(session, email)

    recorder = _RecordingEmail(_NullEmail() if no_email else transport)
    changed = reject_user(
        user, session,
        config=config, email=recorder,
        templates=Templates(), hooks=Hooks(), via="cli",
    )
    if not changed:
        typer.echo(f"  · {user.email} is already rejected")
        return
    typer.echo(f"  ✓ rejected {user.email}")
    if no_email:
        return
    if recorder.sent:
        typer.echo(f"  ✓ rejection email sent to {user.email}")
    else:
        typer.echo(f"  ⚠ rejection email failed for {user.email} — see log", err=True)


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
