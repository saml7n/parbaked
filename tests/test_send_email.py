from __future__ import annotations

import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from parbaked import create_app, runtime, send_email
from parbaked.email.base import EmailMessage


class RecordingEmail:
    def __init__(self) -> None:
        self.messages: list[EmailMessage] = []

    def send(self, message: EmailMessage) -> None:
        self.messages.append(message)


@pytest.fixture
def make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(runtime, "_active", None)

    def build(name: str, email: RecordingEmail):
        project = tmp_path / name
        project.mkdir()
        return create_app(
            config_path=project,
            email=email,
            secrets_file=project / ".parbaked.json",
            database_url=f"sqlite:///{project / 'test.db'}",
            admin_password="testadmin",
            banner=False,
        )

    return build


def test_send_email_uses_active_transport(make_app) -> None:
    email = RecordingEmail()
    make_app("active", email)

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        send_email("alice@example.com", "Welcome", "Hello!")

    assert email.messages == [EmailMessage("alice@example.com", "Welcome", "Hello!")]


def test_send_email_uses_request_app_transport_with_html(make_app) -> None:
    email_a = RecordingEmail()
    email_b = RecordingEmail()
    app_a = make_app("first", email_a)
    make_app("second", email_b)

    @app_a.post("/test-send-email")
    def send_from_route(request: Request) -> None:
        send_email("alice@example.com", "Welcome", "Hello!", html="<p>Hello!</p>", request=request)

    assert TestClient(app_a).post("/test-send-email").status_code == 200
    assert email_a.messages == [
        EmailMessage("alice@example.com", "Welcome", "Hello!", "<p>Hello!</p>")
    ]
    assert email_b.messages == []


def test_send_email_without_active_app_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "_active", None)

    with pytest.raises(RuntimeError, match="no active instance"):
        send_email("alice@example.com", "Welcome", "Hello!")


def test_send_email_without_email_transport_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "_active", SimpleNamespace())

    with pytest.raises(RuntimeError, match="no email transport configured"):
        send_email("alice@example.com", "Welcome", "Hello!")
