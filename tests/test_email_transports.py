"""Tests for the HTTP-API email transports (Resend, SendGrid).

We mock the underlying HTTP call rather than hitting the real APIs.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from parbaked import ParbakedConfig
from parbaked.email import HTTPEmailError, ResendEmail, SendGridEmail
from parbaked.email.base import EmailMessage


def _cfg(**over) -> ParbakedConfig:
    defaults = {
        "admin_email": "a@example.com",
        "jwt_secret": "x" * 32,
        "approval_token_secret": "x" * 32,
        "smtp_from": "from@example.com",
    }
    defaults.update(over)
    return ParbakedConfig(**defaults)


_MSG = EmailMessage(to="user@example.com", subject="Hi", body="hello there")


# -------------------- Resend --------------------


def test_resend_requires_api_key() -> None:
    with pytest.raises(ValueError, match="PARBAKED_RESEND_API_KEY"):
        ResendEmail(_cfg(resend_api_key=""))


def test_resend_requires_from_address() -> None:
    with pytest.raises(ValueError, match="PARBAKED_SMTP_FROM"):
        ResendEmail(_cfg(resend_api_key="re_test", smtp_from="", smtp_user=""))


def test_resend_posts_to_correct_endpoint_with_bearer() -> None:
    cfg = _cfg(resend_api_key="re_secret")
    with patch("parbaked.email.resend.post_json") as mock_post:
        mock_post.return_value = b'{"id": "abc"}'
        ResendEmail(cfg).send(_MSG)
    args, kwargs = mock_post.call_args
    assert args[0] == "https://api.resend.com/emails"
    assert args[1] == {
        "from": "from@example.com",
        "to": ["user@example.com"],
        "subject": "Hi",
        "text": "hello there",
    }
    assert kwargs["headers"] == {"Authorization": "Bearer re_secret"}


def test_resend_bubbles_http_errors() -> None:
    cfg = _cfg(resend_api_key="re_secret")
    with (
        patch("parbaked.email.resend.post_json", side_effect=HTTPEmailError("400 bad sender")),
        pytest.raises(HTTPEmailError),
    ):
        ResendEmail(cfg).send(_MSG)


# -------------------- SendGrid --------------------


def test_sendgrid_requires_api_key() -> None:
    with pytest.raises(ValueError, match="PARBAKED_SENDGRID_API_KEY"):
        SendGridEmail(_cfg(sendgrid_api_key=""))


def test_sendgrid_posts_to_correct_endpoint_with_bearer() -> None:
    cfg = _cfg(sendgrid_api_key="SG.test")
    with patch("parbaked.email.sendgrid.post_json") as mock_post:
        mock_post.return_value = b""
        SendGridEmail(cfg).send(_MSG)
    args, kwargs = mock_post.call_args
    assert args[0] == "https://api.sendgrid.com/v3/mail/send"
    # SendGrid's payload shape is more nested
    payload = args[1]
    assert payload["personalizations"][0]["to"][0]["email"] == "user@example.com"
    assert payload["from"] == {"email": "from@example.com"}
    assert payload["subject"] == "Hi"
    assert payload["content"][0]["value"] == "hello there"
    assert kwargs["headers"] == {"Authorization": "Bearer SG.test"}


# -------------------- transport selection --------------------


def test_parbaked_auto_selects_resend_from_env(monkeypatch, tmp_path) -> None:
    from fastapi import FastAPI

    from parbaked import Parbaked

    app = FastAPI()
    pb = Parbaked(
        app,
        config=_cfg(email_transport="resend", resend_api_key="re_test"),
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        secrets_file=tmp_path / ".parbaked.json",
        banner=False,
    )
    assert isinstance(pb.email, ResendEmail)


def test_parbaked_auto_selects_sendgrid_from_env(tmp_path) -> None:
    from fastapi import FastAPI

    from parbaked import Parbaked

    app = FastAPI()
    pb = Parbaked(
        app,
        config=_cfg(email_transport="sendgrid", sendgrid_api_key="SG.test"),
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        secrets_file=tmp_path / ".parbaked.json",
        banner=False,
    )
    assert isinstance(pb.email, SendGridEmail)


def test_invalid_transport_value_rejected_by_pydantic() -> None:
    with pytest.raises(Exception):  # noqa: B017,PT011 — pydantic ValidationError
        _cfg(email_transport="mailgun")  # not in the Literal


# -------------------- _http helper --------------------


def test_http_helper_raises_on_500() -> None:
    """Smoke test the urllib wrapper. We can't easily hit a real 500 in unit
    tests, but the error path is small enough to exercise via mocking."""
    import urllib.error

    from parbaked.email._http import post_json

    err = urllib.error.HTTPError(
        "http://x", 500, "Internal Server Error", {}, fp=None  # type: ignore[arg-type]
    )
    err.read = lambda: b'{"error":"boom"}'  # type: ignore[assignment]

    with (
        patch("urllib.request.urlopen", side_effect=err),
        pytest.raises(HTTPEmailError, match="500"),
    ):
        post_json("http://x", {}, headers={})
