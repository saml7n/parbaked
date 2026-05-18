# {{APP_NAME}} — parbaked configuration.
#
# Loaded by parbaked at startup. Every key shown below is optional — uncomment
# only what you want to override. PARBAKED_* env vars take precedence over
# this file, so secrets stay out of git.
#
# Reference: https://github.com/saml7n/parbaked/blob/main/AGENTS.md
# ──────────────────────────────────────────────────────────────────────────

app_name = "{{APP_NAME}}"

# Public base URL — used to build magic-link URLs. Default http://localhost:8000.
# app_url = "https://{{APP_NAME}}.fly.dev"

# Path on your app where users sign in. Default /login (matches the starter).
# login_path = "/login"

# Set to "production" and parbaked refuses to boot if any required secret was
# auto-generated, warns on WEB_CONCURRENCY > 1, and suppresses the admin
# password in the banner. Default "development".
# env = "production"

# Where signup-approval emails are sent. Required for the approval flow.
# admin_email = "you@example.com"

# Where parbaked's own tables live. Separate from any DB the user's app
# code uses. SQLite-only is the supported path. Default ./parbaked.db.
# database_url = "sqlite:///./parbaked.db"

# ── Email (Resend) ────────────────────────────────────────────────────────
# Set the API key via env var: PARBAKED_RESEND_KEY=re_xxx
# (Don't put real secrets in this file if it's committed to git.)
# resend_key = ""
# mail_from = "hello@yourdomain.com"  # defaults to onboarding@resend.dev

# ── Rate limiting (slowapi syntax) ────────────────────────────────────────
# ratelimit_signup = "5/minute"
# ratelimit_login = "10/minute"
# ratelimit_password_reset = "3/minute"
# ratelimit_global = "100/minute"

# ── Auth tuning ───────────────────────────────────────────────────────────
# jwt_expiry_days = 7
# approval_token_expiry_hours = 72
# password_reset_expiry_hours = 1

# ── Frontend ──────────────────────────────────────────────────────────────
# When the [frontend] block is present, the runtime mounts ``source_dir``
# (or its ``dist_subpath`` after a build) at ``/``. Backend-only mode =
# no block. The starter ships a vanilla HTML placeholder at
# ``web/index.html`` (#116); replace it with Vite / Next / Astro / etc.
# and uncomment ``build_command`` to flip on the multi-stage build (#115).
[frontend]
source_dir = "web"
# build_command = "npm ci && npm run build"
# dist_subpath = "dist"
# build_image = "node:20-alpine"

# ── Networking ────────────────────────────────────────────────────────────
# When true (default), audit logs use the leftmost X-Forwarded-For entry as
# the client IP. Correct for fly.io / Cloudflare / nginx. Set false only if
# FastAPI is exposed directly to the internet.
# trust_proxy_headers = true

# ── Logging ───────────────────────────────────────────────────────────────
# "json" emits one JSON object per line; default "text".
# log_format = "json"
