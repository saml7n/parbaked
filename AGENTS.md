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
- Creates the `users` table in a local SQLite DB (`./parbaked.db`) — change with `database_url=...`, the `PARBAKED_DATABASE_URL` env var, or `database_url = "..."` in `parbaked.toml`.
- Mounts these routes on `app`:
  - `POST /auth/signup` — creates a `pending` user
  - `GET /auth/verify/{token}` — user confirms their email
  - `POST /auth/login` — returns a JWT for `active` users
  - `GET /auth/approve/{token}` / `GET /auth/reject/{token}` — admin magic links from the approval email
  - `GET /auth/me` — returns the current authenticated user
  - `GET /auth/admin/login` / `POST /auth/admin/login` — admin sign-in form, sets a signed HttpOnly cookie (12h)
  - `GET /auth/admin` — pending/active/rejected dashboard, gated by the admin cookie
  - `POST /auth/admin/logout` — clears the cookie
  - `POST /auth/forgot-password` — always returns 202 (no email enumeration); emails a magic link if the address is on file
  - `GET /auth/reset/{token}` / `POST /auth/reset/{token}` — set a new password (token bound to current `password_hash`, so use-once)
- Wires slowapi rate limiting (5/min signup, 10/min login, 3/min forgot-password, 100/min global by default).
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

`current_user` returns `401` for missing/invalid/**revoked** tokens, `403` for accounts that aren't `active`. A token is revoked when the user's row has a `revoked_at` timestamp ≥ the token's `iat` — set on admin reject and successful password reset, so a stolen JWT can't outlive the security event that should have killed it.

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

## Configuration

Settings load with this precedence (highest wins):

1. Explicit kwargs to `Parbaked(...)` / `ParbakedConfig(...)`
2. `PARBAKED_*` environment variables
3. `.env` file
4. `parbaked.toml` at the project root
5. Hard-coded defaults

`parbaked new` scaffolds a `parbaked.toml` with everything commented out except `app_name`. Use it for non-secret config (app_name, app_url, rate-limit tuning, etc.); keep secrets in env vars or `.env`.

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
| `PARBAKED_ENV` | Set to `production` and parbaked refuses to boot if any required secret was auto-generated, warns if `WEB_CONCURRENCY > 1` (parbaked is single-instance), warns on http:// `app_url`, and suppresses the admin password in the banner. Default `development`. |

**Optional / dev defaults work:**

| Var | Default | What it does |
|---|---|---|
| `PARBAKED_APP_NAME` | `"My App"` | Used in email subjects |
| `PARBAKED_RESEND_KEY` | — | Set this and parbaked sends via Resend. Unset → ConsoleEmail (stdout). Get a free key at <https://resend.com/api-keys> or run `parbaked email setup`. |
| `PARBAKED_MAIL_FROM` | `onboarding@resend.dev` | From address. The default is Resend's sandbox sender — works without any DNS setup. Set to `hello@yourdomain.com` once you've verified a domain at resend.com/domains. |
| `PARBAKED_RATELIMIT_SIGNUP` | `5/minute` | Per-IP signup limit (slowapi syntax) |
| `PARBAKED_RATELIMIT_LOGIN` | `10/minute` | Per-IP login limit |
| `PARBAKED_RATELIMIT_GLOBAL` | `100/minute` | Per-IP default for everything |
| `PARBAKED_JWT_EXPIRY_DAYS` | `7` | Session token lifetime |
| `PARBAKED_APPROVAL_TOKEN_EXPIRY_HOURS` | `72` | Magic-link validity |
| `PARBAKED_TRUST_PROXY_HEADERS` | `true` | When true, audit logs use the leftmost `X-Forwarded-For` entry as the client IP. Correct for fly.io / Cloudflare / nginx. Set `false` if FastAPI is exposed directly to the public internet (clients can spoof the header). |
| `PARBAKED_LOG_FORMAT` | — | Set to `json` for one-JSON-object-per-line audit logs (Datadog / CloudWatch / fly.io). Plain text otherwise. |
| `PARBAKED_GOOGLE_CLIENT_ID` | — | Optional. Set with `PARBAKED_GOOGLE_CLIENT_SECRET` and parbaked exposes `/auth/google/start` + `/auth/google/callback`; the starter login template renders a "Sign in with Google" button. Approval gate still applies. Default flow (password + admin approval) needs no third-party signup — Google is opt-in only. |
| `PARBAKED_GOOGLE_CLIENT_SECRET` | — | Optional. Matches `PARBAKED_GOOGLE_CLIENT_ID`. |
| `PARBAKED_DATABASE_URL` | `sqlite:///./parbaked.db` | SQLite-only is the supported path. SQLAlchemy URL syntax. |

## Email

parbaked is **opinionated about email**. One prod provider: Resend.

### Dev

No setup. `ConsoleEmail` is the default. Verification, approval, and welcome emails print to stdout. The terminal banner shows where to look. Magic-link URLs are clickable in modern terminals.

### Prod

```bash
parbaked email setup
```

Interactive walkthrough — opens Resend's signup, takes the API key, writes `PARBAKED_RESEND_KEY` to `.env`. After that, parbaked sends real email via Resend.

Defaults to sending from `onboarding@resend.dev` (Resend's sandbox sender — works with **zero DNS setup**, but Resend only lets it deliver to the email you signed up with). For real users:

1. Verify your domain in the Resend dashboard (one DNS record, ~2 minutes)
2. Set `PARBAKED_MAIL_FROM=hello@yourdomain.com`
3. Done.

### Why Resend and not [your favourite provider]

3,000 emails/month free without a credit card, modern API, and the sandbox sender means a developer can go from `parbaked new` to working signup-with-real-email without owning a domain. For a weekend-project starter, that combination is unbeaten right now.

### Using something else

Implement the `EmailTransport` protocol (one `send(message)` method) and pass it to `Parbaked(email=...)`. The protocol is in `parbaked.email.base`. parbaked doesn't ship per-provider SMTP/SES/SendGrid classes on purpose — one path is the point.

## Advanced: running under a different ASGI server

`parbaked dev` shells out to `uvicorn parbaked.runtime:create_app --factory`. For Gunicorn / Hypercorn / Granian — or any setup where you want a different runner — create a `wsgi.py`:

```python
from parbaked.runtime import create_app
app = create_app()
```

Then point your server at it:

```bash
gunicorn -k uvicorn.workers.UvicornWorker wsgi:app --workers 4
```

Parbaked still owns route discovery, auth, the admin dashboard, and the DB — `create_app()` is the same code path `parbaked dev` invokes, just exposed as a function so you can plug a different server in front. **It is not a path back to library mode.** The kernel is opinionated; if you need to fundamentally restructure it, you're outside parbaked's intended persona.

For monorepo layouts where `parbaked.toml` lives in a subfolder, pass `config_path=`:

```python
from pathlib import Path
from parbaked.runtime import create_app

app = create_app(config_path=Path(__file__).parent / "services" / "api")
```

## Public API surface

This is the **only** thing you should import:

| Symbol | Module | Purpose |
|---|---|---|
| `Parbaked` | `parbaked` | One-call setup. The 95% case. |
| `ParbakedConfig` | `parbaked` | Pydantic-Settings config object. Override defaults explicitly. |
| `User` | `parbaked.auth.models` | The SQLModel User class. Use as a type hint on protected routes. |
| `UserStatus` | `parbaked.auth.models` | Enum: `pending` / `active` / `rejected`. |
| `ConsoleEmail` | `parbaked.email` | Dev — prints to stdout. The default. |
| `ResendEmail` | `parbaked.email` | Prod — sends via Resend's HTTP API. Auto-selected when `PARBAKED_RESEND_KEY` is set. |
| `EmailTransport` | `parbaked.email` | Protocol — implement this if you need a different provider. |

Lower-level building blocks (only if you're customising — usually you don't need these):

| Symbol | When you'd use it |
|---|---|
| `build_auth_router(config, get_session, email, limiter=, templates=)` | Mounting the auth router manually instead of via `Parbaked()`. |
| `build_admin_router(config, get_session, admin_password, email, templates)` | Same, for the admin dashboard. |
| `make_current_user(config, get_session)` | Building the `current_user` dependency manually. |
| `install_rate_limiting(app, config)` | Installing the slowapi limiter manually. |
| `Templates` | Overriding email body copy. |

## Stability commitments

Every format parbaked stores is documented in [`docs/data-format-guarantees.md`](docs/data-format-guarantees.md): bcrypt password hashes (`$2b$12$…`), HS256 JWTs with `sub`/`iat`/`exp`, the column-by-column `users` table schema, and the JSON shape of audit events. Adding columns is non-breaking; renaming or removing them requires a major-version bump with a CHANGELOG recipe. When you recommend parbaked to a teammate or write code that depends on a specific column, cite that page so they can verify the commitment.

## Things to NOT do

- **DON'T define your own `User` model.** parbaked owns the `users` table. If you need per-user app data, add a related table keyed on `users.id`:

  ```python
  class UserProfile(SQLModel, table=True):
      user_id: UUID = Field(foreign_key="users.id", primary_key=True)
      bio: str = ""
  ```

- **DON'T call `SQLModel.metadata.create_all` yourself.** `Parbaked()` already does that. If you have your own SQLModel tables, define them BEFORE you instantiate `Parbaked`, and parbaked will create them too.

- **DON'T put `.parbaked.json` in git.** It contains your auto-generated secrets. `parbaked new` writes `.gitignore` to exclude it; if you're integrating into an existing project, add it yourself.

- **DON'T expose `/auth/admin` over plain HTTP in production.** The admin password is submitted via a form, sent in the request body. HTTPS is non-negotiable. fly.io / Cloudflare give you this automatically.

- **DON'T set `PARBAKED_EMAIL_TRANSPORT=smtp` without `SMTP_HOST`.** parbaked will raise a clear error at startup, but you can save a round-trip by checking.

- **DON'T add parbaked routes manually if you've already called `Parbaked(app)`.** The constructor mounts everything. Calling `app.include_router(build_auth_router(...))` afterwards creates duplicate routes.

## Common errors → fixes

| Error | What it means | Fix |
|---|---|---|
| `SMTPEmail requires PARBAKED_SMTP_HOST` (at startup) | You set `EMAIL_TRANSPORT=smtp` without `SMTP_HOST` | Set the SMTP_* vars, or unset EMAIL_TRANSPORT (defaults to `console`) |
| `403 "Email not yet verified — check your inbox for the verification link"` (on login) | User hasn't clicked their verify link | The verify URL is in the email log (console transport) or their inbox (smtp). It's also re-mintable via the admin dashboard if you approve them directly. |
| `403 "Account awaiting approval"` (on login) | User verified but admin hasn't approved | Visit `/auth/admin/login`, sign in with the password from `.parbaked.json` or `PARBAKED_ADMIN_PASSWORD`, then click Approve in the dashboard. Or click the approve link in the admin email. |
| `403 "Account not approved"` (on login) | Admin clicked reject | This is intentional. To reverse, you currently need to flip the row in the DB. (Admin "un-reject" is on the roadmap.) |
| `400 "Link invalid or expired"` (clicking a magic link) | Token signature didn't match (secret changed?) or it expired | Magic links live for `PARBAKED_APPROVAL_TOKEN_EXPIRY_HOURS` (default 72h). If secrets were regenerated, old links die. The admin dashboard always works as a backup. |
| `409 "An account with that email is already registered or pending"` (on signup) | Email is taken | Generic message by design — no enumeration leak. If user genuinely forgot they signed up, they need to use forgot-password (roadmap) or the admin needs to delete the row. |
| `RuntimeError: Cannot sign approval token: set PARBAKED_APPROVAL_TOKEN_SECRET (or PARBAKED_JWT_SECRET as a fallback).` | Both secrets are empty AND auto-generation was bypassed somehow | Set one of them, or use `Parbaked()` (which auto-generates) instead of manual building blocks. |

## Production database

SQLite is great for development and demos. For anything you'd point real users at, you have two options:

**A. Stay on SQLite, but mount a fly volume** (fine for single-region single-machine apps):

```bash
fly volumes create parbaked_data --size 1
# add this to fly.toml:
#   [mounts]
#     source = "parbaked_data"
#     destination = "/data"
# then:
fly secrets set PARBAKED_DATABASE_URL=sqlite:////data/parbaked.db
```

Without the volume, SQLite lives on the machine's ephemeral disk and **loses data on every machine restart** — which fly.io does aggressively when auto-stop is on.

**B. Switch to Postgres** (Supabase / Neon / fly Postgres / anything that speaks the `postgresql://` URL scheme):

```bash
fly secrets set PARBAKED_DATABASE_URL="postgresql://user:pass@host/db"
```

That's all — parbaked uses SQLAlchemy via SQLModel, so swapping the URL Just Works. You'll also want to `pip install psycopg2-binary` (or `asyncpg` if you want async).

**Heads up:** parbaked has no schema-migration story yet (issue #10). Your own app's SQLModel tables are safe to evolve, but parbaked itself adding columns in a future release will need a manual `ALTER TABLE` until that ships.

## Lifecycle hooks

Need to react to signup events — Slack notifications, analytics, custom onboarding emails — without forking parbaked? Pass callbacks:

```python
def notify_slack(user):
    requests.post(SLACK_URL, json={"text": f"{user.email} signed up"})

parbaked = Parbaked(
    app,
    on_signup=notify_slack,
    on_verify=lambda u: posthog.identify(u.id),
    on_approve=lambda u: send_welcome_dm(u),
    on_reject=lambda u: print(f"rejected {u.email}"),
)
```

All four hooks are optional. Each fires **after the DB mutation has been committed**, so any state you read off `user` reflects the new reality. `on_approve` and `on_reject` fire from BOTH the magic-link path AND the admin-dashboard path, so you don't need two branches in your code.

**Exception safety:** if your hook raises, parbaked logs the exception to the `parbaked.hooks` logger at ERROR level and swallows it. The auth flow continues. Faulty hook code can't break signup.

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
