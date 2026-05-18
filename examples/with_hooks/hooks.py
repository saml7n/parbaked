"""Lifecycle hook callbacks — fire side effects on signup events.

Each callback fires AFTER the relevant DB mutation has been committed.
Exceptions in callbacks are logged and swallowed; parbaked's auth flow
never breaks because of a faulty hook.

Wired in by `wsgi.py` via `create_app(on_signup=..., on_verify=...,
on_approve=..., on_reject=...)`. The kernel runtime auto-discovers
`routes/` and `models.py`, but hooks are intentionally explicit —
they're a side-effect surface (Slack, analytics, queued jobs), so we
make the operator point at them by name.
"""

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


def notify_rejection(user: User) -> None:
    """Fires when an admin clicks Reject on the dashboard."""
    print(f"[ops] rejected signup {user.email} — no follow-up sent")
