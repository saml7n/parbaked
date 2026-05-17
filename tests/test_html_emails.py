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
    cfg = _cfg(app_name="Foo & Bar <Beta>")
    msg = render_user_verify_email(_user(), "https://example.com/v/X", cfg)
    assert "Foo & Bar <Beta>" in msg.body
    assert "Foo &amp; Bar &lt;Beta&gt;" in msg.html
