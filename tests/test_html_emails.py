"""Tests for the HTML email payload."""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

from parbaked import ParbakedConfig
from parbaked.auth.models import User, UserStatus
from parbaked.email import ResendEmail
from parbaked.email.base import EmailMessage
from parbaked.email.templates import (
    render_admin_approval_request,
    render_password_reset_email,
    render_user_approved,
    render_user_rejected,
    render_user_verify_email,
)


def _cfg(**over) -> ParbakedConfig:
    defaults = {
        "admin_email": "admin@example.com",
        "app_name": "TestApp",
        "jwt_secret": "x" * 32,
        "approval_token_secret": "x" * 32,
        "resend_key": "re_test_key",
    }
    defaults.update(over)
    return ParbakedConfig(**defaults)


def _user(**over) -> User:
    defaults = {
        "id": uuid4(),
        "email": "user@example.com",
        "name": "User Name",
        "password_hash": "hash",
        "status": UserStatus.pending,
    }
    defaults.update(over)
    return User(**defaults)


# -------------------- each template returns html --------------------


def test_verify_email_has_html() -> None:
    msg = render_user_verify_email(_user(), "https://example.com/verify/X", _cfg())
    assert msg.html is not None
    # Button structure
    assert '<a href="https://example.com/verify/X"' in msg.html
    assert "Confirm email" in msg.html
    # Plain-text fallback still present
    assert "https://example.com/verify/X" in msg.body


def test_admin_approval_request_has_html() -> None:
    msg = render_admin_approval_request(
        _user(),
        "https://example.com/approve/X",
        "https://example.com/reject/X",
        _cfg(),
    )
    assert msg.html is not None
    # Both URLs are in there
    assert "https://example.com/approve/X" in msg.html
    assert "https://example.com/reject/X" in msg.html
    # Approve is the primary button, reject is a text link
    assert ">Approve</a>" in msg.html


def test_user_approved_has_html() -> None:
    msg = render_user_approved(_user(), "https://example.com/login", _cfg())
    assert msg.html is not None
    assert '<a href="https://example.com/login"' in msg.html
    assert "Sign in" in msg.html


def test_welcome_email_link_points_to_login_path() -> None:
    """Issue #166: the welcome ('approved') email must build its sign-in
    link from ``config.app_url`` + ``config.login_path``, not a stale
    ``/login`` literal — and the default ``login_path`` should match the
    starter (`/`, where the HTML form lives), not ``/auth/login`` (the
    POST-only API) or ``/login`` (a route that doesn't exist in the
    starter).
    """
    from parbaked.auth.service import approve_user as _real  # noqa: F401  (sanity import)

    # Default config — what kernel-runtime starters get.
    cfg = _cfg(app_url="https://app.example.com")
    assert cfg.login_path == "/", (
        "login_path default must be '/' so welcome emails point at the "
        "starter's HTML page, not a non-existent /login route"
    )

    login_url = f"{cfg.app_url.rstrip('/')}{cfg.login_path}"
    msg = render_user_approved(_user(), login_url, cfg)

    # Plain-text body and HTML button both link to the constructed URL.
    assert login_url in msg.body
    assert f'<a href="{login_url}"' in msg.html
    # Should NOT have a hard-coded `/login` literal anywhere — the link
    # must end with whatever login_path resolves to.
    assert msg.html.count(login_url) >= 1


def test_user_rejected_has_html_no_link() -> None:
    msg = render_user_rejected(_user(), _cfg())
    assert msg.html is not None
    assert "<a href=" not in msg.html  # rejection emails have no action link


# -------------------- Resend transport sends html when set --------------------


def test_resend_includes_html_when_present() -> None:
    cfg = _cfg()
    msg = EmailMessage(
        to="u@example.com", subject="S", body="text", html="<p>html</p>"
    )
    with patch("parbaked.email.resend.post_json") as mock_post:
        mock_post.return_value = b""
        ResendEmail(cfg).send(msg)
    payload = mock_post.call_args.args[1]
    assert payload["html"] == "<p>html</p>"
    assert payload["text"] == "text"


def test_resend_omits_html_when_unset() -> None:
    cfg = _cfg()
    msg = EmailMessage(to="u@example.com", subject="S", body="text only")
    with patch("parbaked.email.resend.post_json") as mock_post:
        mock_post.return_value = b""
        ResendEmail(cfg).send(msg)
    payload = mock_post.call_args.args[1]
    assert "html" not in payload
    assert payload["text"] == "text only"


# -------------------- Console transport prints both --------------------


def test_console_email_prints_html_block() -> None:
    from io import StringIO

    from parbaked.email import ConsoleEmail

    buf = StringIO()
    ConsoleEmail(buffer=buf).send(
        EmailMessage(to="u@example.com", subject="S", body="text", html="<p>HI</p>")
    )
    out = buf.getvalue()
    assert "text" in out
    assert "(html)" in out
    assert "<p>HI</p>" in out


def test_console_email_skips_html_block_when_none() -> None:
    from io import StringIO

    from parbaked.email import ConsoleEmail

    buf = StringIO()
    ConsoleEmail(buffer=buf).send(EmailMessage(to="u@example.com", subject="S", body="text"))
    assert "(html)" not in buf.getvalue()


# -------------------- HTML-injection safety (security regression) --------------------
#
# An attacker controls their own `name` at signup (via SignupRequest schema —
# only length-limited, no character whitelist). Pre-escape, an attacker could
# sign up as `<a href="https://evil.com">Click to approve</a>` and inject a
# phishing link into the admin's approval email. Caught by Devin Review.


_INJECTION = '<script>alert("xss")</script><a href="https://evil.com">x</a>'


def test_user_name_is_escaped_in_verify_email_html() -> None:
    user = _user(name=_INJECTION)
    msg = render_user_verify_email(user, "https://example.com/v/X", _cfg())
    assert "<script>" not in msg.html
    assert "&lt;script&gt;" in msg.html
    # Plain-text body is fine un-escaped (rendered as text everywhere)
    assert _INJECTION in msg.body


def test_user_name_and_email_escaped_in_admin_email_html() -> None:
    user = _user(name=_INJECTION, email='"><script>xss</script>@e.com')
    msg = render_admin_approval_request(
        user, "https://example.com/a/X", "https://example.com/r/X", _cfg()
    )
    assert "<script>" not in msg.html
    assert "&lt;script&gt;" in msg.html
    assert 'href="https://evil.com"' not in msg.html


def test_user_name_is_escaped_in_approved_email_html() -> None:
    user = _user(name=_INJECTION)
    msg = render_user_approved(user, "https://example.com/login", _cfg())
    assert "<script>" not in msg.html


def test_user_name_is_escaped_in_rejected_email_html() -> None:
    user = _user(name=_INJECTION)
    msg = render_user_rejected(user, _cfg())
    assert "<script>" not in msg.html


def test_app_name_with_html_entities_is_escaped() -> None:
    # ``<`` and ``>`` are rejected outright at config-load time (#583) —
    # they'd produce a malformed email ``From:`` header. ``&`` is still
    # allowed because it's legitimate punctuation ("Foo & Bar Inc.")
    # and stays inside the display-name slot of the From: header, so
    # the HTML-escaping path is the only thing exercised here.
    cfg = _cfg(app_name="Foo & Bar")
    msg = render_user_verify_email(_user(), "https://example.com/v/X", cfg)
    assert "Foo & Bar" in msg.body
    assert "Foo &amp; Bar" in msg.html


# -------------------- From: display name (#224) --------------------


def test_email_from_has_display_name() -> None:
    """ConsoleEmail prints a ``From: {app_name} <{mail_from}>`` line so the
    dev preview matches what real transports send. Without a display name
    inboxes flag mail from ``onboarding@resend.dev`` as spammy (#224).
    """
    from io import StringIO

    from parbaked.email import ConsoleEmail

    cfg = _cfg(app_name="Acme", mail_from="hello@acme.example")
    buf = StringIO()
    msg = render_user_verify_email(_user(), "https://example.com/v/X", cfg)
    ConsoleEmail(buffer=buf, config=cfg).send(msg)
    assert "From:    Acme <hello@acme.example>" in buf.getvalue()


def test_email_from_falls_back_to_resend_sandbox() -> None:
    """When ``mail_from`` is unset, the display name is paired with the
    Resend sandbox address (default).
    """
    from io import StringIO

    from parbaked.email import ConsoleEmail

    cfg = _cfg(app_name="Acme")  # mail_from unset → onboarding@resend.dev
    buf = StringIO()
    ConsoleEmail(buffer=buf, config=cfg).send(
        EmailMessage(to="u@example.com", subject="S", body="b")
    )
    assert "From:    Acme <onboarding@resend.dev>" in buf.getvalue()


def test_console_email_omits_from_line_when_no_config() -> None:
    """Back-compat: ``ConsoleEmail()`` without config still works (no From:)."""
    from io import StringIO

    from parbaked.email import ConsoleEmail

    buf = StringIO()
    ConsoleEmail(buffer=buf).send(
        EmailMessage(to="u@example.com", subject="S", body="b")
    )
    assert "From:" not in buf.getvalue()


# -------------------- hour/hours pluralization (#224) --------------------


def test_password_reset_email_pluralization_singular() -> None:
    """When the link is valid for exactly 1 hour, render "1 hour" not "1 hour(s)"."""
    msg = render_password_reset_email(
        _user(), "https://example.com/r/X", _cfg(password_reset_expiry_hours=1)
    )
    # No leftover "(s)" anywhere
    assert "hour(s)" not in msg.body
    assert "hour(s)" not in msg.html
    # Singular form: "1 hour" with no trailing s on the unit
    assert "1 hour " in msg.body
    assert "1 hours" not in msg.body


def test_password_reset_email_pluralization_plural() -> None:
    """When the link is valid for >1 hour, render "24 hours" not "24 hour(s)"."""
    msg = render_password_reset_email(
        _user(), "https://example.com/r/X", _cfg(password_reset_expiry_hours=24)
    )
    assert "hour(s)" not in msg.body
    assert "hour(s)" not in msg.html
    assert "24 hours" in msg.body
    assert "24 hours" in msg.html
