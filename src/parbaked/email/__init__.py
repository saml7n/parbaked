"""Email transports for parbaked.

Defaults to :class:`ConsoleEmail` (prints to stdout — for dev/tests). For prod,
choose one of:

- :class:`ResendEmail` (HTTP API, dev-friendly)
- :class:`SendGridEmail` (HTTP API)
- :class:`SMTPEmail` (SMTP — works with anything, including Resend/SendGrid SMTP)

Implement the :class:`EmailTransport` protocol to plug in anything else.
"""

from parbaked.email._http import HTTPEmailError
from parbaked.email.base import EmailMessage, EmailTransport
from parbaked.email.console import ConsoleEmail
from parbaked.email.resend import ResendEmail
from parbaked.email.sendgrid import SendGridEmail
from parbaked.email.smtp import SMTPEmail

__all__ = [
    "ConsoleEmail",
    "EmailMessage",
    "EmailTransport",
    "HTTPEmailError",
    "ResendEmail",
    "SMTPEmail",
    "SendGridEmail",
]
