"""Mocked SMTP delivery, app wiring, and status regression tests."""

from __future__ import annotations

import json
import logging
import smtplib
import ssl
from base64 import b64decode
from email.utils import parsedate_tz
from pathlib import Path
from unittest.mock import MagicMock, call

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from typer.testing import CliRunner

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.service import safe_send
from parbaked.cli._db import make_email_transport
from parbaked.cli.main import app as cli_app
from parbaked.eject import _render_env_example
from parbaked.email import ConsoleEmail, EmailMessage, EmailTransport, ResendEmail, SmtpEmail
from parbaked.exceptions import ParbakedConfigError
from parbaked.operations.doctor import run_doctor
from parbaked.operations.email_status import EmailStatus, email_status_dict, get_email_status

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")

HOST = "smtp.example.com"
PASSWORD = "test-only-smtp-password"
SENDER = "sender@example.com"
MESSAGE = EmailMessage("recipient@example.com", "A subject", "Private SMTP body")


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    connections = MagicMock()
    monkeypatch.setattr(smtplib, "SMTP", connections.smtp)
    monkeypatch.setattr(smtplib, "SMTP_SSL", connections.smtp_ssl)
    for connection in (connections.smtp, connections.smtp_ssl):
        connection.return_value.has_extn.return_value = True
    return connections


def test_transport_requires_hostname(smtp: MagicMock) -> None:
    config = ParbakedConfig()
    assert config.smtp_port == 587
    assert not config.email_enabled
    with pytest.raises(ParbakedConfigError, match="PARBAKED_SMTP_HOST"):
        SmtpEmail(config)
    assert smtp.mock_calls == []


@pytest.mark.parametrize("port", ["0", "65536", "not-a-port"])
def test_smtp_port_validation(monkeypatch: pytest.MonkeyPatch, port: str) -> None:
    monkeypatch.setenv("PARBAKED_SMTP_PORT", port)
    with pytest.raises(ValidationError, match="smtp_port"):
        ParbakedConfig()


@pytest.mark.parametrize("port", ["", "   ", None])
def test_blank_smtp_port_does_not_break_resend_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, port: str | None
) -> None:
    monkeypatch.setenv("PARBAKED_RESEND_KEY", "re_test")
    if port is None:
        config = ParbakedConfig(smtp_port=None)
    else:
        monkeypatch.setenv("PARBAKED_SMTP_PORT", port)
        config = ParbakedConfig()
    runtime = Parbaked(
        FastAPI(),
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'resend.db'}",
        banner=False,
    )
    assert isinstance(runtime.email, ResendEmail)
    assert config.smtp_port == 587


def test_smtp_env_and_eject(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in {
        "SMTP_HOST": HOST,
        "SMTP_PORT": "2525",
        "SMTP_USER": "smtp-user",
        "SMTP_PASS": PASSWORD,
        "FROM_EMAIL": SENDER,
    }.items():
        monkeypatch.setenv(f"PARBAKED_{key}", value)
    config = ParbakedConfig()
    assert config.smtp_host == HOST
    assert config.smtp_port == 2525
    assert config.smtp_user == "smtp-user"
    assert config.smtp_pass == PASSWORD
    assert config.effective_mail_from() == SENDER
    assert config.email_enabled
    assert "smtp-user" not in repr(config)
    assert PASSWORD not in repr(config)
    exported = _render_env_example(config)
    assert f"PARBAKED_SMTP_HOST={HOST}" in exported
    assert "PARBAKED_SMTP_USER=  # secret" in exported
    assert "smtp-user" not in exported
    assert "PARBAKED_SMTP_PASS=  # secret" in exported
    assert PASSWORD not in exported


def test_starttls_with_plain_text_and_auth(
    smtp: MagicMock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PARBAKED_FROM_EMAIL", SENDER)
    transport = SmtpEmail(
        ParbakedConfig(
            app_name="SMTP example", smtp_host=HOST, smtp_user="smtp-user", smtp_pass=PASSWORD
        )
    )
    assert isinstance(transport, EmailTransport)
    with caplog.at_level(logging.INFO, logger="parbaked.email"):
        transport.send(MESSAGE)

    smtp.smtp.assert_called_once_with(HOST, 587, timeout=30)
    smtp.smtp_ssl.assert_not_called()
    server = smtp.smtp.return_value
    outgoing = server.send_message.call_args.args[0]
    assert outgoing["From"] == f"SMTP example <{SENDER}>"
    assert outgoing["To"] == MESSAGE.to
    assert outgoing["Subject"] == MESSAGE.subject
    assert not outgoing.is_multipart()
    assert outgoing.get_content() == f"{MESSAGE.body}\n"
    context = server.starttls.call_args.kwargs["context"]
    assert context.check_hostname
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert server.method_calls == [
        call.ehlo_or_helo_if_needed(),
        call.has_extn("starttls"),
        call.starttls(context=context),
        call.login("smtp-user", PASSWORD),
        call.send_message(outgoing, from_addr=SENDER, to_addrs=[MESSAGE.to]),
        call.quit(),
        call.close(),
    ]
    assert (logging.INFO, "email.sent provider=smtp") in [
        (record.levelno, record.message) for record in caplog.records
    ]
    assert MESSAGE.body not in caplog.text
    assert PASSWORD not in caplog.text


def test_implicit_tls_with_html_and_no_auth(
    smtp: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PARBAKED_FROM_EMAIL", SENDER)
    monkeypatch.setenv("PARBAKED_MAIL_FROM", "override@example.com")
    transport = SmtpEmail(ParbakedConfig(smtp_host=HOST, smtp_port=465))
    html = "<p>Something for HTML clients</p>"
    transport.send(EmailMessage(MESSAGE.to, MESSAGE.subject, MESSAGE.body, html))

    smtp.smtp.assert_not_called()
    context = smtp.smtp_ssl.call_args.kwargs["context"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    smtp.smtp_ssl.assert_called_once_with(HOST, 465, timeout=30, context=context)
    server = smtp.smtp_ssl.return_value
    server.starttls.assert_not_called()
    server.login.assert_not_called()
    outgoing = server.send_message.call_args.args[0]
    assert outgoing["From"].addresses[0].addr_spec == "override@example.com"
    assert outgoing.get_content_type() == "multipart/alternative"
    plain_part, html_part = outgoing.iter_parts()
    assert (plain_part.get_content_type(), plain_part.get_content()) == (
        "text/plain",
        f"{MESSAGE.body}\n",
    )
    assert (html_part.get_content_type(), html_part.get_content()) == ("text/html", f"{html}\n")


@pytest.mark.parametrize(("user", "password"), [("user", "päss"), ("üser", "password")])
def test_authenticates_unicode_credentials_over_tls(
    smtp: MagicMock, user: str, password: str
) -> None:
    server = smtp.smtp.return_value
    server.esmtp_features = {"auth": "LOGIN PLAIN"}
    server.docmd.return_value = (235, b"Authenticated")
    SmtpEmail(
        ParbakedConfig(smtp_host=HOST, from_email=SENDER, smtp_user=user, smtp_pass=password)
    ).send(MESSAGE)
    command, data = server.docmd.call_args.args
    mechanism, encoded = data.split()
    assert (command, mechanism) == ("AUTH", "PLAIN")
    assert b64decode(encoded).decode("utf-8") == f"\0{user}\0{password}"
    assert [entry[0] for entry in server.method_calls] == [
        "ehlo_or_helo_if_needed",
        "has_extn",
        "starttls",
        "ehlo_or_helo_if_needed",
        "docmd",
        "send_message",
        "quit",
        "close",
    ]
    server.login.assert_not_called()


@pytest.mark.parametrize("advertises_plain", [True, False])
def test_failed_unicode_auth_does_not_send(
    smtp: MagicMock, caplog: pytest.LogCaptureFixture, advertises_plain: bool
) -> None:
    server = smtp.smtp_ssl.return_value
    server.esmtp_features = {"auth": "PLAIN" if advertises_plain else "LOGIN"}
    server.docmd.return_value = (535, b"Rejected")
    password = "pässword"
    transport = SmtpEmail(
        ParbakedConfig(smtp_host=HOST, smtp_port=465, from_email=SENDER, smtp_pass=password)
    )
    error = smtplib.SMTPAuthenticationError if advertises_plain else smtplib.SMTPNotSupportedError
    with pytest.raises(error):
        transport.send(MESSAGE)
    assert server.docmd.called is advertises_plain
    server.send_message.assert_not_called()
    server.close.assert_called_once_with()
    assert "email.send_failed provider=smtp" in caplog.text
    assert password not in caplog.text


@pytest.mark.parametrize(
    ("host", "advertises_starttls"),
    [(HOST, True), ("LOCALHOST", False), ("127.0.0.1", False), ("::1", False)],
)
def test_custom_port_without_credentials(
    smtp: MagicMock, host: str, advertises_starttls: bool
) -> None:
    server = smtp.smtp.return_value
    server.has_extn.return_value = advertises_starttls
    SmtpEmail(ParbakedConfig(smtp_host=host, smtp_port=2525, from_email=SENDER)).send(MESSAGE)
    smtp.smtp.assert_called_once_with(host, 2525, timeout=30)
    server.has_extn.assert_called_once_with("starttls")
    assert server.starttls.called is advertises_starttls
    server.login.assert_not_called()
    server.send_message.assert_called_once()


@pytest.mark.parametrize("port", [587, 2525])
def test_remote_relay_without_starttls_is_rejected(smtp: MagicMock, port: int) -> None:
    server = smtp.smtp.return_value
    server.has_extn.return_value = False
    transport = SmtpEmail(ParbakedConfig(smtp_host=HOST, smtp_port=port, from_email=SENDER))
    with pytest.raises(smtplib.SMTPNotSupportedError, match="does not support STARTTLS"):
        transport.send(MESSAGE)
    server.starttls.assert_not_called()
    server.login.assert_not_called()
    server.send_message.assert_not_called()
    server.close.assert_called_once_with()


def test_does_not_send_credentials_without_tls(smtp: MagicMock) -> None:
    server = smtp.smtp.return_value
    server.has_extn.return_value = False
    transport = SmtpEmail(
        ParbakedConfig(smtp_host="localhost", smtp_port=2525, from_email=SENDER, smtp_pass=PASSWORD)
    )
    with pytest.raises(smtplib.SMTPNotSupportedError, match="requires TLS"):
        transport.send(MESSAGE)
    server.login.assert_not_called()
    server.send_message.assert_not_called()


def test_does_not_fall_back_if_starttls_fails(smtp: MagicMock) -> None:
    server = smtp.smtp.return_value
    server.starttls.side_effect = smtplib.SMTPNotSupportedError("STARTTLS unavailable")
    transport = SmtpEmail(ParbakedConfig(smtp_host=HOST, from_email=SENDER))
    with pytest.raises(smtplib.SMTPNotSupportedError):
        transport.send(MESSAGE)
    server.send_message.assert_not_called()


@pytest.mark.parametrize("error_type", [smtplib.SMTPException, OSError])
def test_send_failure_is_logged_without_sensitive_details(
    smtp: MagicMock, caplog: pytest.LogCaptureFixture, error_type: type[OSError]
) -> None:
    server = smtp.smtp.return_value
    failure = error_type(f"{PASSWORD} {MESSAGE.body}")
    server.send_message.side_effect = failure
    transport = SmtpEmail(ParbakedConfig(smtp_host=HOST, from_email=SENDER, smtp_pass=PASSWORD))
    with pytest.raises(error_type) as exc:
        transport.send(MESSAGE)
    assert exc.value is failure
    server.close.assert_called_once_with()
    assert (
        logging.WARNING,
        f"email.send_failed provider=smtp error_type={error_type.__name__}",
    ) in [(record.levelno, record.message) for record in caplog.records]
    assert PASSWORD not in caplog.text
    assert MESSAGE.body not in caplog.text


def test_safe_send_does_not_log_smtp_replies(
    smtp: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    server = smtp.smtp.return_value
    server.send_message.side_effect = smtplib.SMTPDataError(
        554, f"{PASSWORD} {MESSAGE.body}".encode()
    )
    assert not safe_send(SmtpEmail(ParbakedConfig(smtp_host=HOST, from_email=SENDER)), MESSAGE)
    assert "Email send failed: SMTPDataError" in caplog.text
    assert PASSWORD not in caplog.text
    assert MESSAGE.body not in caplog.text


def test_smtp_address_headers_envelope_and_date(smtp: MagicMock) -> None:
    app_name = 'Tea, "Coffee"; & More'
    transport = SmtpEmail(
        ParbakedConfig(app_name=app_name, smtp_host=HOST, from_email="sender@bücher.example")
    )
    transport.send(EmailMessage("recipient@café.example", MESSAGE.subject, MESSAGE.body))
    sent = smtp.smtp.return_value.send_message.call_args
    outgoing = sent.args[0]
    from_addr = "sender@xn--bcher-kva.example"
    to_addr = "recipient@xn--caf-dma.example"
    assert outgoing["From"].addresses[0].display_name == app_name
    assert outgoing["From"].addresses[0].addr_spec == from_addr
    assert outgoing["To"].addresses[0].addr_spec == to_addr
    assert sent.kwargs == {"from_addr": from_addr, "to_addrs": [to_addr]}
    date = parsedate_tz(str(outgoing["Date"]))
    assert date is not None and date[-1] == 0


@pytest.mark.parametrize(
    "address", ["müller@example.com", '"müller x"@example.org', r'"müller \"x\""@example.org']
)
def test_smtp_preserves_international_local_parts(smtp: MagicMock, address: str) -> None:
    SmtpEmail(ParbakedConfig(app_name="Café", smtp_host=HOST, from_email=address)).send(MESSAGE)
    sent = smtp.smtp.return_value.send_message.call_args
    assert sent.args[0]["From"].addresses[0].addr_spec == address
    assert sent.args[0]["From"].addresses[0].display_name == "Café"
    assert sent.kwargs["from_addr"] == address


@pytest.mark.parametrize("sender", ['"ops,alerts"@example.com', '"ops<alerts>"@example.com'])
def test_smtp_accepts_punctuation_in_quoted_sender_local_part(smtp: MagicMock, sender: str) -> None:
    config = ParbakedConfig(smtp_host=HOST, mail_from=sender)
    SmtpEmail(config).send(MESSAGE)
    sent = smtp.smtp.return_value.send_message.call_args
    assert sent.kwargs["from_addr"] == sender
    assert sent.args[0]["From"].addresses[0].addr_spec == sender


def test_email_test_explicit_sender_overrides_invalid_dotenv_sender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')
    (tmp_path / ".env").write_text(
        'PARBAKED_RESEND_KEY=re_from_dotenv\nPARBAKED_MAIL_FROM="Spoof <sender@example.com>"\n'
    )
    post_json = MagicMock(return_value=b'{"id":"abc"}')
    monkeypatch.setattr("parbaked.cli.email.post_json", post_json)
    args = ["email", "test", "you@example.com"]
    runner = CliRunner()
    rejected = runner.invoke(cli_app, args)
    assert rejected.exit_code == 1, rejected.output
    assert "PARBAKED_MAIL_FROM" in rejected.output
    post_json.assert_not_called()

    accepted = runner.invoke(cli_app, [*args, "--from", "valid@example.com"])
    assert accepted.exit_code == 0, accepted.output
    post_json.assert_called_once()
    assert post_json.call_args.args[1]["from"] == "valid@example.com"


@pytest.mark.parametrize("domain", ["straße.example.com", "xn--strae-oqa.example.com"])
def test_signup_sends_to_idna2008_domain(tmp_path: Path, smtp: MagicMock, domain: str) -> None:
    app = FastAPI()
    Parbaked(
        app,
        config=ParbakedConfig(smtp_host=HOST, from_email=f"sender@{domain}"),
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'signup.db'}",
        banner=False,
    )
    with TestClient(app) as client:
        response = client.post(
            "/auth/signup",
            json={
                "email": f"user@{domain}",
                "name": "User",
                "password": "longenoughpassword",
            },
        )

    assert response.status_code == 201, response.text
    assert response.json()["email_sent"] is True
    server = smtp.smtp.return_value
    server.send_message.assert_called_once()
    sent = server.send_message.call_args
    outgoing = sent.args[0]
    to_addr = "user@xn--strae-oqa.example.com"
    from_addr = "sender@xn--strae-oqa.example.com"
    assert outgoing["To"].addresses[0].addr_spec == to_addr
    assert outgoing["From"].addresses[0].addr_spec == from_addr
    assert sent.kwargs == {"from_addr": from_addr, "to_addrs": [to_addr]}


def test_unicode_body_and_html_are_seven_bit_safe(smtp: MagicMock) -> None:
    body, html = "Café 🍵", "<p>Café 🍵</p>"
    transport = SmtpEmail(ParbakedConfig(smtp_host=HOST, from_email=SENDER))
    transport.send(EmailMessage(MESSAGE.to, MESSAGE.subject, body, html))

    outgoing = smtp.smtp.return_value.send_message.call_args.args[0]
    assert outgoing.as_bytes().isascii()
    plain_part, html_part = outgoing.iter_parts()
    assert plain_part["Content-Transfer-Encoding"] == "quoted-printable"
    assert html_part["Content-Transfer-Encoding"] == "quoted-printable"
    assert plain_part.get_content() == f"{body}\n"
    assert html_part.get_content() == f"{html}\n"


@pytest.mark.parametrize("error", [smtplib.SMTPResponseException(421, b"closing"), OSError()])
def test_failed_quit_or_close_does_not_undo_accepted_mail(
    smtp: MagicMock, caplog: pytest.LogCaptureFixture, error: OSError
) -> None:
    server = smtp.smtp.return_value
    server.quit.side_effect = error
    server.close.side_effect = OSError()
    with caplog.at_level(logging.INFO, logger="parbaked.email"):
        SmtpEmail(ParbakedConfig(smtp_host=HOST, from_email=SENDER)).send(MESSAGE)
    server.send_message.assert_called_once()
    server.quit.assert_called_once_with()
    server.close.assert_called_once_with()
    assert [entry[0] for entry in server.method_calls[-3:]] == [
        "send_message",
        "quit",
        "close",
    ]
    assert "email.sent provider=smtp" in caplog.messages
    assert "email.send_failed" not in caplog.text


def test_production_doctor_recognises_smtp(tmp_path: Path, smtp: MagicMock) -> None:
    config = ParbakedConfig(
        env="production",
        app_url="https://app.example.com",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 48,
        smtp_host=HOST,
        from_email=SENDER,
    )
    report = run_doctor(config, tmp_path)
    check = next(check for check in report.checks if check.name == "email")
    assert check.status == "pass"
    assert check.detail["mode"] == "smtp"
    assert smtp.mock_calls == []


@pytest.mark.parametrize(
    ("resend_key", "smtp_host", "expected"),
    [("", "", ConsoleEmail), ("", HOST, SmtpEmail), ("re_test", HOST, ResendEmail)],
)
def test_transport_selection(
    tmp_path: Path,
    smtp: MagicMock,
    resend_key: str,
    smtp_host: str,
    expected: type[EmailTransport],
) -> None:
    config = ParbakedConfig(resend_key=resend_key, smtp_host=smtp_host, from_email=SENDER)
    options = {
        "config": config,
        "secrets_file": tmp_path / ".parbaked.json",
        "database_url": f"sqlite:///{tmp_path / 'smtp.db'}",
        "banner": False,
    }
    assert isinstance(Parbaked(FastAPI(), **options).email, expected)
    assert isinstance(make_email_transport(config), expected)
    explicit = MagicMock(spec=EmailTransport)
    assert Parbaked(FastAPI(), email=explicit, **options).email is explicit
    assert smtp.mock_calls == []


@pytest.mark.parametrize("sender_field", ["from_email", "mail_from"])
def test_production_boot_and_banner(
    tmp_path: Path,
    smtp: MagicMock,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    sender_field: str,
) -> None:
    config = ParbakedConfig(
        env="production",
        app_url="https://app.example.com",
        admin_email="admin@example.com",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 48,
        smtp_host=HOST,
        smtp_pass=PASSWORD,
        **{sender_field: SENDER},
    )
    with caplog.at_level(logging.INFO, logger="parbaked.email"):
        runtime = Parbaked(
            FastAPI(),
            config=config,
            secrets_file=tmp_path / ".parbaked.json",
            database_url=f"sqlite:///{tmp_path / 'smtp.db'}",
        )
    assert isinstance(runtime.email, SmtpEmail)
    assert caplog.messages.count(f"SMTP transport active, sending from {SENDER}") == 1
    banner = capsys.readouterr().out
    assert f"SMTP → {SENDER}" in banner
    assert PASSWORD not in banner + caplog.text
    assert smtp.mock_calls == []


@pytest.mark.parametrize("env", ["production", "development"])
def test_boot_without_smtp_sender(
    tmp_path: Path, smtp: MagicMock, caplog: pytest.LogCaptureFixture, env: str
) -> None:
    config = ParbakedConfig(
        env=env,
        app_url="https://app.example.com",
        admin_email="admin@example.com",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 48,
        smtp_host=HOST,
    )
    options = {
        "config": config,
        "secrets_file": tmp_path / ".parbaked.json",
        "database_url": f"sqlite:///{tmp_path / 'smtp.db'}",
        "banner": False,
    }
    hint = "Set PARBAKED_FROM_EMAIL or PARBAKED_MAIL_FROM"
    if env == "production":
        with pytest.raises(RuntimeError, match=f"production.*{hint}"):
            Parbaked(FastAPI(), **options)
    else:
        assert isinstance(Parbaked(FastAPI(), **options).email, SmtpEmail)
        assert hint in caplog.text
    assert smtp.mock_calls == []


def test_email_status_smtp_and_resend_precedence() -> None:
    settings = {"smtp_host": HOST, "from_email": SENDER, "smtp_pass": PASSWORD}
    config = ParbakedConfig(**settings)
    assert get_email_status(config) == EmailStatus(
        enabled=True,
        mode="smtp",
        transport="SMTP",
        sender=SENDER,
        sandbox_sender=False,
        key_configured=False,
        admin_email=None,
    )
    assert email_status_dict(config) == {
        "ok": True,
        "enabled": True,
        "mode": "smtp",
        "transport": "SMTP",
        "from": SENDER,
        "sandbox_sender": False,
        "key_configured": False,
        "admin_email": None,
    }
    resend = get_email_status(ParbakedConfig(**settings, resend_key="re_test"))
    assert resend.mode == "resend" and resend.key_configured and resend.sender == SENDER


@pytest.mark.parametrize("from_email", ["", "   ", "onboarding@resend.dev"])
def test_smtp_requires_sender_for_delivery_and_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, smtp: MagicMock, from_email: str
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "Example"\n')
    monkeypatch.setenv("PARBAKED_SMTP_HOST", HOST)
    monkeypatch.setenv("PARBAKED_FROM_EMAIL", from_email)
    config = ParbakedConfig()
    with pytest.raises(ParbakedConfigError, match="PARBAKED_FROM_EMAIL"):
        SmtpEmail(config).send(MESSAGE)

    status = get_email_status(config)
    assert status.mode == "smtp"
    assert status.sender is None and not status.sandbox_sender
    check = next(c for c in run_doctor(config, tmp_path).checks if c.name == "email")
    assert check.status == "warn"
    assert "PARBAKED_FROM_EMAIL" in check.message

    runner = CliRunner()
    human = runner.invoke(cli_app, ["email", "status"])
    structured = runner.invoke(cli_app, ["email", "status", "--json"])
    for result in (human, structured):
        assert result.exit_code == 0, result.output
        assert "PARBAKED_FROM_EMAIL" in result.output
        assert "onboarding@resend.dev" not in result.output
        assert "configured for real delivery" not in result.output
    assert json.loads(structured.stdout)["from"] is None
    assert smtp.mock_calls == []


@pytest.mark.parametrize("source", ["PARBAKED_MAIL_FROM", "PARBAKED_FROM_EMAIL", "toml"])
def test_invalid_sender_is_rejected_by_config_status_and_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_SMTP_HOST", HOST)
    non_bare_sender = "Display Name <sender@example.com>"
    project = tmp_path / "parbaked.toml"
    project.write_text('app_name = "Example"\n', encoding="utf-8")
    if source == "toml":
        project.write_text(f'app_name = "Example"\nmail_from = "{non_bare_sender}"\n')
    else:
        monkeypatch.setenv(source, non_bare_sender)
    field = "from_email" if source == "PARBAKED_FROM_EMAIL" else "mail_from"

    with pytest.raises(ValidationError, match="bare email address") as error:
        ParbakedConfig()
    assert error.value.errors()[0]["loc"] == (field,)

    for command in (["email", "status"], ["doctor"]):
        human = CliRunner().invoke(cli_app, command)
        structured = CliRunner().invoke(cli_app, [*command, "--json"])
        assert human.exit_code == structured.exit_code == 1
        assert "bare email address" in human.output
        payload = json.loads(structured.stdout)
        assert payload["ok"] is False
        assert f"PARBAKED_{field.upper()}" in payload["error"]
        assert "bare email address" in payload["error"]


@pytest.mark.parametrize("field", ["mail_from", "from_email"])
@pytest.mark.parametrize(
    "sender",
    [
        "Display Name <sender@example.com>",
        "<sender@example.com>",
        "not-an-email",
        "sender..name@app.local",
        "sender @app.local",
        "sender@-app.local",
        "sender@[127.0.0.999]",
        "sender@app.local,other@app.local",
        "sender@app.local\n",
    ],
)
def test_sender_is_validated_at_header_and_smtp_boundaries(
    smtp: MagicMock, field: str, sender: str
) -> None:
    config = ParbakedConfig(smtp_host=HOST, from_email=SENDER)
    assert config.effective_mail_from_header() == f"{config.app_name} <{SENDER}>"
    config = config.model_copy(update={field: sender})
    with pytest.raises(ParbakedConfigError, match="bare email address"):
        config.effective_mail_from_header()
    with pytest.raises(ParbakedConfigError, match="bare email address"):
        SmtpEmail(config).send(MESSAGE)
    assert smtp.mock_calls == []


@pytest.mark.parametrize(
    "sender",
    ["noreply@app.local", "noreply@[127.0.0.1]", "noreply@[IPv6:::1]", "ops@mx--relay.example"],
)
def test_private_bare_sender_overrides_invalid_fallback(
    monkeypatch: pytest.MonkeyPatch, smtp: MagicMock, sender: str
) -> None:
    monkeypatch.setenv("PARBAKED_MAIL_FROM", sender)
    monkeypatch.setenv("PARBAKED_FROM_EMAIL", "Display Name <sender@example.com>")
    config = ParbakedConfig(smtp_host=HOST)
    assert config.effective_mail_from_header() == f"{config.app_name} <{sender}>"
    assert get_email_status(config).sender == sender
    SmtpEmail(config).send(MESSAGE)
    sent = smtp.smtp.return_value.send_message.call_args
    assert sent.kwargs["from_addr"] == sender
    assert sent.args[0]["From"].addresses[0].addr_spec == sender


@pytest.mark.parametrize("source", ["environment", ".env", "custom.env", "toml", None])
def test_resend_setup_reports_configured_sender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str | None
) -> None:
    monkeypatch.chdir(tmp_path)
    project = tmp_path / "parbaked.toml"
    project.write_text('app_name = "Example"\n')
    args = ["email", "setup", "--key", "re_test"]
    if source == "environment":
        monkeypatch.setenv("PARBAKED_FROM_EMAIL", SENDER)
    elif source == "toml":
        project.write_text(f'mail_from = "{SENDER}"\n')
    elif source:
        (tmp_path / source).write_text(f"PARBAKED_FROM_EMAIL={SENDER}\n")
        args += ["--env-file", source]

    result = CliRunner().invoke(cli_app, args)
    assert result.exit_code == 0, result.output
    if source is None:
        assert "using Resend's sandbox sender: onboarding@resend.dev" in result.output
    else:
        assert f"Using configured sender: {SENDER}" in result.output
        assert "sandbox sender" not in result.output


@pytest.mark.parametrize("as_json", [False, True])
def test_resend_setup_rejects_invalid_retained_sender_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, as_json: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "Example"\n')
    env_file = tmp_path / ".env"
    existing = 'PARBAKED_MAIL_FROM="Spoof <sender@example.com>"\n'
    env_file.write_text(existing)
    runner = CliRunner()
    args = ["email", "setup", "--key", "re_test"]
    if as_json:
        args.append("--json")

    rejected = runner.invoke(cli_app, args)
    assert rejected.exit_code == 1, rejected.output
    if as_json:
        assert rejected.stdout == ""
        payload = json.loads(rejected.stderr)
        assert payload["ok"] is False
        message = payload["error"]
    else:
        message = rejected.output
    assert "PARBAKED_MAIL_FROM" in message
    assert "bare email address" in message
    assert env_file.read_text() == existing

    accepted = runner.invoke(cli_app, [*args, "--from", SENDER])
    assert accepted.exit_code == 0, accepted.output
    assert ParbakedConfig().effective_mail_from() == SENDER


def test_resend_setup_does_not_require_production_runtime_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(f'env = "production"\nmail_from = "{SENDER}"\n')
    result = CliRunner().invoke(cli_app, ["email", "setup", "--key", "re_test"])
    assert result.exit_code == 0, result.output
    assert f"Using configured sender: {SENDER}" in result.output
    assert (tmp_path / ".env").read_text() == "PARBAKED_RESEND_KEY=re_test\n"


def test_smtp_status_on_cli_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, smtp: MagicMock
) -> None:
    from parbaked.mcp.server import tool_email_setup_status, tool_status

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "Example"\n')
    monkeypatch.setenv("PARBAKED_SMTP_HOST", HOST)
    monkeypatch.setenv("PARBAKED_SMTP_PASS", PASSWORD)
    monkeypatch.setenv("PARBAKED_FROM_EMAIL", SENDER)
    runner = CliRunner()
    human = runner.invoke(cli_app, ["email", "status"])
    structured = runner.invoke(cli_app, ["email", "status", "--json"])
    summary = runner.invoke(cli_app, ["status"])
    for result in (human, structured, summary):
        assert result.exit_code == 0, result.output
        assert PASSWORD not in result.output
        assert SENDER in result.output
    assert "SMTP" in human.output
    assert "Resend key" not in human.output
    assert "smtp" in summary.output
    assert (
        json.loads(structured.stdout)
        == tool_email_setup_status()
        == email_status_dict(ParbakedConfig())
    )
    assert tool_status()["email"] == {"mode": "smtp", "from": SENDER, "admin_email": None}
    assert smtp.mock_calls == []
