"""Overriding parbaked's email body copy without forking.

The default templates are friendly but generic. To brand them, build a
``Templates`` instance with your own renderer functions and pass it in.

Run:
    uv run uvicorn examples.custom_emails:app --reload
"""

from fastapi import FastAPI

from parbaked import Parbaked
from parbaked.auth.models import User
from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailMessage
from parbaked.email.templates import Templates


def my_verify_email(user: User, verify_url: str, config: ParbakedConfig) -> EmailMessage:
    return EmailMessage(
        to=user.email,
        subject=f"Welcome to {config.app_name} — one click to confirm",
        body=(
            f"Hey {user.name.split()[0]}!\n\n"
            f"You're almost in. Tap this to confirm your email:\n\n"
            f"  {verify_url}\n\n"
            "If you didn't sign up, ignore this.\n\n"
            f"— Team {config.app_name}\n"
        ),
    )


# Mix and match — only override what you want; the rest fall back to defaults.
templates = Templates(user_verify_email=my_verify_email)

app = FastAPI()
parbaked = Parbaked(app, templates=templates)
