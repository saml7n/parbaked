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


@admin_app.command("invite")
def invite(
    email_addr: str = typer.Argument(
        ..., metavar="EMAIL", help="Email of the new admin to invite"
    ),
) -> None:
    """Send a one-time admin-invite link to EMAIL.

    Useful for bootstrapping the first admin without going through the
    dashboard, or for inviting a co-founder from the terminal. With the
    ConsoleEmail transport (dev), the claim URL is printed below.
    """
    from sqlalchemy import create_engine
    from sqlmodel import Session

    from parbaked.auth.service import invite_admin
    from parbaked.cli._db import load_config, make_email_transport
    from parbaked.email.templates import Templates

    config = load_config()
    transport = make_email_transport(config)
    engine = create_engine(
        config.database_url,
        connect_args={"check_same_thread": False}
        if config.database_url.startswith("sqlite")
        else {},
    )
    with Session(engine) as session:
        _, claim_url = invite_admin(
            email_addr,
            session,
            config=config,
            email=transport,
            templates=Templates(),
        )
    typer.echo(f"✓ admin invite sent to {email_addr}")
    typer.echo(f"  claim URL: {claim_url}")


@admin_app.command("migrate")
def migrate() -> None:
    """Run pending schema migrations against parbaked's DB.

    Normally migrations run automatically on boot — this command is the
    explicit-step escape hatch for operators who set
    ``auto_migrate = false`` in parbaked.toml.
    """
    from sqlalchemy import create_engine

    from parbaked.config import ParbakedConfig
    from parbaked.migrations import apply_migrations

    config = ParbakedConfig()
    engine = create_engine(
        config.database_url,
        connect_args={"check_same_thread": False}
        if config.database_url.startswith("sqlite")
        else {},
    )
    typer.echo(f"Running migrations against {config.database_url}…")
    apply_migrations(engine)
    typer.echo("✓ schema is up to date")
