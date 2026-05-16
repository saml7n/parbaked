"""parbaked CLI.

v1 ships a single command: ``parbaked init`` drops a ``.env.example`` and prints
the integration snippet you paste into your FastAPI app. Deploy scaffolding
(``Dockerfile``, ``fly.toml``, ngrok config) lands in v2.
"""

from __future__ import annotations

from pathlib import Path

import typer

from parbaked import __version__

app = typer.Typer(
    name="parbaked",
    help="A par-baked starter for FastAPI PoC apps.",
    add_completion=False,
    no_args_is_help=True,
)


_ENV_EXAMPLE = """\
# parbaked configuration — env vars are prefixed PARBAKED_

# --- branding ---
PARBAKED_APP_NAME="My App"
PARBAKED_APP_URL=http://localhost:8000

# --- secrets (generate with: python -c 'import secrets; print(secrets.token_urlsafe(32))') ---
PARBAKED_JWT_SECRET=
PARBAKED_APPROVAL_TOKEN_SECRET=

# --- admin (where signup-approval emails go) ---
PARBAKED_ADMIN_EMAIL=you@example.com

# --- email transport ---
# Use "console" in development to print emails to stdout instead of sending.
PARBAKED_EMAIL_TRANSPORT=console
# PARBAKED_SMTP_HOST=
# PARBAKED_SMTP_PORT=587
# PARBAKED_SMTP_USER=
# PARBAKED_SMTP_PASSWORD=
# PARBAKED_SMTP_FROM=

# --- rate limits (slowapi syntax: "<count>/<period>") ---
PARBAKED_RATELIMIT_SIGNUP=5/minute
PARBAKED_RATELIMIT_LOGIN=10/minute
PARBAKED_RATELIMIT_GLOBAL=100/minute
"""

_INTEGRATION_SNIPPET = """\
# main.py — wire parbaked into your FastAPI app

from fastapi import FastAPI
from sqlmodel import Session, SQLModel, create_engine

from parbaked import ParbakedConfig
from parbaked.auth import build_auth_router, make_current_user
from parbaked.email import ConsoleEmail, SMTPEmail
from parbaked.ratelimit import install_rate_limiting

config = ParbakedConfig()  # reads PARBAKED_* env vars / .env

# 1. Your DB. parbaked creates the `users` table for you.
engine = create_engine("sqlite:///app.db")
SQLModel.metadata.create_all(engine)

def get_session():
    with Session(engine) as session:
        yield session

# 2. Pick an email transport.
email = ConsoleEmail() if config.email_transport == "console" else SMTPEmail(config)

# 3. Build the app.
app = FastAPI()
limiter = install_rate_limiting(app, config)
app.include_router(build_auth_router(config, get_session, email, limiter=limiter))

# 4. Use the dependency to protect your routes.
current_user = make_current_user(config, get_session)

@app.get("/profile")
def profile(user = Depends(current_user)):
    return {"email": user.email}
"""


@app.command()
def init(
    target: Path = typer.Argument(Path("."), help="Project directory to scaffold into"),
    force: bool = typer.Option(False, "--force", "-f", help="Overwrite existing files"),
) -> None:
    """Drop a .env.example into TARGET and print the integration snippet."""
    target = target.resolve()
    if not target.exists():
        typer.echo(f"✗ {target} does not exist", err=True)
        raise typer.Exit(1)

    env_path = target / ".env.example"
    if env_path.exists() and not force:
        typer.echo(f"✗ {env_path} already exists. Use --force to overwrite.", err=True)
        raise typer.Exit(1)

    env_path.write_text(_ENV_EXAMPLE)
    typer.echo(f"✓ wrote {env_path}")

    typer.echo("")
    typer.echo("─" * 60)
    typer.echo("Paste this into your FastAPI app (e.g. server/app/main.py):")
    typer.echo("─" * 60)
    typer.echo(_INTEGRATION_SNIPPET)


@app.command()
def version() -> None:
    """Print the installed parbaked version."""
    typer.echo(__version__)


if __name__ == "__main__":
    app()
