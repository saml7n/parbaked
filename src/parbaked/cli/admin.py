"""parbaked admin <sub-command> — manage the admin password / dashboard."""

from __future__ import annotations

import json
import secrets as _secrets
from pathlib import Path

import typer

admin_app = typer.Typer(
    help="Manage the admin password, invite admins, run pending DB migrations.",
    no_args_is_help=True,
)


@admin_app.command("reset-password")
def reset_password(
    secrets_file: Path = typer.Option(
        Path(".parbaked.json"),
        "--secrets-file",
        help="Path to the secrets JSON file (default: ./.parbaked.json)",
    ),
) -> None:
    """Generate a new admin password, write it to .parbaked.json, print once."""
    data: dict = {}
    if secrets_file.exists():
        try:
            data = json.loads(secrets_file.read_text())
        except json.JSONDecodeError:
            typer.echo(
                f"✗ {secrets_file} is corrupt — refusing to overwrite. "
                "Delete it manually or pass --secrets-file pointing elsewhere.",
                err=True,
            )
            raise typer.Exit(1) from None

    new_password = _secrets.token_urlsafe(18)
    data["admin_password"] = new_password
    secrets_file.write_text(json.dumps(data, indent=2) + "\n")

    typer.echo("New admin password:")
    typer.echo("")
    typer.echo(f"    {new_password}")
    typer.echo("")
    typer.echo(f"Saved to {secrets_file.resolve()}")
    typer.echo("Restart your app (or set PARBAKED_ADMIN_PASSWORD) for the change to take effect.")


@admin_app.command("signin")
def signin() -> None:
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
    running app without any additional state.
    """
    from parbaked.auth.tokens import create_admin_signin_token
    from parbaked.cli._db import load_config

    config = load_config()
    if not config.effective_approval_secret():
        typer.echo(
            "✗ No JWT / approval-token secret configured. Set "
            "PARBAKED_JWT_SECRET (or PARBAKED_APPROVAL_TOKEN_SECRET) "
            "and try again.",
            err=True,
        )
        raise typer.Exit(1)

    token = create_admin_signin_token(config)
    base = config.app_url.rstrip("/")
    url = f"{base}/auth/admin/signin/{token}"
    typer.echo("One-time admin sign-in URL (valid 15 minutes):")
    typer.echo("")
    typer.echo(f"    {url}")
    typer.echo("")
    typer.echo("Open it in your browser to land directly in the dashboard.")


@admin_app.command("migrate")
def migrate() -> None:
    """Run pending schema migrations against parbaked's DB.

    Normally migrations run automatically on boot — this command is the
    explicit-step escape hatch for operators who set
    ``auto_migrate = false`` in parbaked.toml.
    """
    from parbaked.cli._db import load_config, open_engine
    from parbaked.migrations import apply_migrations

    # ``load_config()`` so the log line shows the same URL ``open_engine`` is
    # about to use (the helper resolves identically — they both call
    # ``load_config().database_url`` under the hood). Going through
    # ``open_engine`` keeps the sqlite ``check_same_thread`` dance in one
    # place (#188 item 2).
    config = load_config()
    engine = open_engine()
    typer.echo(f"Running migrations against {config.database_url}…")
    apply_migrations(engine)
    typer.echo("✓ schema is up to date")
