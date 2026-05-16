"""SendGrid email transport.

Uses SendGrid's v3 mail/send API: https://docs.sendgrid.com/api-reference/mail-send/mail-send
"""

from __future__ import annotations

from parbaked.config import ParbakedConfig
from parbaked.email._http import post_json
from parbaked.email.base import EmailMessage


class SendGridEmail:
    """Sends via SendGrid's REST API.

    Requires:
    - ``PARBAKED_SENDGRID_API_KEY``
    - ``PARBAKED_SMTP_FROM`` (a sender identity verified with SendGrid)
    """

    def __init__(self, config: ParbakedConfig) -> None:
        if not config.sendgrid_api_key:
            raise ValueError(
                "SendGridEmail requires PARBAKED_SENDGRID_API_KEY. "
                "Sign up at https://sendgrid.com → Settings → API Keys."
            )
        if not config.effective_smtp_from():
            raise ValueError(
                "SendGridEmail requires PARBAKED_SMTP_FROM (a verified sender)."
            )
        self.config = config

    def send(self, message: EmailMessage) -> None:
        post_json(
            "https://api.sendgrid.com/v3/mail/send",
            {
                "personalizations": [{"to": [{"email": message.to}]}],
                "from": {"email": self.config.effective_smtp_from()},
                "subject": message.subject,
                "content": [{"type": "text/plain", "value": message.body}],
            },
            headers={"Authorization": f"Bearer {self.config.sendgrid_api_key}"},
        )
