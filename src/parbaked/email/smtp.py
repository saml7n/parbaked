"""Outbound SMTP email using the Python standard library."""

from __future__ import annotations

import logging
import smtplib
import ssl
from base64 import b64encode
from contextlib import suppress
from email.headerregistry import Address
from email.message import EmailMessage as MIMEMessage
from email.utils import formataddr, formatdate

import idna

from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailMessage
from parbaked.exceptions import ParbakedConfigError

logger = logging.getLogger("parbaked.email")

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
SMTP_SENDER_REQUIRED = "SMTP requires a sender. Set PARBAKED_FROM_EMAIL or PARBAKED_MAIL_FROM."


def _smtp_address(address: str) -> str:
    local, separator, domain = address.rpartition("@")
    if separator and not domain.isascii():
        ascii_domain = idna.encode(domain, uts46=True).decode("ascii")
        return f"{local}@{ascii_domain}"
    return address


def _smtp_login(server: smtplib.SMTP, user: str, password: str) -> None:
    if user.isascii() and password.isascii():
        server.login(user, password)
        return

    server.ehlo_or_helo_if_needed()
    if "PLAIN" not in server.esmtp_features.get("auth", "").upper().split():
        raise smtplib.SMTPNotSupportedError("Unicode SMTP credentials require AUTH PLAIN.")
    encoded = b64encode(f"\0{user}\0{password}".encode()).decode("ascii")
    code, response = server.docmd("AUTH", f"PLAIN {encoded}")
    if code != 235:
        raise smtplib.SMTPAuthenticationError(code, response)


class SmtpEmail:
    """Send mail through the configured SMTP server."""

    def __init__(self, config: ParbakedConfig) -> None:
        if not config.smtp_host:
            raise ParbakedConfigError("SmtpEmail requires PARBAKED_SMTP_HOST.")
        self.config = config

    def send(self, message: EmailMessage) -> None:
        """Send plain text with an optional HTML alternative."""
        sender = self.config.effective_smtp_from()
        if sender is None:
            raise ParbakedConfigError(SMTP_SENDER_REQUIRED)
        from_addr = _smtp_address(sender)
        to_addr = _smtp_address(message.to)
        outgoing = MIMEMessage()
        if from_addr.isascii():
            outgoing["From"] = formataddr((self.config.app_name, from_addr))
        else:
            mailbox = outgoing.policy.header_factory("From", from_addr).addresses[0]
            outgoing["From"] = Address(
                display_name=self.config.app_name, username=mailbox.username, domain=mailbox.domain
            )
        outgoing["To"] = to_addr
        outgoing["Subject"] = message.subject
        outgoing["Date"] = formatdate(localtime=False)
        outgoing.set_content(message.body, cte="quoted-printable")
        if message.html:
            outgoing.add_alternative(message.html, subtype="html", cte="quoted-printable")

        host, port = self.config.smtp_host, self.config.smtp_port
        implicit_tls = port == 465
        try:
            server = (
                smtplib.SMTP_SSL(host, port, timeout=30, context=ssl.create_default_context())
                if implicit_tls
                else smtplib.SMTP(host, port, timeout=30)
            )
            try:
                encrypted = implicit_tls
                if not implicit_tls:
                    server.ehlo_or_helo_if_needed()
                    if server.has_extn("starttls"):
                        server.starttls(context=ssl.create_default_context())
                        encrypted = True
                    elif host.lower() not in _LOOPBACK_HOSTS:
                        raise smtplib.SMTPNotSupportedError(
                            "SMTP server does not support STARTTLS."
                        )
                if self.config.smtp_user or self.config.smtp_pass:
                    if not encrypted:
                        raise smtplib.SMTPNotSupportedError("SMTP authentication requires TLS.")
                    _smtp_login(server, self.config.smtp_user, self.config.smtp_pass)
                server.send_message(outgoing, from_addr=from_addr, to_addrs=[to_addr])
                with suppress(smtplib.SMTPException, OSError):
                    server.quit()
            finally:
                with suppress(OSError):
                    server.close()
        except (smtplib.SMTPException, OSError) as exc:
            logger.warning("email.send_failed provider=smtp error_type=%s", type(exc).__name__)
            raise

        logger.info("email.sent provider=smtp")
