"""Outbound SMTP email using the Python standard library."""

from __future__ import annotations

import logging
import smtplib
import ssl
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


def _smtp_address(address: str) -> str:
    local, separator, domain = address.rpartition("@")
    if separator and not domain.isascii():
        ascii_domain = idna.encode(domain, uts46=True).decode("ascii")
        return f"{local}@{ascii_domain}"
    return address


class SmtpEmail:
    """Send mail through the configured SMTP server."""

    def __init__(self, config: ParbakedConfig) -> None:
        if not config.smtp_host:
            raise ParbakedConfigError("SmtpEmail requires PARBAKED_SMTP_HOST.")
        self.config = config

    def send(self, message: EmailMessage) -> None:
        """Send plain text with an optional HTML alternative."""
        from_addr = _smtp_address(self.config.effective_mail_from())
        to_addr = _smtp_address(message.to)
        outgoing = MIMEMessage()
        if from_addr.isascii():
            outgoing["From"] = formataddr((self.config.app_name, from_addr))
        else:
            local, _, domain = from_addr.rpartition("@")
            outgoing["From"] = Address(
                display_name=self.config.app_name, username=local, domain=domain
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
                    server.login(self.config.smtp_user, self.config.smtp_pass)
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
