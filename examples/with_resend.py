"""parbaked + Resend — the recommended prod path.

The fastest way:
    parbaked email setup            # interactive — opens Resend signup, writes .env

Or set the env vars manually:
    export PARBAKED_RESEND_KEY=re_xxx_your_key
    export PARBAKED_ADMIN_EMAIL=you@example.com
    export PARBAKED_APP_URL=https://your-public-url

    uv run uvicorn examples.with_resend:app --reload

That's it. Verification, approval, and welcome emails now go through Resend.

By default emails come from `onboarding@resend.dev` — Resend's sandbox sender.
It works without any DNS setup, but only delivers to the email address you
signed up with. For real users, verify your domain at resend.com/domains and
set PARBAKED_MAIL_FROM=hello@yourdomain.com.
"""

from fastapi import FastAPI

from parbaked import Parbaked

app = FastAPI()
# Parbaked() sees PARBAKED_RESEND_KEY in the environment and switches from
# ConsoleEmail to ResendEmail automatically. If the key is missing, you get
# ConsoleEmail (stdout) — handy in dev.
parbaked = Parbaked(app)
