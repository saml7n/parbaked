# parbaked

A par-baked starter for FastAPI proof-of-concept apps. Signup-with-admin-approval auth, rate limiting, and (in v2) deploy scaffolding for fly.io / cloudflared / Docker.

> **Status: 0.1 — alpha.** API is settling. Pin to a minor version.

## Why

If you ship PoCs on fly.io, two things will eventually bite you:

1. **You expose a signup form to the open internet.** Anyone can spin up accounts in a loop. Even if your app does nothing expensive on signup, the traffic plus auto-scaling can rack up a bill.
2. **You write the same auth code every time.** Email + password + JWT + "make sure only people I trust get in" — copied from your last project.

parbaked is the slice between "I have an idea" and "this is safe to put online." Signup goes into a `pending` state. You get an email with **approve** and **reject** buttons. Only approved accounts can log in. Rate limits stop the obvious attacks. JWT for sessions. That's it for v1.

## What you get

- `POST /auth/signup` — creates a `pending` user, emails you with magic-link approve/reject buttons
- `POST /auth/login` — only works for `active` accounts; returns a JWT
- `GET /auth/approve/{token}` / `GET /auth/reject/{token}` — HMAC-signed magic links from your admin email
- `GET /auth/me` — returns the current user from a JWT
- `make_current_user(config, get_session)` — FastAPI dependency for your own protected routes
- Pluggable email transports (`ConsoleEmail` for dev, `SMTPEmail` for prod)
- Rate limiting wired in (slowapi) with sane defaults: 5/min signup, 10/min login per IP
- React/TypeScript components for the signup + login flows (`SignupForm`, `LoginForm`, `PendingScreen`) — drop in as source

## Install

```bash
pip install parbaked
# or
uv add parbaked
```

## Quickstart

```python
# main.py
from fastapi import Depends, FastAPI
from sqlmodel import Session, SQLModel, create_engine

from parbaked import ParbakedConfig
from parbaked.auth import build_auth_router, make_current_user
from parbaked.email import ConsoleEmail
from parbaked.ratelimit import install_rate_limiting

config = ParbakedConfig()  # reads PARBAKED_* env vars

engine = create_engine("sqlite:///app.db")
SQLModel.metadata.create_all(engine)

def get_session():
    with Session(engine) as session:
        yield session

app = FastAPI()
limiter = install_rate_limiting(app, config)
app.include_router(
    build_auth_router(config, get_session, ConsoleEmail(), limiter=limiter)
)

# Protect your own routes
current_user = make_current_user(config, get_session)

@app.get("/profile")
def profile(user = Depends(current_user)):
    return {"email": user.email}
```

Required env vars:

```bash
PARBAKED_JWT_SECRET=...                 # generate: python -c 'import secrets; print(secrets.token_urlsafe(32))'
PARBAKED_APPROVAL_TOKEN_SECRET=...      # separate secret for magic links
PARBAKED_ADMIN_EMAIL=you@example.com    # where approval requests are sent
PARBAKED_APP_URL=https://myapp.fly.dev  # base URL for magic links
```

Run `parbaked init` in your project directory to drop a `.env.example` with everything you need.

## The approval flow

```
  ┌────────────┐                ┌──────────────┐                ┌─────────────┐
  │   user     │  POST signup   │  parbaked    │  email + link  │    admin    │
  │  (signup)  │ ─────────────► │   (FastAPI)  │ ─────────────► │   (you)     │
  └────────────┘                └──────────────┘                └──────┬──────┘
                                       ▲                               │
                                       │ HMAC-signed magic link        │ clicks
                                       └───────────────────────────────┘ approve
                                            user gets welcome email
                                            account flips to active
```

Magic links are JWT-encoded with a separate audience (`parbaked-approval`), so a session token can never be replayed as an approval, and vice versa. Tokens expire after 72h by default.

## Security posture (what protects you from a bill)

- **Per-IP rate limits** on signup and login (slowapi). Default: 5/min signup, 10/min login.
- **No email enumeration**: signup with an existing email and login with the wrong password both return generic errors.
- **Approval gate**: even if someone gets past the rate limit, they can't *actually* sign in until you click approve.
- **bcrypt** password hashing, **HS256** JWTs, audience-scoped approval tokens.
- **Out of scope for v1, on the roadmap**: fly.toml templates with `auto_stop_machines = "stop"`, hard `max-machines` caps, Cloudflare Turnstile / hCaptcha integration on signup.

## Configuration reference

All settings are env vars prefixed `PARBAKED_`. Pydantic-Settings reads `.env` automatically.

| Variable | Default | Description |
| --- | --- | --- |
| `APP_NAME` | `"My App"` | Branding in email subjects |
| `APP_URL` | `http://localhost:8000` | Base URL for magic links |
| `JWT_SECRET` | *(random per restart)* | **Set this in prod.** HS256 signing key. |
| `JWT_EXPIRY_DAYS` | `7` | Session token lifetime |
| `APPROVAL_TOKEN_SECRET` | *(falls back to JWT_SECRET)* | Magic-link signing key |
| `APPROVAL_TOKEN_EXPIRY_HOURS` | `72` | Magic-link validity |
| `ADMIN_EMAIL` | *(unset — required for approval emails)* | Where signup notifications go |
| `EMAIL_TRANSPORT` | `console` | `console` or `smtp` |
| `SMTP_HOST` / `_PORT` / `_USER` / `_PASSWORD` / `_FROM` | *(none)* | Required when `EMAIL_TRANSPORT=smtp` |
| `RATELIMIT_SIGNUP` | `5/minute` | Per-IP signup limit |
| `RATELIMIT_LOGIN` | `10/minute` | Per-IP login limit |
| `RATELIMIT_GLOBAL` | `100/minute` | Per-IP default for everything |

## React components

```tsx
import { SignupForm } from "parbaked-frontend/SignupForm";
// the components ship as source in src/parbaked/frontend/ — copy them into your web/src/
```

See `src/parbaked/frontend/README.md` for the props.

## Roadmap

- **v0.2** — Deploy scaffolding: `parbaked init --deploy fly` drops a Dockerfile, fly.toml with sane cost caps, a `make tunnel` recipe that runs `cloudflared tunnel --url http://localhost:8000` (no auth needed — ephemeral trycloudflare.com URL), and a Makefile.
- **v0.3** — Pluggable CAPTCHA on signup (Turnstile, hCaptcha).
- **v0.4** — Resend / SendGrid / SES transports out of the box.
- **Maybe** — Pluggable User model so you can extend the SQLModel.

## License

MIT — see [LICENSE](LICENSE).

## Contributing

Issues and PRs welcome. Run the test suite with:

```bash
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
pytest
```
