"""parbaked + Resend (https://resend.com) — the lowest-friction prod email path.

Set up:

1. Sign up at https://resend.com, verify a domain
2. Grab an API key (re_xxx)
3. Set the env vars:

    export PARBAKED_EMAIL_TRANSPORT=resend
    export PARBAKED_RESEND_API_KEY=re_xxx
    export PARBAKED_SMTP_FROM=hello@your-verified-domain.com
    export PARBAKED_ADMIN_EMAIL=you@example.com
    export PARBAKED_APP_URL=https://your-public-url

    uv run uvicorn examples.with_resend:app --reload

All parbaked emails (signup verification, admin approval requests, user
welcome/rejection) now go through Resend's HTTP API.
"""

from fastapi import FastAPI

from parbaked import Parbaked

app = FastAPI()
# Parbaked() reads PARBAKED_EMAIL_TRANSPORT=resend and constructs ResendEmail
# for you. If the API key or FROM address is missing, you get a clear
# ValueError at startup pointing at the exact missing env var.
parbaked = Parbaked(app)
