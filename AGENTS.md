# parbaked — agent guide

You're an AI coding agent (Claude Code, Cursor, Aider, …) and a developer has asked you to add signup + admin approval to their FastAPI app. Read this. It's everything you need.

## 30-second integration

```python
from fastapi import FastAPI
from parbaked import Parbaked

app = FastAPI()
parbaked = Parbaked(app)   # ← that is the entire setup
```

This single line:

- Auto-generates JWT, approval-token, and admin-password secrets on first run, persists them to `.parbaked.json` (chmod 600).
- Creates the `users` table in a local SQLite DB (`./parbaked.db`) — change with `database_url=...` or `DATABASE_URL` env var.
- Mounts these routes on `app`:
  - `POST /auth/signup` — creates a `pending` user
  - `GET /auth/verify/{token}` — user confirms their email
  - `POST /auth/login` — returns a JWT for `active` users
  - `GET /auth/approve/{token}` / `GET /auth/reject/{token}` — admin magic links from the approval email
  - `GET /auth/me` — returns the current authenticated user
  - `GET /auth/admin` — HTTP-basic-auth-gated dashboard for approvals
- Wires slowapi rate limiting (5/min signup, 10/min login, 100/min global by default).
- Prints a startup banner showing the admin URL + password.

## Protecting your own routes

Use `parbaked.current_user` as a FastAPI dependency:

```python
from fastapi import Depends
from parbaked.auth.models import User

@app.get("/profile")
def profile(user: User = Depends(parbaked.current_user)):
    return {"email": user.email, "name": user.name}
```

`current_user` returns `401` for missing/invalid tokens, `403` for accounts that aren't `active`.

## Lifecycle of a user

```
signup → unverified (status=pending, email_verified_at=None)
       → user clicks /auth/verify/{token}
       → verified (email_verified_at=now)   ← admin notified NOW, not before
       → admin clicks approve or hits dashboard
       → active (status=active)
       → user can log in
```

The verification step exists to keep bot signups out of the admin queue. The admin dashboard only shows verified pending users; unverified ones appear as a count in the header (`"N pending · M unverified (hidden)"`).

## Environment variables

All prefixed `PARBAKED_`. Pydantic-Settings reads `.env` automatically.

**Required for production:**

| Var | What it does |
|---|---|
| `PARBAKED_JWT_SECRET` | Session-token signing key. Auto-generated in dev; **set explicitly in prod**. |
| `PARBAKED_APPROVAL_TOKEN_SECRET` | Magic-link signing key. Auto-generated; set in prod. |
| `PARBAKED_ADMIN_PASSWORD` | Dashboard login password. Auto-generated; set in prod. |
| `PARBAKED_ADMIN_EMAIL` | Where signup-approval emails are sent. Dashboard works without this, but no approval emails fire. |
| `PARBAKED_APP_URL` | Public base URL — used to build magic-link URLs. Defaults to `http://localhost:8000`. |

**Optional / dev defaults work:**

| Var | Default | What it does |
|---|---|---|
| `PARBAKED_APP_NAME` | `"My App"` | Used in email subjects |
| `PARBAKED_EMAIL_TRANSPORT` | `console` | One of `console` (dev), `smtp`, `resend`, `sendgrid` |
| `PARBAKED_SMTP_HOST` / `_PORT` / `_USER` / `_PASSWORD` / `_FROM` | — | Required when `EMAIL_TRANSPORT=smtp` |
| `PARBAKED_RESEND_API_KEY` + `PARBAKED_SMTP_FROM` | — | Required when `EMAIL_TRANSPORT=resend` |
| `PARBAKED_SENDGRID_API_KEY` + `PARBAKED_SMTP_FROM` | — | Required when `EMAIL_TRANSPORT=sendgrid` |
| `PARBAKED_RATELIMIT_SIGNUP` | `5/minute` | Per-IP signup limit (slowapi syntax) |
| `PARBAKED_RATELIMIT_LOGIN` | `10/minute` | Per-IP login limit |
| `PARBAKED_RATELIMIT_GLOBAL` | `100/minute` | Per-IP default for everything |
| `PARBAKED_JWT_EXPIRY_DAYS` | `7` | Session token lifetime |
| `PARBAKED_APPROVAL_TOKEN_EXPIRY_HOURS` | `72` | Magic-link validity |
| `DATABASE_URL` | `sqlite:///./parbaked.db` | Standard SQLAlchemy URL |

## Public API surface

This is the **only** thing you should import:

| Symbol | Module | Purpose |
|---|---|---|
| `Parbaked` | `parbaked` | One-call setup. The 95% case. |
| `ParbakedConfig` | `parbaked` | Pydantic-Settings config object. Override defaults explicitly. |
| `User` | `parbaked.auth.models` | The SQLModel User class. Use as a type hint on protected routes. |
| `UserStatus` | `parbaked.auth.models` | Enum: `pending` / `active` / `rejected`. |
| `ConsoleEmail` | `parbaked.email` | Dev email transport — prints to stdout. |
| `SMTPEmail` | `parbaked.email` | SMTP transport. |
| `ResendEmail` | `parbaked.email` | Resend HTTP-API transport. |
| `SendGridEmail` | `parbaked.email` | SendGrid HTTP-API transport. |
| `EmailTransport` | `parbaked.email` | Protocol for plugging in custom transports. |

Lower-level building blocks (only if you're customising — usually you don't need these):

| Symbol | When you'd use it |
|---|---|
| `build_auth_router(config, get_session, email, limiter=, templates=)` | Mounting the auth router manually instead of via `Parbaked()`. |
| `build_admin_router(config, get_session, admin_password, email, templates)` | Same, for the admin dashboard. |
| `make_current_user(config, get_session)` | Building the `current_user` dependency manually. |
| `install_rate_limiting(app, config)` | Installing the slowapi limiter manually. |
| `Templates` | Overriding email body copy. |

## Things to NOT do

- **DON'T define your own `User` model.** parbaked owns the `users` table. If you need per-user app data, add a related table keyed on `users.id`:

  ```python
  class UserProfile(SQLModel, table=True):
      user_id: UUID = Field(foreign_key="users.id", primary_key=True)
      bio: str = ""
  ```

- **DON'T call `SQLModel.metadata.create_all` yourself.** `Parbaked()` already does that. If you have your own SQLModel tables, define them BEFORE you instantiate `Parbaked`, and parbaked will create them too.

- **DON'T put `.parbaked.json` in git.** It contains your auto-generated secrets. `parbaked new` writes `.gitignore` to exclude it; if you're integrating into an existing project, add it yourself.

- **DON'T expose `/auth/admin` over plain HTTP in production.** The admin password goes over the wire on every request (HTTP basic auth). HTTPS is non-negotiable for that route — fly.io / Cloudflare do this for you.

- **DON'T set `PARBAKED_EMAIL_TRANSPORT=smtp` without `SMTP_HOST`.** parbaked will raise a clear error at startup, but you can save a round-trip by checking.

- **DON'T add parbaked routes manually if you've already called `Parbaked(app)`.** The constructor mounts everything. Calling `app.include_router(build_auth_router(...))` afterwards creates duplicate routes.

## Common errors → fixes

| Error | What it means | Fix |
|---|---|---|
| `SMTPEmail requires PARBAKED_SMTP_HOST` (at startup) | You set `EMAIL_TRANSPORT=smtp` without `SMTP_HOST` | Set the SMTP_* vars, or unset EMAIL_TRANSPORT (defaults to `console`) |
| `403 "Email not yet verified — check your inbox for the verification link"` (on login) | User hasn't clicked their verify link | The verify URL is in the email log (console transport) or their inbox (smtp). It's also re-mintable via the admin dashboard if you approve them directly. |
| `403 "Account awaiting approval"` (on login) | User verified but admin hasn't approved | Visit `/auth/admin` (basic auth: `admin` / password from `.parbaked.json` or `PARBAKED_ADMIN_PASSWORD`), or click the approve link in the admin email. |
| `403 "Account not approved"` (on login) | Admin clicked reject | This is intentional. To reverse, you currently need to flip the row in the DB. (Admin "un-reject" is on the roadmap.) |
| `400 "Link invalid or expired"` (clicking a magic link) | Token signature didn't match (secret changed?) or it expired | Magic links live for `PARBAKED_APPROVAL_TOKEN_EXPIRY_HOURS` (default 72h). If secrets were regenerated, old links die. The admin dashboard always works as a backup. |
| `409 "An account with that email is already registered or pending"` (on signup) | Email is taken | Generic message by design — no enumeration leak. If user genuinely forgot they signed up, they need to use forgot-password (roadmap) or the admin needs to delete the row. |
| `RuntimeError: Cannot sign approval token: set PARBAKED_APPROVAL_TOKEN_SECRET (or PARBAKED_JWT_SECRET as a fallback).` | Both secrets are empty AND auto-generation was bypassed somehow | Set one of them, or use `Parbaked()` (which auto-generates) instead of manual building blocks. |

## What parbaked is and isn't

**Is:**
- A signup-with-admin-approval gate
- Email-verification before the admin sees the queue
- Rate limiting + cost-protection posture for fly.io
- A built-in admin dashboard
- A starter template (`parbaked new`)

**Isn't (yet):**
- OAuth / social login
- Password reset (planned for v0.6)
- Magic-link-only login (planned, opt-in)
- Multi-tenant / org auth
- A full user-management system

Check `https://github.com/saml7n/parbaked/issues?q=label:story` for what's on the roadmap. If the developer is asking for something parbaked doesn't do yet, tell them so directly instead of trying to bolt it on.

## When you're stuck

- Public API: section above. If a symbol isn't listed, it's an internal — don't import it.
- Source: `src/parbaked/` is ~700 LOC, readable top to bottom.
- Tests in `tests/` show the full flow end-to-end (signup → verify → approve → login). Copy patterns from there.
- Issues: `gh issue list --repo saml7n/parbaked` for what's planned / known.
