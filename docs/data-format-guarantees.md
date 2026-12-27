# Data Format Guarantees

This page is parbaked's **stability contract**. Every format described here is publicly committed: the schemas land in `parbaked eject` archives, the formats are verifiable with off-the-shelf tools, and breaking changes only happen on major-version bumps with a CHANGELOG migration recipe.

Read this *before* adopting parbaked. The "boring data, sharp tools" pitch is only credible if the data is documented and you can walk away with it.

## TL;DR — what's portable

| Asset | Format | Verifiable with |
|---|---|---|
| Password hashes | bcrypt (`$2b$...`) | Any bcrypt-compliant library |
| Session tokens | RFC 7519 JWT, HS256 | [jwt.io](https://jwt.io/), `pyjwt`, `node-jsonwebtoken`, etc. |
| Users table | SQLite + documented column schema | `sqlite3` CLI, SQLAlchemy, raw SQL |
| Audit events | One JSON object per stdout line | `jq`, log shippers, plain `grep` |
| Schema version | Single-row `_parbaked_schema_version` table | SQL |

## API tiers

parbaked's Python surface has **three tiers**. This page pins the data formats; the tiering pins which Python symbols you can import:

1. **Public** — `parbaked.__all__`. The kernel runtime (`create_app`, `current_user`, `get_session`, `ParbakedConfig`, `User`, `UserStatus`, `eject`). Breaking changes require a major-version bump + CHANGELOG migration recipe. This is the only tier application code should import.
2. **Test API (stable but undocumented at the application level)** — listed in `parbaked.__test_api__`. Currently `parbaked.app.Parbaked` (tests construct it directly for per-test `secrets_file` / `database_url` injection) and `parbaked.auth.models.SchemaVersion` (tests assert the row, `parbaked.eject` exports it as part of the off-boarding archive). Plus the post-construction mutation pattern in `parbaked.cli._db.load_config` (the CLI fills auto-generated secrets back onto the returned `ParbakedConfig` so subcommands see the same secrets the running app uses). Won't break without a CHANGELOG note, but **not** the public application surface — see [`AGENTS.md` → "Testing-only surface"](../AGENTS.md#testing-only-surface-stable-but-not-public).
3. **Internal** — every other module. May change without notice.

The **data formats below are tier-1**: the on-disk shapes are public regardless of which Python symbols you reach for, and `parbaked eject` writes them in formats any tool can read.

## Password hashes

parbaked stores password hashes in `users.password_hash` using **bcrypt** (via the `bcrypt` Python package).

- **Algorithm:** bcrypt, version `2b`.
- **Cost factor:** 12 (the library default).
- **Format:** the canonical `$2b$<cost>$<22-char-salt><31-char-hash>` string.
- **Migration:** any bcrypt-compliant verifier will accept hashes written by parbaked. The format is the same one written by `bcrypt.gensalt()` in every major language.

Reference: [bcrypt spec / OWASP](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html#bcrypt).

### Password change flow (#571)

There is intentionally **no authenticated `POST /auth/me/password` endpoint**. Password changes go exclusively through the `POST /auth/forgot-password` → emailed reset link → `POST /auth/reset/{token}` flow. The deliberate choice trades a tiny ergonomic loss (the user takes one extra hop through their inbox) for two concrete wins:

- **No UI-CSRF surface for the most security-critical mutation.** A browser-form-mounted change-password endpoint is the prototypical target for cross-site form forgery; routing every change through a one-shot emailed token sidesteps the class of bug entirely.
- **Re-confirms inbox control on every rotation.** A leaked session can't silently mint a new password — the attacker would also need to receive the reset email at the registered address.

If you call `POST /auth/me/password` on a running parbaked you'll get a 405 (method not allowed). That's the documented contract, not a missing feature.

## Session tokens

Session JWTs are minted by password login, invite redemption, and magic-link
login, and verified by `parbaked.current_user`.

- **Algorithm:** HS256 (HMAC-SHA256), per [RFC 7519](https://datatracker.ietf.org/doc/html/rfc7519).
- **Signing key:** `PARBAKED_JWT_SECRET`. Required in production.
- **Claims** (exhaustive — the token carries these and only these):
  - `sub` — the user UUID as a string
  - `iat` — issued-at, epoch seconds (UTC)
  - `exp` — expiry, epoch seconds (`iat + jwt_expiry_days * 86400`)
  - `iss` — issuer, the per-deployment string `parbaked:{app_name}`. Verified on decode so a token minted by one deployment is rejected by another even if `jwt_secret` is accidentally shared (#537).
  - `pwd_iat` — password session generation, an integer epoch-second value that advances on password change or operator revocation. Older tokens may omit this claim.
- **No audience claim** — these are session tokens, not magic links. Magic links (verify / approve / reset / admin sign-in) use the same HS256 algorithm with distinct `aud` values; see [`parbaked.auth.tokens`](../src/parbaked/auth/tokens.py) for the audience strings.
- **No PII in the token.** Profile fields (email, name, …) are *not* carried in the JWT. Look the user up by `sub` in the local DB, or call `GET /auth/me` with the bearer token.

A `current_user`-protected request rejects a JWT when:
- the signature fails,
- `exp` has passed,
- the user row was deleted,
- `user.revoked_at` is at or after the JWT's `iat` (the [revocation contract](../src/parbaked/auth/deps.py)),
- the JWT includes `pwd_iat` and it predates the user's current password session generation,
- `user.status` isn't `active`.

You can validate any parbaked session JWT externally with the public claim format and the shared secret — there's nothing parbaked-specific in the structure.

The default starter stores the JWT in browser `localStorage` and sends it as `Authorization: Bearer <token>`. Consumers who want `HttpOnly` cookie sessions instead (XSS-resistant transport, CSRF tax in exchange) can swap to a cookie-based shape without changing the JWT body — see [Cookie sessions (advanced)](../AGENTS.md#cookie-sessions-advanced) in AGENTS.md for the recipe.

## Users table

The `users` table is part of parbaked's public API.

| Column | Type | Stable? | Notes |
|---|---|---|---|
| `id` | TEXT (UUID, primary key) | ✓ stable | Used as `users.id` foreign-key target by side-tables. |
| `email` | TEXT (unique index `COLLATE NOCASE` on SQLite, v1.3+) | ✓ stable | Case-insensitive uniqueness enforced at the DB on SQLite via the `ix_users_email` unique index's `COLLATE NOCASE` clause (migration 0003). The auth flow still lower-cases at signup so stored values are canonical; the collation is defence-in-depth for any future write path that bypasses the service layer. On Postgres deployments (via `parbaked eject`) the equivalent is `citext` or a `CREATE UNIQUE INDEX ... ON users (lower(email))` — the eject DDL omits the collation clause because `NOCASE` is SQLite-only. |
| `name` | TEXT | ✓ stable | User-provided display name. |
| `password_hash` | TEXT | ✓ stable | bcrypt; see above. May be an empty string on DBs upgraded from v1.2 — placeholder rows from the legacy claim flow retired in #130 are kept verbatim per the additive stability contract. Fresh v1.3+ users always have a real hash. |
| `status` | TEXT enum | ⚠ evolving values | Current values: `pending`, `active`, `rejected`. May gain values on major-version bumps. |
| `email_verified_at` | TEXT (ISO 8601, UTC) | ✓ stable | NULL = not yet verified. |
| `created_at` | TEXT (ISO 8601, UTC) | ✓ stable | |
| `approved_at` | TEXT (ISO 8601, UTC) | ✓ stable | NULL = never approved. |
| `revoked_at` | TEXT (ISO 8601, UTC) | ✓ stable | NULL = no revocation event. See the session-token section. |
| `password_changed_at` | TEXT (ISO 8601, UTC) | ⚠ internal | Non-null password session generation, advanced on password change or operator revocation. Migration 0013 initializes existing rows from their creation time, if available. |
| `failed_login_attempts` | INTEGER | ⚠ internal | Number of failed password login attempts since the last successful password login or operator unlock. Defaults to 0. |
| `locked_until` | TEXT (ISO 8601, UTC) | ⚠ internal | Password login is refused until this UTC time. NULL = no deadline set. |
| `email_change_nonce` | TEXT (urlsafe base64) | ⚠ internal | Per-user nonce that gates email-change verify-link replay (#542). Rotated on every `POST /auth/me/email`; embedded in the minted token's `nonce` claim and checked at `GET /auth/me/email/verify/{token}`. Empty string on rows that have never requested an email change. **Do not** rely on the exact value — treat it as opaque kernel state, same as `_parbaked_admin_signin_nonce.nonce`. Added by migration 0010. |
| `email_changed_at` | TEXT (ISO 8601, UTC) | ⚠ internal | Password-reset generation, advanced when a new email address is verified, not when sessions are revoked. Migration 0017 leaves existing rows NULL until the next verified change. |
| `approval_decision_nonce` | TEXT (urlsafe base64) | ⚠ internal | Per-user nonce that gates admin approve/reject magic-link replay (#629). Minted into BOTH the approve and reject token at the same time when the admin-notification email goes out — both share the value by design so the first click rotates the row to empty string and burns its peer. Empty string on rows whose admin notification has not yet been sent, and on rows where a prior decision has already landed. **Do not** rely on the exact value — treat it as opaque kernel state, same as `email_change_nonce` and `_parbaked_admin_signin_nonce.nonce`. Added by migration 0011. |
| `magic_link_nonce` | TEXT (urlsafe base64) | ⚠ internal | Per-user nonce for opt-in sign-in links (#1025). Rotated on issue and redemption; cleared when an account is rejected, deleted, changes email, or resets its password. Treat it as opaque kernel state. Added by migration 0012. |

**Orphaned in v1.3** (#130, mode-conditional admin auth):

- `is_admin` — kept on DBs that already have it from v1.2 (migration 0002 added it then; v1.3 does not drop it). Fresh v1.3 DBs don't have the column because the User SQLModel no longer maps it and the runner's fresh-DB fast-path skips migration 0002. Never read at sign-in in v1.3 — the invite/claim flow it gated was retired in the same change. Single-admin-per-deployment is the new contract: the admin is whoever reads `admin_email`, or whoever has `admin_password`. The forward-only / additive stability contract is preserved (existing rows keep the column verbatim) — same shape as the v1.1 `google_sub` orphan documented in migration 0001.

The DB lives at `database_url` (defaults to `sqlite:///./parbaked.db`; production deploys typically use `/data/parbaked.db` on a fly volume).

**Adding columns** is non-breaking — parbaked uses forward-only migrations (`parbaked.migrations`) so the columns are guaranteed to exist on any DB that's booted under the current parbaked version. **Renaming or removing columns** counts as breaking and requires a major-version bump.

For per-user app data, **do not extend this model**. Define a related SQLModel table keyed on `users.id`:

```python
from sqlmodel import SQLModel, Field
from uuid import UUID


class Note(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id")
    body: str
```

## Audit events

parbaked emits one audit event per auth-lifecycle action via the `parbaked.audit` logger. There is **no audit-events SQL table** — events go to stdout (or wherever your `logging.Handler` chain points them).

- **Format:** when `log_format = "json"` (default in production), one JSON object per stdout line; when `text`, a human-readable line. Production deploys ship the JSON to CloudWatch / Datadog / Logflare / fly.io's log pipeline.
- **Fields:** `event`, `success`, optional `user_id`, optional `email`, optional `ip`, plus any per-event `extra` keys.
- **Events emitted:** `signup`, `signup.duplicate_suppressed`, `verify`, `verify.fail`, `login.success`, `login.fail`, `approve`, `reject`, `password_reset.request`, `password_reset.fail`, `password_reset.success`, `admin.login.success`, `admin.login.fail`, `admin.logout`, `admin.maintenance.update`, `admin.signin.request`, `admin.signin.success`, `admin.signin.fail`, `user.deleted`, `user.email_change.request`, `user.email_change.fail`, `user.email_changed`, `api_key.created`, `api_key.revoked`.

   `signup.duplicate_suppressed` fires when `/auth/signup` is called with an email that already has an account (#179) — the public response is identical to a fresh signup, but the admin audit feed sees the suppression so abuse patterns are still visible. `user.deleted` fires when the authenticated user soft-deletes their account via `DELETE /auth/me` (#275, GDPR Article 17); the row's UUID is preserved (`user_id`) so consumer tables keyed on `users.id` can be cascaded by consumer code. `user.email_change.request` fires when the user POSTs `/auth/me/email`; `user.email_changed` fires when they verify by clicking the link sent to the new address (`extra` carries `old_email` + `new_email`); `user.email_change.fail` covers expired / replayed / forged verify links.

The list above is the complete set — `tests/test_data_format_guarantees.py` asserts strict parity with the `log_event(...)` calls in `src/parbaked/`, so adding a new event without updating this list (or vice versa) fails the test suite.

**PII and retention.** By default, auth and admin audit records include raw email
addresses and client IPs when available. Restrict access and configure retention
and redaction in any log aggregator that receives these records. Set
`PARBAKED_LOG_REDACT_PII=true` to remove `ip` before the record reaches any
logging handler and replace non-empty `email`, `old_email` and `new_email`
values with `sha256:<16 lowercase hex digits>`. The digits are the first 16 of
the SHA-256 hex digest of the stripped, lowercased email encoded as UTF-8.
Missing fields stay missing. This is pseudonymization, not anonymization:
hashes still correlate events, and other audit fields (including `user_id`)
are unchanged. The setting only applies to parbaked audit events, not to
access logs, consumer logs, or historical records.

Reference: [`parbaked.logging`](../src/parbaked/logging.py).

## Schema version

The `_parbaked_schema_version` table is a single-row marker recording the highest applied migration index. It's read on every boot by `parbaked.migrations.apply_migrations` and lets parbaked know which forward-only migrations to run.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER (always 1) | Primary key. |
| `version` | INTEGER | Highest applied migration index. |

The format is stable across versions — only the value (`version`) changes as parbaked ships new migrations.

## Versioning policy

- **Minor / patch releases:** schemas may gain columns; enum types may gain values; new audit events may appear. **None of these are breaking** — your queries and consumers keep working.
- **Major releases:** column renames, column removals, breaking enum changes, audit-event renames. The CHANGELOG ships a migration recipe (SQL snippet + plain-English explanation) for every breaking change.
- **Format guarantees** (bcrypt, JWT HS256, JSON audit shape) **do not change** across releases. If parbaked ever needs to migrate to a different password hash or token algorithm, it'll dual-write during the transition and the contract here will be updated explicitly.

## How `parbaked eject` packages this

`parbaked eject` produces an archive containing:

- Per-dialect schema DDL (`schema.postgres.sql`, `schema.sqlite.sql`) and a back-compat `schema.sql` (a copy of whichever dialect the live engine speaks).
- A standard-library `restore_sqlite.py` script for loading the SQLite schema and data. SQLite-source exports also include `data/restore.sqlite3`, a native row payload that preserves SQLite storage types, consumer columns present only in the live schema, and `AUTOINCREMENT` high-water marks. Keep it with the archive and protect it like the source database.
- One CSV per table under `data/` — parbaked-owned tables (`users`, `_parbaked_*`) and consumer-defined tables (declared in your `models.py`). NULL handling is the `\N` marker contract below.
- A `MANIFEST.md` listing what's inside and pointing back at this page. The first line is the sentinel `# parbaked-export (v1)` — see "Output-directory contract" below for why the shape is pinned.
- The generated `Dockerfile` and `fly.toml` (so you can take ownership and stop regenerating).
- A `.env.example` listing every `PARBAKED_*` knob the running app respected (secrets shown by name only).
- **Your consumer code** — `hooks.py`, `models.py`, `parbaked.toml`, `pyproject.toml`, `seed.py`, `uv.lock`, `routes/`, `models/`, `web/` (whichever exist). Whitelist-driven; see "Consumer-code copy (#812)" below for the explicit exclusion list.

See [#60](https://github.com/saml7n/parbaked/issues/60) for the eject command. The point of this page is that you can verify every byte in that archive against the formats above with off-the-shelf tools — no parbaked-specific decoder needed.

### Output-directory contract (#290)

`parbaked eject` refuses to write into a non-empty output directory unless either:

1. The directory's `MANIFEST.md` first line starts with `# parbaked-export` (it's a prior eject, safe to overwrite in place), OR
2. The caller passes `--force` (CLI) / `force=True` (Python API / MCP).

`shutil.rmtree` is never run on the output directory. Files are overwritten by name. When re-ejecting over a prior export, a bounded sweep deletes `data/<old-table>.csv` files that were in the prior `MANIFEST.md`'s table list but aren't in the new export — bounded to `data/`, never touching anything outside it. Sidecar files (deploy notes, hand-written READMEs) you keep alongside the export survive every re-eject.

The sentinel shape (`# parbaked-export (v1)`) is part of the format contract. A future breaking change to the export layout bumps the version (`(v2)`, `(v3)`); the leading `# parbaked-export` prefix stays so older consumers parsing the manifest still recognise it as an eject archive.

### CSV NULL marker (#811)

The eject CSVs use **`\N` (backslash + capital N) as the canonical NULL marker** — the PostgreSQL `COPY` convention. Every SQL NULL is written as an unquoted `\N`; strings are always quoted, so the empty string `""` and a literal `"\N"` stay strings. This applies uniformly to all nullable column types — datetime, integer, string, decimal, UUID — so the read side has one rule.

- **Loading into Postgres** with no parbaked tooling: `\copy users FROM 'users.csv' WITH (FORMAT csv, HEADER, NULL '\N')`. The marker is the COPY default; the syntax is verbatim from the [Postgres docs](https://www.postgresql.org/docs/current/sql-copy.html).
- **Loading into SQLite**: run `python restore_sqlite.py restored.db` from the export directory to create a new database and validate its foreign keys. SQLite-source archives restore from the native row payload, not the spreadsheet-safe CSVs. When there is no native payload, the script falls back to CSV, binds `\N` as SQL NULL, and converts UUID columns and active references to them to SQLite's unhyphenated form. Text keys and references to them are left alone unless a non-NULL foreign-key chain connects those values to a UUID column. SQLite's `.import` inserts the marker as text.
- **Loading via `csv.DictReader`** in Python: cells equal to `'\N'` are SQL NULL; convert to `None` before constructing your model. Python's `csv` module drops quoting, so it cannot tell a literal `\N` string from NULL; use `restore_sqlite.py` or Postgres `COPY` if your data contains one. The shared decoder lives at `parbaked.eject._deserialize_cell` (paired with the writer's `_serialize_cell`).

This contract distinguishes "the value is SQL NULL" from "the value is the empty string" — both are valid states in nullable columns, and pre-#811 they collided in the CSV (both wrote as `""`). The marker is symmetric: the writer emits it, the documented decoder consumes it, every nullable type rides on the same one rule.

Consumer JSON columns are written as their stored JSON text, enum columns as their stored labels, and binary columns as `\x`-prefixed hex (Postgres `bytea` input; `restore_sqlite.py` decodes it back to bytes).

### Consumer-code copy (#812)

The export carries your application source alongside the kernel runtime artifacts so it's a self-contained project layout — not just a data dump. The copy is **whitelist-driven** (never a blacklist) so secrets in the project root can't bleed into the archive by accident.

**Copied** (when present at the project root):

- Top-level files: `hooks.py`, `models.py`, `parbaked.toml`, `pyproject.toml`, `seed.py`, and `uv.lock` (not with `--standalone`, whose dependencies differ).
- Top-level directories (recursive): `routes/`, `models/` (the package form of `models.py`), `web/`.

**Never copied** (security):

- `.env`, `.env.*` — production secrets.
- `.parbaked/` — the runtime secrets file (`.parbaked.json` carries the JWT signing key + admin password).
- `.venv/` — gigabytes of platform-specific binaries; would also leak machine paths.
- `.git/` — version-control history (may contain accidentally-committed secrets).
- `__pycache__/`, `*.pyc` — compiled bytecode noise.
- `*.db`, `*.sqlite`, `*.sqlite3` — raw DB files. The CSVs in `data/` carry the row data already.
- `.DS_Store` — macOS Finder noise.

Symlinks are NOT followed: a symlinked `hooks.py` pointing at `/etc/passwd` is skipped with a warning rather than traversed. The exclusion list applies at every level of every directory walk — a `.env` three levels deep inside `routes/` is excluded by the same rule as a top-level `.env`.

Audit before redistributing: parbaked excludes the common-case secrets paths, but if you added secrets to `parbaked.toml`, `pyproject.toml` (a real API key in `[tool.myapp]`, for example) or to a route module the whitelist will still copy it. Treat `parbaked eject` output as no more sensitive than your repo's public files.

---

If you find a mismatch between this page and parbaked's actual behaviour, that's a bug. Open an issue.
