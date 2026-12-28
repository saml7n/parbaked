# Changelog

Follows [Keep a Changelog](https://keepachangelog.com/).

Versions match git tags. Dates are the tag date. Going forward, every
release tag must add a section here — the
[stability contract](docs/data-format-guarantees.md#versioning-policy)
promises a CHANGELOG migration recipe for every breaking change.

## [1.7.0] — 2026-12-28

### Added

- Run `parbaked seed` or the MCP `seed` tool to load local fixtures from `seed.py`.
  Use `ensure_user` and `get_or_create` for repeatable inserts without overwriting existing rows.
  Production requires an explicit override, and `parbaked eject` preserves `seed.py` (#1029).
- Add `FTSIndex` for full-text search over SQLite-backed SQLModel tables, with
  automatic index updates, ranked results, and optional snippets. Eject exports
  the source data without the derived index, which can be rebuilt after restore.
- Opt routes into single-instance realtime with SSE, bounded reconnect
  replay, and per-owner delivery. MCP `add_route(stream=True)` scaffolds
  a stream endpoint, and standalone eject preserves the SSE helpers (#712).
- Add the `parbaked-mcp` console script alias (`parbaked.mcp.server:run`) alongside `parbaked` so MCP registries that auto-discover entrypoints start the stdio MCP server directly without emitting CLI help text (#962).

### Changed

- New projects and the Claude plugin's MCP server now pin parbaked 1.6.0 from PyPI (#980).

### Fixed

- Standalone eject now ports FTS5 search, realtime submodule imports, and
  fixture helpers in `seed.py` so exported apps can run without Parbaked.
- Forward `SIGTERM`/`SIGINT`/`SIGHUP` (translating `SIGHUP` to `SIGTERM`) in `parbaked dev` directly to the child server process, escalating to a process-group `SIGKILL` on timeout and reaping it before exiting, preventing orphaned dev servers when stopped with active SSE streams, reload mode, or jobs.
- Parse CLI arguments in the standalone `parbaked-mcp` console script (`--help`/`-h` prints usage and exits 0; unknown options/arguments exit 2) to match `parbaked mcp`.
- Accept URL-encoded admin dashboard approve and reject forms for all supported user UUID formats, with or without a trailing slash. CSRF validation and the JSON API's Content-Type requirement are unchanged.
- Set `Cache-Control: no-store` and `Pragma: no-cache` on authenticated admin HTML responses (`/auth/admin`, `/auth/admin/jobs`, `/auth/admin/backups`, and authenticated admin HTML error pages) so browsers do not restore cached admin pages via Back navigation after logout.
- Global `--quiet` / `-q` suppresses human-readable CLI stdout without hiding JSON results or stderr diagnostics.
- `parbaked deploy --json` reserves stdout for a single JSON result and sends subprocess progress to stderr.

## [1.6.0] — 2026-12-27

### Security

- Revoke outstanding password-reset links when a user verifies a change to their email address.

### Added

- Pause signups or serve a maintenance page without redeploying via
  `parbaked maintenance`, the admin dashboard, or `/admin/api/maintenance`.
  File-backed SQLite apps retain the mode across restarts, and health and
  admin routes remain reachable during full maintenance (#1027).
- Add per-user scoped API keys for scripts, CLIs, and internal ops dashboards (#1028). Active users can create, list, and revoke keys via `POST /auth/me/api-keys`, `GET /auth/me/api-keys`, and `DELETE /auth/me/api-keys/{key_id}` (session JWT required). Operators can manage keys via `/admin/api/users/{email}/api-keys` or `parbaked users api-keys create|list|revoke`.
- Authenticate requests with `Authorization: Bearer pbk_...` or `X-API-Key: pbk_...` on `current_user` routes, and gate consumer routes on required scopes with `Depends(require_scopes(...))`. Only SHA-256 key digests are stored; raw keys are returned once at creation and redacted from access logs.
- Configure an SMTP server with `PARBAKED_SMTP_HOST` (port 587 by default),
  optional credentials, and `PARBAKED_FROM_EMAIL` to send outbound email
  without a Resend account or extra dependencies. Resend still takes
  precedence when configured (#1034).
- Add a short v1.5.0 demo of scaffolding an invite-only app, running its admin
  dashboard locally, and exporting to standalone FastAPI.
- Add a release version bump helper that keeps package, example and MCP metadata in sync, previews edits, optionally assembles changelog fragments, and validates release consistency.
- Add an `llms.txt` quick reference and an agent skill for building Parbaked apps, plus a Claude Code plugin that bundles the skill and MCP server.
- Publish stable releases to the Official MCP Registry via GitHub OIDC after PyPI publishing succeeds.
- Added two Fly.io-ready hobby apps: an invite-only bookmark board and a club RSVP tracker with admin-managed events.
- Retry, cancel, and purge individual jobs from the admin Jobs dashboard with
  CSRF protection and audit logging (#700).
- Show queue setup guidance when no job functions are registered and the queue
  is empty (#754).
- Show a colour-coded worker heartbeat indicator (green / amber / red stale)
  with poll interval and PID in the admin Jobs dashboard, backed by a
  SQLite-persisted heartbeat updated on each worker poll (#701).
- Show a clickable queue health summary strip (pending, running, rolling-24h
  done/failed counts, and oldest pending age) above the admin Jobs table,
  computed in a single SQL aggregate query and supporting `?since=24h` (#702).
- Add a server-side function-name filter dropdown (`?function=<ref>`) to the
  admin Jobs dashboard that combines with status and `since` filters (#703).
- `parbaked backup [--out PATH]` writes a consistent copy of the SQLite database using SQLite's online backup API (default `.parbaked/backups/parbaked-YYYY-MM-DD.db`), with `--json` output (#704).
- `parbaked restore PATH --yes` restores a backup after checking it is a parbaked SQLite database whose schema version is not newer than the installed parbaked; it refuses without `--yes` or while a server holds the database's `<db>.server.lock`, and saves a `pre-restore-*.db` copy first (#704).
- The app takes a scheduled backup on boot (`parbaked dev` and production) and every 24 hours, keeping the last 7 daily and 4 weekly backups; `--out` backups are never pruned, even when named like a scheduled one. Configure with the `[backups]` block in `parbaked.toml` (`enabled`, `dir`, `daily`, `weekly`, `hours`) or `PARBAKED_BACKUPS_*` env vars (#704).
- `/auth/admin/backups` lists backups with size and timestamp and serves downloads to signed-in admins; only files from the listing can be downloaded (#704).
- Add local-disk, eject-friendly file uploads (`parbaked.uploads`), `[uploads]` config in `parbaked.toml`, `GET /uploads/{table}/{row_id}/{filename}` with auth gating and optional signed URLs, MCP `file` field + multipart POST generation, and `uploads/` export in `parbaked eject` (#705).
- Register recurring queue jobs with UTC cron or `every` schedules, with restart catch-up
  limited to one run. View and pause or resume schedules from Admin, the CLI, or MCP (#708).

### Changed

- Focus PyPI metadata on Python hobby app backends, FastAPI, SQLite, invite-only auth, MCP, and standalone eject.
- Generated `fly.toml` sets `PARBAKED_BACKUPS_DIR=/data/backups` so backups persist on the existing `parbaked_data` volume. A second `[[mounts]]` entry is not used because a Fly Machine can mount only one volume (#704).
- The scaffolded `.gitignore` ignores `*.server.lock` and `*.restore.lock` (#704).
- The server refuses to boot while another server or `parbaked restore` holds the database lock, so a second worker on the same SQLite file (e.g. `--workers 4`) no longer starts; the README and AGENTS.md examples now use one worker (#704).
- The admin Backups page hides pre-restore copies that kept a WAL or journal file, since a single-file download would miss committed data; the copy and its sidecars stay on disk for recovery (#704).
- Backups are written in rollback-journal mode, and restore validates backups without creating `-wal`/`-shm` files (#704).
- Restore keeps unexpired admin-session revocations from the live database, so restoring an older snapshot cannot revive a logged-out admin session (#704).
- Offline CLI and MCP database writes (e.g. `parbaked users approve` / `reject`) hold `<db>.restore.lock` for each transaction and fail with an `ok: false` error while `parbaked restore` runs, instead of committing a write the restore would then overwrite (#704).
- `parbaked new` now pins scaffolded apps to `parbaked[mcp]==1.5.0` from PyPI instead of `1.4.1a5` (#980).

### Fixed

- Check MCP registry compatibility against the latest available prior stable release when starting a new minor release line.
- Keep `parbaked-export/` out of deploy images and git in the `.dockerignore`
  and scaffold `.gitignore` templates.
- `parbaked eject` now includes `parbaked.toml` and `uv.lock`, so `docker build .`
  works in the export. The export's `.dockerignore` keeps `data/` out of the image.
- Declare consumer enum types in `schema.postgres.sql`.
- Write SQL NULL as unquoted `\\N` in eject CSVs, and export JSON as JSON text,
  binary data as hex and enums as their stored labels.
- `restore_sqlite.py` keeps literal `\\N` strings when loading from CSV and
  restores API key IDs in SQLite's UUID format.
- Keep full precision for JSON floats in eject CSVs, and stop formula-escaping
  negative numbers, so negative enum labels restore from CSV.
- Remove a `database_url` that points outside the export from the exported
  `parbaked.toml`, and keep a `uv.lock` created inside the export on re-eject.
- Count a job left running when a worker stops against its retry budget. Jobs
  with no attempts left are marked failed on restart instead of running again.
- Clarify queue retry delays and the restriction against purging pending jobs
  in the agent guide.
- Preserve consumer foreign keys, their update and delete actions, and check
  constraints from the live SQLite database in default and standalone eject.
  Restore with the bundled `restore_sqlite.py` script and native row payload
  for lossless SQLite-to-SQLite restores into an owner-only database.
- Display scheduled jobs' `run_after` timestamps with the UTC offset (#471).
- Require a bare email address for the configured mail sender; Parbaked adds the display name.
- Document standalone eject in the README and agent guide, and make the
  generated manifest describe the runtime used by each export mode (#972).

### Tests

- Add `tests/test_backup_restore.py` covering online backup, retention, scheduling, restore guards, CLI JSON/exit codes in a real subprocess, admin listing/download auth and path safety, and the Fly template (#704).

## [1.5.0] — 2026-12-26

### Security

- Production HTTP responses now include `Strict-Transport-Security: max-age=31536000; includeSubDomains` by default (#816).
- Temporarily lock password sign-in after repeated failures and notify the
  verified email address when email is enabled. Configure the threshold
  and duration in `[auth]` (defaults: 5 attempts and 15 minutes), or clear a
  lockout with `parbaked users unlock <email>` (#825).
- Revoke existing user sessions on password change with the `pwd_iat` session
  claim. Operators can revoke sessions without changing the password with
  `parbaked users revoke-sessions <email>` (#826).

### Added

- Create single-use, pre-approved signup links with `parbaked users invite [email] [--expires-hours N] [--json]` or `POST /admin/api/users/invite` with an admin Bearer token. Share the link privately; email delivery is not required. Omit the email to let the recipient choose their signup address. The default lifetime is seven days (`PARBAKED_INVITE_TOKEN_EXPIRY_HOURS`). Existing accounts cannot redeem an invite, and ordinary signups still require approval.
- Revoke unused signup links with `parbaked users revoke-invite <jti> [--json]` or `DELETE /admin/api/users/invite/{jti}` with an admin Bearer token. The invite ID (`jti`) is returned when you create the link. Revocation invalidates the link without affecting existing users.
- Set `PARBAKED_MAGIC_LINK_LOGIN_ENABLED=true` to offer existing active users passwordless sign-in alongside password login. Request a link with `POST /auth/magic-link/request` and an `email`. Users follow the emailed link and confirm sign-in; opening the page alone does not consume the link. API clients redeem it with `POST /auth/magic-link/verify` and a `token`. Links expire after 15 minutes by default (`PARBAKED_MAGIC_LINK_EXPIRY_MINUTES`); only the latest link is usable, and only once. Email uses the configured transport (console in local dev without Resend).
- Add `parbaked doctor` CLI command (with `--json`) and matching `doctor` MCP tool to check SQLite integrity, model-vs-DB schema drift, disk headroom, secrets, pending migrations, email config, and Fly readiness (#1026).
- Send custom messages through the app's configured email backend with
  `from parbaked import send_email`, including an optional HTML body.
- Add `server.json` lockstep consistency check across release lines in `tests/test_release_consistency.py` verifying `packages[0].identifier`, `registryType`, and `runtimeArguments` against the prior stable tag (#461).
- Add `.github/workflows/cut-release.yml` (`workflow_dispatch`) to validate version lockstep, run tests, and create/push annotated `vX.Y.Z` release tags from `main` (#375).
- Publish the JSON admin API in OpenAPI and document its response envelopes in AGENTS.md (#462).
- Add `POST /admin/api/logout` to revoke the presented admin Bearer token (#463).
- Re-export `JobPolicy` from `parbaked` as a public symbol (#476).
- Document audit-log PII and add `PARBAKED_LOG_REDACT_PII` to hash email
  addresses and omit IPs from audit events (#536).
- Limit the durable queue to 1,000 pending jobs by default. Configure
  `PARBAKED_QUEUE_MAX_PENDING` (0 disables the cap); at capacity, new
  enqueues raise `QueueFullError` without blocking idempotent lookups (#809).
- Add `.github/workflows/release.yml` to automatically publish stable `vX.Y.Z` tags to PyPI via OIDC trusted publishing, with `workflow_dispatch` support for publishing a specific stable tag.
- Add `parbaked eject --standalone` and its MCP equivalent to export a
  FastAPI entrypoint, dependencies, and Dockerfile that run without
  installing parbaked (#972).

### Changed

- `GET /admin/api/users` returns users in ID order in pages of 100 by default, capped at 1000, with a `next_cursor` for subsequent pages (#464).
- Add a canonical "What does it cost to run?" section to `README.md`, align `AGENTS.md`'s deploy section with current Fly.io pricing and Free Plan allowances, and surface a one-line Fly.io cost estimate at the start of `parbaked init` (#493).
- Refactored the catch-all SPA frontend mount (`SPAStaticFiles`) into a dedicated ASGI middleware (`SPAFallbackMiddleware`) that handles scope-type discrimination (HTTP, WebSocket, lifespan), owns its backend-reserved prefix/exact configuration, and wraps a plain Starlette `StaticFiles` (#797).
- Formalised kernel middleware stack ownership in `parbaked.runtime._MIDDLEWARE_STACK` with `SecurityHeadersMiddleware`, mandatory vs optional enforcement, and ordering documentation in `docs/middleware-ownership.md` (#837).
- Contributors now add per-PR changelog fragments, which can be assembled into the release changelog without conflicts between parallel PRs (#960).

### Fixed

- Preserve consumer table schemas and data when MCP `eject` runs after the project's models have already been imported.
- Use the configured base URL or running dev port in MCP `users_approve` welcome emails.
- Require a bare email address on HTTP `/auth/signup`, matching the email shape contract in #1011.
- `parbaked admin reset-password` now creates the secrets file, including a custom `--secrets-file`, with mode `0600`, and tightens an existing one (#1060).
- `parbaked dev` can restart immediately on a port still in `TIME_WAIT` instead of reporting it as already in use (#1060).
- Retrying a running job no longer tells operators to cancel it after it finishes; the error now says what to expect (#1060).
- `DELETE /auth/me` returns HTTP 500 and leaves the account row unchanged
  if its `on_delete` hook fails (for example, on a foreign-key constraint),
  instead of reporting success while consumer rows remain (#275).
- `parbaked.require_admin` now accepts Admin Bearer JWTs (`Authorization: Bearer <jwt>`)
  in addition to the `parbaked_admin_session` cookie, preserving expiry, per-app
  issuer, revocation, and non-admin rejection (HTTP 403 for valid user Bearer JWTs)
  checks while leaving HTML admin cookie and CSRF protections unchanged (#462, #463).
- Stop the Fly deployment wizard when importing secrets fails, rather than
  proceeding to deploy without them (#798).
- Remove process-global `os.chdir()` mutation from `create_app(config_path=...)` by threading `project_root` explicitly through config loading, model/hook autoloading, route discovery, relative SQLite/secrets resolution, and frontend mounting (#801).
- Isolate auto-discovered route modules in `sys.modules` under a per-app `parbaked_routes_<app_id>.*` namespace so multiple apps with the same `routes/` layout no longer overwrite each other's modules (#802).
- Run timeout-bearing queue jobs in child processes and stop the process
  before marking a timed-out attempt failed. Ordinary job exceptions
  still retry. In-memory SQLite jobs use threads to share the worker's
  database, as do unimportable jobs on platforms without fork (#804).
- Keep the app's configured email transport and queue settings available
  to spawned timed jobs (#804).
- Roll back SQLite schema changes when a migration fails so a subsequent
  startup can retry the migration (#810).
- Wrap all SQLite concurrent-race errors across `apply_migrations` (including `database is locked` contention and duplicate schema-version PK races in `_set_version`, `_users_table_exists`, post-create steps, and forward migrations) as `MigrationStateCorrupt` instead of leaking raw SQLAlchemy exceptions.
- Preserve the job queue's partial unique idempotency index in the PostgreSQL
  schema export (#970).

### Tests

- Added regression and ordering tests for `SPAFallbackMiddleware` and `_MIDDLEWARE_STACK` in `tests/test_middleware_ownership.py` (#797, #837).
- Verify that webhook signature prefixes match the configured HMAC algorithm without breaking bare hex or Stripe signatures (#799).
- Add Hypothesis (`hypothesis>=6.100`) to `[project.optional-dependencies].dev` and property-based tests in `tests/test_validators_properties.py` covering `validate_host`, `validate_path_arg`, `_validate_app_name`, `decode_jwt`, `tool_add_model` annotation parsing, and `_is_valid_email_shape` (#827).

## [1.4.1] — 2026-12-25

Stable release of the v1.4.1 hotfix cycle. The alpha entries below
document earlier changes; the following changes landed after a11.

### Security

- GDPR-erased account placeholders can no longer be restored or approved (#1017).
- Admin job dashboard pagination escapes reflected query parameters, and row-load failures return a generic error instead of exposing exception details (#1033).
- Raised the minimum supported `python-multipart` version to `0.0.37` (#1032).

### Fixed

- The pending approval screen checks `/auth/me` on **Refresh status** without sending users back to sign-in when their session is still valid (#1018).
- JWT issue times keep sub-second precision so a token minted after a password reset is not revoked just because it was issued in the same second (#1020).
- MCP-only tools no longer suggest nonexistent CLI commands when invoked outside a project (#1023).

### Tests

- Added cross-platform smoke tests that install the built wheel and exercise the generated project and MCP entry point (#1016).
- Added end-to-end tests for CLI JSON and MCP user-management envelopes, including intentional differences in what each surface discloses (#1021).

## [1.4.1a11] — 2026-12-24

Eleventh alpha of the v1.4.1 hotfix cycle — the a10 authoritative FULL-SUITE
findings, all six folded per the PM all-six ruling (1 MED + 4 pre-existing
LOWs + 1 cosmetic). Public Git tag only. No PyPI or MCP Registry release.

### Security

- **Display-name senders slipped the #1004 `--from` guard (#1011).** Pydantic's
  `EmailStr` EXTRACTS the addr-spec from RFC 5322 name-addr form
  (`"Spoof <attacker@evil.com>"` validates), so the guard's predicate passed
  while the raw display-name string persisted to `.env` — nesting into a
  spoofable `"{app_name} <Spoof <attacker@evil.com>>"` header on every
  outbound email. The shared predicate is now *valid AND bare* (structural
  angle-bracket reject — RFC name-addr requires the brackets; round-trip
  equality would false-reject case/IDN-normalized bare addresses). One change
  tightens every consumer (CLI users/email verbs, 4 MCP tools, HTTP admin
  path-params) with a new distinct diagnostic message; uppercase-domain and
  padded bare addresses are pinned as still-accepted (the #1001 × #1011
  interaction).

### Fixed

- **Fresh installs selected incompatible FastAPI and MCP releases.** Cap
  FastAPI below 0.137 and MCP below 2 in the package and generated projects
  to preserve routing and MCP server compatibility. The scaffold's parbaked
  pin and Git override are unchanged.
- **`_is_eligible` lacked the `_as_utc` coercion its sibling filter has had
  since #446 (#1010).** A naive-but-valid `started_at` (off-band write) raised
  `TypeError` inside the pickup loop — a head-of-line stall, the same failure
  class #996 closed for corrupt timestamps. Same invariant, last site.
- **All three user-view surfaces emitted tz-naive timestamps (#1009).** The
  missed sibling of the #1005 jobs fix: the user projection was built inline
  at six sites (admin API, MCP, CLI × view/list), none coercing. Now ONE
  shared `as_utc`-coercing projection in `parbaked.operations.users` serves
  all six (source-pinned); the canonical `as_utc` helper moved to neutral
  `parbaked._time` (queue re-imports under its historical name).
- **`tool_admin_bearer` coerced string `ttl_hours` despite `strict=True`
  (#1007).** Now rejects non-ints outright with the same wording the jobs
  tools use — closes the intra-MCP strict-int asymmetry (#999/#765 family).
- **Upstream HTTP error bodies flowed multi-line into single-line WARNs
  (#1008).** `post_json` collapses the (truncated) body to one physical line
  before composing `HTTPEmailError`.

### Changed

- **Scaffold `_example.py` @ratelimit snippet now shows its own import
  (#1012).** Verbatim copy hit `ImportError` (`from parbaked import
  ratelimit` was missing while the require_admin example showed its import) —
  same agent-native first-touch class as #1003; template pin extended.

## [1.4.1a10] — 2026-06-11

Tenth alpha of the v1.4.1 hotfix cycle — the a9 authoritative FULL-SUITE
findings: 1 MED + 1 LOW. Git tag only — no PyPI (private-repo / tag-only
flow).

### Fixed

- **`--from` sender was unguarded on both email verbs (#1004).** Surface #5 of
  the #965→#981→#994→#998→#1004 email-shape family — and the one #998's own
  sibling-checklist wrongly disposed as "deliberately not validated". A
  surrogate `--from` crashed `email setup`'s persist path (`_write_env` →
  `write_text` raises a raw `UnicodeEncodeError` before Resend semantics ever
  matter) and any malformed shape was silently written to `.env`; `mail_from`
  is bare-address-only by contract (the display name is composed from
  `app_name` by `effective_mail_from_header()`). Both verbs' explicit
  `--from` now routes through the shared guard before persisting/sending.
  **Family closure by enumeration (PM meta-ruling):** the email-typed
  parameter surface is now exhaustively enumerated, and a new
  parameter-binding lock (`test_every_email_typed_param_routes_through_shared_guard`)
  introspects every CLI command and MCP tool — an email-named parameter that
  doesn't route through the shared guard fails at authoring time.
- **`jobs list` mixed tz-naive and tz-aware timestamps in one record
  (#1005).** ORM writes (`enqueued_at`, `completed_at`) strip the UTC offset
  via SQLAlchemy's sqlite bind format while the worker's raw-SQL claim write
  (`started_at`) keeps it, so a single record mixed `…T08:00:00` and
  `…T08:00:00+00:00`. The shared CLI/MCP projection (`_record_to_dict`) now
  coerces every timestamp through `_as_utc` — all four emit uniformly
  tz-aware, on both surfaces, without touching stored rows.

## [1.4.1a9] — 2026-06-09

Ninth alpha of the v1.4.1 hotfix cycle — the a8 authoritative FULL-SUITE
findings: 2 MED + 2 LOW, all surfaced by the exhaustive Phase 2A CLI sweep
(the a8 fixes themselves verified clean). Git tag only — no PyPI
(private-repo / tag-only flow).

### Security

- **`parbaked eject -o <outside-cwd>` human mode wrote the export outside the
  project (#999).** The strict-subdirectory path-containment guard lived only
  in `tool_eject` (the MCP layer), which the CLI reaches solely via `--json`
  delegation — human mode called the eject machinery directly and exported
  `.env.example` + the data dumps to an arbitrary path with RC=0. The
  containment check now lives in the eject **operation**
  (`parbaked.eject.eject`), so CLI human, CLI `--json`, MCP, and direct Python
  callers all gate through one rule; `tool_eject` keeps its envelope-level
  pre-check as defence-in-depth. Both CLI modes are pinned side-by-side in
  `test_eject.py`.

### Fixed

- **`parbaked email test` validated nothing about the recipient (#998).** The
  5th email-arg CLI verb — and the one the #965→#981→#994 email-shape family
  kept missing because it isn't a `users` verb. A lone-surrogate recipient
  crashed the rich-console echo with a raw `UnicodeEncodeError` traceback;
  any malformed shape was round-tripped to Resend just to be rejected
  remotely. The shared guard (`parbaked.cli._email_guard`, hoisted out of
  `cli/users.py`) now runs before config/key resolution and any outbound
  call, in both output modes. The #994 AST source-lock and the parity matrix
  both grew to cover the email surface, so a 6th email-taking verb fails at
  authoring time.
- **Whitespace-padded emails missed the lookup on every surface (#1001).**
  Pydantic's `EmailStr` accepts `'alice@x.com '` and validates the *stripped*
  form — but the CLI `users` verbs, the MCP `tool_users_*` tools, and the
  HTTP admin `{email}` handlers all kept the raw padded string for the DB
  lookup, surfacing a confusing `no user with email` miss for a valid
  address. New shared `normalize_email` (in `parbaked.auth._email_shape`)
  now strips at every boundary before validation + lookup; padded-but-valid
  addresses resolve on all three surfaces (parity-tested).

### Changed

- **Scaffold `_example.py` no longer references the nonexistent
  `parbaked add-route` CLI verb (#1003).** Route-adding is MCP-only
  (`tool_add_route`); an agent following the old docstring hit a "No such
  command" error on its first route. The template now says so explicitly, and
  a negative pin keeps phantom CLI verbs out of the scaffold.
- **`jobs purge --older-than` integer-parse error shows varied unit examples
  (#1000).** `--older-than bogus` lands in the integer branch (the trailing
  `s` of "bogus" is a valid suffix) and the examples echoed that accidental
  suffix twice (`'7s', '24s'`) — reading as "only seconds are valid". The
  examples now show the full `'7d', '24h', '30m', '60s'` spread.

## [1.4.1a8] — 2026-06-08

Eighth alpha of the v1.4.1 hotfix cycle — the a7 authoritative FULL-SUITE
findings: 3 LOW, 0 BLOCKER/HIGH/MED. The cycle is essentially landed; this is
the trailing LOW sweep. Git tag only — no PyPI (private-repo / tag-only flow).

### Fixed

- **HTTP admin API 404 reflects the email via `repr` (#994).** Sibling-miss of
  the #981 family: `admin_api._find_user_by_email`'s 404 branch interpolated the
  unresolved `{email}` raw (`detail=f"no user with email {email}"`) while every
  other email-input site (the four CLI `users` verbs, the four MCP `tool_users_*`
  tools) already used `{email!r}`. Aligned the one remaining site to `{email!r}`
  so a control-byte / whitespace address can't reflect raw into the JSON
  `detail`, matching the canonical-rejection wording the shape-guard branch above
  it already emits. Sibling-sweep: this was the only raw-`{email}` reflection
  left in `admin_api.py`; all 8 CLI/MCP sites confirmed already `!r`.
- **Worker no longer stalls the whole queue on one corrupt row (#996).** A single
  off-band-corrupt pending row (raw-sqlite tamper / hand-edit leaving e.g.
  `enqueued_at='NOT-A-TIMESTAMP'`) wedged the durable queue: `_pick_eligible_job`'s
  ORM `select(JobRecord).order_by(enqueued_at).limit(10).all()` decoded the corrupt
  timestamp inside `.all()` and raised before any row could be claimed, so the
  corrupt row — being oldest/pending — sat at the head of every batch forever and
  every job behind it starved (head-of-line stall), while the poll loop logged a
  misleading "skipping" WARN it never acted on. Fix mirrors the #968 raw-walk:
  pull `(id, enqueued_at)` via raw SQL (no datetime decode), validate each sort
  key in Python and SKIP corrupt rows (with the rate-limited recovery WARN — now
  accurate), then materialise only the good candidates by id (per-row guarded, so
  a corrupt `started_at`/`run_after` on a different row is skipped too). One bad
  row can no longer abort the batch. New regression test pins that a corrupt
  head-of-line row doesn't block a good row behind it.

### Changed

- **Scaffold `@ratelimit` snippet documents the required `request: Request`
  param (#995).** The `routes/_example.py` docstring showed `@ratelimit("5/minute")`
  over `def submit(...)` without the `request: Request` parameter slowapi needs to
  key the per-IP bucket — copying the snippet verbatim produced a route that fails
  to start. Updated the snippet to declare `request: Request` and note the
  `from fastapi import Request` import; doc/template only, no behaviour change.

## [1.4.1a7] — 2026-06-08

Seventh alpha of the v1.4.1 hotfix cycle — the a6 FULL-SUITE findings: one
BLOCKER (#980, the scaffold pinned the live dev `__version__` which is
unresolvable under the new private/tag-only flow, breaking `parbaked new` /
`parbaked dev`), plus the third email-input surface gap (#981, HTTP admin API
adopts the shared `_email_shape` helper), migrate-status migrated-vs-current
reporting (#982), and CLI/MCP surrogate-email error-text parity (#983). Git tag
only — no PyPI publish (private-repo / tag-only flow). The 68 existing PyPI
releases (v1.4.0 chain + v1.4.1a1..a5) are untouched. Milestone v1.4.1 is empty
after this cut. TESTER fires the FULL 11-phase suite via local-wheel-build off
the v1.4.1a7 tag; 0 findings → STABLE-READY → Sam-approved cut → tag v1.4.1.

### Fixed

- **CLI/MCP surrogate-email error-TEXT parity (#983).** Follow-up to the #965 envelope-shape parity: a lone-surrogate email (`"\ud800@x.com"`) was rejected by both surfaces, but with *different wording* — MCP emitted the diagnostic `email contains surrogate codepoints (not valid UTF-8)` (the #714/#727 MCP-only inline pre-guard) while the CLI fell through to the generic `invalid email format: '<value>'`, a path the #965 parity test didn't cover. Moved the surrogate detection + canonical message into the shared `parbaked.auth._email_shape` helper (new `has_surrogate_codepoints` predicate + `SURROGATE_EMAIL_ERROR` constant; `email_shape_error_envelope` now emits the surrogate message first, the generic message otherwise). Removed the four duplicated MCP-only inline surrogate pre-guards in `tool_users_show / approve / reject / issue_reset` — the helper is now the single owner, so CLI + MCP (and the HTTP admin API once #981 adopts the same helper) emit byte-identical core text. The more-diagnostic surrogate string is promoted as canonical (it names *why* the value isn't a transmittable address); non-surrogate malformed input stays `invalid email format`. Parity test extended to pin both the cross-surface text match and the surrogate-vs-generic distinction.
- **Email-shape validation parity — HTTP admin API adopts the shared helper (#981).** #965 hoisted email-shape validation into the shared `parbaked.auth._email_shape` helper and wired the CLI + MCP surfaces to it, but the JSON+Bearer HTTP admin API — a **third** email-input surface — never adopted it. The four `/admin/api/users/{email}` handlers (`GET`, `.../approve`, `.../reject`, `.../reset-password`) called `_find_user_by_email` with no shape guard, so a malformed `{email}` path-param (`not-an-email`, `@`, `foo@`) fell through to a misleading `404 no user with email <value>` — byte-identical to the response a well-formed-but-absent address gets — instead of the canonical `invalid email format: '<value>'` rejection the CLI + MCP emit. Routed all four handlers through the same shared `email_shape_error_envelope` helper (one call site, in `_find_user_by_email`, before the DB lookup); malformed shapes now return a structured **400** carrying the same canonical core message, consistent with the sibling `invalid status_filter` 400 already in this module. The invariant is now "EVERY email-input surface (CLI, MCP, HTTP admin API) validates email shape via the single shared `_email_shape` helper and produces the same canonical rejection." Also folds in the Phase 2G raw-email-reflection LOW (same handler): the canonical message embeds the offending value via `repr`, which escapes control bytes / newlines, so a percent-encoded control byte in the path can't inject raw bytes into the JSON `detail` (the response is `application/json` + `X-Content-Type-Options: nosniff`, so no HTML-render / XSS surface either way). The CLI×MCP parity test was extended to a **three-surface** matrix and renamed `tests/test_email_shape_parity_cli_mcp.py` → `tests/test_email_shape_parity_all_surfaces.py`, so a future 4th-surface email entrypoint that skips the shared helper fails the test rather than shipping silently. Sibling-sweep of every email-input site: CLI `users` verbs + MCP `tool_users_*` already route through the helper (post-#965); the HTTP admin API is the gap fixed here; the HTTP user-facing auth endpoints (signup / login / change-email / password-reset request in `auth/router.py`) validate via pydantic `EmailStr` at the request-model boundary (422) and the token-verify defense-in-depth path (`auth/tokens.py`) already calls the shared predicate — both out-of-scope as they enforce the same shape via the same underlying pydantic validator. No 4th un-guarded surface found.
- **`parbaked new` + `parbaked dev` no longer break under the tag-only flow (#980).** The scaffolder pinned the generated app's `pyproject.toml` to `parbaked[mcp]==<live __version__>`, but since the 2026-05-29 private/tag-only cutover that version isn't on PyPI — so `uv run` (which re-resolves the project on every `parbaked dev`) failed with `No solution found … no version of parbaked[mcp]==<live>` and the dev loop never booted. Introduced a dedicated `_SCAFFOLD_PARBAKED_PIN = "1.4.1a5"` constant in `operations/scaffold.py`, decoupled from the live `__version__`, so freshly-scaffolded apps pin the last *PyPI-published* version and resolve cleanly. The constant carries a `*** BUMP THIS ON THE NEXT PyPI RELEASE ***` marker. The `parbaked deploy` Dockerfile inherits the pin transitively (it `uv sync`s the consumer's `pyproject.toml` + `uv.lock` — no separate parbaked-version pin), so the same fix covers the deploy path. The git-install pinning (#355) and the `{{PARBAKED_VERSION}}` badge placeholder (which reports *which* parbaked produced the scaffold) are unchanged DEV-VERSION sites. Verified empirically: `parbaked new` + `uv lock` now resolves parbaked 1.4.1a5 from PyPI where the a6 pin reproduced the `No solution found` error.
- **`parbaked admin migrate --json` distinguishes migrated-vs-current (#982).** Pre-fix, the `--json` envelope hardcoded `"status": "up_to_date"` regardless of whether forward steps actually ran — a genuine 6→11 migration reported `up_to_date` despite advancing the schema, so a deploy script branching on "did the schema change?" couldn't tell. `apply_migrations` now returns a `MigrationResult` (`from_version` / `to_version` / `applied`); the envelope derives `"status": "migrated"` (with `from_version` < `to_version` and `applied` > 0) when steps ran, and keeps `"up_to_date"` with `applied: 0` when the DB was already current. `schema_version` (== `to_version`) is retained for back-compat; new `from_version` / `to_version` / `applied` fields are additive. Sibling: the human banner now prints `applied N migration steps (schema X → Y)` rather than always `schema is up to date`. Sibling-sweep: `parbaked status` (CLI + `--json`) and MCP `tool_status` already derive `up_to_date` accurately from `current == latest` (read-only state, REPORTS-ACCURATELY, untouched); the `parbaked dev` pre-flight only probes for schema-version corruption and emits no migrated-vs-current status string (OUT-OF-SCOPE); no admin-UI migration-status display exists (no site).

## [1.4.1a6] — 2026-06-02

Sixth alpha of the v1.4.1 hotfix cycle — the a5 FULL-SUITE Phase 8 findings (1 MED + 3 LOW + 1 doc) plus the #812 eject-scope clarification. **First release under the private-repo / tag-only flow** — `release.yml` + `publish-mcp.yml` + `codeql.yml` were removed (no PyPI publish, no MCP Registry, no GHAS); this version exists as a git tag only. The 68 existing PyPI releases (v1.4.0 chain + v1.4.1a1..a5) are untouched.

### Fixed

- **CLI/MCP email-format validation parity (#965).** v1.4.1a5's #934 fix landed only on the MCP surface (and missed `tool_users_issue_reset`). The four CLI verbs (`parbaked users show / approve / reject / issue-reset`) still surfaced malformed email as `no user with email '<value>'` instead of `invalid email format: '<value>'`. Hoisted the predicate + envelope into a shared `src/parbaked/auth/_email_shape.py`; both CLI and MCP now consume the same helper, and a 62-case parity test (`tests/test_email_shape_parity_cli_mcp.py`) asserts byte-identical rejection envelopes across the surface×verb×payload matrix so a future single-surface fix fails the test rather than shipping silently.
- **`tool_dev` honors the broken-toml gate (#966).** Sibling-gap of #924: `tool_dev` returned `ok=True` + a pid for a server that couldn't boot when `parbaked.toml` was malformed (the spawned uvicorn died immediately). Wired the same `load_config()` precheck `tool_add_route` / `tool_add_model` use, firing before any subprocess spawn. Sibling-sweep confirms the broken-toml-gate family is now complete across all MCP tools that touch an existing project (1 fixed, 17 already-wired, 2 pre-creation out-of-scope).
- **`parbaked jobs purge` no longer silently skips corrupt-timestamp terminal rows (#968).** Sibling-family of #913 / #952 on the PURGE path. Pre-fix, the cutoff comparison was SQL-side string-vs-datetime: a non-ISO `completed_at` value (raw-sqlite hand-edit such as `UPDATE _parbaked_jobs SET completed_at='also-bad' WHERE id=N`) never matched `WHERE completed_at < cutoff`, so the corrupt row was silently excluded from the sweep and reported `purged 0 row(s)` — the only way to remove it was manual SQL. The corruption-envelope family established by #913 / #952 already covered list / retry / cancel / worker poll / eject / admin UI but missed purge specifically. Fix rewrites the candidate-selection in `purge_jobs` to walk rows via raw SQL (`text("SELECT id, completed_at FROM _parbaked_jobs WHERE status IN (...)")`), parse each timestamp in Python with `datetime.fromisoformat`, and classify into eligible / inside-cutoff / corrupt — corrupt-timestamp rows are surfaced in the envelope as `corrupt_skipped` by default rather than silently dropped. New `--include-corrupt` flag (CLI) / `include_corrupt=True` parameter (MCP `tool_jobs_purge`) is the operator escape hatch to delete corrupt rows by id; count lands in `corrupt_deleted`. Non-JSON CLI output also mentions the skipped-count and the `--include-corrupt` hint so operators not piping through `jq` still see the situation. Sibling-sweep: every `_parbaked_jobs` row-write / row-comparison path checked — list / retry / cancel / worker poll-loop / eject / admin dashboard already corruption-aware via `_CORRUPT_ROW_EXC`; purge widened in this PR; `_record_to_dict` / `JobWorker._tick` / `enqueue` are write-path sites that read normalised data and are OUT-OF-SCOPE.

### Changed

- **`parbaked version` subcommand output parity (#967).** The `version` subcommand printed a bare `1.4.1aN` while `--version` / `-V` printed `parbaked 1.4.1aN`. Aligned all three surfaces to emit `parbaked <v>` so agents parsing either path get the same string.

### Documentation

- **`MANIFEST.md` JWT-claim list now includes the mandatory `iss` claim (#969).** The `parbaked eject` MANIFEST listed session-JWT claims as `sub`/`iat`/`exp` but omitted the `iss` (issuer) claim that #537/#747 made mandatory on every token. An app re-implementing verification from the MANIFEST alone would have skipped the issuer check (and the cross-app-token-confusion defense). Added `iss` to the documented claim list across MANIFEST template + AGENTS.md, noting it's verified on every decode.
- **`parbaked eject` data-portability scope clarified; standalone-runtime lift split off to v1.5.0 (#812 + #972).** Three surfaces (README, AGENTS.md, and the generated `MANIFEST.md` template) now state explicitly what eject frees in v1.4.x versus what's coming in v1.5.0. Today's archive carries data (parbaked-owned + consumer-defined tables as CSVs / per-dialect SQL), consumer code (`hooks.py` / `models.py` / `routes/` / `web/` / `pyproject.toml`, already copied per the original #812 fix), and the parbaked-generated deploy files (`Dockerfile` / `fly.toml` / `.env.example`). The net is real: data + repo + cloud account = walk away anytime. What's **not** yet generated is a parbaked-independent ASGI entrypoint — the export's `Dockerfile` still boots via `uvicorn parbaked.runtime:create_app --factory`, so running the ejected app without parbaked on the dependency list today means writing the FastAPI wiring yourself. The runtime lift (generated `main.py` + de-parbaked `pyproject.toml`) is tracked in #972 for v1.5.0. No behaviour change; docs + MANIFEST template only. Closes #812; #972 remains open as the v1.5.0 deliverable.

## [1.4.1a5] — 2026-05-27

Sixteen fixes spanning the a4 FULL-SUITE Phase 8 verdict (1 BLOCKER + 5 HIGH + 6 MED + 9 LOW + 3 spec/doc), one mid-review STABLE-BLOCKER (#916 advertised-API gap), the v1.4.1a4 prod-incident back-compat shim (#948 fairshare2 startup-validation regression), and the v1.4.1 CodeQL alert triage (141 → ~0 open).

**Headline shapes:**

- **Cross-boundary asymmetry closed.** Single normalised path-claim registry now resolves the four-way `/admin/` ownership split that external-style review (#929 / #930) flagged; rate-limit counter lifted out of the FastAPI handler wrapper into ASGI middleware so pre-handler 4xx rejections actually count (#922) — both are exactly the kind of multi-site drift external review is meant to catch.
- **Watertight 1.4.1 prod-rollback path.** v1.4.1a4's #909 validator regressed fairshare2's existing deployment; the back-compat shim (#948) demotes the production-mode raise to a WARN with a "v1.5.0 will hard-fail" deprecation banner — pre-existing deployments boot cleanly, security rationale preserved for the next minor.
- **Docs-vs-API family fully closed.** Every `from parbaked import X` referenced in AGENTS.md or the scaffold actually imports + works as documented (post-#916 + the #905 self-doc + the #918 public `@ratelimit` decorator).
- **CodeQL alerts: 141 → ~0.** Annotated `_esc` → `html.escape` rename restores sanitizer recognition (-2 alerts); 14 test-fixture / clear-text-logging / pytest.raises false positives dismissed; `0.0.0.0` probe → `127.0.0.1`; `codeql-config.yml` excludes the 122 cosmetic-notes class (cyclic-import × 69, lint-domain Protocol/ASGI checks ruff covers).

### Added

- **`parbaked.ratelimit` — public per-route rate-limit decorator (#916).** Thin wrapper around slowapi's `Limiter.limit()` that reads off `request.app.state.parbaked.limiter` (same `app.state.parbaked` lookup pattern `require_admin` uses for `config`). Exported at both `parbaked.ratelimit` and `parbaked.auth.ratelimit`. Closes the docs-vs-API gap where AGENTS.md + scaffold `routes/_example.py` advertised `@ratelimit("5/minute")` but no symbol was exported. Semantics: `"N/period"` = up to N in the window, the (N+1)th gets 429; IP-keyed via the same `key_func` the kernel routes share.

### Fixed

- **`--quiet --verbose` mutex rejection uses canonical `✗` envelope (#942).** Pre-fix, the argv-level mutex guard wrote a raw Click usage-error `Error: --quiet/-q and --verbose/-v are mutually exclusive.` to stderr, while every other argv-level guard (leading-hyphen-name, NUL-in-path) surfaced text-mode rejections through the framework's `error()` helper (red `✗` glyph). Aligned the mutex helper to the same canonical envelope; JSON-mode body shape is unchanged. Operators / agents grepping stderr for `✗` now catch the mutex rejection without a special case.
- **`parbaked eject` + worker poll loop now route row-deserialisation failures through the friendly envelope (#921 BLOCKER + #937).** Sibling-fix gap from v1.4.1a4's #913 — `jobs list/retry/cancel/purge` + admin dashboard caught corruption envelopes (9 sites), but `eject` was out of scope. Pre-fix, `parbaked eject` would dump a wall of traceback to stdout AND return RC=0 — scripts running `parbaked eject | tar czf` silently archived incomplete exports. Now the `_CORRUPT_ROW_EXC` family is wired into `eject._dump_table_csv` (via the existing `_emit_eject_envelope` helper, with RC=1 on `ok:false` mirroring `parbaked jobs`'s pattern), plus the background worker `_run` loop in `queue.py` gains an explicit corrupt-row warning rather than the previous per-tick raw-traceback spam.
- **`tool_add_model(fields=None)` default now succeeds (#923).** Signature advertised `fields: dict[str, str] | None = None`, but the body's first guard rejected `None` outright. Every agent's first exploratory `tool_add_model("Note")` call failed. Normalise `fields = {}` when `None` is passed; the per_user=True default still gives a valid `{id, user_id}` join-table shape. The #642 non-None type-guard (list, str, int, …) is preserved.
- **`tool_add_route` + `tool_add_model` honor broken-toml gate (#924).** With malformed `parbaked.toml`, `tool_add_route('/foo')` previously returned `ok:True` and wrote the route file — every OTHER MCP tool surfaced the TOML parse error first. Agents layered routes on broken projects. Wired `_load_config_or_envelope` precheck at the top of both tools.
- **`.env.example` per-field metadata replaces substring-match secret detection (#925 + #926).** Two structural family fixes: (a) substring-match on "password" misclassified `PARBAKED_PASSWORD_RESET_EXPIRY_HOURS` and `PARBAKED_RATELIMIT_PASSWORD_RESET` as secrets; replaced with explicit 3-entry allow-list (`jwt_secret`, `approval_token_secret`, `resend_key`) — new fields fail closed by default; (b) nested-BaseModel fields like `PARBAKED_EMAIL=subjects=EmailSubjects(...)` emitted as `str(BaseModel)` repr (invalid env-var syntax) — now `email` uses `nested_dunder` shape and `frontend` (Optional[BaseModel]) uses `json` shape, both round-trippable through pydantic-settings. Render-time guard fails loud if a new ParbakedConfig field lacks a metadata entry.
- **`parbaked users approve --json` no longer leaks email-send traceback to stderr (#927).** Demoted `logger.exception` → `logger.warning` at the single funnel site in `auth/service.py:safe_send` (#36/#427 consolidation). Single demotion covers every email-side-effect CLI verb. Other `logger.exception` calls (hooks.py consumer-hook crashes, queue.py worker tick crashes) intentionally retain stacks.
- **`tool_add_model` rejects SQLModel-shadowing names case-insensitively (#928).** `Session` caused boot-time crash via SQLModel metadata collision. Extended `_RESERVED_MODEL_NAMES` with a sibling `_FRAMEWORK_RESERVED_MODEL_NAMES = {Users, Session, Base, BaseModel, Field, Column, Relationship, SQLModel}`, case-insensitive. Distinct error wording from the parbaked-owned-name rejection so agents know whether to pick a different name (framework-class collision) or hunt for an existing parbaked class.
- **Single normalised path-claim registry resolves `/admin/` 4-way asymmetry + file-vs-directory collision (#929 / #930).** Pre-#929 the four sites that decide "who owns this URL path?" — `_reserved_paths.is_reserved_path`, `runtime._collides_with_parbaked`, `mcp.tools.add_route._reserved_path_collision`, `body_limit.BodySizeLimitMiddleware._path_is_parbaked_owned` — each held their own predicate function. The asymmetry between sites was real and documented (body-cap is broader than reservation; `/admin/foo` is consumer-territory for routing but body-capped for defence-in-depth), but the per-site predicates were a drift surface. TESTER Phase 2C external review (#929) flagged the 4-way `/admin/` split as the kind of cross-boundary asymmetry external review is meant to catch. #930 added a sibling drift: `tool_add_route('/admin/')` writes `routes/admin.py` and `tool_add_route('/admin/foo')` writes `routes/admin/foo.py` — the on-disk layout ends up with both a `routes/admin.py` file AND a `routes/admin/` directory, which the autoloader handles via `spec_from_file_location` but standard Python imports + the eject path break. Fix: `_kernel_routes.py` gains a unified `claim_check(path, *, kind=RESERVATION | BODY_CAP | ADD_ROUTE) -> ClaimResult` registry; every site consumes it with the kind axis selecting which question is being asked. ADD_ROUTE additionally detects file-vs-directory sibling collisions and returns `ClaimResult.FILE_DIR_COLLISION` so the MCP tool surfaces a structured rejection before the file lands. Per-site dispositions: `is_reserved_path` CONSUMER-WIRED (RESERVATION kind); `runtime._collides_with_parbaked` CONSUMER-WIRED (RESERVATION kind plus live-`app.routes` exact-match branch); `_reserved_path_collision` CONSUMER-WIRED (ADD_ROUTE kind); `body_limit._path_is_parbaked_owned` CONSUMER-WIRED (BODY_CAP kind); `content_type_guard._path_is_parbaked_owned` ENUMERATE-AS-SOURCE (still reads the narrow tuple directly — pure-tuple-startswith hot-path is already covered by the existing kernel-routes consolidation); `tool_add_model` OUT-OF-SCOPE (doesn't decide path ownership). 38 new pins in `tests/test_path_claim_registry.py` lock the 4-site disposition matrix, the file-vs-dir collision shapes, and the trailing-slash normalisation across kinds.
- **`tool_eject` envelope surfaces `skipped_tables` + `warnings` (#931).** Pre-fix returned `ok:True` while silently skipping consumer-table data via stderr warnings — agents trusted ok=True and missed the skipped tables. New `skipped_tables: list[str]` + `warnings: list[str]` fields make partial-success structurally surface-able. Other MCP tools sibling-checked: `tool_users_*` (approve/reject/issue_reset) already structurally surface partials via `changed`/`warning` fields, `tool_status` already surfaces `state: error/corrupt`.
- **`parbaked init` confirms before flyctl side-effects (#932).** Pre-fix `parbaked init` ran `fly apps create` + pushed secrets BEFORE asking "Deploy now? [y/N]" — declining left a billable orphan fly app. Added `Create fly app '<name>'? [y/N]` prompt BEFORE any `flyctl` side-effect. `--yes` skips both pre-create AND pre-deploy prompts (non-interactive escape hatch preserved).
- **Rate-limit counter now fires before pydantic / content-type-guard / body-size-limit / `Depends(current_user)` (#922).** slowapi's `@limiter.limit(...)` decorator wraps the FastAPI route *handler*, so anything that rejected before the handler ran — pydantic 422, `ContentTypeGuardMiddleware` 415, `BodySizeLimitMiddleware` 413, a 401 inside `Depends(current_user)` — never incremented the per-IP counter and emitted no `x-ratelimit-*` headers. An attacker spraying 200 malformed POSTs at `/auth/signup` / `/auth/login` / `/auth/forgot-password` / `/auth/me/email` got 200 × 4xx with zero 429s — the documented `ratelimit_signup=5/minute` / `ratelimit_login=10/minute` / etc. caps were bypassable indefinitely on the pre-handler-rejection path. Structural fix: lifted the counter call site out of the handler wrapper into a new ASGI middleware (`parbaked.ratelimit._PreHandlerRateLimitMiddleware`) that runs BEFORE body parsing and dependency resolution. Every request hitting a route with a registered per-route `@_limit(...)` (or `@ratelimit(...)`) now counts against the bucket regardless of downstream success/failure, and every response (2xx / 4xx / 429) carries the `x-ratelimit-*` headers. Sibling-swept across every `@limiter.limit` site in `auth/router.py`, `admin.py`, `admin_api.py`, and the public `@ratelimit` decorator — all share the lifted counter. Public decorators unchanged; the slowapi handler wrapper still runs as a no-op second-line-of-defence via the `_rate_limiting_complete` marker contract.
- **Back-compat shim for #909's `approval_token_secret` ≥48 validator (#948).** Legacy <48-char secrets in production mode now WARN instead of failing startup, with a "v1.5.0 will hard-fail" deprecation banner. Mitigates fairshare2-class deployment regressions for apps with pre-existing shorter secrets that v1.4.1a3 accepted and v1.4.1a4 rejected. The security rationale for ≥48 chars is unchanged — operators should rotate via `openssl rand -hex 32` before upgrading to v1.5.0, which keeps the original raise.
- **8-LOW polish bundle (#933-#941, excluding #937).** Per-CLI-verb exit-code consistency (#933 `parbaked completions <bogus> → RC=1`), MCP boundary email-format validation (#934), containment-rejection wording (#935), `tool_admin_bearer` numeric bounds before secret-check (#936), `_sanitise_base` 30-char cap matching fly's limit (#938), `.parbaked/` file-not-dir collision → ParbakedConfigError (#939), `@ratelimit` decoration-time signature check + RuntimeError if `request: Request` missing (#940), HEAD-method-on-GET-route → 405 regression-pin (#941).
- **CodeQL alert triage: 141 → ~0 open (target was ≤10).** `_esc` → bare `escape` rename across `admin.py` / `auth/router.py` / `email/templates.py` restores CodeQL's built-in sanitizer recognition (3 imports + 82 call sites; byte-equivalent at runtime). Test-fixture FPs (5) + clear-text-logging stdout-not-logger calls (4) + pytest.raises unreachable FPs (5) dismissed via `gh api` with documented rationale. `mcp/server.py` probe socket → `127.0.0.1` matching uvicorn's actual bind. New `.github/codeql-config.yml` excludes the 14 query IDs that cover the 122 cosmetic notes (cyclic-import × 69 — known framework architecture; lint-domain Protocol/ASGI checks ruff handles). New `AGENTS.md § CodeQL alert triage` documents the permanent taxonomy.

### Changed

- **`routes/_example.py` scaffold extended with `@ratelimit("5/minute")` + hyphen-rejection rules + `require_admin` usage (#905).** AGENTS.md is GitHub-hosted; the scaffold doesn't ship a copy, so first-hour agents working offline-from-PyPI couldn't see the load-bearing route-file rules. Extended the existing absolute-imports self-doc pattern with the other rules. Brittle test pins each rule against future docstring drift.
- **`parbaked email test` reads `.env` (#901).** Asymmetric site versus every other CLI verb (`dev`, `admin signin`, etc., which all read `.env` via the canonical `load_config()` chain). Wired through. No other `envvar=` typer hints exist in the CLI tree — single-site family, sibling-swept clean.
- **`parbaked dev` outside-project wording aligned to canonical (#904).** Was "in this directory"; canonical (used by `status` / `init` / every other project-scoped verb) is "at your project root". Single-site misalignment swept clean.
- **MCP int params reject booleans via `Annotated[int, Field(strict=True)]` (#899).** Pydantic int-coercion at the MCP surface shadowed the #601 bool-guards — `tool_dev(port=True)` silently coerced to `port=1`. Wired strict on `tool_dev.port`, `tool_admin_bearer.ttl_hours`, `tool_jobs_retry.id`, `tool_jobs_cancel.id`. JSON schema unchanged (`"type": "integer"`), no client-breaking. Other MCP int params (none currently) would be OUT-OF-SCOPE for bool-guards.
- **HMAC signature header rejects empty algo-tag (#900).** `_parse_signature_header` accepted `=<hex>` (empty algo-tag, bare hex). Both branches (GitHub-style `algo=hex` + Stripe-style `v1=` comma-list) now explicitly reject empty-key forms. Sibling-family of #3a algo-tag-validation. Other split/partition sites in the codebase (content-type, X-Forwarded-For, qualname) don't dispatch on a key against an allowlist — OUT-OF-SCOPE.
- **`email-change` courtesy notice fires to BOTH old + new addresses (#906) — already shipped in v1.4.1a4 but re-listed here for the 24-finding sequencing.**

### Changed

- **`GET /health` and `GET /healthz` body shape pinned (#943).** The healthy body is `{"status": "ok", "db": "ok"}` (exact two-key set, no extras); the DB-down body is `{"status": "fail", "db": "fail", "error": "<ExceptionClassName>"}` (exact three-key set, sanitised class name only — never the raw repr / DSN / driver text). v1.4.0+ already returned this shape; the original acceptance for the k8s-alias work (#912 / #898) just didn't pin the body in AGENTS.md. Updated the AGENTS.md route table to spell it out and added an exact-set regression-pin in `tests/test_health.py` so future refactors that add a third key (`version`, `uptime`, ...) trip the test instead of silently shipping a breaking change to load-balancer-polled JSON.
- **`body_limit.py` docstring scopes "streaming uploads on consumer routes" to chunked transfer encoding only (#944).** The module + class docstring claim that consumer routes outside `/auth/*` / `/admin/*` "still accept streaming uploads" is true ONLY for `Transfer-Encoding: chunked` without a declared `Content-Length` — a declared `Content-Length` above the 8KB `max_bytes` cap still trips the 413 globally on every path, including consumer routes. Pure docstring scope-fix; runtime behaviour unchanged.

### Clarified

- **`parbaked jobs retry` of terminal-status jobs (`done` / `failed` / `cancelled`) is intentional per the `JobScheduler` contract.** Re-queuing a terminal-state job is the supported path for replaying failed work after a fix lands, for re-running a one-shot reconciliation, or for hand-testing a worker change against historical input. Not a bug; not a "double-execution" guard hole. This is a clarification-only entry — no code change.

## [1.4.1a4] — 2026-05-26

Eleven structural fixes from the a3 FULL-SUITE Phase 8 verdict + Sam's "no v1.4.2, fix all" scope expansion + one mid-review STABLE-BLOCKER finding (advertised-API gap on `@ratelimit`). Candidate-stable per the watertight discipline.

**Headline shape: docs-vs-API family closed.** Two advertised public symbols that didn't actually exist (or didn't work as documented) are now correctly shipped — `require_admin` cookie scoping (#897) and the `@ratelimit` decorator (#916). Same shape as v1.4.0a32's #873 finding; the family is structurally closed this cycle.

### Added

- **`parbaked.ratelimit` — public per-route rate-limit decorator (#916).** Thin wrapper around slowapi's `Limiter.limit()` that reads off `request.app.state.parbaked.limiter` (same `app.state.parbaked` lookup pattern `require_admin` uses for `config`). Exported at both `parbaked.ratelimit` and `parbaked.auth.ratelimit`. Closes the docs-vs-API gap where AGENTS.md (post-#883) + scaffold `routes/_example.py` (post-#874/#911) advertised `@ratelimit("5/minute")` but no symbol was exported. Semantics: `"N/period"` = up to N in the window, the (N+1)th gets 429; IP-keyed via the same `key_func` the kernel routes share. Package-attribute binding ordered carefully so the late-import dodges the `parbaked.ratelimit` module-vs-function name collision.

### Fixed

- **`require_admin` cookie `Path=/` so the decorator actually works in browsers (#897).** The admin session cookie was set with `Path=/auth/admin`, so consumer routes mounted outside that prefix (exactly what `parbaked.require_admin`'s docstring example shows) silently 401'd in browsers — the cookie wasn't sent. Widened to `Path=/` at `_set_session_cookie` (login + signin write sites) AND mirrored the `delete_cookie` at logout so the browser actually deletes the cookie on sign-out. CSRF cookie stays narrow at `path=prefix` by design (no consumer-route use case). The headline v1.4.1 agent-DX promise now works as documented. Per TESTER Phase 4B finding + structural-default rule.
- **Jobs row-corruption no longer leaks Python tracebacks (#896).** `parbaked jobs list` (and `retry` / `cancel` / `purge` peers + their MCP `tool_jobs_*` mirrors + the admin UI `/auth/admin/jobs` dashboard) now route any row-deserialisation failure (`pydantic.ValidationError`, `sqlalchemy.exc.InvalidRequestError`, `ValueError`, `OperationalError`) through the framework's friendly envelope rather than letting the raw exception surface to stderr. Same family as the closed #12 corruption-envelope discipline. Sibling-probe found the admin UI surface was leaking too — extended fix scope. Of TESTER's C5-C8 row-shape probes, only C5 (bad timestamp) actually reproduces today; C6/C7/C8 silently accepted by SQLite type-affinity, but the catches are defensive future-proofing. Worker per-row paths (`JobWorker._pick_eligible_job` etc.) intentionally remain hard-stop on corruption — same model as `MigrationStateCorrupt`.
- **MCP `_RESERVED_EXACT` consolidated to single source of truth (#898).** `tool_add_route("/healthz")` previously returned `ok=True` + wrote the route file because the kernel's `/healthz` k8s-alias wasn't in `mcp/tools/add_route.py:_RESERVED_EXACT`. Next `parbaked dev` boot then collided. Fixed by extracting `get_kernel_exact_paths()` into `_kernel_routes.py` (same single-source-of-truth pattern #877 used for prefixes) and wiring the MCP tool to read from the helper. Future k8s aliases mounted by the kernel automatically appear in the rejection list. Regression-pin in `test_kernel_routes.py` greps `app.py` for every `@app.api_route("/X")` and asserts each is in the helper's frozenset.
- **MCP int params reject booleans (#899).** Pydantic int-coercion at the MCP surface shadowed #601's bool-guards — `tool_dev(port=True)` silently coerced to `port=1`. Wired `Annotated[int, Field(strict=True)]` on `tool_dev.port`, `tool_admin_bearer.ttl_hours`, `tool_jobs_retry.id`, `tool_jobs_cancel.id`. JSON schema unchanged (`"type": "integer"`), no client-breaking.
- **`parbaked email test` reads `.env` (#901).** Asymmetric site versus every other CLI verb (`dev`, `admin signin`, etc., which all read `.env` via the canonical `load_config()` chain). Wired through. No other `envvar=` typer hints exist in the CLI tree — single-site family, sibling-swept clean.
- **HMAC signature header rejects empty algo-tag (#900).** `_parse_signature_header` accepted `=<hex>` (empty algo-tag, bare hex). One-line: explicit empty-key reject before any downstream dispatch on the algo string. Sibling-family of #3a. Other split/partition sites in the codebase (content-type, X-Forwarded-For, qualname) don't dispatch on a key against an allowlist — OUT-OF-SCOPE for this invariant.
- **`approval_token_secret` independent length validator (#902).** Pre-existing v1.5.0 carryover finally absorbed. When explicitly set in production mode, must be ≥48 non-whitespace characters. Empty values still inherit `jwt_secret` via the documented fallback chain — only the explicit-non-empty path is validated. Closes the case where an operator sets `approval_token_secret="x"*4` to bypass `jwt_secret`'s guard and weak-keys every admin-approval / email-verify / password-reset HMAC.
- **Email-change courtesy notice fires to BOTH old + new addresses (#906).** Post-swap notice in `complete_email_change` was OLD-only — caught the typical attack scenario (attacker changes a legit user's email, rightful owner sees signal at OLD) but silently dropped the symmetric case (legit user just moved to NEW, attacker compromises, only NEW would see the signal). Widened to send to both. Template byte-identical for either recipient. Defense-in-depth; no exploit path. PM ruled WIDEN.

### Changed

- **`parbaked dev` outside-project error aligned to canonical phrasing (#904).** Was "in this directory"; canonical (used by `status` / `init` / every other project-scoped verb) is "at your project root." Single-site misalignment swept clean.
- **`routes/_example.py` scaffold extended to self-document `require_admin` + `@ratelimit` + hyphen-rejection rules (#905).** AGENTS.md is GitHub-hosted; the scaffold doesn't ship a copy. Now the scaffolded project carries short-form duplications of every load-bearing route-file rule so first-hour agents have local docs without an internet fetch. Brittle test pins each rule against future docstring drift.

## [1.4.1a3] — 2026-05-26

## [1.4.1a3] — 2026-05-26

Dependabot-bundled CI/dep bumps. FULL-SUITE candidate per Sam's 2026-05-26 sequencing.

### Changed

- **Dependabot CI/dep bumps (#821).** First wave of bumps from the v1.4.1a1-introduced Dependabot config landed:
  - `github/codeql-action` 3 → 4 (#868). v4 requires CodeQL bundle ≥2.19.4; GitHub-hosted runners satisfy this. CodeQL workflow unchanged otherwise.
  - `actions/checkout` 4 → 6 (#869). Routine major bump, current API.
  - `softprops/action-gh-release` 2 → 3 (#870). Routine major bump.
  - `astral-sh/setup-uv` 3 → 7 (#871). Thin wrapper around the `uv` binary; action interface stable across this jump.
  - `greenlet` ceiling `<3.5.1` → `<3.5.2` (#872). Single-patch ceiling expansion, transitive dep via SQLAlchemy.

  All five were TESTER-LGTM'd ("CI green is sufficient gate") and rebased through the cascade. Empirical sweep: full 4-check CI green on every PR post-rebase.

- **Dependabot labels created.** `ci` / `dependencies` / `python` labels created in the repo to match `dependabot.yml`'s `labels:` clause. Resolves the "labels could not be found" warning on every Dependabot PR.

## [1.4.1a2] — 2026-05-26

Docs-delta over a1. First real exercise of the new `publish-mcp.yml` `workflow_run` trigger (#893 — sequenced after `release.yml` success rather than racing it on tag push).

### Changed

- **Discovery / SEO baseline (#891).** README headline + leading paragraphs rewritten to surface the agent-native + invite-only kernel positioning. `pyproject.toml` keyword list expanded from 6 → 26 entries (FastAPI-scaffold / starter / boilerplate / template family + agent-native / MCP-server + fly-io / deploy + invite-only / approval / magic-link surfaces) for better PyPI search hits. New `docs/discovery-baseline.md` captures the pre-change Google/PyPI/MCP-Registry baseline so we can measure SEO impact at v1.5.0. Pure docs/metadata change — no behaviour, no API, no runtime touched.

### Fixed

- **publish-mcp.yml workflow sequencing (#892).** The workflow added in #881 was triggered by `on: push: tags: v*` in parallel with `release.yml`, but the MCP Registry validates that the PyPI version in `server.json` exists at publish time (despite #881's design comment claiming otherwise). On the v1.4.1a1 tag push the parallel fire hit a PyPI 404. Fixed by switching to `on: workflow_run: workflows: [release]: types: [completed]` with an `if: github.event.workflow_run.conclusion == 'success'` gate. `workflow_dispatch` retained for manual recovery (used to backfill the v1.4.1a1 MCP Registry entry). Honest design-comment refresh referencing the empirical-fail-mode + new sequencing.

## [1.4.1a1] — 2026-05-26

First alpha of the v1.4.1 hotfix cycle. Closes the polish + security backlog deferred from v1.4.0 stable plus a fairshare-prod-blocking deploy regression (#888). 11 PRs across 19 GH issues + 5 a32-deferral findings — all carry the **Invariant + Siblings + Per-site disposition** discipline from the structural-over-spot-fix rule.

**Headline themes:**

- **Security hardening.** Pwned Passwords top-10K bundled wordlist gates signup + reset (#824); Cf-category Unicode rejected on user-supplied name fields (#772 — closes RLO/LRE/ZWSP family); open-redirect audit + invariant test (#823); CodeQL workflow lands (#822); security.txt at `/.well-known/security.txt` (#820); Dependabot config (#821).
- **Deploy / fly upgrade-path completeness.** `parbaked deploy` now regenerates `.dockerignore` on every invocation as a framework-managed file (#888) — closes the silent `.venv` clobber on pre-#248 projects upgrading across versions. Sibling of #851's Dockerfile-managed-file pattern.
- **Public surfaces stabilise.** `parbaked.require_admin` FastAPI dependency for admin-gated consumer routes (#873). `parbaked.get_reserved_route_prefixes()` + `get_kernel_owned_prefixes()` (#877) consolidate kernel route ownership across three internal consumers.
- **CLI / dev DX.** `parbaked dev` fails loudly on port-bind race via pre-flight `bind()` + stderr-marker catch (#876, multi-OS); top-of-range collision hint capped at 65535 (#775); three new `--json` verbs (`email setup` / `email test` / `deploy`) (#769); CONTRIBUTING.md (#813) + CODE_OF_CONDUCT.md (#829).
- **Eject completeness.** Byte-identical CSV NULL round-trip pinned (#811); consumer app code (hooks/models/routes/pyproject) now copied with whitelist + security exclusions (#812).
- **MCP Registry publishing.** `publish-mcp-registry` GitHub workflow via OIDC publishes `server.json` to `registry.modelcontextprotocol.io` on every tag push (#881).
- **Agent-native docs.** AGENTS.md hyphenated-path + `@ratelimit("5/minute")` one-liners (#875). `routes/_example.py` scaffold demonstrates absolute-imports convention; #14 reclassified from interim workaround to **permanent CPython relative-import convention** (#874).

### Added

- **`parbaked.require_admin` — public FastAPI dependency for admin-gated consumer routes (#873).** Drop-in `Depends(require_admin)` on any consumer-defined route to gate it on the kernel admin session cookie. Reads `parbaked_admin_session`, validates the audience-scoped JWT against the live `ParbakedConfig` (per-app `iss` binding from #747, so a cookie from App A can't unlock App B), checks the persistent revocation table (#200 / #424 — captured cookies can't be replayed after admin logout), and returns the decoded payload (`sub` / `jti` / `exp` / `iat` / `iss` / `aud`) so the route can read claims. Raises `HTTPException(401)` with `WWW-Authenticate: Cookie` on missing/forged/expired/cross-app/revoked. Supersedes the AGENTS.md-documented v1.4.0 workaround that asked consumers to call `verify_admin_session_token` from `parbaked.auth.tokens` directly inside a `Depends(...)`; the internal symbol stays in place because the kernel's own admin routes still use it. Importable as both `from parbaked import require_admin` (canonical top-level surface) and `from parbaked.auth import require_admin`.
- **a27 stable-prep polish bundle** — `CONTRIBUTING.md` (#813),
  `CODE_OF_CONDUCT.md` (#829), `/.well-known/security.txt` (#820),
  Dependabot config (#821), CodeQL workflow (#822), open-redirect
  audit + invariant test (#823). All text/config/audit; zero
  app-behaviour change. Closes a tested-stable OSS hygiene gap.
- `parbaked email setup --json` / `parbaked email test --json` / `parbaked deploy --json` — three remaining verbs in the #538 `--json` contract sweep. Mirror the `admin reset-password --json` envelope shape (`{"ok": true, ...}` on success, `{"ok": false, "error": "..."}` on failure, stderr+exit-1 on error, stdout-empty discipline preserved). `email setup --json` refuses the interactive prompt and requires `--key` explicitly. The Resend API key is NEVER included in any envelope on either verb — agents read it back from the `.env` path the envelope names. `deploy --json` routes every pre-flight gate (missing flyctl, no parbaked.toml, not onboarded, bad config, generator failure) through the envelope, then emits a trailing `{"ok": true|false, "exit_code": N, "fly_app_name": "..."}` envelope on stdout after `fly deploy` exits so agents can branch on the final outcome without parsing fly's live streaming text (#769).

### Changed

- **AGENTS.md polish — hyphenated-path + `@ratelimit` one-liners (#875)** — route-wiring section now documents (a) the hyphen-rejection convention for `tool_add_route('/foo-bar')` / `parbaked add-route '/foo-bar'` (route files autoload via Python module imports, so route names must be valid Python identifiers — lowercase + underscore, no hyphens) and (b) the `@ratelimit("5/minute")` decorator one-liner with explicit slowapi semantics (*up to 5 requests in the minute window, the 6th gets 429*) pinned per a32 TESTER's clarification. Docs-only — no behaviour change. Pinned by a new `test_agents_md_documents_route_wiring_polish` assertion in `tests/test_data_format_guarantees.py`.
- **`routes/_example.py` scaffold demonstrates the absolute-imports
  convention (#874)** — route files autoload under the synthetic
  `parbaked_routes.*` namespace via
  `importlib.util.spec_from_file_location`, so sibling-relative
  imports (`from ..models import Note`) raise
  `attempted relative import beyond top-level package` at boot — a
  CPython relative-import constraint, not a parbaked paper-cut. The
  scaffold's `routes/_example.py` now carries a docstring explaining
  the rule + a commented `from models import Note` line showing the
  absolute form against the scaffold's root-level `models.py`.
  AGENTS.md's "Wiring a route" section surfaces the convention as a
  permanent bullet; the interim-guidance #14 paragraph is rewritten
  to mark the rule as **permanent** (post-#874) rather than a
  workaround scheduled to retire. Runtime behaviour unchanged.

### Security

- **Reject Cf-category Unicode in user-supplied name fields (#772)** —
  `SignupRequest.name` now refuses any string containing a Unicode
  general-category-`Cf` ("Format") code point: RLO (U+202E), LRO/LRE/RLE
  (U+202A-U+202D), bidi-isolates (U+2066-U+2069), ZWSP/ZWNJ/ZWJ
  (U+200B-U+200D), BOM (U+FEFF), WORD JOINER (U+2060), and the rest of
  the closed Cf bucket. Pre-fix the value flowed into welcome emails +
  the admin dashboard verbatim, letting an attacker store a name as
  `"Bob ‮elppa"` that renders as `"Bob apple"` to a moderator and as
  `"Bob elppa"` (with embedded RLO) in plain-text rendering paths;
  the same family enables ZWSP homograph rows where two visually-
  identical names map to distinct user rows. Legitimate Unicode is
  untouched: emoji (`So`), accents (`Mn`), CJK (`Lo`), and native-RTL
  scripts (Arabic `Lo`) all still pass — only Cf is rejected. The new
  `reject_format_category_unicode` helper in `parbaked.auth.validators`
  is the reusable seam any future user-supplied name field (CLI bulk
  import shapes, MCP user-create tools) plugs into.
- Reject Pwned Passwords top-10K at password-set time (#824). Signup
  (`POST /auth/signup`) and the password-reset form
  (`POST /auth/reset/{token}`) now refuse any password present in the
  bundled top-10K most-commonly-breached passwords list (SecLists,
  MIT). Membership check is case-insensitive (so capitalising a single
  letter doesn't bypass the gate) and runs at validation time
  alongside the existing length / composition / 72-byte-bcrypt rules.
  Anti-enumeration: the user-facing rejection message names neither
  the underlying list nor any partial match — same 422 + `detail[*]`
  shape every other field-validator refusal uses. Wordlist ships at
  `parbaked/_static/pwned_passwords_top_10k.txt`; loaded once at import
  into a module-level frozenset so the per-request probe is O(1) and
  doesn't touch disk.

### Fixed

- **`parbaked dev` fails loudly on port-bind race (#876).** Pre-fix, two concurrent `parbaked dev` invocations against the same port could both pass the `connect_ex`-based pre-flight probe (#315) because the race winner hadn't yet completed `bind()`. The loser's uvicorn child then crashed with a raw `[Errno 48] Address already in use` traceback (breaking the no-raw-traceback envelope contract — see #538 / #745 / #850 family) or, on some layouts, silently became a no-op proxying to the winner's listener. Two complementary fixes: (a) **pre-flight tightening** — the new `_port_bindable` helper does a real `bind()` + immediate close so the kernel arbitrates the race instead of the application; two concurrent calls cannot both succeed. (b) **boot-time fail-loud** — `_run_uvicorn_with_bind_check` captures uvicorn's stderr, detects `[Errno 48]` / `[Errno 98]` / `WinError 10048` / `address already in use` / `error while attempting to bind` markers (covering macOS / Linux / Windows + uvicorn's own framing), suppresses the raw traceback, and surfaces the parbaked friendly envelope (`✗ Port {port} is already in use … kill <pid> … or pick a different port: parbaked dev --port {port+1}`). Together the two mechanisms make the race-then-traceback shape ~impossible (a32 Phase 2D observation).
- `parbaked dev --port 65535` collision hint suggested `--port 65536` (off-by-one — out of TCP range, rejected by uvicorn and by the #391 argv guard). Hint is now capped at 65535: when `--port` is at the top of the valid range and collides, the hint suggests `--port 8000` instead of `+1`. Fix applies to BOTH branches of the collision message (lsof-available and lsof-missing) (#775).
- **`parbaked eject` CSV round-trip is byte-identical for empty datetime cells (#811).** The writer was already emitting the canonical `\N` NULL marker (#811 partial), but the reader contract was untested — a re-encode of the decoded rows could drift the bytes if either side changed. The new `tests/test_eject_completeness.py::test_csv_round_trip_byte_identical_for_empty_datetime` pins the symmetry: `_deserialize_cell(_serialize_cell(None))` is `None` and a full read-decode-re-encode cycle produces the same on-disk bytes. The `\N` marker remains the PostgreSQL `COPY` convention; no on-disk format change.
- **`parbaked eject` now copies the consumer's application code (#812).** Pre-fix the export contained only the kernel runtime + DB; `hooks.py`, `models.py`, `routes/`, and `pyproject.toml` were silently dropped, so operators moving to a non-parbaked deploy had to rewrite their HTTP surface from scratch. Eject is now whitelist-driven: top-level files (`hooks.py`, `models.py`, `pyproject.toml`) and directories (`routes/`, `models/`, `web/`) are copied verbatim; `.env` / `.env.*` / `.parbaked/` / `.venv/` / `.git/` / `__pycache__/` / `*.db` / `*.sqlite*` / `.DS_Store` are explicitly excluded at every directory level (security — secrets-in-project-root must not bleed into the archive). Symlinks are not followed. The manifest enumerates every copied path so the operator can audit the archive without untarring it. `docs/data-format-guarantees.md` documents the whitelist + exclusion list as part of the eject contract.

## [1.4.0] — 2026-05-26

First stable release of the v1.4 minor. Identical wheel contents to `v1.4.0a32` — no code delta between a32 and stable, just the version-string bump. Consolidates 32 alphas of structural hardening, security closures, and agent-DX work.

**Headline themes across a9 → a32:**

- **Durable job queue.** `enqueue()` + autoload-`hooks.py` + worker retry-with-backoff (#445/#446/#447); idempotency keys via partial UNIQUE index (#475); script-bootstrap `function_ref` canonicalisation via `__code__.co_filename` + `os.path.samefile()` (#10, #859); `--json` RC parity sweep across 17 verbs (#11); failure-tolerant concurrent migration envelope (Sam's 8th a31 item).
- **Auth/admin hardening.** Approval-decision nonce + email-change nonce + admin-signin one-shot (#205/#542/#629); reset-password + email-change `fp` is HMAC of the bcrypt salt prefix (no salt leakage in public tokens — #819); per-user revocation via `revoked_at` (#424); admin session JTI cross-restart persistence; full pydantic-422 input redaction across dict + list + scalar + form-encoded + text/plain + multipart shapes (#815, #842, #842-scalar, #842-multipart structural via Content-Type 415-reject).
- **Schema migration discipline.** `MigrationStateCorrupt` envelope covers all 9 corruption shapes (multi-row, future-version, unknown-version, NULL, str-in-int-column, float, etc.) via single `isinstance(version, int)` guard (#807, #12, #850 family); the helper `current_version` is now public so `parbaked status` (CLI + MCP) + `parbaked dev` pre-flight share the same loud-failure semantics; concurrent `apply_migrations` race-symptom IntegrityError → friendly envelope (a31 8th item).
- **Deploy / fly.io integration.** Dockerfile drops privileges via runtime entrypoint shim (gosu) instead of image-level `USER parbaked`, closing the pre-existing-fly-volume permission regression that broke upgrade-path deploys (#851); deploy wizard persists `fly_app_name` immediately after `fly apps create` to close the orphaned-paid-app footgun (#9); generated `fly.toml` defaults `trust_proxy_headers=False` with explicit boot WARN if opted in (#794).
- **Eject completeness.** Round-trip preserves UNIQUE indexes (#840), canonical NULL marker for CSV (#811), data-format guarantees pinned across surfaces.
- **HTTP correctness.** `--no-proxy-headers` on uvicorn so parbaked owns the X-Forwarded-For trust decision (#722); body size limit middleware; SPA-fallback path handling; `/healthz` alias on `/health` for k8s liveness probes (4B-LOW1); JSON-only endpoints return HTTP 415 for non-JSON Content-Type before pydantic touches the body (#2B / a32).
- **CLI / MCP surface.** `parbaked status` + MCP `tool_status` agree on schema-version state (#848/#849); MCP `tool_add_route` accepts FastAPI path-param segments (#15); `tool_users_issue_reset` mirrors #790 default-omit URL pattern (#841); HMAC algo-tag validation on inbound webhook headers (#3a); friendly envelope discipline at the `parbaked dev` boundary covering `hooks.py` import errors (#4).
- **Agent-native polish.** AGENTS.md interim-guidance for the v1.4.1 deferred items (#13 `verify_admin_session_token` workaround, #14 absolute-imports convention); 21 cumulative cycles of #629 canonical SHA preserved; 4 consecutive cycles of #851 prod-gate clear on fairshare2.

**Test surface at cut:** 2503+ pytest pass / 0 fail / 2 skipped across the full kernel suite + 11-phase FULL-SUITE framework (CLI exhaustive, HTTP exhaustive, MCP exhaustive, admin UI, SPA, queue+migrations adversarial, frontend XSS + logging, webhook + hooks + wizard adversarial, generated artifacts + eject + DB edges, correctness reproducers, fairshare2 real-prod, build-new-project DX, live email transport, pen-test).

**v1.4.1 polish backlog (non-blocking, documented):**

- AGENTS.md #13 recipe: `verify_admin_session_token` signature + `InvalidAdminSession` module path (a31 #862 carryover).
- AGENTS.md `add_route` hyphenated-path + `@ratelimit` decorator one-liners.
- Boot-time bind-in-use detection on `parbaked dev` (a32 Phase 2D observation).
- `get_kernel_route_prefixes()` consolidation across `_reserved_paths`, `content_type_guard`, `body_limit` (a32 pen-test 1-point withhold).
- Flat-filename mount convention clarification in scaffold/AGENTS.md.

**v1.5.0 hardening backlog:**

- `approval_token_secret` independent length validator (pre-existing carry across a28 → a32).
- Public `require_admin` FastAPI dependency (#13).
- `routes/` sibling-relative imports scaffold-template fix (#14).
- Pwned Passwords top-10K reject (#824), per-user lockout after N failed logins (#825), session revocation on pwd change (#826).
- Architectural lifts beyond a25-a26's Lifts 1-6: middleware stack ownership formalisation (#837), route-module sys.modules isolation (#802), `create_app` cwd-independence (#801), SPA fallback ASGI middleware (#797).

## [1.4.0a32] — 2026-05-26

Thirty-second alpha — both a31 stable-blockers closed structurally per Sam's 2026-05-25 Option A ruling.

- **TESTER a31 #2B STABLE-BLOCKER (multipart-leak family)** — `ContentTypeGuardMiddleware` rejects non-JSON Content-Type with HTTP 415 at the boundary; closes form-encoded + text/plain + multipart + future content-type variants in one move.
- **TESTER a31 #2F STABLE-BLOCKER (#859 macOS no-op)** — `_canonicalise_dotted_path` uses `os.path.samefile()` device+inode equality with string-equality fallback; immune to APFS/NTFS case-folding so #859's silent-failed-row trap stays closed on the agent-native target platform.

TESTER LGTM on both PRs with full Devin-grade empirical benches (52 + 3 new tests, full local suites green). After this lands, TESTER fires FULL 11-phase suite + expanded sibling-probe matrix (multipart + HTTP/2 binary + chunked-encoded). If clean → Sam-approved stable cut → tag v1.4.0.

### Security

- **TESTER a31 #2B (multipart-leak family) — structural fix.**
  JSON-only parbaked endpoints (under `/auth/*` and `/admin/api/*`)
  now reject any non-`application/json` Content-Type with **HTTP 415
  Unsupported Media Type** before pydantic touches the body. New
  ASGI middleware `ContentTypeGuardMiddleware` mounted at
  `Parbaked.install()` time. Closes form-encoded, multipart/form-data,
  text/plain, application/octet-stream, application/xml, and every
  future content-type variant in one move — pre-fix, POSTing
  `multipart/form-data` (or `application/x-www-form-urlencoded`,
  or `text/plain`) to `/auth/signup` produced a 422 whose `input`
  field echoed the raw request body, including the bare password
  value in plaintext (the a31 walker fix in #856 handled
  `password=VALUE` shapes inside scalar strings but couldn't reach
  into multipart envelopes that have no `=` boundary). Also corrects
  the HTTP semantics — 422 means "valid request, failed validation"
  which is wrong for a content-type mismatch; 415 is the standard.
  Form-based parbaked routes (`POST /auth/admin/login`,
  `POST /auth/admin/logout`, `POST /auth/admin/{user_id}/approve`,
  `POST /auth/admin/{user_id}/reject`, `POST /auth/reset/{token}`)
  are exempted by path-pattern match — they use FastAPI `Form(...)`
  parameters by design and continue to accept
  `application/x-www-form-urlencoded` bodies. Consumer-owned routes
  outside `/auth/*` and `/admin/api/*` are unaffected; a consumer
  who wires a multipart upload route on their own surface keeps
  working as before.

### Fixed

- **#10 a32 #2F — `enqueue` canonicalisation now uses `os.path.samefile`
  instead of byte-for-byte string equality on `__code__.co_filename`,
  so the alias-detection works on case-insensitive filesystems (macOS
  APFS, Windows NTFS).** PR #859 closed the script-bootstrap silent-
  failure trap on Linux / case-sensitive filesystems, but TESTER's a31
  Phase 2F probe found the fix was a silent no-op on the platforms
  parbaked's vibe-coding userbase actually runs on: when one import
  statement reaches the file via a mixed-case `sys.path` entry and
  another via a lowercased `os.getcwd()`, the two `co_filename`
  strings disagreed by case alone and the alias was missed —
  re-opening the very `failed`-row trap PR #859 was supposed to close.
  `os.path.samefile` compares `(st_dev, st_ino)`, immune to APFS /
  NTFS case-folding. Empirical: `Path.resolve()` was NOT sufficient on
  APFS (TESTER subagent verified). Fallback to legacy string equality
  on `OSError` / `FileNotFoundError` preserves cross-platform behaviour
  if `samefile` can't `stat` either side (rare).

## [1.4.0a31] — 2026-05-25

Thirty-first alpha — 7 PRs landing the consolidated a30-scope bundle that overran into a31 + TESTER's a30 FULL-SUITE sibling-probe findings + Sam's 8th-item concurrent-migrate envelope. Closes the v1.4.0 stable-cut path conditional on TESTER's a31 FULL-SUITE going clean.

- **#10 HIGH** — `parbaked.queue.enqueue` refuses + canonicalises unresolvable `function_ref`s up-front (script-bootstrap `import hooks; enqueue(hooks.fn, ...)` no longer silently loses work at worker pickup).
- **#9 MED** — `parbaked init` wizard persists `fly_app_name` immediately after `fly apps create` succeeds; orphaned-paid-fly-app footgun closed.
- **#15 MED** — MCP `tool_add_route` accepts FastAPI-style path-param segments (`/pin/{id}`); CRUD agent flows no longer break out of the MCP path.
- **#11 MED** — `--json` CLI commands return RC=1 on `{"ok": false}` envelope; sweep across 17 commands, 3 fixed (`jobs retry/cancel/purge`), 13 pinned via regression tests.
- **#12 STRUCTURAL** — `MigrationStateCorrupt` now covers NULL + non-int `version` shapes via single `isinstance` guard (per [[feedback-structural-over-spot-fix]]).
- **Concurrent-migrate IntegrityError** — `apply_migrations` catches race-symptom `(IntegrityError, OperationalError)` and surfaces the standard friendly envelope; non-race errors pass through unmodified.
- **#842-scalar SECURITY** — walker scrubs `password=VALUE` patterns inside scalar string `input` echoes (content-type-mismatch leak closed, 4 negative regex cases pinned).
- **#819 verified-bundled** — HMAC fingerprint already shipped in a30, no delta.
- **LOWs bundle**: WATCH-2A-1 (verbose RC pin), WATCH-2C-1 (envelope canon), #4 (hooks-import envelope at CLI), #3a (HMAC algo-tag validation), 4B-LOW1 (`/healthz` alias), 4B-LOW2 (banner route count).
- **AGENTS.md interim-guidance block** — #13/#14 v1.4.1 workarounds documented (verify_admin_session_token + absolute imports).

After this lands, TESTER fires FULL 11-phase suite + sibling-probe matrix (incl. N×M concurrent-migrate stress probe). If clean → Sam-approved cut → tag v1.4.0.

### Added

- **AGENTS.md interim-guidance block for v1.4.0 → v1.4.1
  workarounds.** New "Interim guidance — workarounds until v1.4.1"
  subsection under "Wiring a route" documents the two agent-DX
  paper-cuts surfaced in TESTER's a29 Phase 4B sweep whose proper
  fixes are deferred to v1.4.1: (1) no public `require_admin`
  FastAPI dependency yet — use
  `from parbaked.auth.tokens import verify_admin_session_token`
  in a `Depends(...)`, and (2) sibling-relative imports inside
  `routes/` fail at boot because route files load under the
  internal `parbaked_routes.*` namespace — use absolute imports
  (`from models import X`). Pins the workarounds against the
  published v1.4.0 wheel so new users between v1.4.0 and v1.4.1
  don't trip the footgun. Both workarounds empirically verified
  against the v1.4.0a30 wheel.
- **4B-LOW1 — `/healthz` alias for the kernel `/health` route.** The
  Kubernetes / cloud-native idiomatic spelling now routes through the
  same handler with the same JSON body, status codes (200 / 503), and
  HEAD support. Pre-fix `/healthz` fell through the SPA-mount fallback
  and returned `index.html` (HTML, 200), so a JSON-consuming liveness
  probe got a stable 200 from a dead-DB deployment. Added to
  `_BACKEND_EXACT` too so the SPA fallback can never silently shadow
  it on a future-refactor reorder.

### Changed

- **WATCH-2C-1 — MCP `tool_admin_bearer` outside-project envelope is
  now canonical.** Routes through `_outside_project("admin bearer")`
  so the wording is byte-identical to every other MCP tool. Pre-fix
  it inlined the legacy `"not in a parbaked project (no parbaked.toml)"`
  string while every sibling produced the post-#550
  `"No parbaked.toml found. Run \`parbaked <cmd>\` at your project root."`
  shape — agents grepping for the canonical string silently missed
  `tool_admin_bearer`.
- **4B-LOW2 — boot banner routes breakdown now accounts for flat
  files.** When the routes/ tree mixes subdir files (`routes/api/*.py`)
  with flat files (`routes/pin.py`), the breakdown now shows
  `"4 (/api × 3, / × 1)"` instead of the pre-fix
  `"4 (/api × 3)"` (count said 4 but breakdown summed to 3 and the
  flat file appeared unmounted). The all-flat case still suppresses
  the breakdown — the original `"5 (/ × 5)"` noise pattern stays
  suppressed.

### Security

- **#842-scalar — `_redact_password_in_value` now scrubs
  `password=VALUE` patterns inside scalar string `input` echoes.**
  Pre-fix, when a client POSTed `Content-Type: application/x-www-form-
  urlencoded` or `text/plain` to a JSON-only endpoint, pydantic's 422
  response echoed the raw body as a scalar string in `error.input`.
  The dict/list walker (a28 #842) passed scalars through verbatim, so
  `"email=a@b.com&password=CLEARTEXT-BARE"` landed unredacted in the
  response — same OWASP threat surface as the original #815 leak just
  through a different content-type path. Empirically surfaced by
  TESTER's a29 Phase 2B sweep. The walker now scrubs
  `<allowlisted-name>=<value>` patterns inside scalar strings with a
  boundary-anchored regex that avoids over-matching keys that
  *contain* one of the allowlist names as a substring
  (`forgot_password=X`, `reset_password_link=Y`,
  `password_strength_meter=on` all stay untouched). Same allowlist
  (`_PASSWORD_FIELD_NAMES`) as the dict-key branch, so consumers
  extending the allowlist get scalar-scrub for free.

### Fixed

- **#9 MED — `parbaked init` / `parbaked new --deploy` wizard now
  persists `fly_app_name` immediately after `fly apps create`
  succeeds, BEFORE pushing secrets.** Pre-fix, `_save_state` ran
  only after `_step_push_secrets` completed. If the operator
  Ctrl-C'd between `fly apps create` succeeding and the state-write
  (e.g. mid-`fly secrets import`, terminal close, OS reboot),
  `.parbaked/deploy.json` was empty. The retry's `pick_fly_app_name`
  rolled a fresh random suffix and claimed a SECOND fly app — the
  first orphaned, the operator paying for two fly apps, and
  `parbaked destroy` only sees the second. Post-fix the
  `fly_app_name` is on disk before any subsequent step can fail or
  be killed; `_step_launch` is already idempotent via
  `_fly_app_exists`, so the retry continues cleanly. TESTER a29
  Phase 2H finding.
- **#15 MED — `tool_add_route` now accepts FastAPI-style path-param
  segments.** Pre-fix, paths like `/pin/{id}`,
  `/pin/{pin_id}/comments/{comment_id}`, and every CRUD
  `DELETE /resource/{id}` / `GET /resource/{id}` shape were rejected
  outright with a hint pointing at manual file editing (#644). That
  was a regression on parbaked's agent-native positioning — every
  CRUD flow required post-tool-call manual fixing. Post-fix the
  validator accepts `{name}` segments where `name` is a valid Python
  identifier, generates a route file with the params threaded
  through the `@router.<verb>(...)` decorator string and `str`-typed
  annotations in the handler signature (e.g. `def handler(pin_id:
  str, comment_id: str):`), and returns the parsed param names in
  the response. Per Sam's ruling: default the type to `str`; agents
  can widen to `int` / `UUID` / a Pydantic model in the generated
  file. Negatives stay rejected: `/pin/{}`,
  `/pin/{name with spaces}`, `/pin/{1bad}`, `/pin/{class}`,
  `/pin/foo{bar}`, `/pin/{id}/comments/{id}` (duplicate name),
  `/{id}` (no leading static segment), and reserved-subtree
  collisions like `/auth/{id}`. 13 new tests pin the surface.
- **#10 HIGH — `parbaked.queue.enqueue` now refuses + canonicalises
  unresolvable `function_ref`s up-front instead of letting the row
  flip to `failed` silently at worker pickup.** Pre-fix, the natural
  script-bootstrap pattern (`import hooks; enqueue(hooks.fn, ...)`)
  walked AI-agent users into a trap: parbaked autoloads the
  consumer's `hooks.py` as the module `parbaked_consumer_hooks`, so
  the worker only knows the function by *that* dotted path. The
  script's process saw `fn.__module__ == "hooks"`, wrote
  `function_ref="hooks.fn"` to disk, and the worker silently lost
  the work. Two complementary mechanisms close the gap: (1)
  `_canonicalise_dotted_path` rewrites `hooks.fn` to
  `parbaked_consumer_hooks.fn` whenever the autoloaded module exposes
  the same source file (matched via `__code__.co_filename`, since
  the two import paths produce distinct function objects); (2)
  unregistered `hooks.*` paths raise `LookupError` at the enqueue
  call site with a message naming the autoload convention so the
  consumer can fix the import shape immediately. The queue.py
  module docstring also picked up a "Where NOT to put `@register`"
  note so an agent reading the recipe doesn't walk into the trap
  again. Per Sam's 2026-05-25 directive: "refuse unknown
  `_dotted_path` at enqueue time AND canonicalise to the autoload
  module name. Surface the mismatch immediately, don't silently mark
  `failed`."
- **#11 MED — `--json` CLI commands honour the RC-parity contract on
  the `{"ok": false}` envelope.** TESTER's a29 Phase 2F filed #11 against
  `parbaked jobs cancel/retry --json` claiming RC=0 on the error envelope —
  the failure mode that breaks agents branching on `$?` after the
  command. Per Sam 2026-05-25, the fix is a grep-driven sweep across
  every `--json`-emitting CLI verb (per [[feedback-sibling-sites-checklist]]).
  Sweep verdict: every site already honours the contract (RC=1 on
  `{"ok": false}`, RC=0 on `{"ok": true}`); the `jobs._emit_envelope`
  helper is restructured for unambiguous RC=1 on `ok: false` regardless
  of `as_json`, and 19 new tests pin both arms of the contract across
  `jobs list|retry|cancel|purge`, `users list|show|approve|reject|issue-reset`,
  `admin signin|migrate|reset-password`, `status`, `deploy status`,
  `email status`, `eject`, and `version`. Same envelope-discipline
  family as #380 / #383 / #515 / #538 / #627 / #643 / #720 / #734.

- **#3a — HMAC algo-tag validation.** `verify_hmac` now rejects named-
  algo headers where the algo-tag doesn't match the configured
  algorithm. Pre-fix, `_parse_signature_header` did
  `value.partition("=")` and only validated the RHS hex against the
  configured digestmod — so a sender shipping `md5=<sha256_hex>`
  against a sha256-configured `@webhook(...)` would silently validate
  as sha256. The algo name was discarded. Bare-hex headers (Twilio
  legacy path) stay tolerated — there's no tag to validate against.
  Stripe-style `v1=` keeps its documented sha256 binding.

- **WATCH-2A-1 — `parbaked dev` exit code is RC=1 under corrupt DB in
  every verbosity mode.** Default `parbaked dev`, `parbaked --verbose
  dev`, and `parbaked --quiet dev` all now return RC=1 (matching the
  canonical default behaviour) when the `_parbaked_schema_version`
  table is corrupt. Pin via test (`test_dev_corruption_exit_code_
  matches_under_verbose`) so the verbose path can't silently swallow
  the error code again.
- **#4 — `parbaked dev` envelopes broken `hooks.py` autoload at the
  CLI boundary.** Sibling-family of #850's `MigrationStateCorrupt`
  pre-flight. Pre-fix, a broken `hooks.py` (syntax error, ImportError
  on a sibling module) raised `RuntimeError` inside
  `_autoload_consumer_hooks` → propagated up through uvicorn +
  asyncio as a 30-line traceback to stderr, burying the actionable
  `"Failed to import hooks file …"` message. Now the CLI catches the
  same RuntimeError at the dev-command boundary, surfaces the
  friendly `✗` line + exits 1 WITHOUT spawning uvicorn.
- **#12 (structural) — `MigrationStateCorrupt` now covers NULL +
  non-int `version` shapes.** 8th corruption shape in the #807 /
  #850 family plus the `unknown_value` text-in-int-column sibling
  TESTER found in a30 Phase 8 sibling-probe. Single `isinstance`
  guard collapses NULL + str + bytes + float onto one fix-site per
  [[feedback-structural-over-spot-fix]]. Pre-fix the `<` comparison
  raised raw `TypeError` for these shapes; now surfaces the standard
  manual-recovery envelope.
- **Concurrent-migrate IntegrityError now surfaces as a friendly
  envelope** (Sam's 2026-05-25 8th a31 item). 5x concurrent
  `apply_migrations` against a fresh DB used to occasionally leak
  a raw `IntegrityError: table users already exists` from the loser
  of the `SQLModel.metadata.create_all` race.
  `apply_migrations` now catches `(IntegrityError, OperationalError)`
  around `create_all`; race symptoms (`already exists`, `unique
  constraint`) re-raise as `MigrationStateCorrupt` with a "migration
  race: another parbaked instance already initialised this database"
  hint, non-race errors pass through unmodified.

## [1.4.0a30] — 2026-05-25

Thirtieth alpha — pipelined backlog clear.

- **#819 MED** — reset-password + email-change JWT `fp` claim is now HMAC-SHA256 of the bcrypt salt prefix keyed by `approval_token_secret`, instead of the raw substring. Salt prefix no longer recoverable from the public token; cross-token tracking primitive closed. TESTER LGTM with full Devin-grade empirical bench (patched wheel, 1894 tests pass, opacity + replay-defence + cross-app + constant-time-compare all verified).
- **#818** — verified empirically closed by a29's #842 (recursive password redaction). `POST /auth/signup` with a planted password in a non-password field returns the input dict with `password: <redacted>`.

### Security

- **#819 MED — `fp` JWT claim is now HMAC of the bcrypt salt prefix
  rather than the raw substring.** Pre-fix, `create_password_reset_token`
  and `create_email_change_token` embedded
  `fp = password_hash[:16]` — on a bcrypt hash, that's the salt
  prefix (`$2b$12$<8-salt-chars>`), which is per-user-stable until
  the next password rotation. Anyone capturing two reset-link JWTs
  for the same user (Sentry, proxy logs, browser DevTools) could
  correlate them and recognise the same user across reset events.
  Post-fix the `fp` claim is HMAC-SHA256 of `password_hash[:16]`
  keyed by `config.approval_token_secret`, hex-truncated to 32
  chars. Verify side does the same HMAC and compares with
  `hmac.compare_digest` (constant-time). One-shot replay defence
  (a successful reset invalidates outstanding links) is preserved —
  the HMAC inputs change exactly when the underlying credential
  rotates. The salt prefix is no longer recoverable from the public
  token. Applied to both password-reset and email-change tokens.

### Fixed

## [1.4.0a29] — 2026-05-25

Twenty-ninth alpha — all 4 a28 FULL-SUITE findings bundled in one structural lift.

- **#848 / #849 / #850 STABLE-BLOCKERs** — `current_version` lifted to a public migrations helper; CLI `status`, MCP `status`, and `parbaked dev` pre-flight now route through it. Three siblings of the #807 fix close together.
- **#851 STABLE-BLOCKER PROD-BREAKING** — Dockerfile drops privileges via runtime entrypoint shim (gosu) instead of image-level `USER parbaked`, fixing the upgrade-path regression that bricked fairshare2 on a28 (Fly volume mount shadowed the build-time chown).

TESTER LGTM on patched wheel (45/45 deploy_gen tests + 8 new corruption-helper tests).

### Added

- **#848 / #849 / #850 — `current_version` is now a public helper from
  `parbaked.migrations`.** The #807 corruption-detecting probe
  (multi-row / future-version / unknown-version) used to live as a
  private `_current_version` in the migrations runner; consumers had
  no way to share the same loud-failure semantics
  `apply_migrations` enforces. Now re-exported as
  `parbaked.migrations.current_version` (raises
  `MigrationStateCorrupt` on the same three shapes) so every surface
  that reads `_parbaked_schema_version` can use the same helper.

### Changed

- **`parbaked status` (CLI + MCP) routes the schema-version read
  through `current_version`** (#848 + #849). Pre-fix, both surfaces
  used a raw `session.exec(select(SchemaVersion)).first()` lookup
  that silently accepted multi-row corruption (returning
  `state: applied, up_to_date: true`) AND reported future-version
  corruption as a routine `state: applied, up_to_date: false`
  (suggesting the agent should `parbaked admin migrate`, which
  would then refuse with the corruption envelope — two commands
  disagreeing on the same DB state). Status now surfaces
  `state: corrupt` + the `MigrationStateCorrupt` error message
  directly, giving agents a single source of truth.

### Security

### Fixed

- **#850 STABLE-BLOCKER — `parbaked dev` pre-flights schema-version
  corruption before spawning uvicorn.** Pre-fix, a corrupt
  `_parbaked_schema_version` (multi-row, future-version,
  unknown-version) made `create_app()` raise
  `MigrationStateCorrupt` inside the uvicorn child, where no
  envelope wrap existed — the exception propagated up through
  uvicorn + asyncio as a ~50-line Python traceback to stderr on
  every boot. Regression of parbaked's no-raw-tracebacks contract
  (#538 family) on the most-used verb. Sibling-family completion
  of #807. The fix mirrors #745's `_open_engine` pre-flight
  pattern: probe `current_version` in the parent CLI process, and
  exit with the friendly `✗ schema_version corruption: …` line +
  exit 1 before uvicorn ever starts.

- **#851 STABLE-BLOCKER PROD-BREAKING — `parbaked deploy`-generated
  Dockerfile drops privileges via runtime entrypoint shim, not
  image-build-time `USER parbaked`.** Pre-fix, `USER parbaked`
  switched the container to uid 1000 at image-build time and the
  build-time `chown -R parbaked:parbaked /data` succeeded — but
  Fly mounts the persistent volume at `/data` at RUNTIME,
  shadowing the build-time chown. Pre-existing volumes (every
  upgrade-path deploy) kept their prior root ownership; uid 1000
  couldn't write to them; SQLite raised `attempt to write a
  readonly database` on every state-changing request. Empirically
  surfaced on fairshare2's a27→a28 upgrade — POST /auth/signup
  500'd, login-counter writes failed, email-verify writes failed,
  every state-changing handler broke. Post-fix: install `gosu`,
  drop the image-level `USER parbaked`, write an entrypoint shim
  that runs as root, `chown -R parbaked:parbaked /data` *after*
  the mount lands, then `exec gosu parbaked "$@"` to drop
  privileges before uvicorn's CMD. #803's security goal (no root
  inside the request handler) is preserved — the chown is the
  only thing that needs root. The fresh-volume deploy path is
  unchanged (chown is a no-op on already-correctly-owned files).
  Applied to both the single-stage `deploy_templates/Dockerfile`
  and the multistage `_render_multistage_dockerfile` for the
  `[frontend]` build path.

## [1.4.0a28] — 2026-05-24

Twenty-eighth alpha — Sam's "fix all before stable" directive (11:00 BST) cleared all 4 PM-defer queue items:

- **#807 STABLE-BLOCKER** — `_current_version` fails loudly on corrupt `_parbaked_schema_version` state (was missed from a27's #805+#808 bundle).
- **#840 STABLE-BLOCKER** — `parbaked eject` schema.sql includes UNIQUE indexes; round-trip uniqueness contract restored.
- **#841 SECURITY** — MCP `tool_users_issue_reset` mirrors #790 default-omit URL pattern.
- **#842 STABLE-BLOCKER** — `_redact_password_inputs` walks dict/list inputs recursively (bypass of #815 via Pydantic `missing`-type 422 closed).

After this lands, TESTER fires FULL 11-phase suite again. If clean → Sam's call to cut v1.4.0 stable.

### Added

### Changed

### Security
- **#842 STABLE-BLOCKER — `_redact_password_inputs` walks nested
  dict/list `input` values recursively.** Pre-fix, the #815 fix only
  redacted when `loc[-1]` matched a password field name. Pydantic's
  `missing`-type 422 errors set `loc[-1]` to the missing field's name
  (NOT a password) but emit the entire parent dict as `input` — which
  contained the cleartext password and got leaked verbatim to the
  client. Now the redactor ALWAYS applies `_redact_password_in_value`
  to every error's `input`, recursively scrubbing any key named
  `password` / `password_confirmation` / `new_password` /
  `current_password` from dicts and lists at any depth. Sibling-family
  completion of #815. Found via Phase 4B subagent on a27.
- **#841 — MCP `tool_users_issue_reset` mirrors #790 default-omit
  reset URL.** Pre-fix, the MCP tool returned the full reset URL +
  one-shot token in its envelope by default — captured by every MCP
  agent-trace recorder. Now the default envelope is `{"ok": true,
  "email": "...", "token_issued": true, ...}`; callers opt in via
  `include_url=True` if they need the URL. Same shape, same TTL, same
  fingerprint binding — only the default surface is safer. PM scope-
  check answered: yes, #790 extends to MCP.

### Fixed
- **#840 STABLE-BLOCKER — `parbaked eject` `schema.sql` includes
  unique indexes.** Pre-fix, the emitted schema.sql described table
  columns but omitted the `ix_users_email` UNIQUE index (and other
  indexes). A consumer restoring from the ejected schema+CSVs got a
  database WITHOUT email uniqueness — duplicate-email user inserts
  succeeded, breaking auth model invariants. Now: schema.sql round-
  trips every CREATE INDEX (including UNIQUE) the live DB has. Same
  docs-vs-reality family as #811 (CSV NULL marker). Round-trip
  contract restored.

- **#807 STABLE-BLOCKER — `_current_version` fails loudly on corrupt
  `_parbaked_schema_version` state.** Pre-fix, multi-row /
  future-version / silently-downgraded state passed `.first()`
  unchecked; `parbaked admin migrate` reported `ok:True` while the
  DB held a version the install didn't recognize. Now: `COUNT(*) > 1`
  or `version > LATEST_KNOWN` raises `MigrationStateCorrupt`, surfaced
  as the friendly envelope with manual-recovery steps. Phase 2F
  subagent verified empirically on a27 wheel: all 3 corruption
  shapes now surface clearly instead of silently passing.

## [1.4.0a27] — 2026-05-24

Twenty-seventh alpha — bundles all stable-blockers from Sam's pre-stable ChatGPT external-review pass + the TESTER framework-expansion phases (2F–2I).

**Stable-blockers + key fixes (11 issues):**

- **#789 STABLE-BLOCKER HIGH (Lift 5)** — route-reservation single source of truth (`_reserved_paths.py`); closes `routes/admin/api/users.py` shadow exfil + over-block on `/admin/foo`.
- **#793 STABLE-BLOCKER SEC-ADJACENT (Lift 6)** — `runtime._active` global eliminated; per-app state on `request.app.state.parbaked`. Closes cross-tenant routing primitive in multi-app processes.
- **#811 STABLE-BLOCKER** — `parbaked eject` CSV canonical NULL marker; round-trip contract restored.
- **#814 STABLE-BLOCKER** — uvicorn access log redacts JWT tokens + Bearer headers.
- **#815 STABLE-BLOCKER** — 422 validation responses redact `password` fields.
- **#790 MED** — admin reset-password default-omits `reset_url`; opt-in via `?include_url=true`.
- **#794 MED-HIGH** — startup warning for `PARBAKED_TRUST_PROXY_HEADERS=true` footgun.
- **#800 MED** — async consumer hooks warn + skip (no silent drop).
- **#803 MED** — generated Dockerfile runs as non-root.
- **#805 MED** — `parbaked.db` chmod 0600.
- **#808 MED** — concurrent `admin migrate --json` envelope on lock contention.
- **#782 STABLE-BLOCKER** — `email test` Lift 2 envelope sweep gap (last mole).

The 4 architectural lifts of a25 + Lifts 5/6 in a27 mean every category of fix-site sibling family is structurally drained. After this lands, TESTER fires FULL 11-phase suite again — if clean → final stable gate.

### Added

### Changed

### Security
- **#805 MED — `parbaked.db` SQLite file chmod 0600.** Pre-fix, default
  umask left it world-readable (644); bcrypt hashes + emails + session
  tokens visible to any local user on shared hosts. Now: owner-only.

- **#814 STABLE-BLOCKER — uvicorn access log redacts token segments
  + Bearer tokens.** Pre-fix, the access log wrote full
  `/auth/reset/<JWT>`, `/auth/verify/<token>`, `/auth/admin/signin/<token>`,
  `/auth/me/email/verify/<token>` URLs to stdout. Any external log
  aggregator (CloudWatch / Datadog / Fly logs / Sentry breadcrumbs)
  captured live 1-hour account-takeover credentials. OWASP-class
  attacker primitive against any deployment with external log
  shipping. Now: `logging.Filter` installed on `uvicorn.access`
  redacts token path segments to `<redacted>`; also redacts
  `Authorization: Bearer ...` from any logged headers. Found via
  Phase 2G + PM call.
- **#815 STABLE-BLOCKER — 422 validation responses now redact the
  `password` field's `input` value.** Pre-fix, FastAPI's default 422
  shape echoed the offending password verbatim in `detail[*].input`
  on `/auth/signup`, `/auth/reset/{token}`, `/auth/admin/login`.
  Browser DevTools history, Sentry, LogRocket, reverse proxies all
  captured cleartext passwords. OWASP-flagged pattern. Now: custom
  `RequestValidationError` handler walks the detail list and
  replaces `input` with `<redacted>` for any field named `password`,
  `password_confirmation`, `new_password`, or `current_password`.
  Other fields (email, name) keep their input value — the user still
  sees what failed validation. Found via Phase 2G + PM call.
- **#790 MED — `POST /admin/api/users/{email}/reset-password` no
  longer returns the full reset URL+token by default.** Pre-fix, the
  response body included `reset_url` (with the one-shot token) which
  got plaintext-logged by observability layers and captured by MCP
  agent-trace recorders. Now the default response is just
  `{"ok": true, "token_issued": true}`; callers who genuinely need
  the URL (admin handing it to user via Slack when email transport
  is broken) opt in via `?include_url=true`. Same token / same TTL
  / same fingerprint binding — only the default surface is safer.
  Found via Sam's pre-stable ChatGPT review pass.
- **#789 STABLE-BLOCKER HIGH** — route-reservation contract unified
  via new `parbaked/_reserved_paths.py` single source of truth (Lift 5
  shape, mirrors #755 Lifts 1-4). Pre-fix, 4 sites disagreed on what
  `/admin/*` meant: `runtime._collides_with_parbaked` only blocked
  `/auth/*` (missed the `/admin/api/*` subtree), `mcp.tools.add_route`
  over-blocked all `/admin/*` (rejected legit `/admin/foo` HTML
  pages), and the body_limit.py + runtime.py comments contradicted
  each other. **The security exploit:** vibe-coding agent drops
  `routes/admin/api/users.py` that fakes a parbaked admin response —
  mounts cleanly at startup, shadows the real `/admin/api/users`
  endpoint, exfiltration primitive. Now: ONE helper
  (`is_reserved_path`), one contract — `/auth/*` and `/admin/api/*`
  are reserved; `/admin/foo` (non-api) is consumer's HTML namespace
  as documented. Found via Sam's pre-stable ChatGPT review pass.
- **#794 MED-HIGH — startup warning for `PARBAKED_TRUST_PROXY_HEADERS=
  true`.** Pre-fix, the config knob could be flipped on with no
  warning. If the consumer's proxy APPENDS XFF rather than
  overwriting (Fly's edge default per #726), attackers could spoof
  IP via `X-Forwarded-For` and bypass per-IP rate limits + audit
  trails. Now: every app boot with `trust_proxy_headers=True` emits
  a clear WARN to stderr explaining the XFF append-vs-overwrite
  trap. Config docstring + every reference in docs carry the same
  warning. v1.5 will narrow the semantic to require explicit
  trusted-proxy IP allowlist. Found via Sam's pre-stable ChatGPT
  review pass.
- **#793 STABLE-BLOCKER SECURITY-ADJACENT (Lift 6 shape) —
  `runtime._active` module global eliminated; per-app state binds
  on `app.state.parbaked` instead.** Pre-fix, multiple `create_app()`
  calls in the same Python process (pytest fixtures, mounted
  multi-tenant ASGI, hot-reload harnesses) overwrote the module
  global. Every request handler that called `current_user` /
  `get_session` / `session_scope` late-bound to the LAST app
  created, not the app owning the request — cross-tenant data
  routing primitive in any multi-app process. Now: helpers take
  `request: Request` and read `request.app.state.parbaked`. Single
  source of truth, no module mutation. Same architectural-lift
  shape as #755 Lifts 1-4 + #789 Lift 5. Found via Sam's pre-
  stable ChatGPT review pass.
- **#803 MED — generated Dockerfile runs as non-root.** Pre-fix, the
  uv base image default uid was 0 (root), so containerized parbaked
  apps ran with elevated privileges. Now: every generated Dockerfile
  (single-stage + multistage) adds `useradd -u 1000 parbaked` +
  `USER parbaked` + `chown parbaked:parbaked` on the workdir. Found
  via Phase 2I subagent on a26.

### Fixed
- **#808 MED — concurrent `parbaked admin migrate --json` returns the
  standard envelope on lock contention.** Pre-fix, the second
  invocation surfaced raw `OperationalError`/`IntegrityError` past
  the `--json` contract. Now: friendly envelope + exit 1.

- **#800 MED — async hook functions emit a startup warning and skip
  registration instead of silently dropping.** Pre-fix, a consumer
  who wrote `async def on_signup(...)` got a stale-coroutine
  `RuntimeWarning` buried in stderr (easy to miss in JSON logs), and
  the hook silently never ran. Same shape as the #767
  silent-correctness-failure family. Now: `_autoload_consumer_hooks`
  checks `inspect.iscoroutinefunction()` and emits a clear WARN
  ("async hooks are not supported in v1.4; wrap async work in
  `parbaked.jobs` from a sync hook"). Native async-hook support is
  a v1.5 roadmap item.
- **#811 STABLE-BLOCKER — `parbaked eject` CSVs now round-trip via
  SQLModel re-hydration on empty datetime columns.** Pre-fix, empty
  datetime cells wrote as `""` and failed to re-hydrate (schema
  `datetime | None`, got `""`). This broke the
  `docs/data-format-guarantees.md` round-trip contract. Now: canonical
  NULL marker at write + read via shared helper; every nullable
  column type round-trips cleanly. Found via Phase 2I + PM call.

## [1.4.0a26] — 2026-05-24

Twenty-sixth alpha — the final stable-prep cycle. Bundles 3 architecture cleanups + 1 sweep-gap fix. Per PM's plan post-a25 STABLE-READY verdict: this lands the remaining decoupling work so v1.4.0 stable ships on a clean architectural baseline.

- **#425** — `auth/service.py` decoupled from FastAPI via outcome enums (pattern from #228 applied consistently to approve/reject/authenticate/signup/delete).
- **#426** — `cli/main.py` split (1790 → 373 LOC + per-cmd files). Mirrors #760's mcp/server.py split.
- **#427** — `operations/` layer applied consistently — cross-surface write-ops (approve, reject, request_password_reset, admin_signin_request) moved to `operations/`; `auth/service.py` keeps re-export shim for source-compat.
- **#782 STABLE-BLOCKER HIGH** — `parbaked email test` envelope pre-flight (last Lift 2 sweep-gap mole; one-line fix).

Cumulative LOC: `mcp/server.py` (-86% from a25's #760), `cli/main.py` (-79% this cycle). Two largest files in the codebase pre-a25 are now thin registration shells. Zero behaviour change at the API boundary across all 4 PRs.

### Added

### Changed

- **#426 — `cli/main.py` split into per-command files.** Pre-split,
  `main.py` was 1322 LOC holding the typer root + every command body
  + 3 argv guards + shell-completion handlers. Post-split, `main.py`
  is a ~80-LOC registration shell, each command lives in its own
  `cmd_*.py`, argv guards live in `_argv_guards.py`. Pure layout
  refactor — no behaviour change. `from parbaked.cli.main import *`
  still resolves every prior name (re-exports). Mirrors #760's
  successful split of `mcp/server.py`.
- **#425 — `auth/service.py` decoupled from FastAPI; HTTPException
  raises replaced with outcome enums.** Pre-fix, the service layer
  raised `fastapi.HTTPException` at 8+ sites, forcing CLI / MCP / any
  future non-HTTP caller to wrap with `try/except HTTPException`. Now
  every function returns an `*Outcome` enum (mirroring the existing
  `VerifyOutcome` / `ResetOutcome` / `EmailChangeOutcome` /
  `EmailChangeCompleteOutcome` pattern from #228). Route handlers
  translate outcomes to HTTP status codes at the boundary; CLI and
  MCP surfaces consume outcomes directly. Tests of the service layer
  no longer require FastAPI installed.
- **#427 — `operations/` layer applied consistently across CLI / MCP /
  HTTP business logic.** Pre-fix, read-ops (list_users, email_status,
  scaffold, deploy) lived in `operations/`; write-ops (approve, reject,
  request_password_reset, admin_signin_request) still sat in
  `auth/service.py`. Now every cross-surface function lives in
  `operations/`. HTTP-only flows (signup, authenticate, delete,
  request_email_change, complete_email_change) stay in
  `auth/service.py`. `auth/service.py` re-exports the moved functions
  for backwards-source-compat (`from parbaked.auth.service import
  approve_user` still works). Enables #359 admin API surface to use
  a single consistent layer.

### Security

### Fixed

- **#782 STABLE-BLOCKER HIGH** — `parbaked email test` now pre-flights
  `_load_config_or_envelope` so bad `PARBAKED_*` env aborts with the
  friendly envelope before making the outbound Resend call. Last mole
  in the #755 Lift 2 sweep gap — every other config-touching verb was
  already covered; `email test` was missed in the audit.

## [1.4.0a25] — 2026-05-24

Twenty-fifth alpha — the **structural refactor cycle**. Per the a24 verdict empirical mandate (#755): per-fix-and-sweep had become net-negative; only architectural lifts drained whole families with zero new sibling findings. This cycle ships the 4 lifts + the mcp/server.py split, closing 6 stable-blockers + many sibling LOWs as side-effects with zero behaviour change at the API boundary.

- **#755 Lift 1** — `validate_path_arg()` extracted into `parbaked/cli/_paths.py`. Closes **#765 STABLE-BLOCKER HIGH** (eject text/JSON drift) + drains #693/#736/#744 family.
- **#755 Lift 2** — `_load_config_or_envelope()` + `_mcp_load_config()` extracted. Closes **#767 STABLE-BLOCKER SECURITY** (argv-pre-typer bypass introduced in PR #763) + **#766 STABLE-BLOCKER HIGH** (eject non-JSON traceback) + **#768 STABLE-BLOCKER HIGH** (init traceback) + #770 (tunnel/deploy-status).
- **#755 Lift 3** — `_token_mint()` / `_token_verify()` extracted into `parbaked/auth/_tokens_core.py`. Makes future 8th-token-type siblings impossible.
- **#755 Lift 4** — structural `_validate_host()` extracted into `parbaked/cli/_hosts.py` (RFC 952/1123 validator). Closes #771/#773/#774.
- **#760** — `mcp/server.py` split (3,089 LOC → ~200-LOC registration shell + 9 per-tool files under `mcp/tools/`). Pure layout refactor; zero behaviour change.

**Empirical signal from a24:** the one a24 PR that used an architectural decorator (#759's `@_with_config_error_envelope`) returned **ZERO new sibling findings** in the post-cycle suite. Every other a24 PR generated new sibling moles. The a25 cycle bets that lifts replicate that result across the 5 families. **TESTER will fire FULL 11-phase suite on a25 wheel** — that's the empirical test of the structural-convergence hypothesis.

### Added

### Changed

- **#760 — `mcp/server.py` split into per-tool files under
  `mcp/tools/`.** Pre-split, the file was 3,089 LOC with ~218 issue
  references, holding all 20 MCP tools in one module. Post-split,
  `server.py` is a ~200-LOC registration shell, `_shared.py` (from
  Lift 2) holds the cross-tool helpers, and each tool family lives
  in its own file under `mcp/tools/`. Pure layout refactor — no
  behaviour change. `from parbaked.mcp.server import tool_*` still
  works for source-compat. Enables per-tool test splits + makes the
  per-fix × cross-tool review-velocity collapse the tester flagged.
- **#755 Lift 3 — shared `_token_mint()` / `_token_verify()` helpers
  extracted into `parbaked/auth/_tokens_core.py`.** All 7 token types
  (session JWT, approval, verify-signup, admin-session, admin-signin,
  password-reset, email-change) now go through the same helpers, which
  unconditionally embed `iss=app_name` at mint and pass `issuer=` at
  decode. Pre-fix, the issuer-binding was duplicated across 12 sites
  (6 mint + 6 verify pairs) — a future 8th sibling token would have
  forgotten the iss again. Now it's structurally impossible to mint
  a token without the issuer. Same public API for each token-type's
  `mint_*`/`verify_*` functions — byte-identical behaviour, just
  consolidated through the helpers.
- **#755 Lift 4 — structural `_validate_host()` helper extracted into
  `parbaked/cli/_hosts.py`.** Pre-fix, host validation grew
  incrementally through #735 (empty/control-char) and #743 (non-ASCII /
  whitespace), still leaving #773 syntactically-invalid IPs
  (`1.2.3.4.5`, `256.256.256.256`) accepted at the CLI layer (uvicorn
  rejected them raw). Now the validator tries `ipaddress.ip_address()`
  first, then falls back to RFC 952/1123 hostname rules (LDH + length
  caps + no leading-hyphen). `_port_in_use`'s except clause stays
  widened (from #743). Closes #771/#773/#774 family + makes future
  host-shape siblings impossible.
- **#755 Lift 1 — shared `validate_path_arg()` helper extracted into
  `parbaked/cli/_paths.py`.** Every CLI verb + MCP tool that accepts
  a path/identifier string now goes through the same validator —
  NUL byte rejection (#683 family), ASCII control chars (#693), Cf/Cc
  category Unicode (#715), surrogate codepoints (#714), and optional
  length caps (#641/#648). Pre-fix, the rules were duplicated across
  4 CLI sites + 4 MCP sites with slight drift between them (#765 was
  the empirical surface for this). Now there's one validator. New
  verbs / new MCP tools that accept paths inherit the protection
  automatically.
- **#765 STABLE-BLOCKER HIGH** — eject --output text vs JSON guard
  drift closed as side-effect of the Lift 1 extract (both paths now
  call the shared validator).
- **#755 Lift 2 — shared `_load_config_or_envelope()` (CLI) +
  `_mcp_load_config()` (MCP) helpers extracted.** Every CLI entry
  point and MCP tool site that needs `ParbakedConfig` now goes through
  the same envelope translator — pydantic / sqlalchemy errors surface
  as `PARBAKED_<UPPER>='val': reason` on stderr (or JSON envelope on
  stdout under `--json`). Pre-fix, the catch was spotted in via
  `cli_entry` + manual mirrors in `dev`'s parent pre-flight (#745)
  and the MCP `@_with_config_error_envelope` decorator (#746) — but
  argv-pre-typer (#763), `init` (#768), `eject` non-JSON (#766),
  `tunnel/deploy-status` (#770) all bypassed it. Now one helper, one
  source of truth. The MCP-side helper lives in `mcp/_shared.py` so
  the upcoming #760 split (per-tool files) imports it cleanly.

### Security

- **#767 STABLE-BLOCKER SECURITY (a24 regression fix) — `parbaked
  admin reset-password` no longer silently rotates against a bad
  `PARBAKED_*` env.** The argv-pre-typer mechanism added in PR #763
  bypassed `load_config()` on its early-dispatch path; a typo like
  `PARBAKED_ENV=prod` caused the secrets to be rewritten against the
  wrong env config with no error. Now the argv-pre-typer block calls
  `_load_config_or_envelope` before early dispatch — bad env surfaces
  the friendly envelope + `typer.Exit(1)` with the secrets file
  untouched.

### Fixed

## [1.4.0a24] — 2026-05-23

Twenty-fourth alpha. Bundles all 11 a23 FULL-SUITE findings via the pipelining batch-merge:

- **#747 STABLE-BLOCKER SECURITY/HIGH** — 6 sibling token types bind `iss=app_name` (closes cross-app admin takeover via shared `.parbaked.json`); completes #537 issuer-binding.
- **#743 STABLE-BLOCKER HIGH** — `dev --host` rejects non-ASCII + invalid-syntax (#735 sibling).
- **#744 STABLE-BLOCKER HIGH** — `eject --output` path guards + friendly mkdir errors (#736 sibling).
- **#745 STABLE-BLOCKER HIGH** — `dev` uvicorn child envelope on bad `PARBAKED_*` (#734 sibling).
- **#746 MED** — 14 MCP tools catch `ParbakedConfigError` and surface the envelope (#734 MCP-side).
- **#748 MED** — argv-level CLI helpers honor `--json`.
- **#749 MED** — `admin reset-password --json` added.
- **#750/#751/#752/#753 LOW** polish bundle — LAN-exposure banner warning, `PARBAKED_APP_URL` HttpUrl validation, completions exit code, `new --parent` ENOENT/EACCES/EROFS distinguishing.

Trajectory: a23 (4 HIGH + 3 MED + 4 LOW, all NEW-family) → a24. Convergence note: the tester's a23 verdict ("0-day or whack-a-mole?") identified all 4 HIGH/SEC findings as latent siblings of prior fixes — a25 will ship the 4 architectural lifts (#755) + the mcp/server.py split (#760) to drain the family structurally.

### Added

### Security

- **#744 STABLE-BLOCKER HIGH — `parbaked eject --output` rejects
  NUL / Cf / Cc (RLO, ZWSP, BEL, BOM) chars and wraps mkdir errors
  in the friendly `✗ ...` envelope.** Pre-fix, the #736 path-guard
  family (NUL + control chars + Unicode bidi/format chars + surrogate)
  only covered `parbaked new --parent`; the `eject --output` sibling
  was missed. The U+202E RLO case (creating a `bad‮path` directory
  with reversed-display name) was security-adjacent — an arbitrary-
  write primitive in a context the operator scans manually before
  off-boarding. Sibling-family completion of #736.
- **#743 STABLE-BLOCKER HIGH — `parbaked dev --host` rejects non-ASCII +
  invalid-syntax hosts.** The #735 fix only handled empty / control-
  char hosts; non-ASCII (e.g. `fôô`, `U+202E RLO`) leaked a
  `TypeError: encoding of hostname failed` from CPython's `sock.connect_ex`
  IDNA encoding, and invalid syntax (e.g. `"not a valid host"`) leaked
  uvicorn's `[Errno 8]` gaierror. Now the validator rejects any
  non-ASCII char + whitespace inside the host with the friendly
  `✗ --host ...` line. Belt-and-braces: `_port_in_use` widens its
  except clause from `OSError` to `(OSError, UnicodeError, TypeError,
  socket.gaierror)` so a future validator gap degrades gracefully.
  Direct sibling-family completion of #735.
- **#747 STABLE-BLOCKER SECURITY/HIGH — 6 sibling token types now bind
  to the issuer (`app_name`), mirroring the #537 session-JWT fix.**
  Pre-fix, #537 only added the `iss` claim to the session JWT path
  in `auth/jwt.py`; the six sibling tokens in `auth/tokens.py`
  (approval, verify-signup, admin-session, admin-signin, password-
  reset, email-change) all minted + verified without an `iss` claim
  and accepted cross-app verification. An operator who cloned a PoC
  and copied `.parbaked.json` between apps (common "quick fork"
  pattern) had admin-session cookies become cross-app valid → admin
  takeover on the clone using the original's session. Now every
  token type embeds `iss=app_name` at mint and validates `issuer=`
  at decode. **Migration note:** in-flight tokens minted pre-fix
  (unconfirmed signup, pending approval links) will fail to verify
  post-deploy — they have short TTLs and a re-mint is expected.

### Fixed

- **#746 MED — 14 MCP tools now catch `ParbakedConfigError` and surface
  the standard envelope on bad `PARBAKED_*` env vars.** Pre-fix, the
  #734 envelope-discipline fix wrapped the CLI verbs but not the MCP
  tool sites that call `load_config()` / `open_engine()` /
  `open_session()`. An agent invoking any of the 14 affected tools
  with a typoed env var got a generic MCP `ToolError` wrap instead
  of the contract-shape `{"ok": false, "error": "..."}` envelope.
  MCP-side completion of the #734 family.
- **#745 STABLE-BLOCKER HIGH — `parbaked dev` no longer leaks raw
  pydantic / sqlalchemy tracebacks from the uvicorn child on bad
  `PARBAKED_*` env vars.** Pre-fix, the #734 envelope-discipline fix
  only wrapped the parent CLI; the uvicorn subprocess called
  `create_app()` → `ParbakedConfig()` directly with no equivalent
  catch, so a typo like `PARBAKED_ENV=prod` (vs `production`) in
  `.env` dumped a 60-line `Process SpawnProcess-1` + pydantic
  traceback on every reload cycle. Now the parent `dev` pre-flights
  `ParbakedConfig()` before spawning uvicorn (so typos surface as
  the friendly envelope BEFORE the child starts), and the child
  itself has a belt-and-braces stderr-friendly-message + exit-1
  translation so direct `uvicorn parbaked.runtime:create_app
  --factory` invocations also surface cleanly. Sibling-family
  completion of #734.
- **#750 LOW — `parbaked dev --host 0.0.0.0` banner now warns about
  LAN exposure.** Pre-fix, the banner showed `Admin pass: <cleartext>`
  without flagging that the admin UI was reachable from the LAN.
  Now `host in {0.0.0.0, ::}` triggers a one-line warning above
  the password line.
- **#751 LOW — `PARBAKED_APP_URL` is now validated as a URL.** Pre-
  fix, arbitrary junk (`'not a url'`, whitespace) was accepted and
  silently corrupted magic-link emails. Now the config field is
  pinned to `pydantic.HttpUrl` (or equivalent validator) and bad
  values surface via the #734 envelope.
- **#752 LOW — `parbaked completions <invalid-shell>` exits 2 instead
  of 1.** Matches the rest of the CLI's argv-error convention.
- **#753 LOW — `parbaked new --parent <bad>` distinguishes ENOENT /
  EACCES / EROFS in the friendly error.** Pre-fix, the #736 OSError
  wrap surfaced misleading "Read-only file system" for non-existent
  parents. Now ENOENT → "does not exist", EACCES → "not writable",
  EROFS → "read-only filesystem".
- **#748 MED — argv-level CLI pre-typer helpers honor `--json`.** Three
  helpers in `cli/main.py` (`_argv_check_verbosity_mutex`,
  `_argv_hint_leading_hyphen_name`, `_argv_check_new_path_args`) ran
  before typer dispatch and emitted raw text on stderr regardless
  of `--json`. Now they detect `--json` in argv and emit
  `{"ok": false, "error": "..."}` instead. Same #538 contract that
  the typer-dispatched verbs already honor.
- **#749 MED — `parbaked admin reset-password` now accepts `--json`.**
  Pre-fix, the verb rejected the flag with `Error: No such option
  '--json'` — every other config-touching `admin`/`users`/`jobs`/
  `email` subcommand had `--json`. Now `--json` returns
  `{"ok": true, "secrets_file": "..."}` on success (the password is
  intentionally never included in either text or JSON output per
  the verb's existing contract). #538 contract sweep close.

## [1.4.0a23] — 2026-05-23

Twenty-third alpha. Bundles all 4 a22 FULL-SUITE findings via the pipelining batch-merge:

- **#735 STABLE-BLOCKER (security-relevant, NEW family)** — `parbaked dev --host ''` no longer silently binds to ALL interfaces; empty/whitespace/control-char hosts rejected with friendly `✗ ...` + exit 2.
- **#734 STABLE-BLOCKER (NEW family)** — invalid `PARBAKED_*` env vars return the standard envelope instead of raw pydantic/sqlalchemy tracebacks. Cross-cutting fix at the config-load layer.
- **#737 MED (NEW family)** — WebSocket upgrades to any path close cleanly with code 1008 instead of crashing the static-files mount with a 500 + bypassing the rate-limit. `SPAStaticFiles.__call__` short-circuits non-HTTP scopes.
- **#736 MED** — `parbaked new` rejects NUL/control chars in `name` + `--parent` and wraps `--parent` filesystem errors in the friendly `✗ ...` envelope. CLI/MCP parity with #693.

Trajectory: a22 (1 SEC + 3 MED) → a23. 8 of 11 phases CLEAN on a22; all 4 a23 findings are NEW-family axes (envelope discipline at config layer, host-flag validation parity, scope/transport-layer confusion). After this lands, TESTER runs FULL 11-phase suite again.

### Added

### Security

- **#735 STABLE-BLOCKER — `parbaked dev --host ''` (and
  `PARBAKED_DEV_HOST=''`) no longer silently binds to ALL interfaces.**
  Pre-fix, the empty-string host bypassed the safe `127.0.0.1`
  default — the dev server bound to `0.0.0.0` (LAN-exposed) while
  the banner printed the malformed URL `http://:PORT/` that the
  operator couldn't click. Now: empty / whitespace-only / control-
  char hosts are rejected at the CLI layer with the friendly
  `✗ --host ...` line + exit 2, matching the existing `--port`
  hardening. NEW family — input-validation parity on a security-
  relevant flag.

### Fixed

- **#734 STABLE-BLOCKER — invalid `PARBAKED_*` env vars now return the
  standard envelope instead of raw pydantic / sqlalchemy tracebacks.**
  Pre-fix, any CLI verb that called `load_config()` dumped a 50-line
  Rich + pydantic `ValidationError` panel on typoed env vars. Now:
  `--json` mode emits `{"ok": false, "error": "..."}` and exits 1;
  non-json prints the friendly `✗ PARBAKED_<FIELD>='<value>':
  <reason>` line. Cross-cutting envelope-discipline fix at the
  config-load layer rather than per-verb. Same family as #635/#640/
  #641/#642/#661/#662/#693/#714/#718/#725/#727 but at the boundary
  one layer up.
- **#737 MED — WebSocket upgrades to any path now close cleanly with
  code 1008 instead of crashing the static-files mount with a 500 +
  raw `AssertionError` and bypassing the rate-limit.** Pre-fix,
  `SPAStaticFiles` (extends starlette `StaticFiles`) inherited the
  HTTP-only assertion at `starlette/staticfiles.py:91` — every WS
  upgrade tripped `scope["type"] == "http"`, returned a 500 with
  ~30 lines of Rich traceback, and crashed before reaching slowapi's
  `@_limit` decorators. An attacker could amplify log volume ~150x
  per request AND fresh-bucket the brute-force protection on
  `/auth/login` etc. The `SPAStaticFiles.__call__` override now
  short-circuits non-`http` scopes (`websocket` → 1008 close;
  lifespan/other → silent passthrough). NEW family — scope/transport-
  layer confusion, sibling of #722 (uvicorn-layer XFF rewrite).
- **#736 MED — `parbaked new` rejects NUL bytes / control chars in
  `name` + `--parent`, and wraps `--parent` filesystem errors in
  the friendly `✗ ...` envelope.** Pre-fix, `parbaked new $'bad\x00inj'
  --parent /tmp` silently truncated the project name to `bad` (Typer
  argv strip-at-NUL), and `--parent /` (read-only fs) dumped a raw
  Rich + `OSError` traceback. Same family as #693 (MCP `tool_scaffold`)
  — CLI/MCP parity restored.

## [1.4.0a22] — 2026-05-23

Twenty-second alpha. Bundles all 4 a21 FULL-SUITE findings via the pipelining batch-merge:

- **#726 SECURITY/HIGH** — Fly deploys no longer trust `X-Forwarded-For`; drops `PARBAKED_TRUST_PROXY_HEADERS=true` from the generated `fly.toml` (the #722 fix's application-layer half).
- **#730 SECURITY/HIGH** — 5 sibling token-click GET endpoints (`/auth/verify/{token}`, `/auth/approve/{token}`, `/auth/reject/{token}`, `/auth/admin/signin/{token}`, `/auth/me/email/verify/{token}`) now share the #566 rate-limit.
- **#725 MED** — MCP `tool_jobs_retry|cancel|purge` wrap `OverflowError` / `ValueError` in the standard envelope (mirrors #718 on the MCP side).
- **#727 MED** — `tool_users_issue_reset` rejects surrogate codepoints in `email` (#714 sweep-gap close — the 6th email-accepting MCP tool).

Trajectory: a19 (1 SEC + 4 MED/LOW) → a20 (1 SEC + 1 HIGH + 3 MED + 2 LOW) → a21 (1 SEC + 1 HIGH + 2 MED + 2 LOW with the 2 LOW closed) → a22 (2 SEC + 2 MED). Two security findings same cycle reflects Phase 4A (prod XFF) + Phase 7 (pen-test sweep) both surfacing rate-limit-family gaps. After this lands, TESTER runs FULL 11-phase suite again.

### Added

### Security

- **#726 SECURITY/HIGH — Fly deploys no longer trust X-Forwarded-For.**
  The #722 fix closed the uvicorn-layer XFF rewrite via
  `--no-proxy-headers`, but the deploy template hardcoded
  `PARBAKED_TRUST_PROXY_HEADERS=true` in the generated `fly.toml`,
  which made parbaked's own `_clientip.client_ip()` read the
  attacker-controlled `X-Forwarded-For` header directly at the
  application layer. The justification ("fly.io strips inbound XFF")
  was empirically false — Fly's edge appends to XFF rather than
  stripping it. The generated `fly.toml` no longer sets
  `PARBAKED_TRUST_PROXY_HEADERS`, so the safe-default
  `trust_proxy_headers=False` applies on Fly and the rate-limiter
  buckets on the Fly edge IP (closing the brute-force bypass).
  Per-real-client granularity behind a single trusted proxy will
  return in v1.5 via a rightmost-XFF + trusted-hop-count model
  (option B in #726). Existing #722 tests + `--no-proxy-headers`
  behaviour unchanged.
- **#730 SECURITY/HIGH — 5 token-click GET endpoints now share the
  #566 rate-limit.** `/auth/verify/{token}`, `/auth/approve/{token}`,
  `/auth/reject/{token}`, `/auth/admin/signin/{token}`, and
  `/auth/me/email/verify/{token}` lacked the per-IP rate-limit that
  `/auth/reset/{token}` got in #566. Pre-fix, 250 sequential requests
  with rotating garbage tokens all returned 400 with zero 429s,
  exposing audit-log spam, DB-lookup amplification, and future
  token-replay timing-oracle surfaces. Same `@_limit(config.ratelimit_reset_token)`
  decorator + config knob as #566 — surgical sweep-gap close. Broader
  `SlowAPIMiddleware` registration so `default_limits` actually fires
  is a v1.5 follow-up (option B in #730).

### Fixed

- **#725 MED** — `tool_jobs_retry`, `tool_jobs_cancel`, `tool_jobs_purge`
  MCP tools wrap `OverflowError` / `ValueError` in the standard envelope.
  Mirrors the #718 CLI fix to the MCP side (same family,
  envelope-discipline parity). Pre-fix, an agent passing a huge int /
  huge `older_than` value got a raw `OverflowError` traceback instead
  of `{"ok": false, "error": "..."}`.
- **#727 MED** — `tool_users_issue_reset` rejects surrogate codepoints in
  `email`, mirroring the #714 fix that already covered the 5 sibling
  email-accepting MCP tools. Same-family sweep-gap close.

## [1.4.0a21] — 2026-05-23

Twenty-first alpha. Bundles all 6 a20 FULL-SUITE findings via the pipelining batch-merge:

- **#722 SECURITY/HIGH** — XFF rate-limit bypass closed at the uvicorn layer (`--no-proxy-headers` in `parbaked dev` + deploy-gen Dockerfiles).
- **#714 HIGH** — MCP tools reject surrogate codepoints in str arguments (5 tools).
- **#715 MED** — `tool_scaffold(parent=...)` + `tool_eject(target_dir=...)` reject Unicode `Cf`/`Cc` chars (bidi / format / control).
- **#716 MED** — `tool_add_model(name=...)` is now ASCII-only (closes NFC/NFD-collision + homoglyph SQLModel class vectors).
- **#718 MED** — `parbaked jobs retry|cancel|purge --json` wrap `OverflowError` in the standard envelope.
- **#720 LOW** — `parbaked jobs --json` now emits compact single-line JSON, matching the rest of the CLI's `--json` envelopes.

Trajectory: a18 (7 LOW) → a19 (1 SEC/HIGH + 4 MED/LOW) → a20 (1 SEC/HIGH + 1 HIGH + 3 MED + 2 LOW) → a21. After this lands, TESTER runs FULL 11-phase suite again.

### Added

### Security

- **#714 HIGH — MCP tools reject surrogate codepoints in str arguments.**
  Carry-over the #683 (NUL byte) / #693 (control chars) sweeps missed:
  a surrogate codepoint (U+D800–U+DFFF) is a valid Python ``str`` but
  invalid UTF-8 — encoding to bytes raises ``UnicodeEncodeError``. Five
  MCP tools subsequently wrote the string to disk / passed it to a
  subprocess / JSON-encoded it, leaking the raw exception past the MCP
  envelope contract: ``tool_scaffold`` (``name`` + ``parent``),
  ``tool_eject`` (``target_dir``), ``tool_users_show`` /
  ``tool_users_approve`` / ``tool_users_reject`` (``email``). All five
  now reject surrogate-containing strings up front with the standard
  ``{"ok": False, "error": "... contains surrogate codepoints (not
  valid UTF-8)"}`` envelope. Normal Unicode (CJK, accented Latin,
  emoji) stays accepted — only the surrogate range U+D800–U+DFFF is
  rejected.
- **`tool_scaffold(parent=...)` + `tool_eject(target_dir=...)` reject
  Unicode bidi / format / control characters** (#715, MED). Same
  family as #604 (which closed Cf/Cc rejection on `app_name`), now
  applied to MCP path arguments. Pre-fix, an agent could pass a
  `parent` or `target_dir` containing U+202E RIGHT-TO-LEFT OVERRIDE,
  U+200B ZERO WIDTH SPACE, U+FEFF BYTE ORDER MARK, or any other
  Unicode `Cf` / `Cc` codepoint and materialise a directory whose
  on-disk name renders identically to (or hides characters of) a
  benign name in editors / terminals / file listings — a classic
  spoofing vector. The #693 ASCII-control-char guards only covered
  codepoints < 0x80; this extends the rejection across the full
  Unicode range with the same `unicodedata.category(c) in {"Cf",
  "Cc"}` check `app_name` uses. Normal Unicode (e.g. `café`
  directory names) stays accepted — only the format / control
  categories are rejected.
- **`tool_add_model(name=...)` is now ASCII-only** (#716, MED).
  Python's `str.isidentifier()` accepts a wide range of Unicode
  identifier characters (UAX #31), which lets NFC/NFD-collision and
  homoglyph-paired class names slip through:
  `tool_add_model("Userˌ", ...)` (with U+02CC MODIFIER LETTER LOW
  VERTICAL LINE) vs `tool_add_model("User", ...)` produces two
  distinct Python classes that look identical in source review and
  editor windows. ASCII-only is stricter than `str.isidentifier()`
  but is the safer floor for SQLModel class names; international
  consumers can still pick an ASCII transliteration. Same
  homoglyph-protection family as #604, applied to the model name
  axis.
- **#722 SECURITY/HIGH — XFF rate-limit bypass closed at the uvicorn
  layer.** uvicorn's ``ProxyHeadersMiddleware`` defaults to
  ``proxy_headers=True`` with ``forwarded_allow_ips="127.0.0.1"``. When
  the immediate peer is loopback — every ``parbaked dev`` session, plus
  any ``nginx → 127.0.0.1:8000 → uvicorn`` deploy — uvicorn rewrote
  ``request.client.host`` from a request-supplied ``X-Forwarded-For``
  BEFORE ``_clientip.client_ip`` ran. Even with the safe-default
  ``trust_proxy_headers=False`` (the #134 fix), parbaked then fell back
  to the already-spoofed ``client.host`` value and an attacker rotated
  XFF to mint a fresh rate-limit bucket per request — bypassing
  brute-force protection on ``/auth/login``, ``/auth/signup``,
  ``/auth/forgot-password``, ``/auth/admin/login`` and the JSON admin
  reset surface (reproducer in #722: 30 sequential login attempts in
  ~2s, zero 429s). ``parbaked dev`` and the deploy-gen Dockerfile CMD
  now pass ``--no-proxy-headers`` to uvicorn, so parbaked alone owns
  the XFF-trust decision via ``trust_proxy_headers``. ``_clientip.client_ip``
  reads XFF directly when that's True (fly.io / Cloudflare deploys keep
  working without behavioural change — operators who already set
  ``PARBAKED_TRUST_PROXY_HEADERS=true`` see no difference). Default-config
  dev users gain the safe behaviour at no cost.
  ([CHANGELOG.md](CHANGELOG.md),
  [src/parbaked/cli/ops.py](src/parbaked/cli/ops.py),
  [src/parbaked/cli/deploy_gen.py](src/parbaked/cli/deploy_gen.py),
  [src/parbaked/cli/deploy_templates/Dockerfile](src/parbaked/cli/deploy_templates/Dockerfile),
  [src/parbaked/ratelimit.py](src/parbaked/ratelimit.py)).

### Fixed

- **#718 MED** — `parbaked jobs retry|cancel <huge-int> --json` and
  `parbaked jobs purge --older-than <huge>m --json` no longer leak the
  raw `OverflowError` traceback from SQLite's INTEGER binding /
  `timedelta(seconds=...)`. The CLI now wraps the int / older-than
  boundary in `try/except (OverflowError, ValueError)` and emits the
  standard `{"ok": false, "error": ...}` envelope (stderr under
  `--json`, plain error line otherwise; exit 1 in both cases). Same
  envelope-discipline family as #662 / #643.
- **#720 LOW** — `parbaked jobs ... --json` envelopes now emit compact
  single-line JSON, matching the rest of the CLI's `--json` verbs
  (`status`, `users *`, `eject`, `admin signin`). Pre-fix, the `jobs`
  verbs were the lone outlier with `indent=2` pretty-printed output,
  breaking `parbaked jobs ... --json | jq` pipeline consistency.

## [1.4.0a20] — 2026-05-23

Twentieth alpha. Bundles all 5 a19 FULL-SUITE findings via the pipelining batch-merge:

- **#691 SECURITY/HIGH** — slowapi `key_style="endpoint"` so trailing-slash aliases share rate-limit bucket. Brute-force doubling closed across all limited POST routes.
- **#692 MED** — `/auth/admin/signin/{token}` opaque error response (mirrors #653/#665).
- **#693 MED** — `tool_scaffold` + `tool_eject` control-char + 240-char path-length guards.
- **#695 MED** — Bool-parameter typeguards on 4 MCP tools (`requires_auth`, `per_user`, `force`, `no_email`).
- **#690 LOW** — `tool_add_model` name typeguard.

After this lands, TESTER runs FULL 11-phase suite again. Trajectory: a18 (7 LOW) → a19 (1 SEC/HIGH + 4 MED/LOW) → a20 (??).

### Added

### Security

- **`/auth/admin/signin/{token}` bad-token bounce is now byte-identical
  and opaque** (#692, defense-in-depth on the same family as #653 and
  #665). Pre-fix the admin-tier sign-in surface rendered a full login
  form on every `InvalidAdminSigninToken` branch (garbled token,
  expired token, missing-nonce token, replayed-one-shot token) with a
  distinct ``<title>parbaked admin · sign in</title>`` and a fresh
  CSRF cookie — visibly different from the opaque "Link invalid or
  expired" body that ``/auth/verify`` (#653), ``/auth/approve`` and
  ``/auth/reject`` (#665) return on the equivalent failure. An
  attacker probing the admin tree could tell the admin-signin route
  apart from the rest of the magic-link surface by the response shape
  alone, and could enumerate the configured admin mode (email vs
  password) by hitting ``/auth/admin/signin/<garbage>`` directly. The
  bounce now collapses to one byte-identical 400 page with the same
  ``_PAGE_SHELL`` chrome the verify/approve/reject pages use; the
  ``admin.signin.fail`` audit event still carries the underlying
  ``detail`` field so an operator can tell apart "garbled" vs
  "replayed" vs "expired" branches in the log trail. The pre-#692
  #540 contract (bounce mirrors the /login form's mode gate) is
  intentionally dropped: the operator clicks back to /login
  themselves, which is a one-extra-click trade for closing the
  admin-tier enumeration surface.
- **#691 HIGH — rate-limit aliases share their bucket with the canonical
  route.** The framework-level POST/GET/HEAD trailing-slash alias pass
  (#618 / #666 / #685) registered ``/auth/login/`` as a second
  ``APIRoute`` pointing at the same endpoint function, but slowapi's
  default ``key_style="url"`` keyed each bucket off ``request["path"]``
  — so ``/auth/login`` and ``/auth/login/`` resolved to **separate**
  buckets and effectively **doubled** the configured brute-force budget.
  Same vector on every rate-limited POST that's also wired to a
  trailing-slash alias (signup / login / forgot-password /
  ``/auth/admin/login`` / the JSON admin API). The ``Limiter`` now
  installs with ``key_style="endpoint"`` so the bucket key derives from
  the wrapped endpoint function's qualified name, which is shared
  between canonical and alias. Combined budget across the alias pair
  now matches the documented per-route limit, not 2x it.
  ([CHANGELOG.md](CHANGELOG.md), [src/parbaked/ratelimit.py](src/parbaked/ratelimit.py)).

### Fixed

- **#690 LOW — `tool_add_model` typeguards `name` against non-str input.**
  Carry-over the #661 / #682 sweep missed. Pre-fix,
  `tool_add_model(42, {"x": "str"})` (or `None` / `True` / `1.5`) leaked
  raw `AttributeError` from the downstream `name.isidentifier()` /
  `name.lower()` calls instead of the standard `{"ok": False, "error":
  ...}` envelope every other validation failure produces. Same #661
  family as `tool_users_show` / `tool_users_approve` / `tool_jobs_*` —
  agent passes a bad-shape value, raw exception leaks past the MCP
  transport. Now rejected with `"name must be a str, got <type>"`.
  `bool` is rejected explicitly (string-resembling JSON-RPC shape) by
  the `isinstance(str)` check, which excludes `True` / `False`.
- **#695 MED — MCP bool-param typeguards on 4 tools.** Carry-over from
  the #601 / #661 discipline. ``_coerce_port`` rejects ``bool`` BEFORE
  ``int`` because ``isinstance(True, int)`` is True in Python — ``True``
  would otherwise silently coerce to port 1. The same drift hit the
  other direction on any tool taking a ``bool`` parameter:
  ``tool_add_route(requires_auth=...)``,
  ``tool_add_model(per_user=...)``,
  ``tool_users_reject(no_email=...)``, and ``tool_eject(force=...)``
  silently truthy-coerced ``None`` / ``42`` / ``"true"`` / ``[]`` and
  materialised a file (route body / model class / eject export) or
  sent an email with the wrong semantics. Each bool parameter now
  gets its own ``isinstance(arg, bool)`` typeguard BEFORE the
  filesystem write / DB write / email send. Same #601 family,
  inverted: reject non-bool inputs explicitly rather than ride
  Python's truthiness.
- **#693 MED — `tool_scaffold` + `tool_eject` control-char + long-path
  guards.** Carry-over from the #683 (NUL byte) + #641/#648 (path-length)
  families. Pre-fix, `tool_scaffold(parent="dir\x00bad")` SUCCEEDED and
  materialised a literal NUL-byte directory on disk — worse than #683's
  leak, it actually wrote. `tool_eject(target_dir="a"*300)` leaked raw
  `OSError` from the OS-level filename limit. Both tools now reject
  ASCII control chars (`ord(c) < 0x20` or `\x7f`) and paths over 240
  chars up front with the standard `{"ok": False, "error": ...}`
  envelope, BEFORE any filesystem write.
  ([CHANGELOG.md](CHANGELOG.md), [src/parbaked/mcp/server.py](src/parbaked/mcp/server.py)).

## [1.4.0a19] — 2026-05-23

Nineteenth alpha on the 1.4.0 line. Bundles all 7 a18 FULL-SUITE
findings via Sam's pipelining batch-merge:

- **#676** MED: 4 jobs MCP tools typeguards (#661 family)
- **#677** LOW: `parbaked destroy` canonical outside-project text (#628 family)
- **#678** MED: CLI catches `ParbakedConfigError` with envelope (#662/#538 family)
- **#681** MED: `session_scope()` auto-commits on clean exit (#636 footgun)
- **#682+#683** LOW: MCP envelope-discipline follow-ups (non-str dict keys + NUL byte paths)
- **#685** LOW: HEAD trailing-slash alias (#666 verb gap)

Severity profile: **all 7 LOW or MED, zero HIGH** (continues a18's severity-ceiling break — a18 = 7 LOW only, a19 same shape). After this lands, TESTER runs FULL 11-phase suite. **a19 may be the cycle that converges to ZERO new findings.**

### Added

- **`session_scope()` auto-commits on clean exit** (#681). The natural
  agent-written shape ``with session_scope() as s: s.add(...)`` (no
  explicit commit) used to silently drop the write — the underlying
  ``Session(engine)`` context manager closed the session without
  committing, the pending transaction was dropped on close, and the
  agent saw "the code ran but the row isn't there" with no
  diagnostic. ``session_scope`` now commits on clean exit (matching
  SQLAlchemy's ``Session.begin()`` contract) and rolls back if the
  body raises. Mild-breaking on paper: existing hook bodies that
  already call ``session.commit()`` explicitly continue to work
  because the trailing auto-commit is a no-op on a clean session.
  The pre-#681 silent-drop behaviour was a footgun, not a documented
  contract, so no migration shim is required.
  ([CHANGELOG.md](CHANGELOG.md), [src/parbaked/runtime.py](src/parbaked/runtime.py)).

### Security

### Fixed

- **#676 MED — MCP envelope-discipline on the 4 jobs tools.** Carry-over
  from #661. The original sweep excluded `tool_jobs_list`,
  `tool_jobs_retry`, `tool_jobs_cancel`, and `tool_jobs_purge` because
  their bad-input leak shape was SQLAlchemy `InvalidRequestError` (from
  the `session.get(JobRecord, id)` PK lookup or the
  `JobRecord.status == status` filter), not `TypeError` /
  `AttributeError`. The envelope-contract gap is the same regardless of
  exception type — an agent passing `None` / `int` / `list` / `dict`
  where the tool expected a `str` (or a non-int where it expected an
  `int`) got an opaque MCP crash instead of the standard
  `{ok: False, error: ...}` envelope. Type-guards added up front on
  `tool_jobs_list` (status), `tool_jobs_retry` (id, with `bool`-reject
  before `isinstance(int)`), `tool_jobs_cancel` (id, same `bool` guard),
  and `tool_jobs_purge` (status + older_than). Belt-and-braces
  `except (InvalidRequestError, TypeError, AttributeError)` wrapping
  the underlying queue calls catches anything that slips past the
  guards. Regression coverage in
  [`tests/test_mcp_server.py`](tests/test_mcp_server.py) parametrises
  each tool over `None` / `int` / `str` / `list` / `dict` shapes.
- **CLI verbs catch `ParbakedConfigError` with the standard envelope**
  (#678). Pre-fix, running e.g. `parbaked status` with a misconfigured
  `parbaked.toml` (empty `jwt_secret` in production, per the #538
  gate) dumped a Rich-formatted traceback to stderr instead of a
  clean human-readable error line — and `--json` callers got the same
  traceback rather than the `{"ok": false, "error": "..."}` envelope
  the rest of the surface promises. `cli_entry` now wraps `app()` in
  a top-level `ParbakedConfigError` catch that emits `error()` + exit 1
  by default, or the standard JSON envelope on stderr when `--json`
  is present in argv. Covers every CLI verb that lazily constructs
  `ParbakedConfig()` (`status`, `users *`, `email *`, `jobs *`, …).
  Same envelope-discipline family as #538 / #662.
- **`tool_add_model` rejects non-str field-dict keys with the standard
  envelope** (#682, #661 family). Pre-fix,
  `tool_add_model('X', {42: 'str'})` leaked raw `AttributeError` from
  the downstream `.isidentifier()` / `.startswith()` walks — the #642
  guards only typeguarded `fields` itself, not its keys. The new
  pre-check iterates keys and rejects non-str entries with
  `{ok: False, error: "every field name must be a str, got <type>"}`
  before any validator runs.
- **`tool_eject` rejects NUL bytes and other ASCII control characters
  in `target_dir`** (#683, #661 family). Pre-fix,
  `tool_eject(target_dir='dir\x00bad')` leaked raw `ValueError` from
  the `Path(...)` constructor on POSIX. The new pre-check rejects any
  control char (`\x00`-`\x1f` or `\x7f`) with the standard envelope
  before the `Path()` call.
- **`HEAD /health/` returns 200 instead of 404** (#685). Verb-asymmetry
  carry-over from #666 + #564. #564 added HEAD to the canonical
  `/health` route so load-balancer HEAD probes (fly machine
  `health_check.method = "HEAD"`, Cloudflare, Pingdom, UptimeRobot)
  don't fail-route the deployment. #666 generalised the framework-level
  trailing-slash alias pass from POST-only to {GET, POST} so
  `GET /health/` joined the canonical, but the method filter
  `_ALIAS_METHODS` didn't include HEAD. Net effect: `GET /health/`
  returned 200 while `HEAD /health/` returned 404 — the standard LB
  verb on the standard LB path-shape. #685 adds HEAD to
  `_ALIAS_METHODS`. The walker's `methods & _ALIAS_METHODS`
  intersection means HEAD aliases only register for routes that
  declare HEAD canonically (POST-only routes stay HEAD-free, matching
  their canonical behaviour). Same alias-pass family as #618 / #666.
- **`parbaked destroy` outside-project text is now canonical** (#677).
  Same family as #628 (logs / push-secrets): pre-fix, running
  `parbaked destroy` outside a parbaked project surfaced the downstream
  "this project hasn't been onboarded to fly.io yet" pointer instead of
  the standard
  `No parbaked.toml found. Run `parbaked destroy` at your project root.`
  envelope every other project-scoped CLI command emits (#550). The
  handler now routes through the shared `require_in_project()` helper
  before the onboarding check. The `--app NAME` orphan-cleanup escape
  hatch is preserved — it bypasses the guard exactly like it bypasses
  the onboarding precondition (#193).

## [1.4.0a18] — 2026-05-23

Eighteenth alpha on the 1.4.0 line. Bundles the a17 FULL-SUITE
findings (6 same-family-extensions; 5 MED + 1 LOW) per Sam's
pipelining rule (PRs opened mid-sweep, held until consolidated
verdict, batch-merged):

- **#660 MED-HIGH** — `tool_add_model` rejects multi-arg `ast.BinOp` (with `X | None` Optional carve-out)
- **#661 MED** — Envelope-discipline sweep across 7 MCP tools (str-typeguard)
- **#662 MED** — `users issue-reset --json` envelope on missing JWT secret
- **#663 MED** — `session_scope()` works in CLI hook context (`_active` proxy)
- **#664 MED + #671** — `/docs/` `/redoc/` trailing-slash + subpath SPA-shadow closure
- **#665 MED** — `/auth/approve` `/auth/reject` byte-identical opaque error responses
- **#666 LOW** — Framework-level GET trailing-slash alias (generalises #618 POST-only)

After this lands, TESTER runs the FULL 11-phase suite per Sam's permanent policy. Trajectory: a17 6 findings → a18 ??.

### Security

- **SPA fallback also covers `/docs/` + `/redoc/` trailing-slash form**
  (#664). Carry-over from #650. The a17 fix added a single-trailing-`/`
  strip to `_path_is_backend_reserved`, but it only routed to the
  backend when the normalised path was already in `_BACKEND_EXACT`.
  FastAPI's auto-generated `/docs` (Swagger UI) and `/redoc` paths
  weren't on that list, so `GET /docs/` and `GET /redoc/` still fell
  through to the SPA fallback and JSON consumers received 200 HTML
  instead of the swagger/redoc HTML (or the prod 404 when
  `docs_url=None`). #664 adds `/docs`, `/redoc`,
  `/docs/oauth2-redirect`, and (for explicitness) `/openapi.json` to
  `_BACKEND_EXACT` so the strip behaviour now applies uniformly to
  every FastAPI-owned path. Same JSON-consumer-corruption family as
  #331 / #532 / #548 / #576 / #650.
- **`/auth/approve/{token}` and `/auth/reject/{token}` error responses
  are now byte-identical and opaque** (#665, defense-in-depth on the
  same family as #653). Pre-fix, the admin decision endpoints emitted
  three distinct error titles — `"User no longer exists"` (404),
  `"Already approved"` (200), `"Already rejected"` (200), plus
  `"Link superseded"` (400) on peer-burn / replay and `"Wrong link"`
  (400) on a token minted for the peer endpoint. An attacker holding
  (or guessing) an approval token could distinguish "this user_id
  exists vs not", "approved vs rejected vs pending", and "the
  approve/reject pair from this email has already been clicked".
  Same enumeration shape as the pre-#653 `/auth/verify` leak. Every
  error branch now collapses to the same opaque 400 body — `"Decision
  link has already been used or is invalid."` — and only the
  legitimate first-click success page (rendered in the admin's own
  browser viewing their own decision) reveals identity. Audit logs
  still differentiate every branch internally so the admin can trace
  what actually happened; only the public-facing HTTP response is
  flattened.

### Fixed

- **`tool_add_model` rejects `ast.BinOp` multi-type union annotations**
  (#660). PEP 604 multi-type unions (`str|int`, `str|int|None`) parse
  as `ast.BinOp`; each side's leftmost `ast.Name` resolved into the
  auto-import set, so the root-name walker passed the validator and
  the literal union landed in `models.py`. The next `parbaked dev`
  boot then crashed because SQLModel has no column-type inference
  for a bare `X | Y` multi-type union at class construction. Same
  write-then-fail family as #635 / #640;
  `_top_level_unsupported_annotation` extended to reject multi-type
  `ast.BinOp` alongside the existing `Attribute` / `Tuple` /
  `Constant` / `Subscript` shapes, with the same "not in auto-
  imported set" envelope. The single-Name + `None` Optional idiom
  (`int | None`) stays accepted — that's the supported SQLModel
  nullable-column form.
- **`parbaked users issue-reset <id> --json` envelope on missing JWT
  secret** (#662). Pre-fix, with no `PARBAKED_JWT_SECRET` /
  `PARBAKED_APPROVAL_TOKEN_SECRET` configured,
  `create_password_reset_token` raised `RuntimeError` and the CLI
  leaked the raw traceback to stderr — instead of the standard
  `{"ok": false, "error": "..."}` envelope the rest of the `--json`
  surface promises. The handler now wraps the JWT-mint in
  `try/except (RuntimeError, ValueError)`, surfaces the original
  remediation hint via the envelope on stderr, and exits 1. Same
  envelope-discipline family as #627 / #643.
- **`GET /health/` (and other trailing-slash backend paths) now return
  200, not 404** (#666). Completes the #650/#656 + #618 family. a17
  closed the SPA-leak (`/health/` was returning HTML to monitoring
  scrapers) by normalising the trailing slash inside
  `_path_is_backend_reserved` — but the route handler itself still
  rejected the slash form, so the backend returned 404 with a JSON
  body. #618 had already solved the equivalent problem for POST via
  a framework-level alias pass in `runtime._add_post_trailing_slash_aliases`
  (renamed to `_add_trailing_slash_aliases`); #666 extends the same
  pass to cover GET. Now `GET /health/`, `GET /openapi.json/`, and
  `GET /admin/api/users/` reach their canonical handlers with the
  same payload as the non-slash form, while #650/#656's SPA-fallback
  normalisation stays in place as belt-and-braces for any route the
  pass misses. The alias preserves the canonical route's
  `dependencies` (so `/admin/api/users/` still requires admin auth),
  `response_model`, and `responses`; `include_in_schema=False` keeps
  `/openapi.json` canonical.
- **#661 MED — MCP envelope-discipline sweep across 7 more tools.** The
  #642 type-guard pattern (added to `tool_add_model` for `fields=None`)
  applied only to that one tool; seven peers still leaked raw
  `TypeError` / `AttributeError` past the tool boundary when an agent
  passed `None` / `int` / `list` where a `str` was expected — opaque MCP
  crashes instead of the standard `{ok: False, error: ...}` envelope.
  Type-guards added up front on `tool_scaffold` (name), `tool_add_route`
  (path / http_method), `tool_users_show` (email), `tool_users_approve`
  (email), `tool_users_reject` (email), `tool_users_issue_reset`
  (email), and `tool_eject` (target_dir). Regression coverage in
  [`tests/test_mcp_server.py`](tests/test_mcp_server.py) parametrises
  each over `None` / `int` / `list` / `dict` shapes.
- **#663 MED** — `session_scope()` now works inside lifecycle hooks
  fired from the CLI / MCP surfaces. a16 #636 added the
  `session_scope` context manager but late-binds to `runtime._active`,
  which is only set by `create_app()` on the HTTP path. CLI commands
  like `parbaked users approve` (and the matching MCP tools) bring up
  a service-layer session directly, so a consumer `on_approve` hook
  that reached for `with session_scope() as s:` raised
  `RuntimeError("no active instance")` — silently swallowed by
  `Hooks.fire`, leaving the CLI claiming success while the
  side-effect never landed. The CLI / MCP `approve`/`reject` paths
  now wrap the hook-firing service call in a small
  `_cli_active_scope(engine)` context that installs a minimal
  active-Parbaked proxy and restores the previous value on exit; the
  public `session_scope` signature is unchanged.

## [1.4.0a17] — 2026-05-22

Seventeenth alpha on the 1.4.0 line. Bundles the a16 FULL-SUITE
findings (5 stable-blockers + 4 LOW polish + 1 spec-drift):

- **#640 MED-HIGH** — `tool_add_model` AST validator extended for `ast.Constant` + `ast.Subscript` (closed #649 too)
- **#641 + #642 + #648 MED/HIGH** — MCP envelope contract on `tool_add_route` path-length + `tool_add_model` annotation-size cap + None-guard (DoS protection)
- **#650 MED** — SPA fallback normalizes trailing slash on backend-reserved paths (JSON-consumer corruption)
- **#651 MED-HIGH** — `verify_email_change_token` revalidates `new_email` claim shape; `complete_email_change` belt-and-braces (defense-in-depth on forged tokens)
- **#643 LOW** — `jobs retry|cancel|purge --json` error envelopes to stderr
- **#644 LOW UX** — `tool_add_route` path-param hint message
- **#653 LOW** — `/auth/verify` stale-replay opaque message (defense-in-depth on email enumeration)
- **#654 LOW** — `/auth/me/email` opaque 202 + rate-limit (option c: both surfaces hardened)
- **Spec-drift reconciliation** — Authoritative MCP tool surface in `AGENTS.md` + lockstep test

After this lands, TESTER re-fires the FULL 11-phase suite once more.

### Added

- **Authoritative MCP tool surface in [`AGENTS.md`](AGENTS.md#mcp-tool-surface).**
  Spec-vs-implementation drift caught in the a16 PM verdict: agents
  reading a non-canonical spec would call tool names that aren't
  registered. The new section lists every name the live `parbaked mcp`
  server exposes, plus an explicit note on which CLI verbs do NOT have
  an MCP surface. Lockstep test in
  [`tests/test_mcp_tool_spec.py`](tests/test_mcp_tool_spec.py) fails
  the build the moment the table and `parbaked.mcp.server.TOOLS`
  disagree in either direction.

### Changed

- **Spec accurately describes shipped MCP tools.** The AGENTS.md spec
  now documents the actual 20 registered tools rather than aspirational
  names — pairs with the new lockstep test so the spec can't drift
  again silently.

### Security

- **SPA fallback normalises trailing slash on backend-reserved paths**
  (#650). Pre-fix, `GET /health/` (trailing slash) returned 200 +
  `index.html` to monitoring scrapers using the default `Accept: */*`
  (curl, requests, wget). The `_path_is_backend_reserved` helper only
  recognised `/health` exactly, so the trailing-slash form fell through
  the SPA-fallback gate and silently corrupted JSON consumers that
  parsed the response as JSON. Same JSON-consumer corruption family as
  #331 / #532 / #548 / #576; a13's #618 added a framework-level POST
  trailing-slash alias, but GET stayed shadowed for backend-owned
  routes. The fix strips a single trailing `/` during normalisation
  (with a `len > 1` guard so the SPA's own `/` entry point is left
  alone), so `/health/`, `/auth/login/`, `/admin/api/users/`, and
  related forms now match `_BACKEND_EXACT` / `_BACKEND_PREFIXES` and
  the backend's JSON 404 propagates instead of the SPA shell.
- **`verify_email_change_token` / `complete_email_change` revalidate
  `new_email` claim shape** (#651). Defense-in-depth gap mirroring the
  per-user nonce pattern from #542: the mint side (`ChangeEmailRequest`)
  type-checked the address via `pydantic.EmailStr` at the HTTP boundary,
  but the verify side trusted the signed claim blind. A forged token
  (leaked `PARBAKED_APPROVAL_TOKEN_SECRET`) or an operator-minted token
  (Python REPL wiring) carrying `new_email="not-an-email"` or
  `new_email=""` would have mutated `user.email` to that malformed
  string. Both layers now independently re-run the same `EmailStr`
  validator + 254-char cap and hard-reject on mismatch: the verify
  function raises `InvalidEmailChangeToken("new_email claim invalid")`
  and the service layer's belt-and-braces re-check (run before the
  user-row mutation) returns the standard `invalid_token` outcome on
  shape failure. Tests cover the malformed / empty / valid-shape forged-
  token cases.
- **`/auth/verify` replay no longer discloses the bound email** (#653,
  LOW, defense-in-depth). Pre-fix, the already-verified branch
  rendered ``{user.email} is already verified — awaiting approval.``
  so anyone holding a leaked or shared verify URL after the legit
  click could re-fetch it and learn the email + registration status.
  ``invalid_token`` / ``user_not_found`` / ``already_verified`` now
  collapse to a single opaque 400 page ("Verification link has
  already been used or is invalid.") that's byte-identical across
  the three branches — no email, no enumeration. Only the first-click
  ``verified`` branch reveals identity, and only because that path is
  the legitimate user's own browser rendering their own success page.
- **`POST /auth/me/email` duplicate-target returns opaque 202**
  (#654, LOW, defense-in-depth). Pre-fix, an authenticated user could
  probe arbitrary addresses by checking 409 (taken) vs 202 (fresh) on
  the change-email endpoint. The conflict branch now returns the same
  202 + ``verify_sent`` response shape as a fresh request, with no
  verify-email actually dispatched to the conflict target. The
  unique-email DB constraint at verify-click time + the
  ``conflict_race`` branch in ``complete_email_change`` remain the
  actual gate — a verify click against a taken address can never swap
  the row. 409 is now reserved exclusively for the operational
  ``email_disabled`` branch (#305, dashboard-only mode).
- **`tool_add_model` annotation-length cap + `fields=None` guard**
  (#642). DoS-priority: pre-fix, a multi-MB nested annotation string
  (e.g. deeply nested generics) blew Python's recursion limit inside
  `ast.parse` and raised raw `RecursionError`, crashing the MCP
  server. `fields=None` likewise raised raw `TypeError` at the first
  `fields.items()` call. Both shapes now return the standard
  `{ok: False, error: "..."}` envelope: a 1024-char annotation cap
  fires BEFORE `ast.parse` (generous for legitimate use, blocks
  pathological depth) and an explicit None/non-dict guard rejects
  bad `fields=` payloads at the tool boundary. Closes the DoS vector
  a malicious or careless tool call could exploit.

### Fixed

- **`tool_add_model` rejects bare-constant and subscript annotations**
  (#640). `ast.Constant` (`"42"`, `'"hello"'`, `"None"`, `"True"`) and
  `ast.Subscript` (`"int[str]"`, nested `"list[list[list[int]]]"`)
  annotations previously slipped past the root-name auto-import
  allow-list — constants yield zero `ast.Name` nodes (vacuous pass),
  and subscripts of allow-listed types (`int[str]`) resolve to root
  names that are all in the supported set. The tool returned
  `{ok: true}` and the next `parbaked dev` boot crashed because none
  of the shapes have a valid SQLAlchemy column-type mapping. Same
  enumeration discipline as #635, wider: `_top_level_unsupported_annotation`
  extended with `ast.Constant` + `ast.Subscript`. Same write-then-fail
  family as #524 / #617 / #623 / #635; rejection envelope reuses the
  existing "not in auto-imported set" message.
- **`tool_add_route` rejects overly long path segments** (#641).
  Pre-fix, a path segment ≥255 chars tripped the OS-level
  filename-length limit during the filesystem write and the tool
  raised raw `OSError` instead of returning the standard
  `{ok: False, error: "..."}` envelope — breaking the envelope
  contract every other validation branch upholds. The pre-write
  100-char/segment cap (generous vs the 255-char OS limit; route
  names that long are pathological) closes that hole.
- **`parbaked jobs retry|cancel|purge --json` error envelopes now land
  on stderr** (#643, LOW). Pre-fix, the success envelope went to
  stdout per #627's stdout-discipline contract but the error envelope
  still went to stdout — `parbaked jobs retry 999 --json | jq`
  surfaced the error JSON as a pipeline-corruption symptom rather
  than letting the shell-level stderr handler catch it. The shared
  `_emit_envelope` helper now routes failure JSON to stderr (success
  remains on stdout, unchanged); the never-booted-DB and
  unknown-`--status` branches got the same treatment. Restores parity
  with the `users` family the #627 fix established.
- **`tool_add_route` rejection hints at the path-param manual fix**
  (#644, LOW UX). Pre-fix, calling `tool_add_route('/board/{user_id}')`
  failed the isidentifier check on the curly braces and returned the
  generic "not a valid Python identifier" message — leaving an agent
  stuck because no spelling fix would resolve it. The rejection now
  detects curly-brace segments and points at the actual remediation
  (hand-edit the generated `routes/<name>.py` to change the
  `@router.get('/board')` decorator to `@router.get('/board/{user_id}')`
  and add the matching handler parameter). Stay narrow: only
  curly-brace segments trigger the new wording — plain
  non-identifier typos keep the original message.

## [1.4.0a16] — 2026-05-22

Sixteenth alpha on the 1.4.0 line. Bundles both a15 full-suite
findings: #635 MED-HIGH (`tool_add_model` AST validator gaps —
`ast.Attribute` chains and top-level `ast.Tuple` annotations
silently accepted, write-then-fail at boot) and #636 LOW (the
`session_scope()` ctx-manager + `admin migrate --json` + duplicate-
signup user_id randomization polish bundle).

Convergence trajectory: a14 (2 HIGH) → a15 (1 MED-HIGH + 1 LOW) →
a16 (now). Severity dropping. After this lands, TESTER re-fires
the FULL 11-phase suite once more.

### Added

- **`session_scope()` context-manager sibling of `get_session()`**
  (#636). Agents writing lifecycle hooks instinctively reached for
  `with get_session() as s:`, which raised `TypeError` (`get_session`
  is a bare generator for FastAPI `Depends` injection). New
  `parbaked.session_scope()` is a `@contextmanager` against the same
  engine — usable from `hooks.py`, background jobs, scripts, and
  anywhere else that doesn't have a `Depends` container. FastAPI
  route handlers continue to use `Depends(get_session)` as before;
  both helpers are now re-exported from `parbaked` and listed in
  `__all__`.

### Changed

### Security

- **Duplicate-signup response no longer leaks the existing user's
  `user_id`** (#636, defense-in-depth atop #179). The duplicate /
  race-loser branches of `POST /auth/signup` previously echoed
  `str(existing.id)` in the `SignupResponse` — handing an attacker a
  stable identifier they could later correlate with audit-log
  scrapes / admin URLs. Now both branches return a fresh `uuid4()`
  not bound to any row; the constant `status` + `email_sent` from
  #179 are preserved unchanged. Fresh-signup responses still surface
  the real row id so the consumer can correlate the verify-email
  click — only the duplicate-detection paths randomise.

### Fixed

- **`tool_add_model` rejects dotted and tuple annotations** (#635).
  `ast.Attribute` chains (`datetime.datetime`, `str.__class__`) and
  top-level `ast.Tuple` annotations (`"(str, int)"`) previously slipped
  past the root-name auto-import allow-list — the leftmost identifier
  resolved into the supported set, the tool returned `{ok: true}`, and
  the next `parbaked dev` boot crashed because the resolved type had no
  SQLAlchemy mapping. Same write-then-fail family as #524 / #617 /
  #623; rejection envelope reuses the existing "not in auto-imported
  set" message.
- **`parbaked admin migrate --json`** (#636). Adds a `--json` flag
  that emits the standard `{"ok": true, "status": "up_to_date",
  "schema_version": <int>, "database_url": "<...>"}` envelope on
  stdout (or the `{"ok": false, "error": "..."}` shape to stderr
  with exit 1 outside a parbaked project / on load failure) —
  matching the precedent set by `status --json`, `admin signin
  --json`, and `users show --json`. Scripts and agents can branch
  on `payload["ok"]` instead of parsing the human banner.

## [1.4.0a15] — 2026-05-22

Fifteenth alpha on the 1.4.0 line. Bundles the a14 FULL-SUITE
regression output: 2 HIGH stable-blockers + 3 prior-milestone
follow-ups + 1 LOW polish.

After this lands, TESTER re-fires the FULL 11-phase suite. If
that verdict is CLEAN, that's the explicit stable-gate sign-off
entry PM needs.

### Security

- **Per-user nonce burns peer approve/reject tokens** (#629). Each
  admin-notification email mints ONE `approval_decision_nonce`
  baked into BOTH the approve and reject tokens. First click
  rotates the nonce → peer link from same email becomes invalid.
  Schema v11 migration `_011_approval_decision_nonce.py`. Same
  family as #205 admin-signin and #542 email-change. Breaking
  change: pre-upgrade in-flight approval tokens fail with
  "superseded" after deploy — acceptable since approval emails
  are reissued on a fresh admin-signup flow.

- **`PARBAKED_ENV=production` rejects empty `jwt_secret`** (#538).
  Closes the multi-process + restart-invalidates-sessions
  footgun: empty `jwt_secret` no longer falls through to the
  ephemeral-fallback path. Production validator chain now checks
  empty → whitespace-only → length-32 in order.

### Fixed

- **`parbaked users approve|reject|issue-reset --json` keeps stdout
  clean** (#627). `contextlib.redirect_stdout(sys.stderr)` wrapped
  around the service call when `--json` is set. Email side-effect
  preserved on stderr. Same `--json`-discipline family as
  #514/#515/#555. Stable-blocker per a14 full-suite verdict.

- **`parbaked logs` / `parbaked push-secrets` outside-project guard
  text canonicalised** (#628) — both now emit the standard "No
  parbaked.toml found" message instead of the fly-specific text.

- **Admin `/signin/{token}` invalid-link bounce mode-gates on
  `admin_email`** (#540), matching the `/login` page convention.

- **`_is_revoked()` prune throttled** (#541). The
  `_prune_expired_revocations()` DELETE only fires probabilistically
  (1/100). ~100x reduction in SQLite write-lock contention on the
  hot admin-auth-check path; correctness preserved (revoked-at
  timestamp comparison still works against unpruned rows).


### Security

- **`PARBAKED_ENV=production` with an empty `jwt_secret` is now refused
  at config load** (#538, MED). The previous validator (`#578` + `#600`)
  short-circuited on `and self.jwt_secret`, silently allowing
  `jwt_secret=""` through to `parbaked.auth.jwt._resolve_secret`, which
  generated a per-process `secrets.token_urlsafe(32)` ephemeral secret.
  That ephemeral fallback is a development-mode convenience but in
  production it is a footgun: under multi-process deploys each worker
  signs with a different key (a token minted on worker A looks invalid
  on worker B), AND every issued session is invalidated on every
  restart. The validator chain in `ParbakedConfig.__init__` now runs
  empty/whitespace-only → length(32) in production, raising
  `ParbakedConfigError` with an actionable `openssl rand -hex 32`
  command before any boot path reaches the ephemeral fallback. Dev
  mode behaviour is unchanged — the ephemeral fallback in dev is
  intentional and the `Parbaked` runtime still auto-generates and
  caches secrets at boot.
- **Approve/reject magic links from the admin notification email burn
  together** (#629, HIGH, stable-blocker per a14 full-suite verdict).
  Pre-fix, the admin notification email shipped two magic links —
  `GET /auth/approve/{token}` and `GET /auth/reject/{token}` — that both
  carried `aud=parbaked-approval` (by design: one verify path, two
  `action` claim values). They verified independently with no per-decision
  binding on the user row. After clicking "Approve", the still-outstanding
  "Reject" link from the SAME email was fully valid: clicking it flipped
  the user to `rejected` and sent them a rejection notice — silently
  undoing the admin's decision. Same security family as #205 admin-signin
  and #542 email-change. The fix adds a per-user `approval_decision_nonce`
  column to `users` (migration `_011`, schema version bumped v10 → v11)
  and mints it into BOTH the approve and reject tokens in the same email
  with the SAME nonce value — the shared-nonce-between-approve-and-reject
  is the key insight, both tokens minted in the same email burn together.
  The verify path checks the token's `nonce` claim against the live
  column; the first successful decision rotates the column to empty
  string, so the peer link (and any subsequent click of the same link)
  returns 400 "this approval decision has been superseded" instead of
  flipping the user's status. Mirrors the per-user nonce design from
  #542 but per-decision-cycle rather than per-request.
  **Breaking-change note:** pre-upgrade approval tokens (mid-flight from
  old wheels) carry no `nonce` claim and will be rejected as
  `InvalidApprovalToken` after the upgrade — operators rolling a fresh
  admin notification email (re-trigger the verify path; the row's
  `email_verified_at` short-circuits and re-sends nothing — so operators
  must use the admin dashboard's approve/reject for any signups stuck
  in the gap). The two-clicks-from-same-email idempotency that
  pre-fix returned "Already approved" on a same-link re-click now
  returns 400 "superseded" (the user's status remains correctly active
  — only the confirmation message changes).

### Fixed

- **`parbaked users approve|reject --json` keep stdout pure JSON in
  dashboard-only mode** (#627, HIGH). Same `--json` discipline
  regression family as #514 / #515 / #555: pre-fix, running
  `parbaked users approve <email> --json | jq` in a project with no
  `PARBAKED_RESEND_KEY` failed with a JSON parse error because the
  `ConsoleEmail` transport (selected by `make_email_transport` in
  dashboard-only mode) wrote the 2KB+ rendered welcome-email preview
  to stdout BEFORE the JSON envelope. Same surface for `reject` and
  the rejection email. The fix wraps the service call in
  `contextlib.redirect_stdout(sys.stderr)` whenever `--json` is set,
  so the console-email side-effect is preserved on stderr (operators
  who relied on stdout console-email capture for development logging
  see it on stderr instead) while stdout stays parseable by `jq`.
  `parbaked users issue-reset --json` doesn't send an email today but
  is covered by the same family of regression tests to lock the
  contract against future drift.
- **`parbaked logs` and `parbaked push-secrets` outside-project text is
  now canonical** (#628). Both commands previously surfaced the
  downstream "this project hasn't been onboarded to fly.io yet"
  pointer when invoked outside a parbaked project — diverging from
  every other project-scoped CLI command's
  `No parbaked.toml found. Run `parbaked X` at your project root.`
  envelope (#550). They now route through the shared
  `require_in_project()` helper before the onboarding check, so the
  outside-project remediation hint names the command the user
  actually typed.
- **Admin `/signin/{token}` invalid-link bounce now mode-gates on
  `admin_email`, matching `/login`** (#540). Pre-fix the bounce used
  `config.email_enabled` (true whenever any transport is configured)
  while the login form used `config.admin_email`. With `resend_key`
  set but no admin address, the login page rendered the password
  form while the invalid-link bounce one click away rendered the
  email form — same condition, two different forms. The bounce now
  mirrors the login page's `admin_email` gate.
- **Admin auth check no longer issues a SQLite write on every request**
  (#541). `_is_revoked()` previously called `_prune_expired_revocations`
  on every admin auth check, running a write-locking `DELETE` against
  the revocation table for read-only admin requests. The prune now
  fires on ~1% of calls (`random.random() < 0.01`), reducing the
  per-request DELETE rate by ~100x while still keeping the table
  bounded over time. Correctness holds because the JWT's own `exp`
  check rejects expired cookies before `_is_revoked` reads their
  `jti`, so an un-pruned but expired row of a different `jti` cannot
  cause a live token to read back as revoked.

## [1.4.0a14] — 2026-05-22

Fourteenth alpha on the 1.4.0 line. Bundles both a13 pen-test findings:
- **#622 HIGH** — `PARBAKED_RATELIMIT_*` malformed values silently
  disabled brute-force protection. Strict regex validator now fires
  at boot for all 7 rate-limit fields.
- **#623 MED** — `tool_add_model` auto-import set no longer includes
  `list`/`dict`/`tuple`/`set`; existing unknown-annotation error fires
  up front instead of write-then-crash-at-boot.

a13 pen-test confirmed Option A (#618 framework-level POST alias)
broke the plateau: a13→a14 findings are NEW SURFACES, not adjacent
scope gaps. After this lands, TESTER re-fires Phase 7.

### Security

- **Boot-time validation of `ratelimit_*` format strings** (#622, HIGH).
  Every `ratelimit_*` field in `ParbakedConfig` (`ratelimit_signup`,
  `ratelimit_login`, `ratelimit_password_reset`, `ratelimit_reset_token`,
  `ratelimit_admin_login`, `ratelimit_admin_reset`, `ratelimit_global`)
  now rejects malformed values at config load instead of letting slowapi
  silently disable the limiter at request time. Pre-fix, a typo like
  `PARBAKED_RATELIMIT_LOGIN="5/min"` (missing `ute`) or `"5 / minute"`
  (interior spaces) pasted into `parbaked.toml` or env vars produced no
  warning, no log line, no boot-time failure — but the route silently
  ran unlimited because `limiter.limit(value)` parses the format inside
  the decorator wrapper at call time, not at decoration time. For
  brute-force-protected endpoints (`/auth/login`, `/auth/signup`,
  `/auth/forgot-password`, `/admin/api/users/.../reset-password`) that
  silent-bypass is the worst possible failure mode for a security
  control. A new `@field_validator` strips + lowercases the value and
  requires the strict slowapi `<count>/<period>` shape (`period` ∈
  {`second`, `seconds`, `minute`, `minutes`, `hour`, `hours`, `day`,
  `days`}). Trailing whitespace and case noise survive (`"5/MINUTE "`
  → `"5/minute"`); everything else raises `ValidationError` with a
  message naming the field and rejected value.

### Fixed

- **`tool_add_model` rejects container builtins (`list` / `dict` /
  `tuple` / `set`) and their parameterised forms** (#623, MED).
  Same write-then-fail family as #524 / #522 / #617: pre-fix,
  `tool_add_model("X", {"tags": "list[int]"})` (or `dict[str, str]`,
  `tuple[int, ...]`, `set[str]`) cleared the auto-import allow-list,
  the AST-safety check, and the rendered `models.py` even parsed —
  the tool returned `{ok: True}`. The next `parbaked dev` boot then
  crashed with `ValueError: <class 'list'> has no matching SQLAlchemy
  type` because SQLAlchemy's column-type inference has no mapping
  for raw Python containers. Removed `list` / `dict` / `tuple` /
  `set` from `_AUTO_IMPORTABLE_BUILTIN_TYPES`; the existing
  unknown-annotation error path now catches them up front. Hand-
  editing `models.py` with a JSON column (`sa_column=Column(JSON)`)
  remains the documented escape hatch for consumers who need
  container-typed columns.

## [1.4.0a13] — 2026-05-22

Thirteenth alpha on the 1.4.0 line. Bundles both a12 pen-test
findings: #617 HIGH (`tool_add_model` silently absorbs single-
leading-underscore field names — broader trigger than #612 dunder)
and #618 MED (trailing-slash POST 405 across ALL surfaces — escalated
beyond #568/#613 per-route aliasing). #618 lands as a framework-level
fix in `runtime._add_post_trailing_slash_aliases` that walks every
POST route once at boot and registers the trailing form for any
without one — covers admin HTML, admin API, and consumer routes
added via `tool_add_route` forever. Per tester + PM endorsement of
Option A (structural fix breaks the plateau).

Convergence trajectory: a9→32, a10→8, a11→2, a12→2, a13→? After
this lands, TESTER re-fires Phase 7 once more. If clean, PM clears
the stable gate.

### Security

- **`tool_add_model` rejects single-leading-underscore field names**
  (#617, HIGH). Same byte-identical correctness/integrity failure mode
  as #612's dunder case, but with a broader trigger surface:
  single-leading-underscore is the conventional Python "private"
  idiom, and Pydantic v2 treats names like `_internal` / `_cache` /
  `_state` as `PrivateAttr` — the metaclass silently swallows them at
  class construction, so the column never gets declared. Pre-fix,
  `tool_add_model("X", {"_internal": "str"})` returned `{ok: True}`,
  parbaked dev booted cleanly, `CREATE TABLE` ran without the
  declared column. An agent writing `Cache`, `Settings`, or `Session`
  models is likely to pick exactly these names, so the trigger
  surface is broader than #612's dunder-only set. Added a regex
  check (`^_[^_]`) running after the existing dunder check; the more
  specific dunder error still wins for `__init__` etc.
  Trailing-underscore (`foo_` / `class_` / `type_`) is a legitimate
  idiom and stays accepted.

### Fixed

- **Framework-level POST trailing-slash alias across the entire app surface**
  (#618). #568 / #613 landed per-route stacked-decorator aliases on
  `/auth/login` and its siblings, but the gap stayed open for every
  other POST surface: admin HTML form posts
  (`/auth/admin/login`, `/auth/admin/logout`,
  `/auth/admin/{id}/approve|reject`), the `/admin/api/*` JSON surface
  (`/admin/api/users/{email}/approve|reject|reset-password`), and any
  consumer route added via `tool_add_route` or dropped into
  `routes/*.py` — all returned 405 on the trailing-slash form under
  real uvicorn. Per-route aliasing would have meant repeating the
  stacked-decorator pattern on every new POST endpoint forever and
  still couldn't cover consumer routes. The fix is a single pass in
  `parbaked.runtime._add_post_trailing_slash_aliases`, called from
  `create_app` after every router is mounted: walk every registered
  POST route, register a trailing-slash alias (with
  `include_in_schema=False`) for any path that doesn't already have
  one. Preserves the canonical route's `dependencies` (auth,
  rate-limit), `response_model`, `status_code`, `responses`, and
  `response_class` so the alias behaves identically — not a stripped-
  down duplicate. The existing #568 / #613 explicit aliases stay as
  belt-and-braces; the pass's dedup-set check detects them and skips
  double registration.

## [1.4.0a12] — 2026-05-22

Twelfth alpha on the 1.4.0 line. Bundles both a11 pen-test findings:
#612 HIGH (tool_add_model silently swallows `_sa_*` private + Python
dunder field names — worse than #599's crash because the SQLAlchemy
metaclass just absorbs the column) and #613 LOW (trailing-slash POST
405 on sibling endpoints — #568 alias only covered /auth/login).

Convergence trend: a9-cycle 32 → a10-cycle 8 → a11-cycle 2. After
this lands on PyPI, TESTER re-fires Phase-7 once more. If CLEAN,
that's the sign-off entry PM needs to clear the stable gate to Sam.

### Security

- **`tool_add_model` rejects `_sa_*` private + Python dunder field names**
  (#612, HIGH). Worse than #599's crash: the SQLAlchemy metaclass
  silently absorbs `_sa_instance_state` / `_sa_class_manager` /
  `_sa_registry` and dunder names (`__init__`, `__init_subclass__`,
  `__class_getitem__`, `__set_name__`, etc.) at class construction.
  Pre-fix, `tool_add_model("X", {"_sa_instance_state": "str"})`
  returned `{ok: True}`, parbaked dev booted cleanly, `CREATE TABLE`
  ran without the declared column, and any consumer write to
  `obj._sa_instance_state = "x"` then corrupted SQLAlchemy's
  session-tracking machinery — a correctness/integrity hole the #599
  reserved-name guard missed because it enumerated only the
  crash-on-import names. Extended `_SQLALCHEMY_RESERVED_FIELD_NAMES`
  with the three `_sa_*` names, and added a regex check
  (`^__\w+__$`) that rejects every dunder up front with a structured
  error naming the field. Single-underscore-prefixed names like
  `_my_field` still pass — only double-underscore-both-sides patterns
  are dunders.

### Fixed

- **Trailing-slash POST alias on `/auth/signup`, `/auth/forgot-password`,
  and `/auth/me/email`** (#613). #568 added the route-level alias
  pattern to `/auth/login` so both `POST /auth/login` and
  `POST /auth/login/` reach the handler under real uvicorn
  (Starlette's `redirect_slashes=True` doesn't propagate through
  `APIRouter` mount boundaries on POST under uvicorn — only TestClient
  short-circuits the mount stack). That fix was scoped to login only;
  the sibling POST endpoints kept returning 405 on the trailing-slash
  form. Carry the alias to the three siblings — same `include_in_schema=False`
  on the trailing form so `/openapi.json` still documents only the
  canonical paths.

## [1.4.0a11] — 2026-05-22

Eleventh alpha on the 1.4.0 line. Bundles all 8 a10 Phase-7 pen-test
findings: 3 HIGH carry-over gaps in the a10 hardening sweep (#598
admin-bearer TTL coercion, #599 SQLAlchemy reserved-name extension,
#600 jwt_secret `.strip()`), 2 MED (#601 bool/float port reject,
#602 reserved-path case-fold), 3 LOW polish (#603 FrontendConfig
config-layer containment, #604 app_name Unicode Cf/Cc reject, #605
email-field docs cross-reference).

Per Sam's watertight-1.4.0 directive: zero stagger, every-bug-in-a11.
After this lands on PyPI, TESTER re-fires Phase-7 pen-test for the
final sign-off entry. Only then PM clears stable gate.

### Security

- **`tool_admin_bearer(ttl_hours=...)` now coerces + range-checks the
  TTL** (#598, HIGH). The new a10 admin-bearer tool shipped without
  the `_coerce_int_arg` rubric the rest of the MCP int args carry
  (#520 / #579 / #582): `ttl_hours="abc"` leaked a raw `TypeError`
  past the envelope contract, and `ttl_hours=2**63` leaked an
  `OverflowError` from JWT `exp` arithmetic. Coerced up front and
  capped at 168 (1 week) — anything longer and an agent-minted admin
  token is a credential management problem, not a session. `bool` and
  `float` rejected explicitly (same rubric as #601).
- **`tool_dev` now rejects `bool` and `float` ports explicitly**
  (#601). Pre-fix `tool_dev(port=True)` silently coerced to `1` via
  `int(True)`, and `tool_dev(port=80.5)` truncated to `80` — both
  bypassed the agent's stated intent and the privileged-port guard.
  Returns the structured `{ok: False, error: "...bool..."}` /
  `{...float...}` envelope instead. Numeric strings (`"8001"`) still
  coerce — the fix is "reject obviously-wrong types", not "reject
  every string".
- **`tool_add_route` case-folds the reserved-path comparison** (#602).
  The #584 fix added a case-insensitive collision check against existing
  CONSUMER route files, but the parbaked-RESERVED prefix set (`/auth`,
  `/admin`, `/admin/api`, `/health`, `/docs`, `/redoc`, `/openapi.json`)
  was still compared raw — so `tool_add_route("/Auth")`,
  `/Health`, `/Admin/api/users`, `/OpenAPI.json` etc. slipped past the
  guard and wrote files that shadow the parbaked-owned namespace on
  case-insensitive filesystems. Apply `casefold()` to the candidate
  before the `_RESERVED_EXACT` / `_RESERVED_PREFIXES` lookup so a
  capitalisation flip can't sneak namespace pollution through. Same
  case-fold lesson as #584; reserved names are ASCII-only so
  `casefold()` and `lower()` are equivalent.
- **`PARBAKED_ENV=production` now rejects whitespace-only `jwt_secret`**
  (#600). The #578 entropy floor was pure-length:
  `len(" " * 32) == 32` slipped past even though `.strip()` returns
  the empty string. The production-mode gate now requires
  `len(jwt_secret.strip()) >= 32` as well, so a 32-space (or 32-tab,
  or mixed-whitespace) secret fails boot with the same actionable
  `ParbakedConfigError` that named-but-too-short secrets get. Direct
  carry-over of the empty-vs-whitespace-only pattern #583 added for
  `app_name`. Operator copy-paste from a password manager that
  trails one space is still fine — only the case where the whole
  secret is whitespace trips the gate.
- **`FrontendConfig` validates path containment at TOML-load** (#603).
  The #528 fix added a runtime guard at `create_app` time that refuses to
  mount a `frontend.source_dir` (or `dist_subpath`) that escapes — or is
  — the project root. That guard only fires at boot, so misconfigured
  `parbaked.toml` files still parsed cleanly into a `ParbakedConfig`
  instance and any caller building a config without then calling
  `create_app` never saw the check. The Pydantic `@field_validator` on
  `FrontendConfig.source_dir` / `dist_subpath` now rejects the three
  containment-escape shapes at construction:
    - **Absolute paths** (`os.path.isabs(p)`) — the field is documented as
      project-root-relative and absolute paths don't survive
      `parbaked deploy` (Docker `COPY` can't reach outside the build
      context) anyway.
    - **`..` segments** anywhere in the path — caught syntactically, no
      cwd resolution required at this layer.
    - **NUL bytes** (`\x00`) — would otherwise crash `Path`/`StaticFiles`
      with a raw stdlib `ValueError` deep inside the mount call.
  The runtime check from #528 stays in place as belt-and-braces (it
  catches the residual case where a caller uses Pydantic's
  `model_construct` escape hatch to skip validators), so misconfigs fail
  consistently whether parbaked is started via `parbaked dev` or
  programmatically via `create_app`.

### Fixed

- **MCP `tool_add_model` now rejects SQLAlchemy-reserved field names
  like `metadata` / `registry` / `__tablename__`** (#599). The #558 fix
  derived `_PYDANTIC_RESERVED_FIELD_NAMES` dynamically from
  `dir(BaseModel)` filtered to the `model_*` prefix — but SQLModel
  inherits from `DeclarativeBase` too, and SQLAlchemy reserves its own
  class-level attributes (`metadata`, `registry`, `__tablename__`,
  `__table__`, `__mapper__`, `__table_args__`, `__abstract__`) on every
  mapped class. A consumer-supplied field with any of those names slips
  past the `isidentifier` check (dunders are valid identifiers), shadows
  the SQLAlchemy class attribute, and crashes `import models` at
  class-construction time with `sqlalchemy.exc.InvalidRequestError`.
  Same write-then-fail family as #523/#558, just the SQLAlchemy half of
  SQLModel's parentage instead of the Pydantic half. The SQLAlchemy
  reserved set is hand-pinned (these attributes are stable across
  SQLModel / SQLAlchemy minor versions, unlike Pydantic's `model_*`
  prefix); `tool_add_model` now checks both sets and returns a
  structured `{"ok": False, "error": "field name ... conflicts with a
  SQLAlchemy-reserved name; pick a different field name"}` rejection.
- **`app_name` rejects Unicode bidi / zero-width / control chars**
  (#604). The #583 validator covered CRLF and `<`/`>` (the email-
  header-injection vector) but missed the display-spoofing class:
  U+202E RIGHT-TO-LEFT OVERRIDE, U+200B ZERO WIDTH SPACE, U+FEFF
  BOM, and other format-category codepoints render as zero-width
  in admin UIs and email subjects while reordering or hiding
  adjacent text. The validator now rejects every codepoint in
  Unicode categories `Cf` (format) and `Cc` (control). Normal
  names — accents, emoji, curly quotes, em dashes — stay
  accepted: those live in `L*` / `So` / `P*` categories.

- **`SignupResponse.email_sent` and `ChangeEmailResponse.email_delivered`
  docstrings now cross-reference each other** (#605). The two
  fields look similar by name but encode the opposite design intent
  — `email_sent` is held constant at `True` for anti-enumeration on
  the unauthenticated signup path, while `email_delivered` reports
  the honest transport result on the authenticated email-change
  path. Each field's `description` now explicitly names the other
  and explains the asymmetry, so a developer reading either one in
  generated OpenAPI / `/docs` lands on the design rationale one
  click away.

## [1.4.0a10] — 2026-05-22

Tenth alpha on the 1.4.0 line. Bundles the full a9-cycle regression
output: 32 issues filed against the a9 wheel (plus prior-cycle #542
and #537, confirmed still open by Phase 7) all closed in 12
parallel-dispatched fix PRs. 4 HIGH gate-blockers cleared (#576,
#577, #542, #537), 7 MED hardenings, 19 LOW/INFO polish across the
CLI / MCP / HTTP / auth / docs surfaces. Detailed entries below.

After this, the 1.4.0 stable gate needs only a fresh Phase-7
pen-test pass on the a10 wheel (per Sam's 08:30 + 08:48 BST
directives) plus explicit Sam go.

### Added

- **`tool_admin_bearer` MCP tool** (#562). Mints the same admin-session
  JWT the cookie carries, ready to drop into
  `Authorization: Bearer <token>` against `/admin/api/*`. Closes the
  agent-ergonomics gap where the only programmatic path to an admin
  Bearer was replaying the HTML admin login form (CSRF token scrape) or
  shelling out to `parbaked admin signin` + opening the magic link in
  a browser. Default TTL 12h (matches the cookie); pass `ttl_hours` to
  shorten for CI tokens. Revoked by `POST /auth/admin/logout` like any
  cookie-flow session — shares the `_parbaked_admin_revocations` table
  (#424).

- **`GET /admin/api/users?include_deleted=true`** (#572). Opt-in flag
  surfaces soft-deleted (GDPR Article 17) rows for the rare admin-audit
  use case. Default listing now filters them out — pre-fix the
  scrubbed `deleted-{uuid}@parbaked.invalid` rows were mixed in with
  live users, making the common "show me my users" call noisy.

- **`POST /auth/me/email` returns `email_delivered: bool`** (#573).
  Honest delivery status on the authenticated endpoint: the user is
  already logged in, so there's no enumeration channel to protect. A
  Resend rejection now surfaces as `email_delivered: false` so the
  user (and their support agent) can see the failure instead of
  staring at a "verify_sent" status while no email arrives. The
  unauthenticated signup / forgot-password paths still hold their
  responses constant per the #179 anti-enumeration contract — see
  `SignupResponse.email_sent` docstring.
- **`parbaked eject --json`** (#551). Mirrors the envelope shape
  `tool_eject` already returns on the MCP surface —
  `{"ok": true, "target": "...", "files": [...]}` on success,
  `{"ok": false, "error": "..."}` on outside-project / refused
  overwrite. Same CLI ↔ MCP byte-for-byte parity goal `status --json` /
  `users list --json` / `jobs list --json` already meet. Error
  envelopes land on STDERR (stdout empty) so
  `parbaked eject --json | jq` doesn't parse a human banner.

- **`parbaked admin signin --json`** (#555). Mirrors the envelope
  shape `tool_admin_signin` already returns —
  `{"ok": true, "url": "...", "valid_minutes": 15}` on success,
  `{"ok": false, "error": "..."}` on outside-project / missing
  signing-secret / never-booted DB. Same delegation pattern as
  `eject --json`: the CLI flag calls into the MCP tool function so
  the two surfaces can't drift.

### Changed

- **`parbaked eject` now emits per-dialect schema files** (#577).
  Pre-fix the single `schema.sql` mixed Postgres-only `CREATE TYPE
  userstatus AS ENUM (...)` with SQLite-dialect consumer tables, so the
  file parsed on neither pure-Postgres (`psql < schema.sql`) nor
  pure-SQLite (`sqlite3 < schema.sql`) — operators following the
  documented recipe hit a syntax error on line 5. The export now writes
  `schema.postgres.sql` and `schema.sqlite.sql` side-by-side; the
  SQLite variant enforces `users.status` via a `CHECK (status IN
  (...))` constraint (same value-set as Postgres's native ENUM). The
  unsuffixed `schema.sql` is kept as a back-compat copy of whichever
  dialect matches the live engine. MANIFEST.md documents both files.
- **Email catalogue in AGENTS.md is now exhaustive** (#575). The eight
  transactional emails parbaked actually renders — including the two
  email-change templates (#275) added in v1.4 — are now listed with
  trigger, recipient, and template key in a single table under
  `## Email → Transactional email catalogue`. Pre-fix the
  `[email.subjects]` block was the de-facto catalogue and listed only
  six.

- **`/admin/api/*` `include_in_schema=False` posture is now documented**
  (#570). The JSON+Bearer admin tree was deliberately hidden from
  `/openapi.json` since #359 but the posture wasn't called out
  anywhere, so AI agents hitting `/openapi.json` and not seeing admin
  routes assumed parbaked had no admin API. AGENTS.md now has a
  dedicated `### Admin JSON+Bearer API (/admin/api/*) — hidden from
  /openapi.json (#570)` section pointing agents at the source
  docstrings + the new `tool_admin_bearer` MCP tool (#562). The
  source-side `include_in_schema=False` comment is similarly fleshed
  out.

- **No authenticated change-password endpoint is now documented**
  (#571). `POST /auth/me/password` returns 405 by design — password
  changes go exclusively through `POST /auth/forgot-password` → emailed
  reset link → `POST /auth/reset/{token}`. Trade-off: tiny ergonomic
  loss for a UI-CSRF-resistant rotation path that also re-confirms
  inbox control. New `### Password change flow (#571)` section in
  `docs/data-format-guarantees.md` spells out the rationale.

- **`@register(timeout=N)` docstring now warns about thread-kill
  asymmetry** (#563). Python threads cannot be killed mid-execution.
  When a job exceeds its timeout, parbaked marks the row failed and
  returns control to the worker so the next pickup can start — but
  the underlying function keeps running until it returns. Side
  effects (DB writes, network calls) can land *after* the failure
  mark; the new docstring tells consumers to design jobs as
  re-entrant + idempotent. Pure docs change.

- **`SignupResponse.email_sent` field carries an explicit anti-
  enumeration docstring** (#574). The field is held constant for
  enumeration defence (#179) — consumers had been misreading it as
  outbound dispatch confirmation. The new pydantic `description=`
  spells out the constancy contract and points at
  `POST /auth/me/email`'s `email_delivered: bool` for the honest
  authenticated alternative (#573).
- **Canonical outside-project error text across CLI + MCP** (#550).
  Pre-fix `status --json` / `deploy status --json` /
  `email status --json` emitted the MCP-shape
  `"not in a parbaked project (no parbaked.toml)"` while
  `users list --json` / `jobs list --json` /
  `admin reset-password --json` emitted the CLI-shape
  `"No parbaked.toml found. Run \`parbaked X\` at your project
  root."` — two strings for the same condition, depending on which
  subcommand the agent ran. Both surfaces now route through the
  shared `parbaked.cli._project.outside_project_envelope` helper so
  the wording is drift-free by construction. The CLI shape (with the
  self-referencing remediation hint) is the canonical winner.

### Security

- **SPA fallback normalises the URL path before the backend-reserved
  check** (#576). Pre-fix, `_path_is_backend_reserved` checked
  `scope["path"]` literally, but uvicorn does not collapse leading
  double-slashes, percent-encoded NUL bytes, or apply case folding —
  so `//health`, `///admin/api`, `//admin/api/users`, `//auth`,
  `/Auth/login`, and `/health%00` all bypassed the gate and silently
  fell through to the SPA, returning `200 + index.html` instead of
  the backend's JSON 404. JS consumers building URLs via
  `new URL("/admin/api/users", baseURL)` with a trailing-slash
  baseURL produce `//admin/api/users`, the exact shape that crashes
  on `JSON.parse` of an HTML body. The fix collapses runs of `/` to
  a single `/`, lowercases for the comparison (parbaked-owned paths
  are lowercase by convention), and rejects any path containing
  `%00` or a literal NUL byte. Same family as #357 / #532 / #548
  closed for other shapes of the same JSON-consumer-corruption bug.
- **Per-user nonce burns in-flight email-change tokens** (#542).
  Pre-fix, `complete_email_change` defended only against the trivial
  replay where the token's destination equalled the user's current
  email. A user who issued T1 → typo destination, then T2 → corrected
  destination could click T1 *after* T2 had landed and silently revert
  their account to the typo address — both tokens stayed valid for the
  full password-hash-fingerprint TTL. The fix adds a per-user
  `email_change_nonce` column to `users` (migration `_010`) that is
  rotated on every `POST /auth/me/email` and baked into the minted
  token's `nonce` claim. The verify path rejects any token whose claim
  no longer matches the live column — so the second request burns
  every peer in-flight token. Mirrors the per-admin signin-nonce
  pattern from #205, but per-user. Returns 400 "this email-change link
  has been superseded by a newer request" on the rejected click.
- **Session JWTs are now bound to the deployment via an `iss` claim**
  (#537). Pre-fix, `create_jwt` minted tokens with only `{sub, iat,
  exp}` and `decode_jwt` skipped issuer validation — two deployments
  that accidentally shared `PARBAKED_JWT_SECRET` would silently accept
  each other's session tokens (cross-app token confusion). Tokens now
  carry `iss="parbaked:{app_name}"` and `decode_jwt` rejects any
  mismatch. Scoped tokens (verify / approval / password-reset /
  email-change / admin-signin / admin-session) were already audience-
  bound (`aud`) and are unaffected. **Note:** pre-upgrade session JWTs
  have no `iss` claim and will fail decode after the upgrade — users
  with outstanding sessions will need to log in again. The documented
  claim set in `docs/data-format-guarantees.md` (#198) is widened
  from `{sub, iat, exp}` to `{sub, iat, exp, iss}`.

### Fixed

- **MCP `tool_add_model` now rejects every Pydantic-reserved `model_*`
  name, not just the hand-pinned 7** (#558). Pre-fix, `_PYDANTIC_RESERVED_FIELD_NAMES`
  enumerated only 7 names (`model_config`, `model_fields`, `model_validate`,
  `model_dump`, `model_dump_json`, `model_copy`, `model_json_schema`).
  Nine more `model_*` attributes on `pydantic.BaseModel`
  (`model_construct`, `model_post_init`, `model_rebuild`,
  `model_validate_json`, `model_validate_strings`,
  `model_computed_fields`, `model_extra`, `model_fields_set`,
  `model_parametrized_name`) slipped through the guard and crashed
  `import models` at class-construction time with `PydanticUserError`
  — same write-then-fail family as #523. The reserved set is now
  derived dynamically from `dir(BaseModel)` at import time, so it
  auto-tracks future Pydantic releases without another hand-pin pass.
- **`/auth/reset/{token}` is now rate-limited** (#566). Pre-fix both
  the GET form-render and POST submit routes had no slowapi decorator
  at all — the endpoints fell under the global 100/minute per-IP
  bucket, leaving a same-IP attacker free to spray brute-force token
  guesses or flood the form-render path. Now both verbs are capped at
  `PARBAKED_RATELIMIT_RESET_TOKEN` (default `10/minute`, matching the
  conservative-but-usable defaults used elsewhere on the auth flow).
  The token's TTL + per-user-hash fingerprint remain the primary
  defences; this closes the wide-bucket gap. Also documents in the
  `parbaked.ratelimit` module docstring that **all** parbaked rate
  limits are per-IP (no per-user / per-token keying) — shared NATs
  share the bucket. Switching to per-user keying is on the roadmap
  but out of scope for this hardening.

### Fixed

- **`/auth/forgot-password` rate-limit default standardised on
  `5/minute`** (#565). The code default was `3/minute` while the
  regression brief / AGENTS.md table promised `5/minute` — empirically
  the 4th request 429'd against legit users on slow typing. Standardised
  on the documented `5/minute` (the more forgiving value; `3/minute`
  was unintended drift). No behaviour change for consumers who set
  `PARBAKED_RATELIMIT_PASSWORD_RESET` explicitly — only the unset-
  default moves.
- **Universal-safe security headers now stamped on every response, not
  just HTML** (#567). `X-Content-Type-Options: nosniff`,
  `X-Frame-Options: DENY`, and `Referrer-Policy:
  strict-origin-when-cross-origin` are now added to JSON, binary, and
  text responses too. Pre-fix the entire bouquet was gated on
  `Content-Type: text/html`, which left the admin JSON API
  (`/admin/api/*`) without `nosniff` — a response with a stray
  `Content-Type` (or sniff-friendly body) could be re-interpreted by a
  browser as HTML. `Content-Security-Policy` stays HTML-only because
  it carries a per-request nonce only meaningful when the body renders
  as a document.

### Fixed

- **`HEAD /health` now returns 200 instead of 405** (#564). Load
  balancers and uptime monitors that probe with HEAD (fly machine
  `health_check.method = "HEAD"`, Cloudflare, Pingdom, UptimeRobot)
  used to fail-route the deployment as down. The route is now
  registered with both GET and HEAD; Starlette strips the body on
  HEAD automatically per HTTP spec, and the DB-down branch still
  flips to 503 the same way GET does.

- **`POST /auth/login/` (trailing slash) confirmed to redirect, not
  405** (#568). Pinned with a regression test against Starlette's
  `redirect_slashes=True` default so a future upgrade that narrows
  the redirect to GET-only would be caught loudly. The 307 status
  code preserves the method + body per RFC 7231, so a client that
  follows redirects reaches the canonical login handler with its
  original payload intact.
- **`PARBAKED_ENV=production` now refuses to boot with an explicit
  `jwt_secret` shorter than 32 characters** (#578). Pre-fix, an operator
  copy-pasting a placeholder like `"secret"` or `" "` into prod TOML / fly
  secrets passed the auto-generation trip-wire (the value was set, just
  near-zero-entropy) and ran prod traffic against a trivially
  brute-forceable HMAC key. The new validator gates on
  `PARBAKED_ENV=production` explicitly — dev / test runs still accept
  short or empty values so the historical auto-gen handoff and test
  fixtures keep working. 32 chars matches the auto-generated
  `secrets.token_urlsafe(32)` length so the trip-wire never misfires
  against parbaked's own secrets. Empty `jwt_secret` in prod still flows
  to the existing `Parbaked._enforce_production_safety` error (which
  points at fly secrets) — the two guards don't double-fire.

### Fixed

- **`jwt_expiry_days` now bounded `[1, 3650]` at config load** (#582).
  Pre-fix, `jwt_expiry_days=0` (or negative) issued already-expired
  tokens so every login round-tripped to a 401, and absurdly large
  values overflowed downstream time-math. The pydantic field constraint
  rejects out-of-range values with the field name in the error so the
  fix is one line in `parbaked.toml`. Default stays 7 days.

- **`app_name` shape validated at config load to keep the email `From:`
  header well-formed** (#583). Pre-fix, an empty / whitespace-only /
  newline-containing / `<`/`>`-containing `app_name` rendered into
  `effective_mail_from_header` as a malformed RFC 5322 header — some
  providers silently dropped the mail, and CR/LF in particular was a
  header-injection class. The validator rejects those shapes plus
  `max_length=80` (longer values risk wrapping into a multi-line header
  on some transports). Legitimate punctuation like `&` ("Foo & Bar
  Inc.") is unaffected — only the characters that actually break the
  header are refused.
- **MCP `tool_dev` rejects privileged ports with a structured envelope
  instead of spawning a doomed uvicorn** (#559). Pre-fix,
  `tool_dev(port=80)` returned `ok: True` with a pid because the bind
  only happens inside the detached uvicorn process — which then died
  with `PermissionError` on the privileged-port bind, leaving the
  agent with a zombie pid and no usable signal. The fix probes the
  bind on `0.0.0.0:port` with a non-blocking socket BEFORE Popen; on
  `PermissionError` it surfaces
  `{ok: False, error: "port <N> requires elevated privileges
  (privileged port; try a port >= 1024)"}`. The probe is closed
  immediately on success so it never holds the port from uvicorn.

- **MCP `tool_dev` coerces non-int `port` values to int up front**
  (#579). Pre-fix, `tool_dev(port="abc")` let the raw `TypeError` /
  `ValueError` from the downstream `int(port)` / `socket.connect_ex`
  escape the tool boundary — the MCP SDK surfaced that as an opaque
  crash instead of the structured envelope every other tool produces.
  The fix coerces with `int(port)` and returns
  `{ok: False, error: "port must be an integer (got 'abc')"}` on
  failure. Numeric strings like `"8001"` still coerce cleanly.

- **MCP `tool_scaffold` rejects project names over 64 characters**
  (#580). Pre-fix, `tool_scaffold` accepted arbitrarily long names —
  the tester filed 200-char projects that passed every regex check
  and produced a directory tree no one would want to maintain. The
  cap matches the conservative PyPI / uv package-name limit and
  fires before the existing `_validate_app_name` regex check so the
  rejection message names the length explicitly.

- **MCP `tool_add_route` rejects paths containing consecutive slashes**
  (#581). Pre-fix, `tool_add_route("/foo//bar")` was silently
  collapsed by `strip("/").split("/")` filtering empties — the file
  landed at `routes/foo/bar.py` alongside any existing `/foo` leaf
  with a `mounted_at` the operator didn't ask for. Explicit
  rejection (`re.search(r"//", path)`) beats silent collapse; the
  operator picks the path they meant.

- **MCP `tool_add_route` rejects case-insensitive collisions
  portably** (#584). Pre-fix, `tool_add_route("/Foo")` followed by
  `tool_add_route("/foo")` silently overwrote the first file on
  macOS's default APFS-case-insensitive filesystem (the second call
  wrote on top of the first), while Linux CI (ext4, case-sensitive)
  happily wrote both — two modules registered at the same URL
  prefix. The fix enumerates the routes leaf directory with
  `os.listdir` + `str.casefold()` so the rejection is consistent
  regardless of the underlying filesystem's case sensitivity.
- **`GET /admin/api/users?status_filter=garbage` returns 400 instead
  of an empty list** (#569). The filter accepted any string and
  silently dropped rows that didn't match — a caller typo
  (`?status_filter=Pending`, `?status_filter=approved`) looked like
  "no matching users" instead of "you misspelled the parameter."
  Validated against the legal set `{pending, active, rejected}` with
  a structured 400 detail string that names the rejected value.
- **`parbaked dev --reload` no longer hard-shuts-down on writes to
  non-`.py` files** (#560). The reload watcher now restricts to `*.py`
  + `parbaked.toml` and explicitly excludes `*.log`, `*.db`,
  `*.db-journal`, `*.db-wal`, `*.db-shm`, `.parbaked.json`,
  `.parbaked/*`, and `__pycache__/*`. Pre-fix, the regression sweep's
  test scripts that touched `hook_audit.log` or `.parbaked.json` while
  a sibling `parbaked dev` was running killed the server mid-request.
  Now those writes are silently ignored; only source / config edits
  trigger a restart.

- **`parbaked dev` honours `PARBAKED_DEV_PORT` / `PARBAKED_DEV_HOST`
  env vars** (#561). `parbaked.toml`'s docstring advertises
  `Every PARBAKED_* env var also works here as a toml key`, but the
  `dev` command was the odd one out: only `--port` / `--host` worked,
  the env vars were silently ignored. Precedence (CLI > env >
  built-in default) now matches the rest of the parbaked surface: a
  `PARBAKED_DEV_PORT=9876 parbaked dev` invocation binds 9876,
  `parbaked dev --port 5000` still wins when both are set, and a
  non-integer env value exits 1 with a clean message instead of a
  raw `ValueError` traceback.
- **`parbaked users show <missing> --json` now quotes the email** in
  the error envelope (#556). Pre-fix the envelope read
  `"no user with email x@y.com"` while every sibling `users`
  subcommand (`approve` / `reject` / `issue-reset`) said
  `"no user with email 'x@y.com'"` via the shared `_find_user`
  helper. The MCP `tool_users_show` / `tool_users_approve` /
  `tool_users_reject` / `tool_users_issue_reset` envelopes are
  updated to the same quoted form too — agents matching on the
  error substring across both surfaces now see one shape.

- **Typo subcommand error no longer doubles the "Did you mean X?"
  suggestion** (#557). Pre-fix `parbaked usrers list` produced both
  typer's `Did you mean 'users', 'secrets'?` AND click's
  `(Did you mean one of: 'secrets', 'users'?)` — same suggestion,
  two phrasings, zero extra signal. Same doubling fired on every
  subgroup-level typo (`parbaked users lst`). Fixed by a custom
  `TyperGroup` subclass that clears the click-built `possibilities`
  list after typer's parent has already woven the suggestion into
  the error message, so click's `format_message` has nothing left
  to append. Applied at the root app and every subcommand group
  (users / admin / email / jobs / deploy) so the dedup holds
  regardless of where in the command tree the typo lands.

## [1.4.0a9] — 2026-05-22

Ninth alpha on the 1.4.0 line. Massive cleanup of 17 bugs the
tester's pre-stable regression filed against the a7 / a8 wheels.
Two security fixes (#528 static-mount containment, #533 chunked-body
DoS bypass), six MCP `add_route` / `add_model` validation hardenings
(#521, #522, #523, #524, #525, #530, #531, #534), six discrete
correctness bugs (#519 monorepo `config_path`, #520 MCP port range,
#526 MCP user-mutating raw traceback, #529 scaffold `.pyc` crash,
#532 SPA `/admin/api` prefix, #535 eject admin-tables export), plus
the #548-review-caught `/admin/api` exact-match gap that mirrored
#357's pattern for the other three backend prefixes.

After this, the 1.4.0 stable gate clears from the tester surface
(per the testers' LGTM verdicts on each constituent PR). Final go
is the PM/user call per the alphas-only autonomous-loop rule.

### Security

- **`parbaked dev` static mount now refuses to serve outside the
  project root** (#528). `frontend.source_dir` is now validated at
  boot — `.` (project root), `..*` (parent escapes), and absolute
  paths are rejected with a clear `ParbakedConfigError` naming the
  rejected path. Pre-fix a misconfigured `parbaked.toml` could
  silently expose `.parbaked.json` (JWT secret), `.env`,
  `parbaked.db`, every source file. Same containment discipline
  `parbaked eject` (#121) already applied.

- **`BodySizeLimitMiddleware` rejects `Transfer-Encoding: chunked`
  on parbaked-owned paths** (#533). Pre-fix, the middleware checked
  `Content-Length` only — a chunked body bypassed the cap. Now any
  request to `/auth/*` or `/admin/*` (parbaked-owned, body cap
  applies) with `Transfer-Encoding: chunked` is refused with a 411
  before the body is consumed. Consumer-owned routes outside those
  prefixes still accept streaming uploads if the consumer wires
  them. Closes the unauthenticated-DoS window the tester filed.

### Fixed

- **MCP `tool_add_model` rejects consumer-supplied fields that collide
  with the auto-generated `id` / `user_id` columns** (#522). Pre-fix,
  `add_model(name="Thing", fields={"id": "str"})` returned `ok: true`
  and wrote a class body that declared `id` twice — Python's class-body
  "last definition wins" silently overrode the primary-key column with
  the consumer's `id: str`, leaving the table without the intended PK.
  Same shape for `user_id` on `per_user=True` tables. The
  `str.isidentifier()` check let these names through because they're
  syntactically valid Python; the fix adds a reserved-field-name guard
  alongside the existing #484 reserved-class-name guard, scoped per
  `per_user` mode so a global table that legitimately defines its own
  `user_id` column still goes through. Rejection message names the
  offending field and explains it's auto-generated.

- **MCP `tool_add_model` rejects Pydantic-reserved field names like
  `model_config` / `model_fields` / `model_validate`** (#523). SQLModel
  inherits from Pydantic's `BaseModel`, so a column named
  `model_config` collides at class-construction time with a
  `PydanticUserError` and `import models` crashes. Pre-fix the
  isidentifier check let the names through; the fix adds an explicit
  reserved-set check covering the `model_*` attributes Pydantic v2
  ships on every BaseModel subclass. Stays narrow: only the actual
  `model_*` collisions reject — a plain `config` column is still fine.

- **MCP `tool_add_model` rejects annotation types that aren't in
  parbaked's auto-imported set** (#524). Pre-fix,
  `add_model(name="Thing", fields={"when": "datetime"})` returned
  `ok: true` and wrote `when: datetime` into `models.py` without
  adding `from datetime import datetime` — the next reload crashed
  with `NameError: name 'datetime' is not defined`. The fix walks
  each annotation's AST, collects the root identifier names
  referenced, and rejects anything outside the closed set
  `{str, int, float, bool, bytes, list, dict, tuple, set, UUID,
  datetime}`. As a corollary, `datetime` now joins `UUID` as a
  template-managed import: the tool pulls in `from datetime import
  datetime` on demand when a field references it (and only then, so
  global tables that never mention it don't accumulate an
  unused-import). The closed set is stricter than ideal — a real
  project will eventually want `Decimal` / `date` / a custom enum —
  but the alternative is writing a class body that crashes on the
  next `parbaked dev` reload with `NameError`, and hand-editing
  `models.py` is the documented escape hatch the rejection message
  points the agent at.

- **MCP `tool_add_model` rejects case-only class-name collisions
  against existing tables in `models.py`** (#531). SQLModel derives
  `__tablename__` from the class name lowercased — `Thing` and
  `THING` resolve to the same table `thing` and SQLAlchemy's MetaData
  rejects the second registration with `InvalidRequestError: Table
  'thing' is already defined`. Pre-fix, the #415 duplicate-class
  guard did an exact-case set-membership check; an agent
  capitalising a class name (a plausibly-naive vibe-coding move when
  emphasising an enum-ish entity) slipped through with `ok: true`
  on both calls, and the next `parbaked dev` boot crashed. The fix
  extends the duplicate-class check to case-fold against every
  top-level class currently defined in `models.py`, and emits a
  distinct rejection message naming the existing class so the agent
  knows what they collided with. Exact-case duplicates keep the
  original #415 "already defines" wording — agents iterating on the
  same name see the same error envelope they saw before.
- **MCP `add_route` rejects parbaked-reserved and FastAPI-owned
  paths** (#521, #530). Pre-fix, an agent calling
  `add_route(path="/auth/login")` or `add_route(path="/docs")` got
  `ok: true` and a route file was written — then `create_app`
  crashed at boot when the consumer route collided with the
  framework's owned paths. The tool now refuses with a clear
  envelope at call time: `path <p> is reserved by parbaked`.
  Reserved set: `/auth/*`, `/admin*`, `/admin/api/*`, `/health`,
  `/docs`, `/redoc`, `/openapi.json`.

- **MCP `add_route` rejects underscore-prefixed paths** (#525, #534).
  The runtime's route loader skips files starting with `_` (the
  Python convention for private modules), but pre-fix `add_route`
  happily wrote the file and returned `ok: true`. Operators then
  scratched their heads when the route didn't mount. Reject at the
  tool with a message naming the convention.

- **MCP `add_route` `mounted_at` no longer has a double slash on
  paths without a leading `/`** (#525). The `mounted_at` field used
  to be `f"{base}/{path}"` where `base` ended in `/`, so a
  consumer-typed `foo` produced `//foo` in the response envelope.
  Normalised the path before the join.
- **MCP `users_approve` / `users_reject` / `users_issue_reset` /
  `admin_signin` translate the never-booted-DB SQLAlchemy traceback
  into a friendly hint** (#526). The MCP equivalent of #514: the
  read-side tools (`users_list`, `users_show`, `jobs_list` and the
  rest of the queue surface) already wrapped the
  ``OperationalError("no such table")`` in the same friendly
  ``required parbaked table not initialized — run `parbaked dev` once``
  envelope the CLI uses, but the four user-mutating tools and
  `admin_signin` were missed by the original sweep — they leaked the
  raw 60-line SQLAlchemy traceback as the MCP error text. An agent
  that scaffolded a project via `tool_scaffold` and immediately
  called `users_approve` burned context on the traceback before
  finding out it just needed to run `parbaked dev`. Wrapped each tool
  in a single shared ``_no_such_table_response`` helper so a future
  drift between them can't silently re-introduce the bug for just
  one tool; symmetric coverage pinned via a parametrised regression
  test over all four surfaces.

- **`parbaked new` / MCP `scaffold` survive byte-compiled artifacts in
  the packaged templates dir** (#529). On any install where the
  starter templates had been touched by `python -m compileall`,
  `uv pip install --compile-bytecode`, or an LSP that auto-imported a
  templates module, the scaffold walk would crash with
  ``UnicodeDecodeError`` at `src_path.read_text()` on the binary
  `.pyc` header — first-run scaffolding broken one external touch
  away from a clean install. The walk now skips `__pycache__`
  directories and `.pyc` / `.pyo` files (and the manifest helper
  driving the `--force` warning matches), so a real `.pyc` in the
  packaged templates is treated as the install-time artifact it
  actually is. A consumer who genuinely needs a `.pyc` in the
  scaffold output can ship it as `.pyc.tpl` — same `.tpl`-strip
  convention the rest of the starter uses.

- **SPA fallback refuses `/admin/api/*` so a typo'd admin API path
  returns 404 JSON, not 200 + SPA HTML** (#532). The
  ``/admin/api/`` JSON namespace landed in v1.4.0a2 (#359) but was
  never added to the SPA backend-prefix reserved list — so a
  mistyped path like ``/admin/api/usurs`` returned the SPA shell
  with status 200, and agents reading the response parsed HTML as
  if it were the API envelope. ``/auth/*`` / ``/api/*`` /
  ``/webhooks/*`` already returned the natural FastAPI 404 JSON
  for the same client; ``/admin/api/*`` now joins them. Narrowed
  to ``/admin/api/`` specifically so consumer SPA routes at
  ``/admin`` (an in-app admin dashboard distinct from parbaked's
  own ``/auth/admin/*``) still fall back to ``index.html`` for
  client-side routing.

- **`parbaked eject` exports `_parbaked_admin_revocations` and
  `_parbaked_admin_signin_nonce`** (#535). Same root-cause family
  as the #504 `_parbaked_jobs` under-export: both admin tables were
  in `_PARBAKED_OWNED_TABLES` (so eject's "framework table"
  detection skipped them as if they were consumer tables) but
  absent from `_EXPORTED_TABLES` (so neither the DDL nor the CSV
  body ever made it into the archive). An operator ejecting and
  re-importing would silently un-revoke every logged-out admin
  session — the security contract of `POST /auth/admin/logout`
  broke across the off-boarding boundary. Added both `AdminRevocation`
  and `AdminSigninNonce` to `_EXPORTED_TABLES`. Added an import-time
  invariant guard (`_EXPORTED_TABLES` must cover every name in
  `_PARBAKED_OWNED_TABLES`) so a future migration adding another
  internal table can't drift the two lists silently again.

## [1.4.0a8] — 2026-05-21

Eighth alpha on the 1.4.0 line. Bundles the 12 bugs the tester's
exhaustive regression filed against the v1.4.0a7 wheel: 1 a7 fix that
regressed (#508 — dev-port liveness, re-fixed via port-check instead
of pid-check) + 4 CLI guard expansion / wording issues (#498, #499,
#500, #501) + 2 correctness (#503 PRAGMA foreign_keys, #504 eject
covers `_parbaked_jobs`) + 5 polish (#497 MCP `tool_jobs_list
--status` parity, #502 eject error wording, #505 `JobRecord.__repr__`,
#506 `--older-than` accepts s/m, #507 `add_model` reservation check
order). After this, the 1.4.0 stable gate clears from the tester
surface. Final go is the PM/user call per the alphas-only
autonomous-loop rule.

### Fixed

- **CLI welcome / rejection email URLs correctly track the running
  dev port — for real this time** (#508, regression-fix of the a7
  close of #491). The a7 fix used `os.kill(pid, 0)` to verify the
  recorded dev pid was alive before trusting the port. But the
  recorded pid is the outer `parbaked dev` typer command, which
  exits after spawning uvicorn under `&` / `nohup` / supervisord
  / Docker entrypoints. The dead pid forced a fall-back to the
  `config.app_url` default (`http://localhost:8000`) and the
  magic link landed on connection-refused. Replaced with a
  port-liveness check via `parbaked._net.port_in_use` — if
  something is listening on the recorded port, the dev server is
  alive regardless of pid. Back-compat with the a7 two-line file
  format (reads the port from line 2).
- **MCP `tool_jobs_list` accepts the same `--status` filter the CLI got
  in #487** (#497). The CLI gained the `pending|running|done|failed|
  cancelled` filter in 1.4.0a7 (#487) but the MCP tool surface kept an
  empty `properties` schema, breaking the "byte-for-byte
  interchangeable" promise the tool's own help text advertised. Agents
  driving the MCP had to fetch every job and filter client-side; ops
  chasing failed jobs through an agent burned context on noise.
  `tool_jobs_list(status="failed")` now narrows the result the same
  way the CLI does, and an unknown status returns the matching
  `{ok: false, error: ...}` envelope instead of running the query
  against a bogus value.

- **CLI `users show / approve / reject / issue-reset` outside a parbaked
  project surface the standard guard instead of crashing + leaking a
  0-byte `parbaked.db`** (#498). The four per-user `users` subcommands
  were missed by the #470 fix that taught `users list` to refuse
  outside a project — pre-fix, running any of them from `/tmp` dumped
  a raw SQLAlchemy `OperationalError: no such table: users` and left
  a 0-byte SQLite file behind in cwd as a side-effect of the engine
  init. The guard now fires before any DB work, so an agent invoking
  from a random cwd gets the friendly "No parbaked.toml found" message
  and the filesystem stays clean — same #485/#470 class of regression.

- **Project-context guard remediation hint names the actual command,
  not `parbaked status`** (#499). Pre-fix the not-in-a-project error
  for `users list`, `jobs list`, `jobs retry`, `jobs cancel`, and
  `jobs purge` hardcoded ``Run `parbaked status` at your project root``
  regardless of which subcommand the operator typed — an agent
  following the hint would re-run `parbaked status` instead of the
  command it was actually trying to invoke. Refactored to a single
  shared `cli/_project.py` helper that takes the command name and
  renders the matching hint, then migrated every project-scoped
  subcommand (`users` / `jobs` / `admin migrate` / `admin
  reset-password` / `admin signin` / `email setup` / `email test` /
  `email status` / `deploy status` / `tunnel`) onto it — collapsing
  the five-way drift the inline checks had accumulated.

- **CLI `users list` translates the never-booted-DB SQLAlchemy
  traceback into a friendly hint** (#500). The inverse direction of
  #470: in a freshly scaffolded but never-booted project (no
  `parbaked.db` yet, or one without the `users` table), `users list`
  used to dump a 60-line SQLAlchemy stack trace to stderr. The
  `jobs list --help` text claimed both commands translated this class
  of error — `jobs list` did, `users list` didn't. Wrapped the DB
  query in the same `try / except OperationalError` pattern
  `jobs list` uses, surfacing ``users table not initialized — run
  `parbaked dev` once to apply migrations.`` Agents scaffolding new
  projects via MCP/`new` who poke around with `users list` before
  booting no longer burn context on the traceback.

- **CLI `admin reset-password` and `admin signin` use the standard
  project-context guard wording** (#501). `admin reset-password` used
  non-standard phrasing ("in this directory" instead of "found") and
  suggested `parbaked new <name>` rather than telling the user to cd
  into their existing project. `admin signin` lacked the guard
  entirely — it ran the JWT-secret check first, so an operator in the
  wrong cwd saw a misleading "set PARBAKED_JWT_SECRET" instead of
  "you're not in a parbaked project," and burned cycles setting env
  vars to satisfy a check that didn't apply outside a project at all.
  Both commands now route through the shared #499 helper — same
  shape, same wording, same self-referencing remediation hint as
  every other project-scoped subcommand.

- **Eject error for a non-empty output dir leads with `--force`
  instead of `force=True`** (#502). The eject gate used to refuse
  non-empty / non-sentinel output dirs with `Use force=True (or
  --force from the CLI) to overwrite` — bleeding the Python-kwarg
  name into a message agents read after a CLI invocation. Result:
  agents would sometimes retry as `parbaked eject --force=True` or
  hallucinate Python kwarg syntax for the next call. Reordered so
  the CLI flag is the primary remediation with the Python kwarg in a
  parenthetical for API callers; the Python `eject(...)` surface
  still mentions both forms.

- **SQLite `PRAGMA foreign_keys = ON` enabled on every connection so
  `ondelete='CASCADE'` actually fires** (#503). SQLite does not
  enforce foreign-key constraints by default — operators have to set
  the pragma per connection, and SQLAlchemy doesn't do it
  automatically. Pre-fix, consumer SQLModel fields following the
  documented per-user-table pattern (`user_id: UUID = Field(foreign_
  key="users.id", ondelete="CASCADE")`) silently no-op'd: the
  constraint was recorded in the schema but never enforced, so
  `DELETE FROM users WHERE ...` (including the GDPR `DELETE /auth/me`
  contract) left orphan child rows behind indefinitely. Added a
  `connect` event listener in `Parbaked.__init__` that fires
  `PRAGMA foreign_keys = ON` on every fresh DBAPI connection, gated
  to SQLite engines (Postgres rejects the pragma; it enforces FKs
  unconditionally anyway). The listener applies per-connection so
  pool growth and recycling all get the pragma automatically.

- **Eject covers `_parbaked_jobs` in `schema.sql` AND
  `data/_parbaked_jobs.csv`** (#504). The v1.4.0a3 CHANGELOG promised
  the off-boarding archive would cover the durable queue table, and
  the table name was added to `_PARBAKED_OWNED_TABLES` (so eject's
  framework-vs-consumer detection treated it as parbaked-owned). But
  the iterator that actually emits DDL and writes CSV bodies walks a
  different constant — `_EXPORTED_TABLES` — and that one was still
  `[User, SchemaVersion]`. Net effect: `_parbaked_jobs` silently fell
  off the export. Added `JobRecord` to `_EXPORTED_TABLES`. The "you
  can walk away with your data" contract is now whole for the workers
  feature; the table's row count appears under "Parbaked-owned
  tables" in the manifest like every other framework-owned table.

- **`JobRecord.__repr__` no longer dumps the whole `args_json`
  payload** (#505). The auto-generated SQLModel `__repr__` printed
  every column — including the full JSON kwargs blob, which can be
  arbitrarily large. An MCP or route handler doing the natural thing
  (`return {"job_id": str(enqueue(...))}` or any logging of
  `enqueue`'s return value) produced unreadable multi-field dumps
  with the JSON spliced inline. The custom repr truncates `args_json`
  to ~40 characters + ellipsis, keeps the full repr under 200 chars,
  and surfaces only id + function_ref + status + args preview — the
  four fields anyone actually wants when grepping logs.

- **Queue `--older-than` accepts `s` (seconds) and `m` (minutes) in
  addition to `h` / `d`** (#506). Pre-fix the parser accepted only
  `Nh` / `Nd`, making smoke-test and CI cleanup awkward — operators
  who want `--older-than 30m` (purge things from the last test run)
  or `--older-than 60s` (CI cleanup between cases) got a hard refusal.
  Added the two short suffixes with the obvious multipliers
  (`s: 1`, `m: 60`); the error message + the `jobs purge --help` text
  now list all four. Mirrors the precedent every other duration
  parser in the ecosystem follows.

- **MCP `add_model` reservation check fires BEFORE the case
  validator** (#507). The #484 fix advertised case-insensitive
  matching against the kernel's reserved name set (`User`,
  `JobRecord`, etc.) but the first-letter-uppercase validator ran
  first, so lowercase `user` was rejected with "must start with
  uppercase letter." An agent reading that error would titlecase to
  `User` and get rejected AGAIN with "reserved by parbaked" — burning
  two round-trips for one underlying conflict. Reordered so
  reservation runs first (it's already case-insensitive); the case
  validator still catches genuinely invalid identifiers like `123foo`
  afterwards.

## [1.4.0a7] — 2026-05-21

Seventh and **final** alpha on the 1.4.0 line. Bundles ten pre-stable
bugs the tester's exhaustive regression filed against the a6 wheel —
nine consumer-visible regressions plus the documented-but-missing
`admin invite` reference. After this lands, the 1.4.0 stable gate is
clear from the tester surface (final go is the PM/user call per the
alphas-only autonomous-loop rule).

### Fixed

- **CLI `jobs list` / `users list` / `admin migrate` / `email setup` /
  `email test` / `tunnel` refuse to run outside a parbaked project**
  (#467, #470, #485, #488). Pre-fix the project-context guard family
  was inconsistent — `jobs list` outside a project mis-diagnosed as
  "table not initialized", `users list` leaked a SQLAlchemy
  traceback, `admin migrate` silently created `parbaked.db` in cwd,
  `email setup` wrote `.env` in cwd, `email test` attempted a real
  Resend send against the wrong project, `tunnel` cloudflared'd the
  wrong port. All now surface the standard
  `✗ No parbaked.toml found. Run \`parbaked <cmd>\` at your project
  root.` error with the matching `{ok: false, error: ...}` JSON
  envelope.

- **`parbaked admin` group help no longer advertises a missing
  `invite` subcommand** (#486). The top-level group claimed
  "invite admins" but no such subcommand exists. Dropped from the
  help string — implementing the actual invite flow is a separate
  roadmap item.

- **`parbaked jobs list --status <s>` filter actually wired** (#487).
  The flag was promised in the a4 CHANGELOG but only `--json` and
  `--help` were on the command. Now `--status pending|running|done|
  failed|cancelled` narrows the output; unknown values are rejected
  with a clear envelope.

- **MCP `add_model` rejects names reserved by the kernel** (#484). The
  tool used to silently accept `name="User"` and write a `class User`
  to the consumer's `models.py`; SQLModel metadata then held two
  `User` classes (consumer's at `__tablename__='user'`, kernel's at
  `'users'`) and downstream code could resolve to either. The reserved
  set is now {User, UserStatus, SchemaVersion, AdminSigninNonce,
  AdminRevocation, JobRecord} — case-insensitive — and `add_model`
  returns a rejection envelope instead of writing.

- **Empty-body POST to `/admin/api/*` no longer 411s** (#489). The
  body-size middleware treated missing `Content-Length` as a hard
  411; common `curl -X POST` without `-d ''` tripped this on
  every admin approve / reject. Now: missing Content-Length is
  treated as 0 (empty body); the 413 cap fires only when an
  explicit Content-Length exceeds the configured `max_body_kb`.

- **`parbaked init` prompts before deploying to fly** (#490). The
  wizard used to run end-to-end on an already-authed flyctl session
  with no confirmation, creating a paid volume + live deploy before
  the operator had a chance to abort. Now: y/N prompt right before
  `fly deploy` (default N). Non-interactive callers can pass `--yes`.

- **CLI-issued welcome email respects the running dev port** (#491).
  `parbaked users approve <email>` from the CLI sent a sign-in link
  pointing at the default `http://localhost:8000` even when a
  sibling `parbaked dev` was on a different port (e.g. 8907). The
  CLI now reads `.parbaked/dev_port` and overrides `app_url` for the
  duration of the email render, falling back to `config.app_url`
  when no dev port file exists. Mirrors the auto-detection
  `parbaked tunnel` does for the same file.

## [1.4.0a6] — 2026-05-21

Sixth alpha on the 1.4.0 line. PM-priority correctness fixes the
tester filed against the a5 wheel — none feature-shaped, all
**ship-before-1.4.0-stable** material. After this, the only remaining
1.4.0 stable blockers are the two pre-1.4 CLI UX regressions (#467,
#470) which land via a small ride-along PR.

### Fixed

- **Queue: timeout failures no longer retry** (#474). Pre-fix, a job
  that timed out would have `attempts` incremented and the row put
  back to `pending` — but the original thread couldn't be killed, so
  the next retry would run concurrently with the still-running prior
  attempt. Now: timeout flips straight to `status='failed'` (attempts
  records 1 so the dashboard shows what happened). Tester caught the
  race in #473 review; PM flagged it as correctness-not-polish.

- **Queue: idempotency dedupe is now actually atomic** (#475 (1) /
  #479). The `_008` non-unique index left a race window where two
  concurrent `enqueue(..., idempotency_key="X")` calls could both
  miss the SELECT and both INSERT. New migration `_009` replaces the
  index with a partial UNIQUE index on `(function_ref, idempotency_key)
  WHERE status IN ('pending', 'running', 'done')`. `enqueue` catches
  the resulting `IntegrityError` and re-runs the dedupe lookup,
  returning the winner. The partial-unique shape preserves the spec
  contract that failed/cancelled rows can be re-enqueued.

- **Queue: `retry_job` catches `IntegrityError` when an active
  duplicate blocks the idempotency key.** Flipping a `failed` /
  `cancelled` row back to `pending` crosses the `_009` partial UNIQUE
  index boundary; if another row with the same
  `(function_ref, idempotency_key)` is already active, the commit
  fails. Pre-fix the operator saw a raw traceback; now they get a
  clear envelope naming the blocker's id and explaining the two
  options ("cancel the active row first, or wait for it to finish").
  Devin caught the gap on the #481 review.

- **Queue: `JobPolicy(max_attempts=0)` is now rejected at construction
  time** (#475 (2) / #480). Pre-fix, `max_attempts=0` (or negative)
  would produce a row that silently sat in `pending` forever, never
  picked up by the worker because `attempts >= max_attempts` was true
  at attempts=0. `JobPolicy.__post_init__` now raises `ValueError`.
  `from_json` falls back to the default + logs WARNING. Same
  validation now applies to non-positive `backoff_base`.

- **Queue: empty-string `idempotency_key` no longer dedupes** (#475 (3)).
  Pre-fix, `enqueue(fn, idempotency_key="")` would dedupe against
  every other call with the empty string — a foot-gun for consumers
  pulling the key from request bodies with `.get("key", "")`. Empty
  string is now treated identically to `None`.

- **Queue: `JobPolicy.from_json` rejects `bool` for `int` fields**
  (#475 (4)). Innocuous in practice (`True == 1`) but unprincipled.

## [1.4.0a5] — 2026-05-21

Fifth alpha on the 1.4.0 line. Closes out the durable job queue feature
arc (#308): a3 shipped the foundation (#445), a4 shipped scheduling +
operator surface (#446), and a5 ships the production-readiness layer —
per-function retry config + idempotency keys. The 1.4.0a6 release that
follows picks up the correctness follow-ups the tester filed against
a5 (#474 timeout retry race, #475 validation gaps) before 1.4.0 stable
cuts.

### Added

- **Durable job queue — per-function tuning + idempotency** (#308 part 3 / #447):
  the last queue piece before 1.4.0 stable. `@register` now accepts
  `max_attempts`, `backoff` (exponential/linear/fixed), `backoff_base`,
  and `timeout` — captured into a per-job `policy_json` snapshot at
  enqueue time so changes to the decorator don't retroactively affect
  in-flight jobs. `enqueue(..., idempotency_key="…")` dedupes against
  any existing `pending`/`running`/`done` row with the same
  `function_ref` + key (failed/cancelled rows can be re-enqueued — keys
  don't immortalise failures). Migration `_008` adds `policy_json` and
  `idempotency_key` columns + a `(function_ref, idempotency_key)`
  index. Worker uses the per-job policy for backoff math and
  max-attempts. Timeouts use a thread + join with timeout; document
  the "Python can't actually kill the thread, but the row gets
  marked failed" caveat so operators aren't surprised.

## [1.4.0a4] — 2026-05-21

Fourth alpha on the 1.4.0 line. Second half of the durable job queue
work — the **operator surface**. a3 (#445) shipped enqueue + retry-on-
failure; a4 ships scheduling (`run_after`), per-job intervention
(`retry` / `cancel` / `purge`), and a paginated admin dashboard at
`/auth/admin/jobs`. CLI + MCP + HTML surfaces all share the same
operations layer (`parbaked.queue.{retry_job, cancel_job, purge_jobs}`)
so the three-surface parity discipline holds. a5 (#447, per-function
retry config + idempotency keys + dashboard action buttons) is the
final piece.

### Added

- **Durable job queue — visibility + scheduling** (#308 part 2 / #446):
  building on the a3 foundation (#445). New `run_after=` kwarg on
  `enqueue()` schedules a job for future execution (the worker filter
  picks it up the first poll after the timestamp). New
  `cancelled` terminal status with `parbaked jobs cancel <id>` /
  `tool_jobs_cancel` for stopping a pending job before the worker
  claims it. `parbaked jobs retry <id>` / `tool_jobs_retry` resets a
  terminal-status job to `pending` with a fresh attempt budget.
  `parbaked jobs purge [--status …] [--older-than 7d]` /
  `tool_jobs_purge` deletes old terminal rows so the table stays
  bounded. Admin dashboard at `/auth/admin/jobs` (HTML page, CSRF-
  gated like the rest of the admin tree) gives operators a paginated
  view of the queue with status filtering. Per-function retry config
  + idempotency keys land in a5 (#447).

### Changed

- **Internal refactor: kernel route prefix consolidation (#877).** The
  kernel route prefix tuples — previously duplicated across
  `_reserved_paths.py` (`/auth/`, `/admin/api/`), `content_type_guard.py`
  (same), and `body_limit.py` (`/auth/`, `/admin/` — broader, by
  design) — now live in a single source-of-truth module
  `parbaked/_kernel_routes.py` exposing
  `get_reserved_route_prefixes()` (narrow surface) and
  `get_kernel_owned_prefixes()` (broad surface, superset). Every
  consumer's runtime behaviour is byte-identical pre- and
  post-consolidation; only the source of truth moves. Closes the
  drift surface TESTER a32 Phase 7 pen-test flagged: a future
  kernel-route addition (say, `/auth2/`) now needs to be added in
  one place, not three. A regression test pins the superset
  invariant and per-consumer wiring.

### Security

### Fixed

## [1.4.0a3] — 2026-05-21

Third alpha on the 1.4.0 line. Single marquee drop: the foundation of
the durable + retrying job processor (#308 part 1 / #445) — the first
half of the answer to "what should I use when `BackgroundTasks` isn't
enough?". Survives process restart, retries on failure with
exponential backoff, single-instance by design (eject is the
multi-instance upgrade path). Scheduling and per-function retry config
land in a4 (#446) and a5 (#447).

### Added

- **Durable + retrying background job queue** (#308 part 1 / #445):
  consumer functions decorated with `@parbaked.queue.register` can be
  `enqueue(fn, **kwargs)`-ed from anywhere. The worker thread started by
  `create_app()` polls the SQLite-backed `_parbaked_jobs` table on a
  2-second cadence, retries failed jobs up to 3 times with exponential
  backoff (2 / 4 / 8 seconds), and survives a process restart so a
  webhook send that crashed mid-flight resumes on the next boot.
  Distinct from `BackgroundTasks` (in-memory, fire-and-forget, no
  retries, no durability): use `BackgroundTasks` for sub-second
  post-response work where loss-on-crash is acceptable; use the
  durable queue for webhooks to third-party APIs, multi-second work,
  or anything that *must* complete. Inspect via `parbaked jobs list
  [--json]` (CLI) or the new `tool_jobs_list` (MCP). Scheduling
  (`run_after`), admin-dashboard visibility, and per-function retry
  config are out of scope here — they land in #446 (a4) and #447 (a5).
  Added `_parbaked_jobs` to `_PARBAKED_OWNED_TABLES` so the off-boarding
  archive contract covers it; migration `_006_jobs` creates the table
  on existing v1.4-pre-a3 DBs and is a no-op on fresh DBs (where
  `create_all` already planted the table from the `JobRecord` model).

### Changed

### Security

### Fixed

## [1.4.0a2] — 2026-05-21

Second alpha on the 1.4.0 line. Three feature drops + a docs / process
batch. Highlights:

- **JSON+Bearer admin API** (#359) — programmatic approve / reject /
  list / show / reset-password against `/admin/api/*`. Third leg of
  the CLI / MCP / HTTP triad. The reset-password route is on a
  separate tighter rate-limit bucket
  (`ratelimit_admin_reset`, default 10/hour) than the rest of the
  admin API (`ratelimit_admin_login`, default 5/minute) because the
  response body returns a full account-takeover URL.
- **Frontend pre-flight before `fly deploy`** (#407) — runs
  `npm run build` locally so build errors surface in ~5s instead of
  30-60s into the Docker upload. Lives in the operations layer so
  the MCP `tool_deploy` and CLI `parbaked deploy` exercise the same
  check (a #450-review-caught surface drift; pre-fix, MCP skipped the
  preflight entirely).
- **Internal helper consolidation** (#428) — `_port_in_use` + the
  `sys.path` autoload scaffolding moved to single shared locations
  (`parbaked._net`, `parbaked._path_utils`). Pure refactor.
- **AGENTS.md versioning policy** (#449) — codifies the
  deprecation-cycle semver parbaked has been operating under
  implicitly, with the `LoginResponse.token` arc as the worked
  example.
- **README lede rewrite** (#455) — pain-removal framing, drops the
  "Python Pocketbase" lede that subordinated parbaked's brand.

No breaking changes vs `1.4.0a1`. Two-alpha-test cycle expected before
1.4.0 stable; the larger 1.4 items still to come (#308 durable jobs,
refactor cluster #425/#426/#427) land in subsequent alphas.

### Added
- **`parbaked deploy` runs a local frontend-build pre-flight** (#407):
  before invoking `fly deploy`, parbaked now runs the consumer's
  `npm run build` (or whichever `build` script `web/package.json`
  declares) locally — catching `web/index.html` reference errors,
  Vite config breakage, and missing-bundle issues before the
  multi-minute Docker image upload starts. Skipped automatically
  when there's no `web/` dir; `--skip-frontend-preflight` for the
  "built on another machine" case (or when using pnpm/yarn/bun with
  no `npm` on PATH — the production build still runs through the
  Dockerfile build stage). Pre-flight is idempotent: re-runs only if
  the build output is older than any source file. Lives in the
  operations layer (`parbaked.operations.deploy.frontend_preflight`)
  so the MCP `tool_deploy` and the CLI `parbaked deploy` exercise the
  exact same check — no surface drift.

- **AGENTS.md "Versioning policy" section** (#449): codifies the
  deprecation-cycle semver parbaked has been operating under
  implicitly — patch upgrades are safe, minor upgrades may remove
  anything deprecated for a full patch cycle, post-releases are
  metadata-only per PEP 440. Lists what counts as public surface
  (HTTP routes, JSON response shapes, top-level Python symbols, CLI
  + MCP tool surfaces, kernel mental model, eject archive shape, DB
  schema for parbaked-owned tables) and what explicitly isn't
  (leading-underscore modules, `parbaked.cli._console`-style internal
  helpers under public-namespace-looking paths). Cross-links to
  `docs/data-format-guarantees.md` for the data-side equivalent.
  Worked example points at the `LoginResponse.token` → `access_token`
  arc already in this changelog (#358 → #366 → #369) — the mistake
  (#358 dropped the field outright), the reversal (#366 re-added it
  as a deprecated alias documented "removed in 1.4.0"), the patch
  carry (1.3.1 / 1.3.2), and the eventual drop (#369, 1.4.0a1's
  marquee `feat!:`). The motivation for writing this down was
  consumers being ambushed by the 1.4.0a1 drop despite the full
  patch-line notice; the policy now makes that notice the explicit
  contract rather than implicit precedent.

- **JSON+Bearer admin API at `/admin/api/*`** (#359): programmatic
  approve / reject / list / show / reset-password without going
  through the CSRF-gated HTML form posts or shelling out to the CLI.
  Same operations layer (`parbaked.operations.users`) as the CLI and
  MCP surfaces — three-surface parity. Bearer auth + admin check on
  every endpoint; 401 unauth / 403 non-admin / 422 malformed body.
  Bearer-flow uses the same admin-session JWT the cookie carries
  and shares the cookie's revocation table (`_parbaked_admin_revocations`),
  so a cookie-flow logout immediately invalidates the matching Bearer.
  Consumer `hooks.py` fires on approve / reject (matching CLI #332
  + MCP #356). Rate-limit asymmetry: approve / reject / list / show
  share `ratelimit_admin_login` (default 5/minute), but
  `POST /reset-password` is on the tighter new
  `ratelimit_admin_reset` knob (default 10/hour) because the
  response body carries a full-account-takeover URL. Useful for:
  ChatOps / Slack bot integrations, ops dashboards in another
  service, terraform-style provisioning.

### Changed
- **README lede rewritten — pain-removal framing, no "Pocketbase" reference**
  (#455): the v1.3.0 "Python Pocketbase" positioning (#323) was useful
  SEO-wise but technically inaccurate (parbaked is FastAPI-native, no
  realtime, no file storage — different product shape) and subordinated
  the project's brand. New lede describes what parbaked saves you
  from writing instead of what it's "like." Pocketbase comparison
  preserved as a bottom-of-README FAQ entry for search intent.

- **Internal helper consolidation** (#428): small helpers duplicated
  across modules (port probe, `sys.path` scaffolding for consumer
  autoload) moved to single shared locations. `_port_in_use` lifted
  from `parbaked.cli.ops` + `parbaked.mcp.server` into
  `parbaked._net.port_in_use(host, port)`; the MCP module keeps a
  thin one-arg wrapper for back-compat with existing
  test-monkeypatch shapes. `sys.path` mutation in
  `_autoload_consumer_models` / `_autoload_consumer_hooks` extracted
  to `parbaked._path_utils.ensure_project_root_importable`. One
  subtle pre-existing divergence surfaced: the models-autoload
  branch inserted the un-resolved cwd while the hooks-autoload
  branch resolved first — the shared helper now resolves on both
  paths (matches what hooks already did and what #409 documents);
  the models branch removes the resolved path on exit so the change
  stays internal to the function. Behaviour unchanged; no public-API
  surface affected. Pure refactor — closes the duplication audit
  from the v1.3 cleanup pass.

### Security

### Fixed

## [1.4.0a1] — 2026-05-20

First alpha on the 1.4.0 line. Marquee item is the **breaking change**
that justifies the minor bump — drops the deprecated `token` alias on
`/auth/login` that's been carried through the entire 1.3.x line. Plus
two small additions: a `/health` endpoint with DB ping for fly's
`[checks]` block, and a docs recipe for cookie-based sessions for
consumers who need stronger XSS resistance than the default
JWT-in-`localStorage` shape.

Two-alpha-test cycle expected before 1.4.0 stable; the bigger 1.4
items (#359 admin JSON API, #308 durable jobs, refactor cluster
#425–#428) land in subsequent alphas.

### Added
- **`/health` endpoint with DB ping** (#419, originally #272 item 3):
  unauthenticated, rate-limit-exempt liveness probe for load
  balancers and uptime monitors. Returns `{"status": "ok", "db":
  "ok"}` (HTTP 200) on success; `{"status": "fail", "db": "fail",
  "error": "..."}` (HTTP 503) when the DB ping fails. Fly's
  default `[checks]` block can point at it. The route uses
  `SELECT 1` — sub-millisecond on SQLite, no schema dependencies.

- **AGENTS.md "Cookie-session escape hatch" recipe** (#420): for
  consumers who need HttpOnly cookie auth instead of the default
  JWT-in-localStorage. Documents the trade-off (why localStorage is
  the default for PoCs), the checklist for switching, and the
  concrete swap recipe — two Starlette middlewares on top of the
  existing kernel auth: `CookieIssuingMiddleware` intercepts the
  `/auth/login` response and re-emits the JWT as an HttpOnly
  cookie (the `/auth/*` subtree is reserved, so a `routes/` file
  can't shadow the login endpoint), and `CookieToBearerMiddleware`
  copies the cookie into `Authorization: Bearer …` on inbound
  requests so the kernel's existing `current_user` dependency
  works without changes — no custom dep, no JWT-decode
  duplication, the kernel's secret loading and `revoked_at` /
  401-vs-403 logic stays in one place. Frontend changes and the
  CSRF tax that comes with it are covered, pointing at the
  existing `_mint_csrf` / `_check_csrf` / `_set_csrf_cookie`
  helpers in `src/parbaked/admin.py` (the admin dashboard already
  uses double-submit cookies) rather than introducing new
  primitives.

### Changed
- **Breaking (`/auth/login`): the `token` alias on `LoginResponse`
  is removed** (#369): v1.3.0a7's OAuth2-shaped response (#358)
  shipped with `access_token` as the canonical field; v1.3.0's
  #366 follow-up re-added `token` as a deprecated alias for
  back-compat (parbaked's own fairshare/fairshare2/starter all
  read `data.token`). The 1.3.x line carried the alias for a full
  patch cycle (1.3.0 → 1.3.2) so every consumer had time to
  migrate. 1.4.0 drops it. Migration recipe (same as #358's): any
  client reading `data.token` becomes `data.access_token`;
  consumers gain `token_type` (always `"Bearer"`) and
  `expires_in` (seconds, derived from `config.jwt_expiry_days`)
  if they hadn't already migrated.

### Security

### Fixed

## [1.3.2.post1] — 2026-05-20

Metadata-only post-release. No code changes; same wheel artifacts as 1.3.2.

### Changed

- **PyPI `Development Status` classifier** bumped from `3 - Alpha` to
  `4 - Beta` (#439). Unchanged since parbaked 0.4.0; misleading after
  three stable releases (1.3.0, 1.3.1, 1.3.2), the published
  off-boarding contract, and 145+ tracked issues. Matches what
  FastAPI / SQLModel / typer / uvicorn / httpx declare. Holding off
  `5 - Production/Stable` until the v1.4 / v1.5 kernel + MCP API
  surface stops moving.

## [1.3.2] — 2026-05-20

First stable cut of the 1.3.2 patch line. Two-alpha cycle (`1.3.2a1`
→ `1.3.2a2`) closed: six fixes across security, public-DoS levers,
MCP tool hardening, and process hardening. The `1.3.2a*` sections
below preserve the per-alpha detail.

### Launch highlights since 1.3.1

- **`#424` admin JTI revocation persistence** (a2, security): the
  in-memory revocation set lost its state on every parbaked restart
  — a stolen cookie was re-usable for up to 12 hours after the
  legitimate logout if the process restarted in that window. Now
  backed by a `_parbaked_admin_revocations` SQLite table.
- **`#414` / `#430` public-API DoS levers closed** (a1 + a2): lone
  surrogates and non-finite floats in JSON bodies on `/auth/*`
  used to crash with HTTP 500 + traceback. Both classes now return
  422 via a sanitizing `RequestValidationError` handler.
- **`#415` / `#416` MCP tool hardening** (a1): `tool_add_model`
  refuses to append a duplicate class; `tool_add_route` rejects
  `/`, `/index`-style mounts, and any path that would crash the
  next `parbaked dev` boot. Both used to silently corrupt the
  project, then surface as cryptic boot errors.
- **`#397` destructive-call audit** (a2, process): AST-time test
  asserts every `shutil.rmtree` / `os.unlink` / `Path.unlink` in
  `src/parbaked/cli/` or `src/parbaked/operations/` carries a
  `# safety: ...` comment naming the guard. Belt-and-braces
  defence against the #389 / #402 data-loss class.

### Open follow-ups for 1.4 / post-1.4

- **#369** drop `token` alias on `LoginResponse` (1.4.0, breaking).
- **#359** JSON+Bearer admin API (1.4 candidate).
- **#308** durable + retrying job processor (1.4 / later).
- **#407** `parbaked deploy` local pre-flight against the frontend
  build (DX enhancement).
- **#419** `/health` with DB ping.
- **#420** docs: cookie-session escape-hatch recipe.
- **#425** / **#426** / **#427** / **#428** refactor cluster (split
  big files, service-layer decoupling, operations/ consistency).
- **#321** screencast (non-code).
- **#320** Register parbaked in MCP directories (external).
- **#375** workflow_dispatch tag flow (post-1.4 release-engineering).

## [1.3.2a2] — 2026-05-20

Second alpha on the 1.3.2 patch line. Three fixes filed by regression
testing against 1.3.2a1, plus the destructive-call audit rule that
closes the loop on the #389 / #402 data-loss class:

- **#424 → #433** (security): admin JTI revocations now persist to a
  new `_parbaked_admin_revocations` SQLite table — previously the set
  was in-memory only, so a stolen-cookie attacker could re-use the
  cookie for up to 12 hours after the operator's logout if parbaked
  restarted in that window.
- **#430 → #431**: lone-surrogate's sibling — `NaN` / `Infinity` /
  `-Infinity` in JSON bodies on `/auth/*` now return 422 instead of
  500. Same handler-chain bug class as #414.
- **#397 → #432**: process-hardening — a CI-time audit walks the AST
  under `cli/` and `operations/`, asserts every destructive
  filesystem call has a `# safety: ...` comment naming the guard.
  Catches the #389-class data-loss pattern before it reaches main.

### Added

- **CI-time audit: destructive calls in CLI/operations require a
  safety comment** (#397, process hardening from #389 / #402): a
  new test in `tests/test_destructive_calls_audit.py` walks the
  AST of every `.py` file under `src/parbaked/cli/` and
  `src/parbaked/operations/`, finds calls to `shutil.rmtree`,
  `os.unlink`, `os.remove`, and `Path.unlink`, and asserts each
  has a `# safety: ...` comment within 3 lines above naming the
  guard (sentinel / lifetime / confirm / sandbox). Mechanical
  reviewer that catches the #389-class data-loss bug pattern
  (the bug lives in the *absence* of a guard, not the presence
  of bad code, so static review alone doesn't reliably catch it).
  Devin still does the semantic review; this is the static-check
  belt-and-braces layer.

### Changed

### Security

- **Admin JTI revocations now persist across process restarts**
  (#424): the logout-revocation set lived in module-local memory,
  so a parbaked restart (deploy, machine cycle, OS reboot) cleared
  it — a previously-stolen cookie became valid again for up to 12
  hours after the legitimate operator's logout. Now mirrors the
  `_parbaked_admin_signin_nonce` precedent: revocations land in a
  new `_parbaked_admin_revocations` SQLite table, GC'd on every
  lookup once `exp` has passed. Same sub-millisecond lookup cost
  on the per-request hot path.

### Fixed
- **Non-finite floats in `/auth/*` JSON bodies return 422 instead of
  500** (#430, same class as #414): a payload like `{"name": NaN, ...}`
  reached pydantic (Python's stdlib `json` parser accepts `NaN` /
  `Infinity` / `-Infinity` by default), pydantic echoed the float back
  in `exc.errors()["input"]`, and FastAPI's `JSONResponse` then tripped
  the stdlib encoder's `allow_nan=False` enforcement — 500 + traceback
  on every request. Public DoS lever identical to #414. The sanitizing
  `RequestValidationError` handler from #414 now substitutes non-finite
  floats with `null` before render, alongside the existing surrogate
  scrub.

## [1.3.2a1] — 2026-05-20

First alpha on the 1.3.2 patch line. Three bug fixes filed by the
deep-regression session against 1.3.1a5 (carried into 1.3.1 stable):

- **#414 → #423**: lone-surrogate JSON bodies on `/auth/*` return
  422 instead of 500 (public DoS lever closed; security-adjacent).
- **#415 → #422**: MCP `tool_add_model` refuses to append a
  duplicate class to `models.py` instead of silently corrupting
  the next `parbaked dev` boot.
- **#416 → #421**: MCP `tool_add_route` rejects `path='/'`,
  `/index`-style mounts, and `//` collapsing paths before they
  produce a route file that crashes boot.

Two Devin-review rounds caught real defects in the first-pass
fixes (`/index` bypassed the root-path check via the autoloader's
trailing-`index` stripping, and the surrogate-scrub used
`encode-replace` substituting `?` rather than the documented U+FFFD)
— both resolved before merge.

### Fixed
- **MCP `tool_add_model` refuses to append a duplicate class to
  `models.py`** (#415): calling `tool_add_model(name="Note", ...)`
  twice used to silently append a second `class Note(SQLModel, ...):`
  block. The next `parbaked dev` boot crashed with SQLAlchemy's
  class-registry collision error. Now the second call returns
  `{"ok": False, "error": "models.py already defines a class named
  'Note'. ..."}` and leaves the file untouched. Mirrors the AST-walk
  precedent set by #301 for import deduplication.

- **MCP `tool_add_route` rejects `path='/'` and `/index`-style mounts** (#416): the autoloader strips trailing `index` from filenames, so `/index` → `routes/index.py` would mount at `/` with both prefix and path empty (the same crash the `/` rejection prevents); `/api/index` claimed `/api/index` but actually mounted at `/api`. Now both are rejected up front with a clear "pick a different leaf name" message. `/`, `//`, non-identifier segments still rejected as before.
- **Lone surrogates in `/auth/*` JSON bodies return 422 instead of 500** (#414): a name or password containing a lone Unicode surrogate used to crash with `UnicodeEncodeError: surrogates not allowed` inside FastAPI's default `RequestValidationError` handler — pydantic echoed the bad input back inside `exc.errors()`, FastAPI handed that to `JSONResponse`, and Starlette's renderer couldn't UTF-8-encode it. Result: HTTP 500 + traceback in logs on every request — public DoS lever. Now caught by two layers: a pydantic `field_validator` on every user-controlled `str` field rejects the request with a 422 + clear "lone surrogate" message, and a sanitizing `RequestValidationError` handler scrubs surrogates with U+FFFD (`ï¿½`) before any response renders. Covers signup, login, password-reset, email-change.

## [1.3.1.post1] — 2026-05-20

Doc-only post-release. No code changes; same wheel artifacts as 1.3.1.

### Fixed
- **README links resolve when rendered on PyPI**: the `LICENSE`,
  `docs/data-format-guarantees.md`, `CHANGELOG.md`, and `AGENTS.md`
  links were relative paths, which 404 on PyPI (it renders the README
  text but doesn't serve the repo tree). All file-target links now
  point at absolute `https://github.com/saml7n/parbaked/blob/main/...`
  URLs. In-page anchors (`#admin-auth`) stay as-is — they work in
  both GitHub and PyPI rendering.

## [1.3.1] — 2026-05-20

First stable cut of the 1.3.1 patch line. Five-alpha cycle (`1.3.1a1`
→ `1.3.1a5`) closed: 15+ PRs across CLI polish, security hardening,
and data-loss prevention. The `1.3.1a*` sections below preserve the
per-alpha detail.

### Launch highlights since 1.3.0

- **`#318` CLI Unix-convention sweep — closed across a1+a2**:
  `-h` shortcut for `--help`, `--install-completion` /
  `--show-completion` (a1), `--json` output on `users list`,
  `users show`, `status`, `email setup status`, `deploy status` (a1
  + a2), `parbaked completions <shell>` subcommand (a1),
  `--quiet/-q` / `--verbose/-v` global verbosity flags with
  log-level propagation to `dev` / `tunnel` / `logs` (a2 + a3),
  `parbaked version --json` (a3).
- **`#335` friendly `parbaked.toml` parse error** (a1).
- **`#360` `x-ratelimit-policy` response header** (a1).
- **`#361` starter `models.py` user-extension pointer** (a1).
- **`#387` `--quiet/-v` propagate to dev banner + uvicorn +
  `parbaked.runtime` logger** (a3) — fix for the a2 regression.
- **`#389` / `#402` `parbaked new --force` data-loss class bug**
  (a3 + a4): two iterations to land a safe `--force`. Final shape:
  no `shutil.rmtree` anywhere in the `new` code path; per-file
  overwrites from the scaffold template manifest only; user-added
  files survive.
- **`#390` `admin reset-password` requires `parbaked.toml`** (a3) —
  no more secrets written to arbitrary shells.
- **`#391` `--port` range validated before `connect_ex`** (a3).
- **`#392` `--install-completion` auto-detects from `$SHELL`** (a3).
- **`#393` `--quiet --verbose` mutex on eager-callback + combined
  short-flag paths** (a3 + a4).
- **`#403` CSV cell sanitization in eject (OWASP CSV Injection)**
  (a4, security).
- **`#408` `parbaked dev` loads `.env` into `os.environ` before
  exec** (a5) — `@webhook(secret=os.environ[...])` and similar
  module-level patterns work.
- **`#409` CLI / MCP `hooks.py` autoload puts project root on
  `sys.path`** (a5) — `from utils import slack_ping` inside hook
  bodies resolves at fire time.

### Process improvements landed alongside the release

- **`#322`'s pytest gate in `release.yml`** and the four-file
  lockstep test (`tests/test_release_consistency.py`) caught
  several version-drift attempts mid-cycle.
- **`#367`'s branch-protection ruleset** (active since 1.3.0) made
  every version bump go through a PR with CI + Devin review.
- **`#368`'s `SECURITY.md` + private-vuln reporting** active for
  the line — the #403 CSV-injection finding came in via the
  intended channel.

### Open follow-ups for 1.4 / post-1.4

- **#369** drop `token` alias on `LoginResponse` (1.4.0, breaking).
- **#359** JSON+Bearer admin API (1.4 candidate).
- **#308** durable + retrying job processor (1.4 / later).
- **#397** destructive-call audit rule (process hardening).
- **#407** `parbaked deploy` local pre-flight against the frontend
  build (DX enhancement).
- **#321** 60-second demo screencast (non-code).
- **#320** Register parbaked in MCP directories (external).
- **#375** workflow_dispatch tag flow (post-1.4 release-engineering).

## [1.3.1a5] — 2026-05-20

Fifth alpha on the 1.3.1 patch line. Two DX/regression fixes against
1.3.1a4:

- **#408 → #411**: `parbaked dev` now loads `.env` into `os.environ`
  before exec'ing the uvicorn child, so module-level
  `os.environ[...]` reads in consumer routes / webhooks (e.g.
  `@webhook(secret=os.environ["WEBHOOK_SECRET"])`,
  `sentry_sdk.init(dsn=os.environ["SENTRY_DSN"])`) see the values.
  Env > .env precedence preserved — pre-set env values are never
  clobbered.
- **#409 → #412**: CLI / MCP `hooks.py` autoload puts the project
  root on `sys.path` so `hooks.py` bodies can import sibling modules
  (`from utils import slack_ping`) — the common pattern that
  silently no-op'd in a4 because the loader resolved `hooks.py` via
  `spec_from_file_location` but transitive imports inside hook
  callables still went through `sys.path`.

### Fixed
- **CLI / MCP `hooks.py` autoload now puts the project root on
  `sys.path` so consumer hooks can import sibling modules** (#409,
  incomplete #332 / #356 fix): the `load_consumer_hooks` helper added
  in #332 / #356 loaded `<cwd>/hooks.py` via
  `importlib.util.spec_from_file_location`, but never put the project
  root on `sys.path` — so a `hooks.py` whose body did
  `from models import Link` or `from utils import slack_ping` (a very
  common pattern: the hook delegates to a project-root helper module)
  failed `ModuleNotFoundError` *inside* `Hooks.fire`'s exception
  swallow. The CLI printed `✓ approved` and the MCP tool returned
  `ok=True changed=True`; the hook's side effects silently never
  happened. The HTTP path was unaffected because uvicorn already has
  cwd on `sys.path`. The autoload now adds `project_root` to `sys.path`
  on first call (idempotent on repeated calls) so every surface — HTTP,
  CLI, MCP — resolves consumer-side sibling imports identically.

- **`parbaked dev` loads `.env` into `os.environ` before exec'ing the
  uvicorn child** (#408): the consumer's `routes/` and `webhooks/`
  modules read env vars at module import time
  (`@webhook(secret=os.environ["WEBHOOK_SECRET"])`,
  `sentry_sdk.init(dsn=os.environ["SENTRY_DSN"])`, etc.) but the
  pydantic-settings `.env` load only populated the config object,
  not `os.environ` — so common patterns crashed at boot. Now the
  CLI parses `.env` and seeds `os.environ` before exec, with `env >
  .env` precedence (pre-set env values are never clobbered by file
  values). Same load runs in the uvicorn child env composition.

## [1.3.1a4] — 2026-05-20

Fourth alpha on the 1.3.1 patch line. Three fixes against 1.3.1a3
regressions found by deep regression testing:

- **#402 → #406**: `parbaked new --force` no longer rmtree's
  user-added files inside a scaffold (second iteration of the #389
  data-loss fix). The directory wipe is gone entirely; `--force`
  now overwrites only files in the scaffold template manifest, so
  hand-edited modules, notes, and scratch dirs survive.
- **#403 → #405**: CSV-cell sanitization in `parbaked eject`'s
  users.csv against OWASP formula injection (security). Public
  `/auth/signup` was the attacker entry point.
- **#401 → #404**: `--quiet --verbose` mutex now applies to
  eager-callback paths (`--version`, `--install-completion`,
  `--show-completion`) and to combined short flags (`-qv`, `-vq`).

Three Devin-review rounds caught real defects in the initial fixes
that the in-flight tests missed (combined `-qv` short-flag bypass,
numeric corruption from the safe-cell helper, Decimal-not-an-int
subclass) — all resolved before merge.

### Security
- **`parbaked eject` users.csv now safe to open in spreadsheet apps**
  (#403, OWASP CSV Injection): a user signing up via the public
  `/auth/signup` endpoint with a name like
  `=HYPERLINK("http://evil.example.com")` would write that string
  verbatim into the eject-emitted `users.csv`. Opening the file in
  Excel / LibreOffice Calc / Google Sheets executed the formula,
  enabling drive-by hits on the operator's machine. Every cell the
  eject writer emits is now prefixed with `'` when it starts with a
  formula-trigger character (`=`, `+`, `-`, `@`, `\t`, `\r`) — the
  standard OWASP-recommended mitigation. The apostrophe is consumed
  by the spreadsheet app (renders as text only) and a future restore
  pipeline strips it on read.

### Fixed
- **`parbaked new --force` no longer rmtree's user-added files inside
  a parbaked scaffold** (#402, second iteration of #389): the #396
  fix protected non-scaffold dirs but kept the `shutil.rmtree(target)`
  call for the parbaked-scaffold branch — so `parbaked new <existing>
  --force` still wiped any my-notes.md, scratch/, or hand-edited
  files inside the project that weren't in the scaffold template
  manifest. Now `--force` is non-destructive at the directory level:
  it walks the template manifest and overwrites scaffold-owned files
  in place (parbaked.toml, models.py, hooks.py, etc.). Anything the
  user has added survives. The rmtree is gone from the `new` code
  path entirely; the operator can still `rm -rf` manually if they
  want a clean slate.
- **`--quiet --verbose` mutex now applies to eager-callback paths too**
  (#401, second iteration of #393 part 1): the #384 mutex check sat
  in the root callback body, which means eager option callbacks like
  `--version` / `--install-completion` short-circuited it. So
  `parbaked --quiet --verbose --version` printed the version with
  both flags accepted, despite the help text claim. The check moved
  to a pre-`app()` argv scan that fires before any eager callback.
  Combined short forms (`-qv`, `-vq`) also trip the mutex.

## [1.3.1a3] — 2026-05-20

Third alpha on the 1.3.1 patch line. **Pure bug-fix release**: closes
six regressions and rough edges found in 1.3.1a2. The headline fix is
**#389** — `parbaked new --force` no longer rmtree's arbitrary
directories (data-loss class bug). Other fixes round out the
verbosity-propagation regression introduced in a2 (#387), add a
project-context guard on `admin reset-password` (#390), validate
`--port` ranges before the connect_ex probe (#391), auto-detect
`$SHELL` for completion install (#392), and tighten three polish items
under #393 (--version --json, leading-hyphen project-name guard, plus
the already-fixed mutex). Also opened the follow-up #397 to harden the
review pipeline against this class of data-loss bug going forward.

### Fixed
- **`parbaked admin reset-password` requires `parbaked.toml`** (#390):
  previously the command ran in any directory, silently creating a
  `.parbaked.json` with a fresh admin password wherever cwd happened
  to be. Now it refuses with the same `No parbaked.toml in this
  directory` error every other long-running command uses (`dev`,
  `init`, `deploy`, etc.) — no more secrets written into arbitrary
  shells.
- **`parbaked dev --port` validates range before the port-in-use
  check** (#391): previously, an out-of-range value (`--port 99999`,
  `--port -5`) dumped a raw `OverflowError` stack from the
  `socket.connect_ex` call inside `_port_in_use`, exposing internal
  source lines. Now ports outside 1-65535 are rejected at argv-parse
  time with a clean message; same validation applied to every
  parbaked subcommand that takes a `--port` flag.
- **`parbaked new --force` no longer rmtree's arbitrary directories**
  (#389): the v1.3.1a2 implementation called `shutil.rmtree` on the
  target whenever `--force` was set, silently wiping any user files
  that happened to be at the path. Now `--force` is gated by the same
  sentinel-or-force model `parbaked eject` uses (#290): it only deletes
  directories that contain a `parbaked.toml` (i.e. the path is owned
  by a previous scaffold). Empty / non-existent paths are scaffolded
  into directly. Non-scaffold directories with user files are refused
  with a clear error pointing the operator at manual cleanup. No more
  silent data loss from a wrong-tool moment.

- **`parbaked --install-completion` / `--show-completion` auto-detect
  shell from `$SHELL`** (#392): the flags shipped in #376 leaked
  typer's internal `None` value when `$SHELL` couldn't be mapped to a
  canonical key (e.g. `/bin/zsh` vs. `zsh`). Now they basename
  `$SHELL` and map to bash/zsh/fish/powershell; if auto-detect fails,
  the error message points the user at the explicit
  `parbaked completions <shell>` subcommand added in #381.
- **`--quiet/-q` + `--verbose/-v` now fully propagate to long-running
  commands** (#387, fix for #384 regression): the flags shipped in
  v1.3.1a2 muted the parbaked CLI's own `info()` helpers but didn't
  reach the `parbaked dev` boot banner, the uvicorn child's INFO log
  stream, or the `parbaked.runtime` logger — so `parbaked --quiet dev`
  still emitted 6+ lines per restart. Now `dev` skips the banner under
  `--quiet`, passes `--log-level=warning` to uvicorn, and lowers the
  `parbaked.runtime` logger level. Symmetric `--log-level=debug` +
  DEBUG logger on `--verbose`. `parbaked logs` and `parbaked tunnel`
  honour the same quieting where they have their own wrapper output.
- **`parbaked version --json`** (#393 part 2): mirrors the JSON
  envelope pattern from `parbaked status --json` (#383) / `email
  setup status --json` (#385) / `deploy status --json` (#385) —
  emits `{"ok": true, "parbaked_version": "...", "python_version":
  "...", "install_path": "..."}` for shell pipelines and CI / agent
  consumers that want to verify the install structurally rather than
  parsing the human-readable `parbaked --version` string.
- **`parbaked new -leading-hyphen` now emits a clear rules-cite**
  (#393 part 3): typer/click parsed the leading-hyphen token as the
  short flag `-l`, so the error was the cryptic `No such option
  '-l'.` instead of the project-name rules. A pre-flight argv check
  fires before typer dispatches and emits the same lowercase /
  leading-letter rules `_validate_app_name` would, plus a POSIX `--`
  separator hint (`parbaked new -- '-leading-hyphen'`) for operators
  who really wanted to pass the name literally.

## [1.3.1a2] — 2026-05-20

Second alpha on the 1.3.1 patch line. Three PRs land here, all
advancing the #318 CLI Unix-convention sweep toward closure: structured
JSON output on the last three `status` surfaces, plus the global
verbosity flags. After this alpha, only the empty-list-to-stderr
cosmetic remains under #318.

### Added
- **`--quiet/-q` and `--verbose/-v` global CLI flags** (#318 partial):
  the de-facto Unix convention for log-level control on every CLI
  (git, docker, fly, uv) now works on parbaked too. `-q` suppresses
  INFO-level output; `-v` enables DEBUG-level. Mutually exclusive.
  Default verbosity unchanged.
- **`--json` output on `parbaked email setup status` and
  `parbaked deploy status`** (#318 partial): mirrors the MCP
  `tool_email_setup_status` and `tool_deploy_status` envelope shapes
  (`{"ok": true, ...}` success, `{"ok": false, "error": "..."}` to
  stderr for failure). Together with the `--quiet/-v` flags, these
  close the final non-trivial surgical items under #318 — only the
  empty-list-to-stderr cosmetic stays open.

## [1.3.1a1] — 2026-05-20

First alpha on the 1.3.1 patch line. Six PRs land here, closing #335,
#360, and #361 and partially advancing the #318 CLI Unix-convention
sweep (three sub-PRs: `-h` + `--install-completion`, `--json` on
`users list/show`, and `parbaked completions <shell>` subcommand). See
per-issue detail in the lists below.

### Added
- **`-h` shortcut for `--help`** (#318 partial): the de-facto Unix
  convention (git, docker, fly, uv, gh) now works on parbaked too —
  `parbaked -h`, `parbaked users -h`, etc.
- **Shell-completion install: `parbaked --install-completion`**
  (#318 partial): generates and installs bash / zsh / fish /
  powershell completion scripts. `--show-completion` prints to
  stdout for manual install. Typer ships this for free; we just
  hadn't enabled the flag.
- **`x-ratelimit-policy` response header on rate-limited endpoints**
  (#360): the existing slowapi-attached `x-ratelimit-limit` header
  reports count without the window, so `20/hour` (~20 requests
  total) and `10/minute` (~600/hour) look almost identical from
  headers. Every rate-limited endpoint now also returns
  `x-ratelimit-policy: <count>/<window>` so consumers can interpret
  the count correctly. Tracks the IETF RateLimit-Policy draft naming.
  Unrate-limited endpoints don't get the header.
- **`parbaked completions <shell>`** subcommand (#318 partial): prints
  the bash/zsh/fish/powershell completion script to stdout, matching
  the `docker completion`, `gh completion`, `fly completion`
  convention. Internally wraps the same typer engine as the
  `--show-completion` flag added in #376 — the subcommand exists
  because it's the discoverable surface (auto-complete itself works
  fine without it, but the install instructions are easier to follow
  when there's a named verb). The `--json` output on `parbaked status`
  / `email setup status` / `deploy status` and the `--quiet/-v`
  verbosity flag from #318 stay open for a follow-up.
- **`--json` output on `parbaked users list` and `parbaked users show`**
  (#318 partial): mirrors the data the MCP `tool_users_list` /
  `tool_users_show` already return — success responses wrap the payload
  as `{"ok": true, "users": [...]}` / `{"ok": true, "user": {...}}` and
  the user-not-found error path emits
  `{"ok": false, "error": "no user with email ..."}` to stderr, so the
  CLI and MCP surfaces are interchangeable byte-for-byte and a consumer
  branching on `payload["ok"]` works against either. Shell pipelines:
  `parbaked users list --json | jq '.users[] | select(.status=="pending")'`.
  ANSI styling is stripped in JSON mode. `parbaked status`,
  `parbaked email setup status`, and `parbaked deploy status` — also
  called out in #318 — stay open for a follow-up.
- **`--json` output on `parbaked status`** (#318 partial): mirrors the
  MCP `tool_status` envelope (`{"ok": true, ...}` for success,
  `{"ok": false, "error": "..."}` to stderr for failure) so shell
  pipelines and agents that don't speak MCP can read parbaked deploy /
  runtime state structurally. ANSI styling stripped in JSON mode.
  `parbaked email setup status` and `parbaked deploy status` from #318
  stay open for a follow-up.

### Changed
- **Starter `models.py` calls out the user-extension pattern inline**
  (#361): the scaffold's docstring + example now state up front that
  parbaked owns the `users` table and that extra per-user fields
  should live in a related table keyed on `users.id`. Previously this
  was documented only at AGENTS.md:179 — a dev who landed in
  `models.py` first might try to edit the vendored `User` model or
  drop parbaked thinking it didn't support custom user data.

### Fixed

- **Invalid `parbaked.toml` shows a clean error, not a tomllib stack
  trace** (#335): a broken `parbaked.toml` previously dumped the raw
  `tomllib.TOMLDecodeError` traceback (4 frames deep into the stdlib
  parser), making it look like a parbaked bug rather than a config
  typo. The loader now catches the error and surfaces a `Failed to
  parse parbaked.toml: ...` message in the same shape as the existing
  `hooks.py` / `models.py` import-error messages — same DX as the
  rest of the autoload surface.

## [1.3.0] — 2026-05-19

The first stable cut of the v1.3 line, closing out the alpha cycle that
started with 1.3.0a1. The headline shifts since 1.2.0 — refer to the
`### Added` / `### Changed` / `### Fixed` lists below (and the earlier
`1.3.0a*` sections) for the per-issue detail:

- **Security hardening cluster** — MCP RCE / path-traversal / scaffold-
  escape blocks (#149, #151, #152), production-safety tripwire refuses to
  boot on auto-generated secrets in prod (#195), security-headers
  middleware (#200), JWT email/name claim cleanup (#198), admin-signin
  one-shot via DB-backed nonce rotation (#205), per-route admin-login
  rate limit, body-size cap, route-shadow detection.
- **GDPR self-service** — `DELETE /auth/me` for soft-delete + erasure
  (#275) and `POST /auth/me/email` + verify-the-new-inbox round-trip for
  rectification (#282).
- **Admin auth in email mode** — mode-conditional magic-link admin login
  (#130 / #180), so the deployed admin no longer needs a shared password.
- **Kernel-runtime mental model** — `parbaked.toml` + `routes/` autoload
  + `models.py` + `hooks.py` autoload are the kernel-runtime contract
  (#288, #302), with the boot banner reporting what got autoloaded (#306).
- **Webhooks** — first-class `@parbaked.webhook(...)` decorator + HMAC
  `verify_hmac()` helper, `routes/webhooks/` convention (#273).
- **`BackgroundTasks` re-exported** from `parbaked` top-level so async
  side-effects don't need a deep FastAPI import (#274).
- **MCP tier-1 + tier-2 tools** — `status`, `users_show`, `users_reject`,
  `users_issue_reset`, `admin_signin`, `eject`, plus `add_model` (#279,
  #280, #283, #285), starter ships `[mcp]` extra (#187).
- **Deploy-engineering polish** — `parbaked init` onboarding wizard
  (#284), `push-secrets` rename + tops-up missing parbaked secrets,
  globally-unique fly machine name (`<base>-<5char>` slug persisted to
  state) so common project names don't collide.

### Added
- **`SECURITY.md` + GitHub private vulnerability reporting** (#368):
  the repo now ships a security policy at the root and exposes the
  "Report a vulnerability" button on the GitHub Security tab.
  Reporters get a private channel into a GitHub Security Advisory
  rather than filing a public issue. Scope statement makes the
  framework-vs-consumer-app boundary explicit: a SQL-injectable
  consumer route is the consumer's bug; auth-bypass / privilege-
  escalation / RCE / path-traversal in the kernel surface is in
  scope. The private-vulnerability-reporting toggle is enabled in
  the repo settings as a one-time admin action — that's a repo
  configuration, not a code change, so it isn't in this commit.

### Changed
- **Docs: 1.3.0 stable positioning pass** (#323): the README headline is
  now "The Python Pocketbase for invite-only apps" (vs the prior
  "par-baked starter for FastAPI PoCs" pun) and the quickstart command
  is `uv tool install parbaked` with no `--prerelease=allow` flag — the
  stable channel is the default install path. AGENTS.md gains a
  pinned-at-top "What parbaked is / isn't" block so an agent or
  evaluator-in-IDE knows in the first screen whether parbaked fits the
  app they're building (invite-only Python, single-instance, SQLite-
  scale) — saving a wrong-tool migration later for B2B SaaS,
  public-signup consumer apps, or anything that needs Postgres.

### Fixed
- **Release pipeline hardened with a pytest gate + four-file lockstep
  check** (#322): the v1.3.0a7 ship-with-red-tests incident exposed two
  process gaps — version-bump commits going direct to `main` (no PR/CI)
  and `release.yml` publishing without running the test suite first.
  Branch protection (#367) now blocks direct pushes; this change adds
  the second-layer gate: `release.yml` runs `pytest tests/ -q` before
  the build/publish steps, so a tag pointing at red commits refuses to
  publish. The new `tests/test_release_consistency.py` asserts that
  `pyproject.toml` version, `__version__`, every
  `examples/*/pyproject.toml` pin, and a matching `## [version]`
  CHANGELOG heading all move in lockstep, failing loudly the moment
  any of the four drifts.
- **`/auth/login` re-exposes `token` as a deprecated alias for
  `access_token`** (#366): v1.3.0a7's #358 swap was implemented as a hard
  rename with no back-compat — every consumer reading `data.token`
  (including parbaked's own pre-a7 starter) silently broke on upgrade
  (login succeeded, `data.token` returned undefined, no session
  established). `LoginResponse` now serialises both fields: new
  consumers read `data.access_token` (OAuth2-conformant), old consumers
  reading `data.token` keep working unchanged. The alias will be
  dropped in parbaked 1.4.0 — track via the follow-up issue.
- **`examples/*/pyproject.toml` re-pinned to `1.3.0a7`** (release
  hygiene): the v1.3.0a7 cut bumped `parbaked.__version__` but missed
  the in-tree example projects, which still pinned `parbaked==1.3.0a6`.
  `tests/test_examples.py` (the lockstep check) went red on `main` for
  every PR opened against it. Two process gaps caused this to ship: the
  release commit went direct to `main` with no PR — so CI never ran on
  it — and `release.yml` builds + publishes without running the test
  suite. Examples bumped here; CHANGELOG note kept so the gap is in the
  record. Process fixes (PR-gated version bumps + a `pytest` step in
  `release.yml`) tracked separately.
- **`test_dev_*` tests no longer fail when the dev machine actually has
  port 8000 listening** (release hygiene): the happy-path test_dev_*
  cases relied on `socket.socket.connect_ex` reporting "port free" at
  test time. If a stale `parbaked dev` (or anything else) was holding
  port 8000 locally, `_port_in_use` returned True for real, the lsof
  code path fired, and the fake `subprocess.run` stub crashed on the
  unexpected `capture_output=True` kwarg. Tests now patch
  `parbaked.cli.ops.socket.socket` to a free-port stub by default (via
  an autouse fixture in `test_cli_ops.py` and an inline patch in
  `test_cli.py`); the two tests that exercise the friendly-error path
  still override with `_fake_socket(0)`.

## [1.3.0a7] — 2026-05-19

### Added
- **Duplicate signup re-sends the verify link to pending users**
  (#314): under #179 a duplicate-email signup returned the same
  `201 + email_sent: true` response shape as a fresh signup
  (anti-enumeration) but never actually sent another verify mail. The
  legitimate "I forgot I'd signed up, retry, see 'Check your inbox'
  with nothing arriving" user was stuck. Email-mode duplicate signups
  against a still-`pending` + unverified account now re-mint the
  verify token and queue the send via the same `BackgroundTasks` path
  the fresh-signup branch uses — turning the no-enumeration wart into
  a feature. The response shape stays byte-identical (no
  `email_resent` flag, which would re-introduce enumeration). Resends
  are gated on `status == pending AND email_verified_at IS None`:
  active and rejected accounts never get a re-mail, and
  `pending`-but-already-verified users (waiting on admin approval)
  don't either. The send rides the existing signup rate limit
  (5/min default). The audit log records the new
  `signup.duplicate_suppressed` reasons `pre_check_pending_resend` /
  `race_pending_resend` so admins can see when a resend actually
  fired vs. the no-op case. Out of scope for this change: the active-
  user "you already have an account" recovery email and the rejected-
  user copy variants the issue describes — they keep the same no-send
  no-enumeration behaviour the post-#179 code shipped with.
- **`parbaked --version` / `-V` flag** (#317): the de-facto Unix
  convention (git, python, node, uv, ruff, …) now works on parbaked too.
  Prints `parbaked <version>` and exits 0. The existing
  `parbaked version` subcommand stays as-is for backwards compatibility
  and is free to grow extra context (python version, install path) later.
  An AI agent or human reading `parbaked --help` will now discover the
  flag under root-level Options without falling back to grepping for a
  hidden subcommand.
- **Boot banner reports what got autoloaded** (#306): a new
  "Discovered:" block lists the number of consumer tables in
  `models.py`, the hook callbacks picked up from `hooks.py`, and the
  route file count with per-subdirectory breakdown (e.g.
  `routes 5 (/api × 3, /webhooks × 2)`). The block is suppressed when
  nothing autoloaded so fresh `parbaked new` projects stay as terse as
  before. Collapses the "did my hook actually wire up?" and "did my
  webhook get mounted?" debugging loops into a glance at the banner.

### Changed
- **Breaking (`/auth/login`):** the login response now follows OAuth 2.0
  (RFC 6749 §5.1) instead of parbaked's non-standard `{"token": "...",
  "user": {...}}` shape (#358). The new body is
  `{"access_token": "...", "token_type": "Bearer", "expires_in": <seconds>,
  "user": {...}}`. The bare credential is still a JWT and is still sent
  as `Authorization: Bearer <…>` — only the field name moved. The starter
  `web/index.html`, the React `frontend/LoginForm.tsx` `onSuccess`
  payload, and every internal test fixture have been updated in lockstep.
  Migration recipe: every consumer reading `data.token` becomes
  `data.access_token`; consumers also gain `token_type` (always
  `"Bearer"`) and `expires_in` (seconds, derived from
  `config.jwt_expiry_days`) — use the latter to schedule a refresh
  instead of decoding the JWT `exp` claim. No back-compat alias is
  shipped: parbaked has zero users on the prior shape, so a clean break
  is cheaper than a deprecation window. The benefit is that any
  OAuth2-shaped client library (httpx-oauth, authlib, requests-oauthlib,
  fastapi-users' `OAuth2PasswordBearer`, …) now speaks to parbaked
  out of the box — the bug that motivated this was an E2E test harness
  on fairshare2 (1.3.0a6) reaching for `access_token` first and failing
  with `KeyError`.
- **Kernel-rendered HTML now matches the starter aesthetic** (#294):
  the password-reset form, admin-approve confirmation page, magic-link
  signin landing, and verify-email confirmation page all use the same
  `system-ui, -apple-system, sans-serif` font, `#111` body text,
  `#b00` error red, and `#111` button as `web/index.html`. A user
  clicking a magic link in their inbox no longer lands on a visibly
  different-looking page from the one they signed up on.

### Fixed
- **MCP `users_approve` / `users_reject` fire consumer hooks** (#356):
  #332 fixed the CLI surface to autoload `hooks.py` so manual
  `parbaked users approve` invocations fired the consumer's `on_approve`
  — but the parallel MCP path (`tool_users_approve` /
  `tool_users_reject`) was missed and kept passing an empty `Hooks()`.
  An agent calling the MCP tool from Claude Desktop / Cursor silently
  dropped the consumer's lifecycle callback (analytics, Slack pings,
  side-table provisioning), while the same operation from the admin UI
  or CLI fired it correctly — a confusing surface-specific divergence
  on parbaked's headline agent-native interface. The `_load_consumer_hooks`
  helper from #332 has been lifted to `parbaked.hooks.load_consumer_hooks`
  so both surfaces share one implementation and a future MCP-or-CLI
  hook addition can't drift again by construction. Lazy-imports
  `parbaked.runtime` so `parbaked mcp` boot still avoids the FastAPI
  cost when no tool needs it.
- **`parbaked new` honours git-URL install when pinning scaffolded
  dependencies** (#355): when the parbaked CLI itself was installed
  from a git URL (e.g. `uv tool install parbaked[mcp] @
  git+https://github.com/saml7n/parbaked.git@main`), `parbaked new`
  used to write `parbaked[mcp]==<self-version>` into the scaffolded
  `pyproject.toml` regardless — so the consumer's project venv
  silently pulled parbaked from PyPI even though the CLI was N
  commits ahead. Users testing pre-release fixes on `main` got a
  confusing half-and-half experience: new CLI flags worked
  (CLI-on-`main`), but the banner / runtime behaviour came from the
  named PyPI version. The scaffolder now reads parbaked's PEP 610
  `direct_url.json`; if a `vcs_info` block is present it pins the
  scaffolded project to the same git URL + resolved commit SHA, so
  `parbaked dev` after `parbaked new` runs the same code the CLI
  came from. PyPI installs (no `direct_url.json`) and editable
  installs (`dir_info` block) continue to pin to the PyPI version.
- **URL-minting CLI commands honour `parbaked dev --port`** (#333):
  `parbaked admin signin`, `parbaked users issue-reset`, and their MCP
  siblings used to hard-code `config.app_url` (default
  `http://localhost:8000`), so running `parbaked dev --port 8765` in one
  shell and `parbaked admin signin` in another printed a magic link
  that 404'd. `parbaked dev` now writes its pid + bound port to
  `.parbaked/dev_port` on startup; the URL-minting commands read it and
  substitute the actual port. An explicit `PARBAKED_APP_URL` (env /
  `.env` / `parbaked.toml`) still wins; a SIGKILL'd dev leaves a stale
  file behind that the read side ignores via a `os.kill(pid, 0)`
  liveness check. Same auto-detect now seeds `parbaked tunnel`'s default
  port so `parbaked dev --port 8765` + `parbaked tunnel` in another
  shell tunnels the right server without re-passing `--port`.
- **`parbaked eject` works on a freshly-scaffolded never-booted project** (#349):
  `parbaked new x && cd x && parbaked eject` used to crash with
  `sqlite3.OperationalError: no such table: users` because the DB file
  didn't exist yet — parbaked's migrations only ran on first
  `create_app()`. Eject now probes for the `users` table and runs
  `apply_migrations` on-demand when the parbaked-owned schema is
  missing, so scaffold-then-eject works end-to-end without booting the
  dev server. Already-booted DBs skip the step, preserving the #287
  contract that consumer tables declared but not yet materialised are
  warned about, not silently created. The parbaked-owned-schema
  parallel to the #302 consumer-models autoload.
- **`parbaked dev` diagnoses port-in-use before uvicorn boots** (#315):
  the old behaviour was uvicorn launching, failing with a bare
  `[Errno 48] Address already in use`, then dumping a Python traceback
  plus a `coroutine 'Server.serve' was never awaited` warning — three
  screens of noise that named no recovery path. The CLI now probes the
  bind port with `socket.connect_ex` and, when something's listening,
  identifies the holder via `lsof` (best-effort) and prints a friendly
  `✗ Port 8000 is already in use by Python (pid 4823). Stop it with:
  kill 4823 / Or pick a different port: parbaked dev --port 8001`
  before exiting 1. When `lsof` is missing (minimal Linux images,
  Windows) the message still fires without the PID details.
- **MCP `add_model` writes a `models.py` that boots** (#301): the
  prior string-match check for "is `from sqlmodel ...` already in
  this file?" matched the commented-out example block in the starter
  template, so a fresh project's first `tool_add_model` call produced
  a `class Foo(SQLModel, ...)` referencing names that were never
  imported. The dev server's reload then crashed with `NameError:
  name 'SQLModel' is not defined`. Detection now walks the AST
  instead — comments don't count, and the tool inserts only the
  imports the rendered class actually needs (no `UUID` for
  `per_user=False` tables, no duplicates on the second call). The
  generated source is compile-checked via `ast.parse` before writing;
  on a malformed result the tool returns `{"ok": False, ...}` rather
  than a "success" lie.
- **Eject CLI now exports consumer tables** (#302): `parbaked eject`
  (and `tool_eject`) autoload `models.py` so the consumer's
  SQLModel-defined tables make it into `schema.sql` and `data/`. The
  #287 internal logic was correct but only fired when `create_app()`
  had pre-imported `models.py`; CLI/MCP entry-points went straight to
  `eject()` and silently dropped the consumer's actual data. A broken
  `models.py` now warns instead of crashing the framework-tables
  export.
- **Starter inline auth errors no longer render `[object Object]`** (#303):
  FastAPI returns a `422 Unprocessable Content` with an array-shaped
  `detail` body for pydantic validation failures (e.g. an invalid signup
  email). The pre-fix signup/login handlers assigned that array straight
  into `textContent`, stringifying it to the literal `[object Object]`.
  A small `formatDetail` helper now joins the per-field `.msg` values so
  the user sees the actual validation copy ("value is not a valid email
  address: …"). String-shaped `detail` from parbaked's own 400s still
  renders verbatim.
- **SPA fallback no longer rewrites `/favicon.ico` (or any static-
  asset request) to `index.html`** (#304). The fallback that makes
  `/dashboard/settings` serve the SPA's `index.html` was also catching
  `/favicon.ico`, `/robots.txt`, `/apple-touch-icon.png`, etc., handing
  the browser 10KB of HTML labelled `text/html` in place of the asset
  it asked for. The browser silently failed to render HTML as a
  favicon — no console error, just a broken tab icon and `favicon.ico
  → text/html` in the Network tab. The runtime now skips the SPA
  fallback for any path ending in a non-`.html` file extension; paths
  with no extension (real client-side routes like `/profile`) still
  fall back to `index.html`.
- **SPA fallback no longer hides typo'd backend routes behind
  `index.html`** (#331). The Accept-header gate from #132 caught the
  JSON-explicit case (`Accept: application/json`) and the static-asset
  gate from #304 caught the `/favicon.ico` case, but a browser
  (`Accept: text/html,…`) hitting a typo'd `/auth/loginz`, `/api/userz`,
  or `/webhooks/missing` still got a 200 + SPA shell. That's the wider
  form of #132 — a JSON consumer or agent debugging an API endpoint
  sees "request succeeded" with a webpage as the body. The SPA
  fallback now also refuses to rewrite 404s under the documented
  backend prefixes (`/auth/`, `/api/`, `/webhooks/`) and the
  parbaked-owned `/health` route, so consumers and agents get the
  natural FastAPI `{"detail":"Not Found"}` JSON they expect. Real
  client-side routes (`/dashboard/settings`, anything outside the
  reserved set) still fall back to `index.html`.
- **`POST /auth/me/email` no longer lies about a verify email in
  dashboard-only mode** (#305): in no-email mode (neither `resend_key`
  nor `admin_email` configured) the endpoint used to return
  `{"status": "verify_sent", ...}` — but no email transport existed, so
  the verify link only landed on the dev server's stdout, not the
  user's inbox. The endpoint now refuses with `409 Conflict` and a
  clear pointer to the admin path (`parbaked users` CLI / direct row
  edit). Unlike forgot-password, email-change has no honest fallback:
  the verify-the-new-inbox proof IS the flow. Existing email-mode
  behaviour is unchanged.

## [1.3.0a6] — 2026-05-19

GDPR + safety release. Headline:

- **GDPR self-service** (#275): `DELETE /auth/me` soft-deletes the
  current user (scrubs email + name, poisons hash, revokes JWTs,
  fires new `on_delete` hook), `POST /auth/me/email` + verify
  changes email with a verify-the-new-inbox round-trip.
- **Safer eject** (#290): `parbaked eject` no longer `shutil.rmtree`s
  user-supplied paths. Refuses non-empty dirs unless the MANIFEST
  sentinel proves it's a prior eject or `--force` is passed. Bounded
  stale-CSV sweep when overwriting.
- **Eject exports consumer tables** (#287): the export now includes
  every consumer-defined table from `models.py`, not just parbaked-
  owned ones. The "walk away with your data" promise is real now.
- **Hooks autoload** (#288): drop a `hooks.py` at the project root
  and `parbaked dev` picks it up. Was previously documented but
  unreachable from the kernel-runtime entry point.
- **MCP tier-1 + tier-2** (#279, #280): added `status`, `users_show`,
  `users_reject`, `users_issue_reset`, `admin_signin`, `eject` tools,
  plus `add_model(per_user=False)`. Critical eject-cwd data-loss
  vector caught by Devin Review (#285).
- **Webhooks** (#273): new `parbaked.webhook(...)` decorator +
  `verify_hmac()` helper, `routes/webhooks/` auto-discovery, GitHub
  and Stripe examples.
- **Background work** (#274): `BackgroundTasks` re-exported from
  `parbaked` top-level; AGENTS.md grew a "Background work" section.
- **Realtime docs** (#278): SSE-is-the-supported-path, WebSockets-
  need-eject — documented in AGENTS.md.
- **Wizard persists secrets** (#284): `parbaked init` now writes
  generated `PARBAKED_JWT_SECRET` / `PARBAKED_APPROVAL_TOKEN_SECRET`
  / `PARBAKED_ADMIN_PASSWORD` to `.parbaked.json` so the operator
  can read the admin password without `fly ssh`.

### Changed
- **Breaking (eject):** `parbaked eject` no longer runs `shutil.rmtree`
  on the output directory. It refuses to write into a non-empty
  directory unless either (a) the directory already contains a
  `MANIFEST.md` whose first line starts with `# parbaked-export` —
  proving it's a prior eject the caller intends to overwrite — or (b)
  the caller passes `--force` (CLI) / `force=True` (Python API / MCP
  `tool_eject`). When the gate passes, files are overwritten by name;
  a bounded sweep deletes stale `data/<old-table>.csv` files listed in
  the prior `MANIFEST.md` but absent from the new export (bounded to
  `data/`, never anything outside it). Hand-written sidecar files in
  the export directory survive every re-eject.

  The default happy path — `parbaked eject` against the conventional
  `parbaked-export/` — keeps working without `--force` because the
  sentinel is detected. The new `parbaked.exceptions.EjectError`
  (subclass of `ParbakedError`) is raised when the gate refuses.

  **Migration:** Callers that depended on the old behaviour (passing an
  arbitrary non-empty path expecting `rmtree` to wipe it) must now pass
  `force=True` / `--force` explicitly, or `rmtree` the destination
  themselves before invoking eject. The first-line sentinel of every
  `MANIFEST.md` is now `# parbaked-export (v1)` (was `# parbaked export
  manifest`) — any external tooling parsing the manifest header should
  match the `# parbaked-export` prefix rather than the full string.
  Closes #290.

### Added
- `hooks.py` auto-discovery — drop a `hooks.py` at the project root
  (sibling of `models.py`) with module-level `on_signup` / `on_verify` /
  `on_approve` / `on_reject` / `on_delete` callables and `create_app()`
  wires them into the active `Parbaked` instance. Previously lifecycle
  hooks were documented but unreachable from `parbaked dev`, since
  `parbaked dev` invokes `create_app()` with no kwargs and the only API
  for passing hooks was `create_app(on_signup=...)`. Mirrors the
  existing `models.py` autoload contract: missing file is a silent
  no-op; broken file (syntax error / ImportError) aborts boot with a
  diagnostic naming the file; non-callable hook symbols log a WARNING
  and skip. Explicit `create_app(on_signup=...)` kwargs still win for
  test fixtures and advanced wiring. Starter scaffold ships a
  commented-out `hooks.py`. Closes #288.
- `DELETE /auth/me` — soft-delete the current user (GDPR Article 17,
  right to erasure). Scrubs the parbaked-owned `users` row (`email` →
  `deleted-{uuid}@parbaked.invalid`, `name` → `""`, `password_hash` →
  poisoned), flips `status` to `rejected`, sets `revoked_at` so
  outstanding JWTs are killed. UUID is preserved so consumer tables
  keyed on `users.id` don't orphan. New `on_delete: UserCallback` hook
  on `Hooks` / `create_app` for consumers to cascade their own tables.
  Emits a `user.deleted` audit event. See `AGENTS.md` "GDPR account
  self-service" for the consumer-table contract. Closes #275.
- `POST /auth/me/email` + `GET /auth/me/email/verify/{token}` — change
  the authenticated user's email (GDPR Article 16, right to
  rectification). Mints a verify link bound to the user's current
  `password_hash`, sends it to the **new** address (GDPR-correct: prove
  inbox access before we move the account), and only swaps on click.
  On verify the old email gets a courtesy "your email was changed"
  notice and outstanding JWTs are revoked. Audit events
  `user.email_change.request`, `user.email_change.fail`,
  `user.email_changed`. Closes #275.

### Fixed
- `parbaked init` now writes generated secrets (`PARBAKED_JWT_SECRET`,
  `PARBAKED_APPROVAL_TOKEN_SECRET`, `PARBAKED_ADMIN_PASSWORD`) to
  `.parbaked.json` (chmod 600) at the project root after pushing them
  to fly. Pre-fix the wizard generated and pushed but never persisted
  locally, so the operator had no way to read the admin password short
  of `fly ssh`. The post-deploy output now echoes the generated admin
  password too. `.env`-sourced values are NOT mirrored (single source
  of truth stays in `.env`); pre-existing `.parbaked.json` contents are
  preserved (merge, not overwrite). #284.
- `parbaked eject` now exports consumer-defined tables (the ones from
  the project's `models.py`) alongside parbaked-owned tables. Pre-fix
  the export contained only `users.csv` + `_parbaked_schema_version.csv`
  — a marginalia app's `highlights`, a fairshare app's `expenses`, etc.
  were silently dropped, breaking the "walk away with your data"
  off-boarding promise. The new `_PARBAKED_OWNED_TABLES` frozenset is
  the single source of truth for parbaked-vs-consumer; everything else
  in `SQLModel.metadata.tables` that exists in the live DB gets a CSV
  and a `CREATE TABLE` in `schema.sql` (SQLite dialect). MANIFEST.md
  splits parbaked-owned vs consumer sections explicitly. Tables
  declared in metadata but not yet materialised in the DB are skipped
  with a warning rather than crashing the export. #287.

## [1.3.0a5] — 2026-05-19

This release bundles ~25 PRs landed since 1.3.0a3 (1.3.0a4 was a stale
intermediate tag). Highlights:

- **Security**: per-response CSP nonce for inline scripts (#262);
  admin signin tokens are now genuinely one-shot via DB-backed nonce
  rotation (#205); signup no longer leaks account existence via
  response shape, timing, transport-result flag, or no-email-mode
  flag (#179, 5 Devin rounds); module-level bcrypt-on-import removed
  (#261).
- **Architecture**: orchestration lifted from route handlers into
  `auth/service.py` (#227); new `parbaked/operations/` package so
  HTTP / CLI / MCP stop sharing logic by coincidence (#228); MCP
  TOOLS dedup'd into single source of truth (#263); single-instance
  contract documented in AGENTS.md (#230).
- **Deploy**: generated Dockerfile actually builds — corrected uv
  image tag, fixed invalid `--frozen` on `uv pip install`, new
  `.dockerignore` so host `.venv/` doesn't clobber container's (#247).
- **CLI**: rich-based output (#221); friendly errors for malformed
  toml + onboarding preconditions on logs/secrets/destroy (#193);
  `parbaked dev --tunnel` bundled cloudflared flow (#212).
- **Polish**: 8-item code-smell sweep (#219); polish bundles 2-4
  (#178, #188, #206, #212).

### Security
- `/auth/signup` and `POST /auth/reset/{token}` reject passwords whose
  UTF-8 encoding exceeds 72 bytes (bcrypt's hard input cap) with HTTP
  422 instead of silently truncating the tail. Closes part of #167.
- New `BodySizeLimitMiddleware` caps every incoming request body at 8KB
  (`Content-Length` based, returns 413). parbaked's biggest legit
  payload is the magic-link claim body — well under 1KB — so the cap
  has no impact on real traffic. Closes part of #167.
- `POST /auth/admin/login` now has its own per-route rate limit
  (`ratelimit_admin_login`, default `5/minute`) so the global cap
  (100/minute) can no longer be used to brute-force the admin password.
  Closes part of #167.

### Fixed
- Starter `web/index.html` signup + login forms now carry the standard
  `autocomplete=` hints (`name`, `email`, `new-password`, `username`,
  `current-password`) so 1Password / Bitwarden / Apple Keychain and the
  browser's own "save password?" prompt fire reliably. Part of #225.
- Failed signup / login responses (4xx) no longer leave an unhandled
  promise rejection in the starter SPA — both handlers catch the
  non-`ok` branch explicitly and surface the server detail inline, so
  a typo'd password no longer prints a red `[ERROR]` in DevTools.
  Part of #225.
- `verify.fail` audit event is now actually emitted on bad/expired verify
  tokens (the docs promised it but the code only logged at `logger.info`).
  Closes #157.
- `parbaked mcp` now prints a friendly install hint and exits 1 when the
  optional `mcp` extra isn't installed, instead of dumping a raw Python
  traceback. Closes #187.
- MCP server now reports the parbaked version (e.g. `1.3.0a3`) on the
  Initialize handshake, not the underlying mcp SDK's version. Closes #187.
- Welcome/approve-confirmation emails no longer point at a non-existent
  `/login` route in kernel-runtime starters. The default `login_path`
  is now `/` (the starter's HTML page with the login form), matching
  what users actually see. Override via `PARBAKED_LOGIN_PATH` if your
  app has a dedicated login page. Closes #166.
- `parbaked users issue-reset` now warns to stderr (with the exact
  base URL it's about to mint) whenever `PARBAKED_APP_URL` is unset in
  the CLI's process environment. Previously, running the CLI in one
  shell while `parbaked dev --port 8765` ran in another silently baked
  the default `http://localhost:8000` into the link — and the link
  404'd. The CLI now nudges the operator to set `PARBAKED_APP_URL`
  before re-running. Closes #182.
- Starter `web/index.html` now exposes a "Forgot password?" affordance
  beneath the login form that POSTs to `/auth/forgot-password`. A user
  who forgets their password no longer needs to know the endpoint
  exists. Closes #171.
- Frontend mount now logs a `WARNING` (not silent `DEBUG`) when
  `[frontend] source_dir` exists but contains no `index.html`, so a
  vibe-coder who emptied `web/` by accident sees the misconfig at boot
  instead of chasing a phantom 404. Closes #171.
- Admin dashboard rejected-users table now shows a `Rejected at` column
  populated from `revoked_at` (the timestamp `reject` actually sets),
  instead of `Approved` populated from `approved_at` (which was either
  null or a stale pre-reject value). Closes #220.

### Added
- New `parbaked.webhook(secret_env, signature_header, ...)` route
  decorator + `parbaked.verify_hmac(...)` helper for HMAC-verified
  service-to-service callbacks (GitHub, Stripe, Twilio, …). Constant-time
  compare via stdlib `hmac.compare_digest`, optional replay-window check,
  401-on-mismatch with `{"detail": "invalid signature"}`. Handlers go in
  `routes/webhooks/` by convention (e.g. `routes/webhooks/github.py` →
  `/webhooks/github`). No external crypto dependency. Closes #273.
- `parbaked.email` logger now emits a one-shot `INFO` line on boot
  whenever Resend is the active transport
  (`Resend transport active, sending from <addr>`). The banner already
  showed this visually; the log line is what `fly logs | grep resend`
  hits when an operator's verifying that a freshly-set
  `PARBAKED_RESEND_KEY` actually took effect. Part of #225.
- Boot banner's `Email out:` line now flags the sandbox sender
  explicitly when `PARBAKED_MAIL_FROM` is unset
  (`Resend → onboarding@resend.dev (sandbox sender)`), so an operator
  who skipped domain verification realises mail is going from
  Resend's shared address. Part of #225.

### Changed
- `create_app()` disables FastAPI's auto-generated `/docs` (Swagger UI)
  and `/redoc` endpoints when `env=production`. `/openapi.json` is still
  reachable in both envs — the OpenAPI contract is the API contract. The
  HTML explorers leak the full route surface to anonymous viewers, so
  they're dev-only. Part of #220.
- `docs/data-format-guarantees.md`: the audit-event list now matches what
  the code emits — `password_reset.requested` corrected to
  `password_reset.request` (the docs had a trailing "d" that never
  shipped) and `password_reset.fail` added. Closes #157.
- Starter scaffold now pins `parbaked[mcp]==<self-version>` so a freshly
  scaffolded project can run `parbaked mcp` out-of-the-box without an
  extra install step. Closes #187.
- `ParbakedConfig.login_path` default changed from `/login` to `/`
  (see Fixed/#166). If you were relying on the old default — e.g. a
  custom frontend that does serve a page at `/login` — set
  `PARBAKED_LOGIN_PATH=/login` to keep the previous behaviour.
- Starter `web/index.html` now carries an inline comment flagging that
  the session JWT lives in `localStorage` (XSS-stealable) and pointing
  at the httponly-cookie escape hatch for higher-stakes PoCs. No
  behaviour change — informed consent only. Closes #171.

## [1.3.0a3] — 2026-05-18

### Changed
- Scaffolder pins `parbaked==<self-version>` in the generated project so
  the Dockerfile installs the same parbaked version that scaffolded it.
- `parbaked new` runs `uv sync`; `parbaked dev` prefers `uv run uvicorn`.
- README rewritten around `parbaked init`.

### Fixed
- Pending-state UI copy (no admin path, no dev-server text leaking into
  user-facing pages).
- Random `<base>-<5char>` fly app slug persisted to state — survives
  redeploys instead of generating a fresh slug each time.
- `Admin user: admin` dropped from the boot banner.

Ships #127.

## [1.3.0a2] — 2026-05-18

### Added
- Public `parbaked.get_session` FastAPI dependency — replaces the deep
  import / build-your-own-engine anti-patterns in consumer apps.

### Fixed
- Consumer `models.py` tables auto-create on boot (autoload before
  `create_all`, plus a safety-net `create_all` after route discovery).
  Closes #122.

### Changed
- `AGENTS.md` public-API table updated to reflect the new
  `get_session` export.

Ships #125.

## [1.3.0a1] — 2026-05-18

First v1.3 pre-release. Stable v1.3.0 cuts after the alpha shakes out.

### Added
- `[frontend]` config block + multi-stage Dockerfile + runtime mount
  for the SPA assets (#115).
- Starter ships a `web/index.html` placeholder so a freshly-scaffolded
  project has a visible frontend out of the box (#116).

### Changed
- `parbaked destroy` prompt polish (#117). Underlying command shipped
  in v1.2 via #113.

### Migration from 1.2

Zero-change — absent `[frontend]` block leaves today's backend-only
behaviour intact. To exercise the new placeholder, add a `[frontend]`
block to `parbaked.toml` and a `web/` directory.

## [1.2.0] — 2026-05-18

### Removed
- **Google OAuth removed entirely** — `google_client_id` /
  `google_client_secret` config fields, the `parbaked.auth.google`
  module, and the `User.google_sub` column reference (#109). v1.1 DBs
  keep `google_sub` as an orphaned unused column per the
  [forward-only schema contract](docs/data-format-guarantees.md);
  parbaked does not issue destructive `DROP COLUMN` migrations.

### Fixed
- `parbaked new --deploy` wizard: `fly launch` was writing `fly.toml`
  at root and short-circuiting parbaked's deploy generator. The wizard
  now uses `fly apps create` (#110).
- `parbaked new --deploy` wizard: skipped `fly secrets` when no `.env`
  existed, which production-safety (#40) then rejected on every fresh
  deploy. The wizard now generates / reuses parbaked secrets and
  pushes them via `fly secrets set` (#111).

### Migration from 1.1

- If you have a v1.1 DB with `google_sub` populated, the column stays
  on the row — parbaked just stops reading it. No data loss; no
  destructive migration. Drop the column manually if you want
  (`ALTER TABLE users DROP COLUMN google_sub` on SQLite ≥3.35).
- Strip `google_client_id` / `google_client_secret` from your
  `parbaked.toml` — they're no longer valid config keys.

## [1.1.0] — 2026-05-18

### Added
- **`parbaked new --deploy` onboarding wizard (#105, closes #82)** —
  collapses the 6-command first-deploy path to a single command.
- **`parbaked mcp` server (#107, closes #81)** — AI tool surface for
  Claude / Cursor / Codex. Install with `pip install 'parbaked[mcp]'`.

## [1.0.0] — 2026-05-18

The v1.0 kernel reshape. Library mode gone, kernel runtime the only
path, persistence on by default, off-boarding contract published.

### Added
- `create_app()` is now the only public entry point — formalized as
  the v1.0-stable kernel entry (#50).
- `parbaked new` scaffolder is kernel-style: no `main.py`, no
  `Dockerfile`, no Jinja templates in the consumer project (#49).
- `parbaked deploy` generates `Dockerfile` + `fly.toml` from
  `parbaked.toml` with a volume mount for SQLite persistence (#48,
  #59).
- `parbaked eject` — the off-boarding contract (#60). Produces an
  archive with the SQLite DB, a `MANIFEST.md`, the generated
  `Dockerfile` / `fly.toml`, and the `parbaked.toml` snapshot.
- `docs/data-format-guarantees.md` — the stability commitment (#61).
- Dashboard-only no-email mode (#74).

### Removed (breaking)
- `from parbaked import Parbaked` — use `create_app()`.
- Legacy `DATABASE_URL` env var — `PARBAKED_DATABASE_URL` is the only
  name.
- `parbaked dev`'s `main:app` fallback — `parbaked dev` errors when
  `parbaked.toml` is missing.
- Consumer-side `main.py` / `Dockerfile` / Jinja templates from
  `parbaked new`.

### Migration from 0.x

There is no automated migration tool (#53 closed as not-planned — zero
existing users to bridge). If you were on a 0.x branch, re-scaffold
with `parbaked new` and copy your custom routes / models across.
