"""SMTP email transport.

Reads connection details from :class:`ParbakedConfig` so consumers don't need
to wire credentials twice.
"""

from __future__ import annotations

import smtplib
from email.message import EmailMessage as _MIMEMessage

from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailMessage


class SMTPEmail:
    def __init__(self, config: ParbakedConfig) -> None:
        if not config.smtp_host:
            raise ValueError(
                "SMTPEmail requires PARBAKED_SMTP_HOST. Use ConsoleEmail for development."
            )
        self.config = config

    def send(self, message: EmailMessage) -> None:
        cfg = self.config
        mime = _MIMEMessage()
        mime["From"] = cfg.effective_smtp_from()
        mime["To"] = message.to
        mime["Subject"] = message.subject
        mime.set_content(message.body)

        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port) as smtp:
            if cfg.smtp_starttls:
                smtp.starttls()
            if cfg.smtp_user and cfg.smtp_password:
                smtp.login(cfg.smtp_user, cfg.smtp_password)
            smtp.send_message(mime)
