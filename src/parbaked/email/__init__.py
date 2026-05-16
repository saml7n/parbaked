"""Email transports for parbaked.

Defaults to :class:`ConsoleEmail` (prints to stdout — for dev/tests). Use
:class:`SMTPEmail` in production. Implement the :class:`EmailTransport`
protocol to plug in Resend, SendGrid, SES, or anything else.
"""

from parbaked.email.base import EmailMessage, EmailTransport
from parbaked.email.console import ConsoleEmail
from parbaked.email.smtp import SMTPEmail

__all__ = ["ConsoleEmail", "EmailMessage", "EmailTransport", "SMTPEmail"]
