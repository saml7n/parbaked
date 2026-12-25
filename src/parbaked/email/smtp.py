"""Outbound SMTP email using the Python standard library."""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage as MIMEMessage

from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailMessage
from parbaked.exceptions import ParbakedConfigError

logger = logging.getLogger("parbaked.email")


class SmtpEmail:
    """Send mail through the configured SMTP server."""

    def __init__(self, config: ParbakedConfig) -> None:
        if not config.smtp_host:
            raise ParbakedConfigError("SmtpEmail requires PARBAKED_SMTP_HOST.")
        self.config = config

    def send(self, message: EmailMessage) -> None:
        """Send plain text with an optional HTML alternative."""
        outgoing = MIMEMessage()
        outgoing["From"] = self.config.effective_mail_from_header()
        outgoing["To"] = message.to
        outgoing["Subject"] = message.subject
        outgoing.set_content(message.body)
        if message.html:
            outgoing.add_alternative(message.html, subtype="html")

        host, port = self.config.smtp_host, self.config.smtp_port
        implicit_tls = port == 465
        try:
            connection = (
                smtplib.SMTP_SSL(host, port, timeout=30, context=ssl.create_default_context())
                if implicit_tls
                else smtplib.SMTP(host, port, timeout=30)
            )
            with connection as server:
                encrypted = implicit_tls
                if not implicit_tls:
                    server.ehlo_or_helo_if_needed()
                    if port == 587 or server.has_extn("starttls"):
                        server.starttls(context=ssl.create_default_context())
                        encrypted = True
                if self.config.smtp_user or self.config.smtp_pass:
                    if not encrypted:
                        raise smtplib.SMTPNotSupportedError("SMTP authentication requires TLS.")
                    server.login(self.config.smtp_user, self.config.smtp_pass)
                server.send_message(outgoing)
        except (smtplib.SMTPException, OSError) as exc:
            logger.warning("email.send_failed provider=smtp error_type=%s", type(exc).__name__)
            raise

        logger.info("email.sent provider=smtp")
