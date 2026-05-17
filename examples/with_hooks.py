"""Lifecycle hooks — react to signup events without forking parbaked.

Each callback fires after the relevant DB mutation has been committed.
Exceptions in your callback are logged and swallowed — parbaked's auth flow
will never break because of a faulty hook.

Run:
    uv run uvicorn examples.with_hooks:app --reload
"""

from fastapi import FastAPI

from parbaked import Parbaked
from parbaked.auth.models import User


def notify_slack(user: User) -> None:
    """Stub — in real life this would POST to a Slack incoming webhook."""
    print(f"[slack] {user.name} <{user.email}> just signed up")


def track_signup(user: User) -> None:
    """Stub — in real life this would call posthog/segment/mixpanel."""
    print(f"[analytics] signup_completed user_id={user.id} email={user.email}")


def send_welcome_dm(user: User) -> None:
    """Fires only after admin approval — user is now active."""
    print(f"[onboarding] welcome DM queued for {user.email}")


app = FastAPI()
parbaked = Parbaked(
    app,
    on_signup=notify_slack,
    on_verify=track_signup,
    on_approve=send_welcome_dm,
    # on_reject is also available; omit if you don't care
)
