"""Resend email transport (resend.com).

Uses the Resend REST API: https://resend.com/docs/api-reference/emails/send-email
"""

from __future__ import annotations

from parbaked.config import ParbakedConfig
from parbaked.email._http import post_json
from parbaked.email.base import EmailMessage


class ResendEmail:
    """Sends via Resend's REST API.

    Requires:
    - ``PARBAKED_RESEND_API_KEY`` (their ``re_xxx`` key)
    - ``PARBAKED_SMTP_FROM`` (a from-address on a domain verified with Resend)
    """

    def __init__(self, config: ParbakedConfig) -> None:
        if not config.resend_api_key:
            raise ValueError(
                "ResendEmail requires PARBAKED_RESEND_API_KEY. "
                "Sign up at https://resend.com → API Keys."
            )
        if not config.effective_smtp_from():
            raise ValueError(
                "ResendEmail requires PARBAKED_SMTP_FROM (a from-address on a "
                "domain you've verified with Resend)."
            )
        self.config = config

    def send(self, message: EmailMessage) -> None:
        post_json(
            "https://api.resend.com/emails",
            {
                "from": self.config.effective_smtp_from(),
                "to": [message.to],
                "subject": message.subject,
                "text": message.body,
            },
            headers={"Authorization": f"Bearer {self.config.resend_api_key}"},
        )
