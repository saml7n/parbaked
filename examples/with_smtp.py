"""parbaked with a real SMTP transport.

Set the SMTP vars in your environment before running:

    export PARBAKED_EMAIL_TRANSPORT=smtp
    export PARBAKED_SMTP_HOST=smtp.resend.com   # or smtp.gmail.com, etc.
    export PARBAKED_SMTP_PORT=587
    export PARBAKED_SMTP_USER=resend            # provider-specific
    export PARBAKED_SMTP_PASSWORD=re_xxx
    export PARBAKED_SMTP_FROM=hello@yourdomain.com
    export PARBAKED_ADMIN_EMAIL=you@yourdomain.com
    export PARBAKED_APP_URL=https://your-public-url

    uv run uvicorn examples.with_smtp:app --reload

Verification + approval emails are now sent for real instead of printed to stdout.
"""

from fastapi import FastAPI

from parbaked import Parbaked

app = FastAPI()
# `Parbaked()` reads PARBAKED_EMAIL_TRANSPORT and constructs the right transport.
# If it's "smtp", you need PARBAKED_SMTP_HOST set or you'll get a clear ValueError
# at startup.
parbaked = Parbaked(app)
