# {{APP_NAME}}

A PoC built with [parbaked](https://github.com/saml7n/parbaked). Signup with admin approval, login, and a protected dashboard.

## Quickstart

```bash
make dev
```

Then:

1. Open <http://localhost:8000> — sign up
2. Open <http://localhost:8000/auth/admin> — sign in as `admin` with the password printed in the terminal banner, approve yourself
3. Go back and log in

That's it.

## What's running

- **`/`** — landing page
- **`/signup`** — signup form (POSTs to `/auth/signup`)
- **`/login`** — login form (POSTs to `/auth/login`)
- **`/dashboard`** — protected page, requires a logged-in account
- **`/auth/admin`** — admin dashboard (basic-auth gated)

## Production

Before deploying, set these explicitly in your environment (don't ship `.parbaked.json`):

- `PARBAKED_JWT_SECRET`
- `PARBAKED_APPROVAL_TOKEN_SECRET`
- `PARBAKED_ADMIN_PASSWORD`
- `PARBAKED_ADMIN_EMAIL`
- `PARBAKED_APP_URL` (the public URL of your app)

For email delivery, set `PARBAKED_EMAIL_TRANSPORT=smtp` and the `PARBAKED_SMTP_*` vars.
