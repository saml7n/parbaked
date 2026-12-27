# parbaked — agent guide

You're an AI coding agent (Claude Code, Cursor, Aider, …) and a developer has asked you to add signup + admin approval to their app. parbaked is a kernel-style framework: scaffold once, drop routes in `routes/`, ship to fly. Read this. It's everything you need.

## What parbaked is

parbaked is for **invite-only Python apps with a small known audience**. Specifically: PoCs, internal tools, agent-built private utilities — apps where signups go through admin approval, where one fly.io machine is enough, and where SQLite covers the data needs. Two-command scaffold to a working app with auth, admin dashboard, and a deploy story. The MCP server lets AI agents extend a parbaked app without learning the framework first.

## What parbaked isn't

- **Not for public-signup consumer SaaS** — pick Lovable, v0, or a clone-and-own template.
- **Not for B2B SaaS with organisations / teams / Stripe** — Clerk + WorkOS + a JS frontend will serve you better.
- **Not for multi-instance horizontal scale** — single-process is a load-bearing opinion. `WEB_CONCURRENCY > 1` is logged as critical.
- **Not for Postgres / async DB / Celery / Redis** — if you need any of those, parbaked will fight you. `parbaked eject` exists for exactly this transition.

If the app you're building is none of those, parbaked is probably for you. If it's one of them, save yourself the migration cost and pick a different tool.

For tighter session-token protection than the default JWT-in-`localStorage` shape (apps with sensitive operations, user-uploaded rich content, or compliance review): see [Cookie sessions (advanced)](#cookie-sessions-advanced) for the swap recipe.

## The kernel mental model

There is **one** way to use parbaked:

```bash
parbaked new myapp
cd myapp
parbaked dev
```

That scaffolds a kernel project — `parbaked.toml`, `routes/`, `models.py`, `pyproject.toml`. **No `main.py`. No `Dockerfile`. No library-mode `Parbaked(app)` setup.** The kernel runtime (`parbaked.runtime.create_app`) owns the FastAPI app; it auto-discovers `routes/`, wires auth + admin + DB + migrations, and runs under uvicorn.

If you're tempted to write `app = FastAPI(); parbaked = Parbaked(app)`, stop — that pattern was the v0.7/v0.8 path and is no longer the supported entry. Tests and internals still use the `Parbaked` class at `parbaked.app.Parbaked`, but you should be using `parbaked new` to scaffold and the kernel runtime to wire things up.

## Seeding local fixtures

Add an optional `seed.py` at the project root and run `parbaked seed` before starting local development or browser tests. For example:

```python
from parbaked.seed import ensure_user, get_or_create
from models import Note


def seed(session):
    user, _ = ensure_user(session, "demo@example.com", name="Demo")
    _, created = get_or_create(
        session,
        Note,
        user_id=user.id,
        title="Welcome",
        defaults={"body": "Sample note"},
    )
    return {"note_created": created}
```

Both helpers return `(row, created)` without changing an existing row. Use stable lookup fields, ideally with a uniqueness constraint. The command requires a persistent database file and creates missing tables. It commits fixture changes only on success, even if the hook calls `session.commit()`. With `PARBAKED_AUTO_MIGRATE=false`, run `parbaked admin migrate` first if migrations are pending. `seed()` with no arguments is also supported.

Use `--file PATH` for an alternate fixture file and `--json` for an envelope. Each run uses a fresh Python process and prefers the project's `.venv` interpreter when it can load Parbaked. JSON and MCP runs suppress fixture output; return a value from the hook to include it in the result. The MCP `seed` tool supports project-local files. Production requires an explicit `--force` (MCP: `force=true`); don't use fixture credentials for real accounts.

## Wiring a route

Drop a `.py` file in `routes/` with a module-level `router`:

```python
# routes/profile.py
from fastapi import APIRouter, Depends
from parbaked import current_user

router = APIRouter()

@router.get("/")
def view(user = Depends(current_user)):
    return {"email": user.email, "name": user.name}
```

That mounts at `/profile/`. The path-to-prefix rule: `routes/api/users.py` → `/api/users`, `routes/index.py` → `/`. Files starting with `_` are skipped (helpers convention). Import errors abort startup with a clear diagnostic naming the offending file.

**Route names are Python identifiers, not URL slugs.** `tool_add_route('/foo-bar')` and `parbaked add-route '/foo-bar'` both reject the hyphen with a 422-shaped error — use `/foo_bar` instead. Route files autoload via Python module imports, so route names must be valid Python identifiers: lowercase letters, digits, and underscores; no hyphens, no dots, no leading digit.

**Imports inside route files: use absolute imports.** Route files are autoloaded under the internal `parbaked_routes.*` namespace (synthetic, no real parent in `sys.modules`), so sibling-relative imports (`from ..models import Note`) raise `attempted relative import beyond top-level package` at boot. The scaffold ships `models.py` / `hooks.py` at project root — import them by bare module name (`from models import Note`). The `routes/_example.py` template demonstrates the pattern.

`current_user` returns `401` for missing/invalid/revoked tokens, `403` for non-active accounts. A token is revoked when the user's row has a `revoked_at` timestamp ≥ the token's `iat` — set on admin reject and successful password reset.

**Per-route rate limiting** — apply `@ratelimit("5/minute")` to gate a custom route on the same per-IP slowapi bucket family the kernel uses. The argument is the standard slowapi rate-limit string (same syntax as `PARBAKED_RATELIMIT_*` env vars), with explicit semantics: `"5/minute"` means **up to 5 requests in the minute window — the 6th gets 429**.

```python
# routes/contact.py — @ratelimit("5/minute") on a custom route
from fastapi import APIRouter, Request
from parbaked import ratelimit

router = APIRouter()

@router.post("/")
@ratelimit("5/minute")  # 5 requests/minute per IP; the 6th in the window returns 429
def submit(request: Request, body: ContactRequest):
    # ``request: Request`` is required — slowapi reads the bucket key
    # off the request. Without it the decorator raises at request time.
    return {"ok": True}
```

### Custom admin-gated routes — `require_admin`

To gate a consumer-defined route on admin authentication — either an `Authorization: Bearer <jwt>` admin token (e.g. from `admin_bearer`) or the admin session cookie minted by the kernel's `/auth/admin/login` flow — use the public `require_admin` FastAPI dependency:

```python
# routes/admin_dashboard.py
from fastapi import APIRouter, Depends
from parbaked import require_admin

router = APIRouter()

@router.get("/stats")
def admin_stats(claims: dict = Depends(require_admin)):
    # claims["sub"] == "admin"; claims has "jti" / "exp" / "iat" / "iss".
    return {"signed_in_as": claims["sub"]}
```

`require_admin` accepts either an `Authorization: Bearer <jwt>` header (taking precedence and failing closed if invalid/revoked/non-admin) or the `parbaked_admin_session` cookie, validates it (audience-scoped JWT, per-app `iss` binding so a token from App A can't unlock App B), and checks the persistent revocation table so a captured cookie or Bearer token can't be replayed after admin logout. Raises `HTTPException(401)` (`WWW-Authenticate: Bearer` for a failed Bearer credential, `WWW-Authenticate: Cookie` otherwise) on missing, forged/expired, wrong-app, or revoked tokens, and `HTTPException(403)` when a valid non-admin user Bearer JWT is presented. Returns the decoded JWT payload (`dict` with `sub` / `jti` / `exp` / `iat` / `iss` / `aud`) on success.

The lower-level `parbaked.auth.tokens.verify_admin_session_token` symbol stays as internal API for kernel-owned routes; consumer routes should always go through the public `require_admin` helper above.


### Interim guidance — workarounds until v1.4.1

One paper-cut in v1.4.0 has a decided fix scheduled for v1.4.1; use the workaround until then.

- **Imports inside `routes/` (TESTER finding #14 — permanent convention as of v1.4.1, #874).** Route files are loaded under the internal `parbaked_routes.*` namespace via `importlib.util.spec_from_file_location`; that namespace has no real parent package in `sys.modules`, so sibling-relative imports (`from ..models import Note`) raise `attempted relative import beyond top-level package` at boot. This is a CPython relative-import constraint, not a v1.4.0 paper-cut: the absolute form (`from models import Note` against the scaffold's root-level `models.py`, or `from myapp.models import Note` against a packaged consumer module) is the stable shape. v1.4.1 documents this as permanent and the scaffold's `routes/_example.py` demonstrates it.

## Background work

parbaked ships two background-work primitives. Pick by the question
"does this job *have* to complete?"

| | `BackgroundTasks` (FastAPI) | `parbaked.queue` (durable) |
|---|---|---|
| **Backed by** | In-process memory | SQLite (`_parbaked_jobs`) |
| **Survives crash?** | No — lost on next request | Yes — retried after restart if attempts remain |
| **Retries** | None | 3 total attempts by default, with 2s and 4s retry waits |
| **Latency target** | Sub-second | Multi-second OK |
| **Use for** | Analytics ping, audit-log tail, post-response email when transient loss is acceptable | Webhooks to third-party APIs, multi-second work, anything that *must* complete |
| **Best signal you picked wrong** | Loss-on-crash matters and you used `BackgroundTasks` | You used `parbaked.queue` for a sub-second housekeeping job |

`BackgroundTasks` runs AFTER the response is sent but BEFORE the request worker is free for the next request — suitable for fire-and-forget that finishes in well under a second:

```python
# routes/contact.py
from fastapi import APIRouter
from parbaked import BackgroundTasks

router = APIRouter()

def send_followup_email(email: str) -> None:
    # in-process, sub-second; no retry, no durability
    ...

@router.post("/")
def submit(email: str, background_tasks: BackgroundTasks):
    background_tasks.add_task(send_followup_email, email)
    return {"ok": True}
```

`BackgroundTasks` is re-exported from `parbaked` so route files don't need to import directly from FastAPI. It IS suitable for fire-and-forget under 1 second; it is NOT a substitute for retry or durability — those land in the durable queue below.

## Durable background work — `parbaked.queue`

When the job *has* to complete (a webhook send to a flaky third-party, a multi-second image resize, anything where "I crashed mid-task" should resume on the next boot rather than silently drop the work), use the durable queue.

The recipe is two steps. Register a function with `@register` at import time, then `enqueue(fn, **kwargs)` from a route handler / hook / wherever:

```python
# routes/contact.py
from parbaked.queue import register, enqueue

@register
def send_followup(email: str, subject: str) -> None:
    # Runs on a background worker thread. May raise — the worker
    # makes up to 3 total attempts with exponential backoff before
    # marking the job ``failed``.
    httpx.post("https://api.example.com/notify", json={
        "to": email, "subject": subject,
    })

@router.post("/contact")
def submit(body: ContactRequest):
    enqueue(send_followup, email=body.email, subject="Got it")
    return {"ok": True}
```

Mechanics:

- `enqueue` writes a row to `_parbaked_jobs` (`status='pending'`) and returns immediately. The function does NOT run inline on the request — it runs on the worker thread, sometime in the next few seconds.
- `create_app()` starts a single background thread on boot (only when at least one function has been `@register`'d — no overhead if you don't use the queue).
- The worker polls `_parbaked_jobs` every 2 seconds, claims one pending row at a time via an atomic `UPDATE ... WHERE status='pending'`, runs the registered function with `json.loads(args_json)` as kwargs.
- On success: row flips to `done`, `completed_at` stamped.
- On exception: `attempts++`, exception `repr` saved as `last_error` (truncated to 500 chars), row back to `pending` so the backoff filter (`started_at + 2**attempts seconds`) holds it out of contention until the cooldown elapses. After 3 failures the row flips to `failed` and the worker stops touching it.
- After a process restart, pending rows are picked up automatically. A job left `running` consumes one attempt; if its budget is exhausted it becomes `failed`, otherwise it can retry with the normal backoff (unless its recurring schedule is paused).

Inspect the queue with `parbaked jobs list` (human table) or `parbaked jobs list --json` (MCP-shaped envelope, pipe through `jq`). The MCP tool `jobs_list` returns the same envelope so an agent can read the queue state structurally. The **Jobs page** at `/auth/admin/jobs` uses the admin session cookie and offers status filters, pagination, and CSRF-protected per-job actions.

### Scheduling — `run_after=`

`enqueue` accepts a keyword-only `run_after: datetime` argument that defers pickup until wall-clock has passed that instant. The worker keeps polling on its normal 2s cadence; the first poll after `run_after` picks the row up under the same eligibility rules as a freshly-enqueued job. `run_after=None` (the default) is the original "run as soon as possible" semantic.

```python
from datetime import UTC, datetime, timedelta
from parbaked.queue import enqueue

# Send the welcome follow-up an hour after signup.
enqueue(
    send_followup,
    email=user.email,
    run_after=datetime.now(UTC) + timedelta(hours=1),
)
```

Pass `run_after` as an **aware UTC** datetime. The column is stored as ISO 8601 text and read back as naive by SQLAlchemy's SQLite adapter; the worker re-attaches `UTC` on read so the comparison works in either direction. This is documented; you don't need to handle it.

### Recurring jobs — cron or every

Register a no-argument function with `@register(cron="0 0 * * *")` for
midnight UTC, or `@register(every="30m")` for an interval after each run
finishes. Intervals use positive integers followed by `s`, `m`, `h`, or
`d`. Calendar schedules use UTC: `every="1d", at="09:00"`,
`every="weekly", at="Mon 09:00"`, or `every="monthly", at="1 09:00"`.
Weekly and monthly default to midnight Monday and midnight on the first,
respectively. A monthly day that does not exist in a given month is skipped.

Recurring runs use the same retry policy as other jobs, do not overlap in
the durable worker, and catch up at most one overdue run after a restart.
Do not call `enqueue` on a recurring function. Use the Recurring tab at
`/auth/admin/jobs?type=recurring`, or `parbaked jobs recurring`,
`parbaked jobs pause <key>`, and `parbaked jobs resume <key>`.
The key is the displayed function reference. Pausing cancels a pending run
but does not interrupt a running attempt; resuming skips missed runs.

### Operator workflow — retry / cancel / purge

When the queue shows a row in a state that needs intervention, the CLI + the MCP tools cover every move you might want to make. Both surfaces share the same operations in `parbaked.queue`, so the semantics are identical regardless of which one the operator uses.

```bash
parbaked jobs list                     # see what's in the queue
parbaked jobs retry <id>               # done/failed/cancelled → pending (fresh budget)
parbaked jobs cancel <id>              # pending → cancelled (worker skips it)
parbaked jobs purge --older-than 24h   # delete done+failed > 24h old
parbaked jobs purge --status cancelled --older-than 7d   # sweep the audit trail
```

Every verb has a `--json` flag that emits the same envelope shape the MCP tool returns (`{"ok": true, "id": 7, "status": "...", "changed": true, "previous_status": "..."}`) so a script can `jq` against either surface.

Semantics worth knowing:

- **`retry`** works for `done` / `failed` / `cancelled`. A `running` row is **rejected** — the worker is holding it and a reset would race the in-flight execution. A `pending` row is an idempotent no-op (`changed: false`).
- **`cancel`** only flips `pending` → `cancelled`. Anything else is rejected. Cancelled is a new **terminal** status; the worker's pickup query filters `status='pending'` so cancelled rows are invisible to every future tick.
- **`purge`** defaults to `done,failed` and 7 days. It refuses `pending` and `running` rows. `cancelled` rows are excluded by default — opt in with `--status cancelled` so a forgetful purge doesn't silently wipe your audit trail of "things I asked to stop". Anchored on `completed_at`, not `enqueued_at`.

For agent-driven operators the MCP tools are `jobs_list` / `jobs_retry` / `jobs_cancel` / `jobs_purge`, registered alongside the user-management tools. Same envelopes as the CLI's `--json` mode.

### Per-function retry config — `@register(...)`

The bare `@register` decorator uses the defaults (3 attempts, exponential backoff base 2, no timeout). When the defaults don't fit, the parameterised form lets you tune per function:

```python
@register(max_attempts=5, backoff="linear", backoff_base=10, timeout=30)
def send_followup(email: str) -> None:
    ...

@register(backoff="fixed", backoff_base=300)
def poll_external_status(order_id: int) -> None:
    ...
```

The four knobs:

- **`max_attempts: int = 3`** — total attempts including the first. The row flips to `failed` once attempts hits this value.
- **`backoff: "exponential" | "linear" | "fixed" = "exponential"`** — retry schedule. See "When to use each backoff" below.
- **`backoff_base: int = 2`** — base/multiplier/interval depending on the mode.
- **`timeout: int | None = None`** — wall-clock ceiling per attempt. The worker stops the job process and marks the row failed without automatically retrying it. Completed side effects are not undone. In-memory SQLite jobs use a thread that can keep running after timeout. Jobs with unimportable functions or non-picklable email transports use fork, or a thread where fork is unavailable.

When to use each backoff mode:

- **`exponential`** (default) — third-party API rate limits. The cooldown in seconds is `base**attempts`: with base 2, retries wait 2s, 4s, 8s, and so on if the attempt budget allows. The default budget of 3 total attempts allows only the 2s and 4s waits.
- **`linear`** — transient failures where the cooldown should grow predictably. Use when "the upstream came back" is more likely than "the upstream is exponentially worse." A `linear` schedule with `backoff_base=10` waits `10s / 20s / 30s`, no surprising 1024-second wait on attempt 10.
- **`fixed`** — periodic re-checks. "Is the order shipped yet?" / "Is the report generated?" — every retry is the same kind of probe, so every retry waits the same constant interval (e.g. `backoff_base=300` → 5 minutes).

**Snapshot semantic — the load-bearing detail.** The policy is captured at `enqueue` time into `JobRecord.policy_json`. Changing `@register(max_attempts=...)` between enqueue and the worker's pickup does NOT retroactively re-tune in-flight rows. The worker reads from the row, not from the live decoration. To re-tune a pending one-off job, cancel it with `parbaked jobs cancel <id>` and enqueue a new job under the updated decoration.

### Idempotency keys — `enqueue(..., idempotency_key=...)`

Pass `idempotency_key="..."` to dedupe an enqueue against an existing row with the same `function_ref` + `idempotency_key`. If a matching row is in `pending` / `running` / `done`, the new call is a no-op and returns the existing `JobRecord`. Failed and cancelled rows do NOT count as dedupe matches — keys don't immortalise failures; an operator who fixed the upstream may legitimately want to re-run under the same key.

Three concrete recipes:

```python
# Welcome email — one per user no matter how many times you call:
enqueue(send_welcome, user_id=user.id,
        idempotency_key=f"welcome-{user.id}")

# Webhook fanout — one per order regardless of webhook retries from
# the upstream (Stripe will replay a webhook several times until your
# endpoint 200s; the dedupe key keeps the queue clean):
enqueue(fanout_order, order_id=order.id,
        idempotency_key=f"order-{order.id}")

# Periodic housekeeping — one per cron tick (so a cron driver that
# accidentally fires the same minute twice doesn't double-enqueue):
enqueue(housekeeping_sweep,
        idempotency_key=f"housekeeping-{date.today().isoformat()}")
```

The key column is indexed `(function_ref, idempotency_key)` so the dedupe lookup stays bounded as the queue grows.

Constraints (deliberate, not bugs):

- **kwargs must be JSON-encodable.** Passing a `User` row, a `datetime`, or a custom class raises `TypeError` at the `enqueue` call site (not later in the worker). Re-fetch the row inside the function from the user id you passed.
- **One in-process worker.** parbaked is single-instance — see "Single-instance contract" above. Horizontal scale is not a goal; eject if you need it.
- **Policy is snapshotted, not live.** Re-decorating `@register` after enqueue doesn't re-tune in-flight rows. See "Snapshot semantic" above.
- **Enqueue can hit the pending limit.** Catch `parbaked.queue.QueueFullError` if callers need to handle back-pressure. `PARBAKED_QUEUE_MAX_PENDING` defaults to 1000; set it to 0 to disable the limit. Idempotent enqueues that return an existing job are allowed even at the limit.

If you need cron-style scheduling, priority queues, job dependencies, or fan-out across multiple machines, eject and adopt RQ / Celery / Dramatiq. parbaked won't grow those features; the upgrade path is real and supported.

## Receiving webhooks

The inverse of `current_user` is `@webhook`: service-to-service callbacks have no user context, just a shared secret and an HMAC signature. parbaked owns the verification (constant-time compare, replay-window check, 401-on-mismatch); your handler runs only on signed-and-fresh requests.

Drop the route file in `routes/webhooks/` — conventional location, mirrors `routes/api/`. The path-to-prefix rule applies: `routes/webhooks/github.py` mounts at `/webhooks/github`.

### GitHub (`sha256=<hex>`)

```python
# routes/webhooks/github.py
from fastapi import APIRouter, Request
from parbaked import webhook

router = APIRouter()

@router.post("")
@webhook(
    secret_env="GITHUB_WEBHOOK_SECRET",
    signature_header="X-Hub-Signature-256",
)
async def github_webhook(request: Request):
    payload = await request.json()
    return {"received": payload.get("zen", "ok")}
```

Sign your secret into GitHub's webhook settings; parbaked verifies via `HMAC-SHA256(secret, body)` and 401s on mismatch with `{"detail": "invalid signature"}`.

### Stripe (`t=<ts>,v1=<hex>` with replay window)

```python
# routes/webhooks/stripe.py
from fastapi import APIRouter, Request
from parbaked import webhook

router = APIRouter()

@router.post("")
@webhook(
    secret_env="STRIPE_WEBHOOK_SECRET",
    signature_header="Stripe-Signature",
    max_age_seconds=300,  # default; 0 disables
)
async def stripe_webhook(request: Request):
    event = await request.json()
    return {"event_id": event["id"]}
```

The Stripe header carries `t=<timestamp>,v1=<digest>`. parbaked auto-detects the comma-separated shape, signs `f"{ts}.{body}"` (Stripe's spec), and rejects signatures whose `t=` is more than `max_age_seconds` from wall-clock — that's the replay-window check.

### Boot-time crash on missing secret

`@webhook(secret_env="…")` reads the env var at decoration time. If unset, the route file fails to import — `create_app()` aborts startup naming the offending file. That's deliberate: a silent 401-on-every-request is much worse to debug than a clear boot crash.

### Just the primitive: `verify_hmac()`

If you need the check outside a route (background job, CLI tool), `parbaked.verify_hmac(body, signature_header_value, secret)` is the same constant-time compare. Returns `True`/`False`; raises only on malformed inputs (non-bytes body, unknown algorithm).

## Realtime: use Server-Sent Events, not WebSockets

Use Server-Sent Events (SSE) for opt-in, one-way updates. The MCP tool
`tool_add_route("/api/notes", stream=True, requires_auth=True)` adds
`GET /api/notes/_stream` to the generated route file and returns its URL
as `stream_at`. Without `stream=True`, no stream is generated.

```python
# routes/api/notes.py
from fastapi import APIRouter, Depends, Request
from parbaked import current_user, publish_event, sse_response

router = APIRouter()


@router.get("/_stream")
async def stream_notes(request: Request, user=Depends(current_user)):
    return sse_response(request, "/api/notes", owner_id=str(user.id))


# Inside an authorized write handler, after the transaction commits:
# publish_event(request, "/api/notes", "updated", note, owner_id=str(user.id))
```

Use the same channel on both sides and the same row-access rule as the
REST handler. Set `owner_id` on **both** subscription and publication
for private rows; omitting it on publication broadcasts to every
subscriber of that channel. Use an event name such as `created`,
`updated`, or `deleted`, and pass a JSON-serializable row payload (SQLModel
and Pydantic models also work). Generated placeholder handlers show
where to publish; generated multipart POST handlers emit `created`
after committing. Arbitrary database changes are not watched.

Native `EventSource` works for a public stream (generate it without auth)
or with your own cookie-based authentication. It cannot set a Bearer
header, so with parbaked's default `current_user` use an SSE client built
on `fetch` with an `Authorization` header for protected streams. Do not put
tokens in stream URLs.

```js
const events = new EventSource("/api/public_notes/_stream");
for (const type of ["created", "updated", "deleted"]) {
  events.addEventListener(type, event => {
    console.log(type, JSON.parse(event.data));
  });
}
// Call events.close() when leaving the page or unmounting the component.
```

`EventSource` reconnects automatically and supplies `Last-Event-ID` when
it has received an event. The server replays newer retained events visible
to that subscriber; without a cursor it streams only new events. Clients
using `fetch` must resend the opaque cursor unchanged. A cursor from an
earlier process replays all events still retained by the new broker. Replay and
live queues are bounded and in memory: a slow client can miss events,
and a restart clears all history. Re-fetch current state with REST when
you need to recover from a gap. The broker is per app and process, not
shared across instances. Standalone eject carries the same SSE helpers.

WebSockets are not supported. The browser's `WebSocket` API can't set arbitrary headers on the upgrade request, so the `Authorization: Bearer <jwt>` pattern `current_user` uses doesn't apply to WS handshakes — and Starlette/FastAPI WebSocket dependencies don't run the same auth code path as HTTP dependencies. Defining a `@router.websocket(...)` route will auto-discover (FastAPI's `APIRouter` accepts it), but `Depends(current_user)` won't work and there's no parbaked-blessed alternative.

If you genuinely need bidirectional realtime (multiplayer game, collaborative editor), eject — parbaked's HTTP-shaped auth doesn't map cleanly to WS, and the right shape depends on whether you want the JWT in a subprotocol (`Sec-WebSocket-Protocol`), a query param, or a first-message handshake. FastAPI's [WebSocket docs](https://fastapi.tiangolo.com/advanced/websockets/) cover the mechanics; parsing the token yourself out of `Sec-WebSocket-Protocol` is the usual escape hatch, but it's out of scope for parbaked. File an issue with the use case and we'll triage.

## Replacing the starter — what you take on

parbaked has no opinion on what lives in `web/` — drop in React, Svelte, htmx, or a hand-rolled `index.html` and the kernel doesn't care. But the starter `web/index.html` quietly satisfies a frontend contract with the auth API and the kernel's security headers. When you replace it, those contracts come with you. This section enumerates them so you know what you're inheriting (#316).

Routes the kernel renders itself — `/auth/admin`, `/auth/admin/login`, `/auth/admin/signin/{token}`, `/auth/reset/{token}`, `/auth/me/email/verify/{token}` — are not part of this contract. They're parbaked's HTML and you can't replace them without forking; the aesthetic mismatch with your starter is filed at #294. Everything else below is yours to re-implement.

**CSP nonce on inline scripts.** parbaked's default Content-Security-Policy refuses inline `<script>` blocks unless they carry the per-response nonce. The runtime substitutes `{{__CSP_NONCE__}}` into served HTML at request time (see `parbaked/security_headers.py` and #262); the starter's `<script nonce="{{__CSP_NONCE__}}">` is what makes the bundled JS run at all. Replacements have two clean options: keep the placeholder on every inline script you author, or serve external `.js` files (which satisfy `'self'` in the default CSP and need no nonce). A bundler that emits external scripts is the path of least resistance.

**Label-for pairing on every input.** Each `<label for="...">` in the starter targets the exact `id` of the input below it (`login-email`, `login-password`, `signup-name`, etc.). Implicit wrapping (`<label>Email <input></label>`) is *not* enough — some assistive-tech stacks drop the association, and mobile tap-to-focus breaks (#241). If you're using a component library, verify it emits explicit `for=`/`id=` pairs, not just visual proximity.

**`autocomplete=` hints that match what password managers expect.** 1Password, Bitwarden, Apple Keychain, and Chrome's built-in manager key off WHATWG `autocomplete` tokens to decide what to fill (#225). The starter pins these:

- Login email → `autocomplete="username"` (not `"email"` — password managers pair the *username* token with the password field below it; `"email"` breaks the pairing).
- Login password → `autocomplete="current-password"`.
- Signup name → `autocomplete="name"`.
- Signup email → `autocomplete="email"`.
- Signup password → `autocomplete="new-password"` (so the manager offers to generate + save a fresh credential rather than auto-filling an existing one).

If you replace the form, preserve those exact tokens or you'll silently break credential autofill for a substantial fraction of users.

**FastAPI 422 `detail` is an array, not a string.** parbaked's own 4xxs return `{"detail": "<string>"}` and can be rendered verbatim. FastAPI/pydantic 422s return `{"detail": [{"loc": [...], "msg": "...", "type": "..."}, ...]}` — `String(detail)` on that array yields the literal `"[object Object]"` (#303). The starter has a `formatDetail` helper that branches on type: render strings as-is, join the `msg` field of each array entry, fall back to `JSON.stringify` for unknown shapes. Your replacement needs the same branching — and it needs to surface the server's `detail` verbatim rather than substituting a hardcoded "Invalid email or password", because the server already distinguishes 401 (bad credentials) from 403 (`"Email not yet verified"` / `"Account not active"`) and those messages are the user's only recovery path.

**JWT storage.** The starter stores the token under `localStorage.parbaked_token` and sends it as `Authorization: Bearer <token>` on every protected call. The kernel only reads the `Authorization` header — it has no opinion on where the client stashed the token. localStorage is XSS-stealable; for higher-stakes deployments the escape hatch is an HttpOnly cookie set by a custom `routes/auth/login.py` that wraps the kernel's login service (see `parbaked.auth.service`). If you swap storage backends, keep the rule "401 on `/auth/me` → clear the stored token, render anon" — otherwise stale tokens leave users stuck on a signed-in shell that 401s every API call.

**ARIA tablist for login-first / signup toggle.** The starter defaults to the login panel (#293) and tucks signup behind a real `role="tablist"` with `role="tab"` buttons and `role="tabpanel"` sections. The toggle updates `aria-selected` and `aria-hidden` in lockstep with the visual `.hidden` class so screen readers stay in sync with the displayed panel. If you swap to a different toggle pattern (segmented control, two separate routes, single combined form), do whichever — but don't ship a toggle that's visual-only with no ARIA semantics; that's the regression #293 fixed.

**`POST /auth/forgot-password` always returns 202.** The endpoint never tells the caller whether the email exists (no enumeration). The response body carries `email_enabled: bool` so the UI can branch copy between "we sent you a reset link" (email mode) and "ask your admin for a reset link" (no-email mode) — but both branches must preserve the "if your account exists" framing. After the user clicks the emailed link, *parbaked* renders the reset form at `/auth/reset/{token}` and the "Password updated" page; your UI sees nothing in between.

**Pending / signed-in / anon are three exclusive states driven by `GET /auth/me`.** The starter has three top-level sections — `#anon`, `#pending`, `#me` — and a `show(id)` helper that hides the other two. On page load, `/auth/me` with the stored token returns 200 (render `#me`) or 401 (clear the token, render `#anon`). After a successful signup, the response's `email_sent: bool` decides the `#pending` copy ("check your inbox" vs "awaiting admin approval", per #88). The kernel also exposes a `rejected` status, but the starter collapses pending + rejected into the same "Account not active" 403 on login (#136) so the UI doesn't have to distinguish them. Your replacement needs the same three-state machine — anything that tries to render "signed in" without first probing `/auth/me` will flash signed-in content for users whose tokens have just been revoked.

The `parbaked.runtime._mount_frontend` docstring points at this section; the starter `web/index.html` header comment does too. If you're reading the kernel source to understand what `web/` is allowed to be, you've found the canonical doc.

## Wiring a per-user table

Define your tables in `models.py` — parbaked picks them up at boot. parbaked owns the `users` table — **don't extend it**. Add a related table keyed on `users.id`:

```python
# models.py
from uuid import UUID
from sqlmodel import Field, SQLModel

class Note(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id")
    body: str
```

`create_app()` imports `models.py` before running `SQLModel.metadata.create_all` against parbaked's engine, so any tables declared there are created automatically on boot. The forward-only migration runner (`parbaked.migrations`) handles parbaked's own schema; your tables are created via `SQLModel.metadata.create_all`.

**Tables defined inside route files won't be created automatically.** `create_app()` runs `create_all` *before* route discovery (so the kernel's auth router has its `users` table ready when imports happen). Declaring `class Foo(SQLModel, table=True)` inside `routes/foo.py` will leave the table un-created and the first query will hit `no such table`. Keep table definitions in `models.py` and import them from route files (`from models import Foo`).

## Lifecycle hooks

React to signup / verify / approve / reject / delete events by dropping a `hooks.py` at the project root (sibling of `models.py`). `create_app()` auto-imports it and wires any module-level callables named `on_signup` / `on_verify` / `on_approve` / `on_reject` / `on_delete` into the active `Parbaked` instance (#288). `parbaked dev` picks this up — no `wsgi.py` needed.

```python
# hooks.py

def on_signup(user):
    # Hooks run on the request path. A 200ms network call here adds
    # 200ms to every signup response. Keep it fast or thread it off.
    print(f"[analytics] {user.email} signed up")

def on_approve(user):
    # Send a welcome DM via your queue / Slack webhook / etc.
    pass
```

Discovery rules:

- Missing `hooks.py` → silent no-op (the common case).
- `hooks.py` with no recognised hook names → boot cleanly, ignore the file (helpers / constants in it are fine).
- Module-level symbol with a recognised hook name that isn't callable (`on_signup = "literal"`) → log a WARNING naming the symbol, skip it, keep booting.
- `hooks.py` that fails to import (syntax error, missing dep) → loud `RuntimeError` naming the file. Same contract as the `models.py` autoload (#181): silently swallowing the failure leaves the consumer with documented-but-non-firing hooks, which is a worse debug experience than a clear boot stop.

`on_signup`, `on_verify`, `on_approve`, and `on_reject` receive the `User` row after the relevant DB mutation has committed. Their exceptions are logged and swallowed, but they still add their full latency to the response. For genuinely async work (third-party API calls, fan-out notifications), push the event to a queue or use a daemon `threading.Thread`. `on_delete` must finish synchronously before the scrub can commit.

> **Tests + advanced wiring.** Explicit `create_app(on_signup=...)` kwargs still work and override `hooks.py` for that hook. Use the kwarg path for test fixtures (mocked hooks) and for any custom factory in a `wsgi.py`; use `hooks.py` for the application itself.

## GDPR account self-service

`DELETE /auth/me` (Article 17, right to erasure) and `POST /auth/me/email` + `GET /auth/me/email/verify/{token}` (Article 16, right to rectification) are exposed unconditionally — every parbaked deployment is one EU user away from needing them.

`DELETE /auth/me` **soft-deletes** the parbaked-owned `users` row. The UUID stays so foreign keys onto `users.id` from consumer tables don't orphan; everything else is scrubbed:

| Column | After |
|---|---|
| `email` | `deleted-{uuid}@parbaked.invalid` |
| `name` | `""` |
| `password_hash` | `"!deleted!"` (bcrypt rejects non-2b hashes, so no password verifies) |
| `status` | `rejected` |
| `revoked_at` | `now()` (kills outstanding JWTs) |

> **Consumer table responsibility.** `DELETE /auth/me` scrubs the parbaked-owned `users` row. Your tables keyed on `users.id` are your responsibility. Register an `on_delete` hook to cascade-delete (or anonymize) your own rows, or run a cascade DELETE in your own handler. parbaked never touches your tables.

The hook receives a scrubbed snapshot while the stored user row is unchanged. Use a single transaction for consumer cleanup and respect foreign-key order (child rows before parents unless you use a database cascade). If the hook raises, parbaked logs the error, leaves the user row unscrubbed, and returns HTTP 500 instead of 204. parbaked cannot undo changes the hook already committed independently.

```python
# hooks.py — auto-discovered by create_app(), see "Lifecycle hooks".
from sqlmodel import select
from parbaked import session_scope
from models import Note  # your per-user table


def on_delete(user):
    with session_scope() as session:
        for note in session.exec(select(Note).where(Note.user_id == user.id)).all():
            session.delete(note)
```

`POST /auth/me/email` mints a verify link bound to (user_id, new_email, password_hash fingerprint) and **emails it to the new address** — GDPR-correct flow: prove you can read the destination inbox before parbaked moves the account onto it. The current email is unchanged until the user clicks through. Clicking the verify link swaps the email, revokes outstanding JWTs, and sends a courtesy "your email was changed" notice to **both** the old and the new address (#906 — defense-in-depth so a recently-changed account is also signalled at the NEW inbox if it's attacked again).

## Single-instance contract

parbaked is built for **one process, one machine**. Scaling horizontally (`uvicorn --workers 4`, fly machines scaled to 2, k8s replicas) breaks auth in surprising ways. The places that assume single-instance:

- **`parbaked.runtime._active`** — module-level singleton holding the live `Parbaked` instance. Two `create_app()` calls in one process clobber each other; `current_user` / `get_session` resolve against whichever was last.
- **`parbaked.auth.jwt._EPHEMERAL_SECRET`** — module-level cache for the auto-generated JWT secret when `PARBAKED_JWT_SECRET` is unset. Two processes mint with different keys; a token issued on one node 401s on the other. (Production refuses to boot without an explicit secret, so this bites in dev / staging.)
- **`slowapi.Limiter`** (`parbaked.ratelimit`) — in-memory buckets, per-process. N machines = N× the configured rate limit; an attacker just round-robins to bypass.
- **SQLite** (`PARBAKED_DATABASE_URL` defaults to `sqlite:///./parbaked.db`) — file on local disk. A second machine writes to its own volume; admin approve/reject on one node never reaches the user hitting the other.
- **`parbaked.hooks.Hooks.fire`** — `on_signup` / `on_verify` / `on_approve` / `on_reject` run in-process on the node that handled the request, **on the request path** — a blocking network call inside a hook adds its full latency to the response. No fan-out, no retry.
- **FastAPI `BackgroundTasks`** (used by `/auth/signup` to dispatch the verify email — see `parbaked/auth/router.py`) — in-process queue that runs the task after the response is sent. If the worker dies between response and task completion the task is lost; there's no on-disk queue or retry. Verify emails in particular: a crash mid-send means the user never receives the link and has to sign up again.

The boot-time check in `Parbaked._enforce_production_safety` warns on `WEB_CONCURRENCY > 1`, and a second worker against the same SQLite file (e.g. `uvicorn --workers 4`) refuses to boot while the first holds the database lock. If you outgrow one machine, `parbaked eject` and migrate to a system with shared state.

## The routes parbaked exposes

The kernel runtime mounts these without you doing anything:

- `POST /auth/signup` — creates a `pending` user (rate-limited, 5/min default). Response carries `email_sent` which reflects whether the deployment is in email-mode (`config.email_enabled`), **not** whether the transport call succeeded — this closes a no-enumeration side channel (#179). Transport failures land in the server warning log; the response shape is identical for fresh-vs-duplicate emails so attackers can't enumerate accounts via either response body or response time (the verify-email send is queued via `BackgroundTasks` so it doesn't extend the request's response time). In email mode, a duplicate signup against a still-`pending` + unverified account re-sends the verify link via the same `BackgroundTasks` path (#314) — the legitimate "I forgot I signed up" user gets a working magic link instead of staring at a 'Check your inbox' screen with nothing arriving. Active and rejected accounts (and `pending`-but-already-verified accounts waiting on admin approval) never get a re-mail. The response shape stays byte-identical across all cases so the resend doesn't re-introduce enumeration.
- `GET /auth/verify/{token}` — user confirms their email; admin only sees the signup after this clicks.
- `POST /auth/login` — returns a JWT for `active` users (rate-limited, 10/min). Response shape is OAuth 2.0 (RFC 6749 §5.1): `{"access_token": "...", "token_type": "Bearer", "expires_in": <seconds>, "user": {...}}` (#358). `expires_in` is derived from `config.jwt_expiry_days`. The bare `access_token` is the value you send back as `Authorization: Bearer <…>` — `token_type` is always `"Bearer"`. Any OAuth2-shaped client library (httpx-oauth, authlib, requests-oauthlib, fastapi-users' OAuth2PasswordBearer) speaks to this endpoint out of the box.
- `GET /auth/me` — returns the current authenticated user.
- `GET /auth/approve/{token}` / `GET /auth/reject/{token}` — admin magic links from the approval email.
- `POST /auth/forgot-password` — always 202 (no email enumeration); emails a reset link if the address is on file.
- `GET /auth/reset/{token}` / `POST /auth/reset/{token}` — set a new password; token bound to current `password_hash` so it's single-use.
- `DELETE /auth/me` — soft-delete the current user (GDPR Article 17, #275). Returns 204. Scrubs the parbaked-owned `users` row (`email`, `name`, `password_hash`), flips `status` to `rejected`, sets `revoked_at` so outstanding JWTs are killed. The row stays so foreign keys onto `users.id` from consumer tables don't orphan. An optional `on_delete` hook receives the scrubbed snapshot before persistence; if it fails, returns 500 without scrubbing the user. Audit event `user.deleted` fires after the scrub commits.
- `POST /auth/me/email` — request an email change (GDPR Article 16, #275). Returns 202. Mints a verify link bound to the user's current `password_hash`, sends it to the **new** address (prove inbox access before we move), and returns. The current email doesn't change until the user clicks through. 400 if the new email matches the user's current one; 409 only in dashboard-only / no-email mode (#305) where the verify round-trip is impossible. **Duplicate-email targets return the same 202 + `verify_sent` shape as a fresh request** so authenticated users can't probe whether an address is already registered (#654) — the unique-email DB constraint at verify-click time is the actual gate (a verify click for a token whose `new_email` matches another user can't swap the row, see the `conflict` branch in `complete_email_change`). Response body carries `email_delivered: bool` — unlike signup's `email_sent` (which is held constant for anti-enumeration), this is honest on the success path because the user is already authenticated and there's no enumeration channel to protect (#573); on the conflict path the same default `True` is returned (the response is opaque end-to-end).
- `POST /auth/me/password` — **deliberately NOT exposed** (405 Method Not Allowed). Password changes go exclusively through the `POST /auth/forgot-password` → reset-token flow; see [`docs/data-format-guarantees.md` → Password change flow](docs/data-format-guarantees.md#password-change-flow-571) for the rationale (#571).
- `GET /auth/me/email/verify/{token}` — landing route for the email-change verify link. Swaps the user's email to the new address, revokes outstanding JWTs, sends a courtesy notice to the **old** address. Audit event `user.email_changed` records both addresses.
- `GET /auth/admin/login` / `POST /auth/admin/login` — admin sign-in form. Per-mode: in **email mode** (`PARBAKED_ADMIN_EMAIL` set) the form asks for the admin email and submitting the matching address sends a 15-minute magic link to that inbox. In **no-email mode** the form asks for the shared `PARBAKED_ADMIN_PASSWORD`. Either way a signed HttpOnly session cookie (12h) is set on success.
- `GET /auth/admin/signin/{token}` — landing route for the email-mode magic link; verifies the token, sets the session cookie, redirects to `/auth/admin`.
- `GET /auth/admin` — pending / active / rejected dashboard, gated by the admin cookie. Includes Suspend / Restore buttons.
- `POST /auth/admin/logout` — clears the cookie.
- `GET /health` (and `GET /healthz`, the k8s-idiomatic alias mounted on the same handler, #898) — uptime probe. Returns `200 {"status": "ok", "db": "ok"}` when the request loop is alive and a one-shot `SELECT 1` against the configured database succeeds; `503 {"status": "fail", "db": "fail", "error": "<ExceptionClassName>"}` when the DB ping raises (#419). The two-key healthy body shape and three-key failure body shape are public contract — added under #943 to pin what `/healthz` already returned in v1.4.0+ but was previously unspecified in #912's acceptance. Body MUST NOT carry the raw exception repr / DSN / driver text — only the sanitised exception class name.

### Admin JSON+Bearer API (`/admin/api/*`)

The JSON admin routes are published in `/openapi.json`; the HTML admin routes under `/auth/admin` remain hidden. Use the `admin_bearer` MCP tool to mint an admin session JWT and send it as `Authorization: Bearer <token>`. The API requires a Bearer header; a session cookie alone is not enough.

| Endpoint | Success response |
| --- | --- |
| `GET /admin/api/users` | `{ok, users, next_cursor}` |
| `GET /admin/api/users/{email}` | `{ok, user}` |
| `POST /admin/api/users/{email}/approve` | `{ok, user, fired_hooks}` |
| `POST /admin/api/users/{email}/reject` | `{ok, user, fired_hooks}` |
| `POST /admin/api/users/{email}/reset-password` | `{ok, email, token_issued, valid_for_hours}`; `?include_url=true` also includes `reset_url` and `token` |
| `POST /admin/api/users/invite` | `{ok, jti, email, invite_url, expires_at}` |
| `DELETE /admin/api/users/invite/{jti}` | `{ok, jti, email, revoked}` |
| `POST /admin/api/logout` | `204 No Content`; revokes the presented token until expiry. Reuse, including a second logout, returns `401`. |

User lists are ordered by ascending user ID. `limit` defaults to 100, must be at least 1, and is clamped to 1000. Omit `cursor` or pass an empty string for the first page. Pass the returned `next_cursor` as `cursor` with the same filters to continue; `null` means the list is exhausted. The cursor is a base64-encoded user UUID. `status_filter` accepts `pending`, `active`, or `rejected`; soft-deleted users are excluded unless `include_deleted=true`. Filters apply before pagination.

Errors: `400` for invalid cursor, status filter, or user email path; `401` for missing, invalid, expired, or revoked credentials; `403` for a valid non-admin token; `404` for an unknown user or invite; `409` for a state conflict (such as approval of an erased user or revocation of a used invite); `422` for malformed JSON or request validation errors; `429` when rate-limited.

List, show, approve, reject, and logout use `ratelimit_admin_login` (default 5/minute). Reset-password and invite creation/revocation use the tighter `ratelimit_admin_reset` (default 10/hour).

## Admin

parbaked has **one admin**. There are two ways to sign them in, picked per-mode (no hybrids):

- **Email mode** — `PARBAKED_ADMIN_EMAIL` is set. The login form asks for the admin email; submitting the matching address mails a 15-minute magic link to that inbox. Clicking the link drops the admin session cookie and lands on the dashboard. **Your inbox is your admin badge.**
- **No-email mode** — `PARBAKED_ADMIN_EMAIL` is unset. The login form asks for the shared `PARBAKED_ADMIN_PASSWORD` printed in the boot banner. **The printed password is your admin badge.**

In no-email mode, `parbaked init` (the fly.io wizard) generates `PARBAKED_ADMIN_PASSWORD` on first run, pushes it to `fly secrets`, **and writes it to `.parbaked.json` (chmod 600) at the project root** so you can read it back any time: `cat .parbaked.json | jq -r .admin_password`. `.parbaked.json` is in the starter `.gitignore` — don't commit it. fly never exposes secret values after `set`, so the local file is the only easy lookup path; the alternative is `fly ssh console -C "parbaked admin signin"` (break-glass below).

Flipping modes is a single env var: add `PARBAKED_ADMIN_EMAIL` and restart, the login form changes on next boot. No DB migration. No state to clean up.

In email mode `PARBAKED_ADMIN_PASSWORD` is unused — the wizard skips it when pushing fly secrets and the production-mode boot check doesn't trip on it.

**Break-glass** when the admin inbox is unreachable: shell into the deployment and run `parbaked admin signin`. It prints a one-time signed URL using the local JWT secret — open it in your browser and you're in. Shell access IS the recovery path; there is no shadow password.

```bash
# locally
parbaked admin signin

# in prod
fly ssh console -C "parbaked admin signin"
```

## Configuration

`parbaked.toml` at the project root is the unified config surface. Loaded by pydantic-settings with this precedence (highest wins):

1. Explicit kwargs to `create_app(...)` / `ParbakedConfig(...)`
2. `PARBAKED_*` env vars
3. `.env` file
4. `parbaked.toml`
5. Hard-coded defaults

Use `parbaked.toml` for non-secret config (app_name, app_url, rate-limit tuning, fly region). Keep secrets in env vars or `.env`.

### Required for production

| Var | What it does |
|---|---|
| `PARBAKED_JWT_SECRET` | Session-token signing key. Auto-generated in dev; **set explicitly in prod**. |
| `PARBAKED_APPROVAL_TOKEN_SECRET` | Magic-link signing key. Auto-generated; set in prod. |
| `PARBAKED_ADMIN_PASSWORD` | Dashboard login password (no-email mode only). Auto-generated; set in prod when no `PARBAKED_ADMIN_EMAIL` is configured. Ignored in email mode. |
| `PARBAKED_ADMIN_EMAIL` | The admin's email address. When set: signup-approval emails go here AND the admin login form switches to a magic-link flow that sends one-time sign-in links to this inbox. |
| `PARBAKED_APP_URL` | Public base URL — used to build magic-link URLs. |
| `PARBAKED_ENV` | Set to `production` and parbaked refuses to boot with auto-generated secrets, warns on `WEB_CONCURRENCY > 1`, suppresses the admin password in the banner. Default `development`. |

### Optional / dev defaults work

| Var | Default | What it does |
|---|---|---|
| `PARBAKED_APP_NAME` | `"My App"` | Used in email subjects. |
| `PARBAKED_RESEND_KEY` | — | Sends via Resend and takes precedence over SMTP. |
| `PARBAKED_SMTP_HOST` | — | Uses this SMTP server when no Resend key is set. If neither is set, email uses ConsoleEmail (stdout). |
| `PARBAKED_SMTP_PORT` | `587` | SMTP port. Port 465 uses implicit TLS; other ports require STARTTLS except for unauthenticated loopback relays (`localhost`, `127.0.0.1`, `::1`). |
| `PARBAKED_SMTP_USER`, `PARBAKED_SMTP_PASS` | — | Optional SMTP credentials. SMTP authentication requires TLS. |
| `PARBAKED_MAIL_FROM`, `PARBAKED_FROM_EMAIL` | `onboarding@resend.dev` for Resend; none for SMTP | From address, with `PARBAKED_MAIL_FROM` taking precedence if both are set. SMTP requires an address authorized by your provider. |
| `PARBAKED_RATELIMIT_SIGNUP` | `5/minute` | Per-IP signup limit (slowapi syntax). |
| `PARBAKED_RATELIMIT_LOGIN` | `10/minute` | Per-IP login limit. |
| `PARBAKED_RATELIMIT_PASSWORD_RESET` | `5/minute` | Per-IP limit on `/auth/forgot-password`. |
| `PARBAKED_RATELIMIT_RESET_TOKEN` | `10/minute` | Per-IP limit on `/auth/reset/{token}` (GET + POST, #566). |
| `PARBAKED_RATELIMIT_GLOBAL` | `100/minute` | Per-IP default for everything. |
| `PARBAKED_JWT_EXPIRY_DAYS` | `7` | Session token lifetime. |
| `PARBAKED_TRUST_PROXY_HEADERS` | `false` | When `true`, use leftmost `X-Forwarded-For` as client IP and rate-limiter key. **WARNING (#794):** only safe when the upstream proxy OVERWRITES inbound XFF. Fly's edge APPENDS (see #726) — leaving this `false` is mandatory on Fly. The runtime emits a one-shot stderr WARN at boot whenever this is `true`. Leaving it `false` is safe-by-default for raw-VPS / direct-port exposure AND for Fly deploys. |
| `PARBAKED_LOG_FORMAT` | auto | `json` in prod, `text` in dev. Override to pin a format. |
| `PARBAKED_LOG_REDACT_PII` | `false` | When `true`, audit events omit `ip` and hash email fields. See [Audit log privacy](#audit-log-privacy). |
| `PARBAKED_DATABASE_URL` | `sqlite:///./parbaked.db` | SQLite-only. Standard SQLAlchemy URL. |
| `PARBAKED_FLY_REGION` | `lhr` | Region for generated fly.toml. |
| `PARBAKED_FLY_MAX_MACHINES` | `2` | Cost cap in generated fly.toml. |
| `PARBAKED_FLY_MEMORY` | `256mb` | VM memory in generated fly.toml. |

### Audit log privacy

Authentication and admin audit events can include raw email addresses and client IPs
by default. Apply access, retention and redaction controls in your log aggregator,
or set `PARBAKED_LOG_REDACT_PII=true` to redact these fields before logging.
Redaction drops `ip` and replaces non-empty `email`, `old_email` and `new_email`
values with `sha256:<16 lowercase hex digits>`: the first 16 hex digits of the
SHA-256 digest of the stripped, lowercased email encoded as UTF-8. This is
pseudonymization, not anonymization. It does not cover other logs or remove
data already collected. See [audit events](docs/data-format-guarantees.md#audit-events).

## Email

parbaked recommends Resend and also supports standard SMTP.

### Dev

No setup. `ConsoleEmail` is the default. Verification, approval, and welcome emails print to stdout. Magic-link URLs are clickable in modern terminals.

### Prod

```bash
parbaked email setup
```

Interactive walkthrough — opens Resend's signup, takes the API key, writes `PARBAKED_RESEND_KEY` to `.env`. Defaults to sending from `onboarding@resend.dev` (Resend's sandbox sender — works without DNS setup, but only delivers to your Resend account email). For real users:

1. Verify your domain in the Resend dashboard.
2. Set `PARBAKED_MAIL_FROM=hello@yourdomain.com`.
3. Done.

To use SMTP instead, leave `PARBAKED_RESEND_KEY` unset. Set
`PARBAKED_SMTP_HOST` and `PARBAKED_FROM_EMAIL` to your server and an authorized
sender address. If your server requires authentication, set
`PARBAKED_SMTP_USER` and `PARBAKED_SMTP_PASS`. Use `parbaked email status` to
inspect the configured transport. The `email setup` and `email test` commands
are Resend-specific.

### Transactional email catalogue (#575)

Every transactional email parbaked sends — the renderer that builds it (`src/parbaked/email/templates.py`), the trigger, and the recipient:

| Template key | Trigger | Recipient |
|---|---|---|
| `user_verify` | `POST /auth/signup` — fresh signup, or duplicate signup against a still-pending unverified row (#314 re-send) | The signing-up user |
| `admin_approval_request` | `GET /auth/verify/{token}` — user clicks the verify link, admin now sees them | `PARBAKED_ADMIN_EMAIL` (the configured admin) |
| `user_approved` | Admin approves a pending user (HTML dashboard, magic-link, CLI `users approve`, MCP `tool_users_approve`, `POST /admin/api/users/{email}/approve`) | The approved user |
| `user_rejected` | Admin rejects a pending user (same four surfaces as approve) | The rejected user (unless the caller suppresses via `--no-email` / `email_user=False`) |
| `password_reset` | `POST /auth/forgot-password` — user requests a reset link, OR admin issues one via `users issue-reset` / `tool_users_issue_reset` / `POST /admin/api/users/{email}/reset-password` | The user |
| `admin_signin` | `POST /auth/admin/login` in email-mode (admin email entered into the dashboard form), or `parbaked admin signin` / `tool_admin_signin` break-glass | `PARBAKED_ADMIN_EMAIL` |
| `email_change_verify` | `POST /auth/me/email` — user requests an email change (GDPR Article 16, #275) | The **new** address (proof of inbox control before the swap) |
| `email_changed_notice` | `GET /auth/me/email/verify/{token}` — user clicks through and the swap commits | **Both** the old and the new address (courtesy / breach-detection signal — #906 widened from old-only so the symmetric attack scenario is also caught) |

All eight are rendered by `parbaked.email.templates`. Override copy or HTML wholesale by building a `Templates(...)` instance with your own callable and passing it to `create_app(templates=...)`. Override just the subject line via `[email.subjects]` below.

### Subject-line overrides (one-liner copy tweaks)

Want to change a subject string without writing a `Templates(callable=...)` override? Drop an `[email.subjects]` block in `parbaked.toml`:

```toml
[email.subjects]
user_verify = "Verify your account at {app_name}"
user_approved = "You're in"
user_rejected = "About your {app_name} signup"
admin_approval_request = "New {app_name} signup: {user_name} <{user_email}>"
password_reset = "Reset your {app_name} password"
admin_signin = "Sign in to {app_name} admin"
email_change_verify = "Confirm your new {app_name} email"
email_changed_notice = "Your {app_name} email was changed"
```

Any subset works — omitted keys keep parbaked's default subject. Each template also has a matching `PARBAKED_EMAIL_SUBJECTS_*` env var that wins over toml (e.g. `PARBAKED_EMAIL_SUBJECTS_USER_VERIFY="..."`).

Placeholders:

- `{app_name}` — always available.
- `{user_name}` — every template except where there's no user in scope.
- `{user_email}` — `admin_approval_request` only (the admin needs to see who signed up).

Unknown placeholders (e.g. a typo like `{weird}`) render verbatim instead of crashing the send. For full body/HTML changes the heavyweight path is still `Templates(callable=...)` passed to `create_app(templates=...)`.

### Sending custom email

Use `from parbaked import send_email` to send through the same transport as the built-in auth emails:

```python
send_email(
    "person@example.com", "Welcome", "Thanks for joining!", html="<p>Thanks for joining!</p>"
)
```

The plain-text body is required; HTML is optional. In routes, pass `request=request` to use the transport of the app handling the request. In hooks without a request, omit it in a single-app process after `create_app()`. Sending is synchronous, and transport failures propagate to the caller.

### Using something else

Implement the `EmailTransport` protocol (one `send(message)` method) and pass it via `create_app(email=...)`. The protocol is in `parbaked.email.base`.

## Deploying

```bash
parbaked deploy
```

Generates `Dockerfile` + `fly.toml` from `parbaked.toml` into `.parbaked/build/`, ensures the SQLite volume exists, and runs `fly deploy`. If you have hand-written `Dockerfile` / `fly.toml` at the project root, parbaked defers to them.

The generated `fly.toml` ships with cost-protection defaults and the `[[mounts]]` stanza for `parbaked_data` → `/data`. SQLite lives on the volume and survives machine restarts.

**Cost to run:** Fly.io uses pay-as-you-go resource pricing with a [Free Plan](https://fly.io/docs/about/free-plan/) allowance for personal orgs ($1 for 7 days without a card, or $5/month after adding a card; 10 GB/month of volume snapshots free). A minimal parbaked app (1 `shared-cpu-1x` machine, 1GB volume, ~5GB egress) runs roughly $3–5/month (estimate before allowances). See the README's **What does it cost to run?** section and [Fly.io Resource Pricing](https://fly.io/docs/about/pricing/).

## Off-boarding: `parbaked eject`

When you outgrow parbaked, run `parbaked eject`. You get a `parbaked-export/` directory:

```
parbaked-export/
├── schema.postgres.sql     # PostgreSQL-dialect DDL
├── schema.sqlite.sql       # SQLite-dialect DDL
├── schema.sql              # copy of the live dialect (back-compat)
├── restore_sqlite.py       # load the SQLite schema and native rows into a new DB
├── data/
│   ├── users.csv
│   ├── _parbaked_schema_version.csv
│   ├── restore.sqlite3    # native restore rows, for SQLite sources
│   └── <your-tables>.csv   # consumer tables from models.py
├── Dockerfile              # parbaked-generated, edit freely
├── fly.toml                # parbaked-generated, edit freely
├── .env.example
├── .dockerignore           # keeps data/ out of the image
├── parbaked.toml
├── uv.lock                 # not with --standalone
├── hooks.py                # your consumer code, copied verbatim (#812)
├── models.py
├── seed.py                 # optional fixture hook, copied verbatim
├── routes/
├── web/
├── pyproject.toml
└── MANIFEST.md             # bcrypt cost, JWT claims, parbaked version
```

Every byte is in a public format — bcrypt 2b hashes, RFC 7519 JWTs, documented SQLite schema, JSON-per-line audit events. See [`docs/data-format-guarantees.md`](docs/data-format-guarantees.md) for the full stability contract. No vendor-specific decoders.

### Data, code, and runtime portability

Plain `parbaked eject` exports your data, code, and deploy files:

- **Data.** Parbaked-owned tables AND your `models.py` tables ship as CSVs with per-dialect DDL. Restore with `psql \copy` or `python restore_sqlite.py restored.db` from the export directory.
- **Consumer code.** Per #812 the eject walks `hooks.py` / `models.py` / `seed.py` / `routes/` / `web/` / `parbaked.toml` / `pyproject.toml` (plus the package-form `models/` directory and, without `--standalone`, `uv.lock`) from your project root into the export, so the archive carries your FastAPI route handlers, SQLModel definitions, and fixtures.
- **Deploy files.** `Dockerfile` + `fly.toml` are parbaked-generated from `parbaked.toml` (the canonical "don't check these into your repo" pair — `parbaked deploy` regenerates them on demand). The eject copy is the same file the running deploy was built from; edit it freely post-eject.

The net is concrete: at any point you can take your data + the eject archive + your cloud account and walk away. No parbaked-side cooperation, no per-deployment vendor blessing, no proprietary file format the OSS package wouldn't read.

The default export's Dockerfile still boots with `uvicorn parbaked.runtime:create_app --factory`. To run without parbaked, use `parbaked eject --standalone` or pass `standalone=True` to the MCP `eject` tool. This option shipped in v1.5.0 ([#972](https://github.com/saml7n/parbaked/issues/972)). It adds a FastAPI `main.py` and `requirements.txt`, updates `pyproject.toml` to remove the parbaked dependency, and generates a Dockerfile that runs `uvicorn main:app`.

For a local run, install with `pip install -r requirements.txt` and start `uvicorn main:app` from the export directory. Restore exported data before startup; the runner doesn't import CSVs. Standalone eject rewrites supported imports (`current_user`, `require_admin`, `ratelimit`, and `BackgroundTasks`) to use `main`; adapt other parbaked-specific code as needed. The runner does not bundle the kernel's admin dashboard, password reset, mail transport, or queue worker. See the generated `MANIFEST.md` for configuration and migration details.

### Output-directory contract (#290)

`parbaked eject` refuses to write into a non-empty directory unless one of:

1. The directory already contains a `MANIFEST.md` whose first line starts with `# parbaked-export` (proving it's a prior eject the caller is intentionally re-running over), OR
2. The caller passes `--force` (CLI) / `force=True` (Python API / MCP `tool_eject(force=True)`).

Empty or non-existent directories proceed without ceremony. The common happy path — re-running `parbaked eject` against the default `parbaked-export/` — works without `--force` because the prior `MANIFEST.md` sentinel is detected.

Eject **never** runs `shutil.rmtree` on the output directory. Files are overwritten by name. When re-ejecting over a prior export, a bounded sweep deletes `data/<old-table>.csv` for any table that was in the prior `MANIFEST.md` but isn't in the new export — bounded to `data/`, never touching anything outside it. Hand-written files you keep alongside the export (deploy notes, signed READMEs) survive across re-ejects.

If eject refuses with "output_dir is not empty and doesn't look like a prior parbaked-export," either point at an empty path, delete the destination yourself, or pass `--force` after confirming you really do want to overwrite that directory.

## Advanced: running under a different ASGI server

`parbaked dev` shells out to `uvicorn parbaked.runtime:create_app --factory`. For Gunicorn / Hypercorn / Granian, write a 2-line `wsgi.py`:

```python
from parbaked.runtime import create_app
app = create_app()
```

Then:

```bash
gunicorn -k uvicorn.workers.UvicornWorker wsgi:app --workers 1
```

parbaked still owns route discovery, auth, admin, DB. `create_app()` is the same function `parbaked dev` invokes — it is **not** a path back to library mode.

For monorepo layouts where `parbaked.toml` lives in a subfolder:

```python
from pathlib import Path
from parbaked.runtime import create_app

app = create_app(config_path=Path(__file__).parent / "services" / "api")
```

## Stability commitments

Every format parbaked stores is documented in [`docs/data-format-guarantees.md`](docs/data-format-guarantees.md): bcrypt password hashes (`$2b$12$…`), HS256 JWTs with `sub`/`iat`/`exp`/`iss` (the `iss` claim binds the token to its minting deployment and is verified on every decode — see #537 / #747), the column-by-column `users` table schema, and the JSON shape of audit events. Adding columns is non-breaking; renaming or removing them requires a major-version bump with a CHANGELOG recipe. When you recommend parbaked to a teammate or write code that depends on a specific column, cite that page so they can verify the commitment.

**Every release tag must add a section to [`CHANGELOG.md`](CHANGELOG.md).** The stability contract promises a migration recipe per breaking change — that recipe lives in the CHANGELOG, not in a PR body or Slack thread. When you cut a release, update the `[Unreleased]` heading to the new version + date and start a fresh `[Unreleased]` section above it.

**Security disclosure policy lives in [`SECURITY.md`](SECURITY.md) at the repo root** — scope statement, private-vulnerability-reporting channel, and response SLAs. Point researchers and triagers at it instead of inventing a contact path.

## Versioning policy

parbaked uses **deprecation-cycle semver** — the version number tells you *when* to expect breakage, not whether breakage can happen below a major bump. Same convention Django, FastAPI, SQLAlchemy, NumPy, and pandas use. If you've been reading the version number as strict semver ("nothing breaks until 2.0.0"), recalibrate: minor bumps can remove things, with full-patch-cycle notice in the CHANGELOG. This section pins the rules; [`docs/data-format-guarantees.md`](docs/data-format-guarantees.md) pins the equivalent contract for the durable data side (eject archive, DB schema, JWT shape).

### Semver shape

Standard `MAJOR.MINOR.PATCH` with PEP 440 pre- and post-release extensions:

- **`1.3.2`** — stable patch release. A new patch release on the `1.3` line never breaks a consumer pinned to `parbaked==1.3.*`. Bug fixes only; no public-surface removals.
- **`1.3.2a3`** — alpha. May contain anything: new features, breaking changes, refactors. Not picked up by `pip install parbaked` without `--pre`. The alpha cycle is where breaking changes land — consumers who want lead time on the next minor track the alphas, everyone else stays on stable.
- **`1.3.2.post1`** — post-release. **Metadata-only** off the parent stable (`1.3.2`). Per PEP 440, post-releases never carry behavioural changes — only README copy, PyPI classifiers, packaging metadata, or doc fixes. The wheel artifact is byte-identical to the parent except for the version string. `pip install parbaked==1.3.2` resolves to the latest `.postN` by default. Enforced mechanically by [`tests/test_release_consistency.py`](tests/test_release_consistency.py) (after #441 lands): a `.postN` whose diff against the parent stable touches `src/` fails CI.

### Deprecation cycle

When parbaked needs to break a public-surface contract (a JSON field on an `/auth/*` response, a CLI flag, a Python import path), the change runs the full cycle:

1. **Announce in the next minor.** Add the new shape alongside the old. v1.3.0a7 added `access_token` to `LoginResponse` while keeping `token` (after #366 reversed #358's outright drop).
2. **Carry the deprecated alias through the full patch cycle.** v1.3.0 → v1.3.1 → v1.3.2 all shipped both fields. The CHANGELOG entry that adds the new shape must explicitly call out the alias removal target ("alias removed in 1.4.0").
3. **Drop in the next minor's first alpha.** v1.4.0a1 dropped `token` as the marquee `feat!:` commit of the 1.4 line. Consumers get the full alpha cycle to test the migration against the same wire shape that stable 1.4.0 will ship.

What this means for consumers:

- **Patch upgrades are safe.** `parbaked==1.3.X` → `parbaked==1.3.Y` never breaks code that worked on the prior patch within the same minor. Auto-update is fine.
- **Minor upgrades can break.** `parbaked==1.3.X` → `parbaked==1.4.X` may break code that relied on a deprecated alias. **Read the CHANGELOG's `Changed` / `Removed` section before bumping the minor.** The entry for every breaking change ships a migration recipe.
- **Major upgrades can break significantly.** Reserved for "the kernel mental model itself shifts" — e.g. v1.0.0 dropping the library-mode `Parbaked(app)` entry-point. Rare.
- **Post-releases are always safe.** `parbaked==1.3.2` and `parbaked==1.3.2.post1` install the same code.

Pin `parbaked==X.Y.*` (or `>=X.Y,<X.(Y+1)`) and you'll never get a breaking change without explicitly opting in via a minor bump.

### What counts as "public surface"

Any of these is a contract — breaking it follows the deprecation cycle above:

- **HTTP routes the kernel exposes** — the `/auth/*` and `/auth/admin/*` subtrees listed in "The routes parbaked exposes" above, plus `/health`.
- **JSON response shapes on those routes** — field names, types, and the no-enumeration response-shape parity rules (e.g. the byte-identical signup response shape).
- **Public Python symbols** — anything re-exported from the top-level `parbaked` namespace and listed in "Public API surface (v1.0)" below: `create_app`, `current_user`, `get_session`, `ParbakedConfig`, `User`, `UserStatus`, `eject`, `BackgroundTasks`, `webhook`, `verify_hmac`, plus the `parbaked.email` protocol + transports.
- **The CLI command surface** — every `parbaked <subcommand>` documented in this file (`parbaked new`, `parbaked dev`, `parbaked deploy`, `parbaked eject`, `parbaked email setup`, `parbaked admin signin`, ...) and their documented flags.
- **The MCP tool surface** — every `tool_*` name and envelope shape exposed by the parbaked MCP server.
- **The kernel-runtime mental model** — `parbaked.toml` + `routes/` autoload + `models.py` + `hooks.py` are the contract. Changing what those files are *for* (or how they're discovered) is a breaking change to the entire kernel mental model, not just one symbol.
- **The `parbaked eject` archive shape** — PostgreSQL-compatible `schema.sql`, CSV table dumps, the `MANIFEST.md` sentinel (`# parbaked-export (v1)`). See [`docs/data-format-guarantees.md` → How `parbaked eject` packages this](docs/data-format-guarantees.md#how-parbaked-eject-packages-this).
- **The database schema for parbaked-owned tables** — `users`, `_parbaked_schema_version`, `_parbaked_admin_signin_nonce`, `_parbaked_admin_revocations`. Additive between minor versions (new columns / new tables); renames and removals are major-version moves. See [`docs/data-format-guarantees.md` → Users table](docs/data-format-guarantees.md#users-table).
- **The on-the-wire data formats** — bcrypt `$2b$`, HS256 JWT claim set, audit-event JSON shape. These are tier-1 in [`docs/data-format-guarantees.md`](docs/data-format-guarantees.md#api-tiers) — they don't change even at major bumps without a dual-write transition.

The **test API** (`parbaked.app.Parbaked`, `parbaked.auth.models.SchemaVersion`, plus the `parbaked.cli._db.load_config` post-construction mutation pattern) is listed in `parbaked.__test_api__` and gets **weaker guarantees** — won't break without a CHANGELOG note, but isn't held to the full patch-cycle deprecation arc. See "Testing-only surface" below.

### What's explicitly NOT public surface

These can change in any release, including a patch:

- **Anything in a leading-underscore module.** `parbaked._*` (e.g. an eventual `parbaked._internal`) is off-limits.
- **Internal helpers under public-namespace-looking paths.** `parbaked.cli._console` (`console`, `stderr_console`, `error`, `info`) lives under `parbaked.cli/` but the leading underscore on the module marks it internal — the CLI subcommands use it, you shouldn't.
- **Anything documented as internal in this file** — `parbaked.runtime._active`, `parbaked.runtime._get_active`, `parbaked.runtime._mount_frontend`, `parbaked.auth.jwt._EPHEMERAL_SECRET`, the `_collides_with_parbaked` helper, etc. All flagged with a leading underscore *and* called out here.
- **Implementation details under public modules.** The exact SQL the migrations runner executes, the exact byte layout of rate-limiter buckets, the exact log line format when `log_format = "text"` (the JSON shape *is* a contract — see audit events; the text shape isn't).

If you're tempted to reach for one of these, file an issue with the use case — we'd rather promote it to the public surface (with the deprecation guarantees that come with it) than have you depend on a moving target.

### Worked example: the token alias arc

The `LoginResponse.token` → `access_token` swap is the canonical case study for the deprecation cycle. The full arc is in [`CHANGELOG.md`](CHANGELOG.md):

- **v1.3.0a7 (#358)** — added the OAuth2-shaped response and **dropped `token` outright**. This was the mistake. Consumers (parbaked's own starter, fairshare, fairshare2) read `data.token` and broke silently when they upgraded.
- **v1.3.0 (#366)** — the reversal. Re-added `token` as a deprecated alias for `access_token`. CHANGELOG entry called out the removal target: "alias removed in 1.4.0."
- **v1.3.1 / v1.3.2** — alias carried unchanged through the patch line, as promised.
- **v1.4.0a1 (#369)** — alias dropped as the marquee `feat!:` of the 1.4 line. CHANGELOG entry shipped the migration recipe (`data.token` → `data.access_token`).

The mistake (#358) is what motivated writing this policy down. The fix (#366 → #369) is what the policy now codifies. Don't repeat #358 — when you're tempted to swap a field, add the new shape, deprecate the old one, and let the patch line carry both until the next minor's alpha cycle.

## Public API surface (v1.0)

This is the **only** thing you should import:

| Symbol | Module | Purpose |
|---|---|---|
| `create_app` | `parbaked` | Build the kernel-runtime FastAPI app. Used by `parbaked dev` and by `wsgi.py` files for swapping ASGI servers. |
| `current_user` | `parbaked` | FastAPI dependency for the authenticated active user. |
| `get_session` | `parbaked` | FastAPI dependency yielding a SQLModel `Session` against parbaked's DB. Use in consumer routes that read/write tables. |
| `publish_event`, `sse_response` | `parbaked` | Publish row events and opt an HTTP route into SSE delivery. |
| `RealtimeBroker`, `RealtimeEvent` | `parbaked` | In-process broker and event record for realtime subscriptions. |
| `send_email` | `parbaked` | Send custom email through the app's configured transport. |
| `ParbakedConfig` | `parbaked` | pydantic-settings config object. Reads `parbaked.toml` + `PARBAKED_*` env vars. |
| `User` | `parbaked` | The SQLModel User class. Use as a type hint on protected routes. |
| `UserStatus` | `parbaked` | Enum: `pending` / `active` / `rejected`. |
| `JobPolicy` | `parbaked` | Durable job retry and timeout policy, including the snapshot stored when a job is enqueued. |
| `eject` | `parbaked` | Off-boarding operation. Writes `parbaked-export/` (schema.sql + CSVs + Dockerfile + fly.toml + .env.example + MANIFEST.md). Callable from Python, MCP, or scheduled jobs — `parbaked eject` is the CLI wrapper. |
| `BackgroundTasks` | `parbaked` | Re-exported `fastapi.BackgroundTasks` for fire-and-forget side effects from route handlers (#274). See "Background work" above. |
| `webhook` | `parbaked` | Decorator for HMAC-verified service-to-service callback handlers (GitHub, Stripe, Twilio, ...). See "Receiving webhooks" above. |
| `verify_hmac` | `parbaked` | Helper exposing the constant-time HMAC verification used by `webhook` — for callers that want the check without the decorator wrapping. |
| `ConsoleEmail` | `parbaked.email` | Dev — prints to stdout. The default. |
| `ResendEmail` | `parbaked.email` | Prod — Resend HTTP API. Auto-selected when `PARBAKED_RESEND_KEY` is set. |
| `SmtpEmail` | `parbaked.email` | Prod — SMTP. Auto-selected when `PARBAKED_SMTP_HOST` is set and there is no Resend key. |
| `EmailTransport` | `parbaked.email` | Protocol — implement for a different provider. |

The `Parbaked` class at `parbaked.app.Parbaked` still exists but is no longer part of the public surface; new code should use `create_app()` instead.

## MCP tool surface

Start the stdio MCP server with either `parbaked mcp` (in-CLI subcommand for local use) or `parbaked-mcp` (standalone console script alias for MCP registries and auto-discovery; both invoke `parbaked.mcp.server:run` with no arguments).

The canonical list of MCP tools the `parbaked mcp` server registers. Names here are the registered tool names (no `tool_` prefix — that prefix is internal to the Python function names in `src/parbaked/mcp/server.py`). This table is the **authoritative spec**: an agent reading this list can rely on every name being callable on a running `parbaked mcp` server. Drift between this table and the registered surface fails [`tests/test_mcp_tool_spec.py`](tests/test_mcp_tool_spec.py).

| Tool | Purpose |
|---|---|
| `scaffold` | Scaffold a new parbaked project |
| `add_route` | Generate a `routes/*.py` file with an empty handler |
| `add_model` | Append a SQLModel table to `models.py` |
| `dev` | Start the local dev server in the background; returns the URL |
| `status` | Single-screen project state — app config, email mode, deploy status, migration version, secret names (never values) |
| `doctor` | Preflight health check — SQLite integrity, model-vs-DB schema drift, disk headroom, secrets, pending migrations, email config, and Fly readiness |
| `seed` | Load idempotent fixtures from the project's `seed.py` into its configured database |
| `users_list` | Every parbaked user as structured JSON |
| `users_show` | Look up a single user by email |
| `users_approve` | Approve a pending user by email |
| `users_reject` | Reject a user by email (symmetric to `users_approve`) |
| `users_issue_reset` | Mint a one-shot password-reset URL for a user |
| `admin_signin` | Mint a one-shot admin sign-in URL — break-glass recovery |
| `admin_bearer` | Mint an admin Bearer token for `/admin/api/*` — canonical programmatic-admin handshake |
| `eject` | Run `parbaked eject` — produce a self-contained off-boarding export |
| `email_setup_status` | Report current email transport mode |
| `deploy_status` | Whether the project has been deployed to fly.io |
| `deploy` | Redeploy to fly.io (requires prior `parbaked init`) |
| `jobs_list` | Every row of the durable job queue (`_parbaked_jobs`) as structured JSON |
| `jobs_retry` | Reset a terminal-status job back to `pending` with a fresh attempt budget |
| `jobs_cancel` | Mark a `pending` job as `cancelled` so the worker skips it |
| `jobs_purge` | Delete terminal-status rows whose `completed_at` is older than the cutoff |
| `jobs_recurring` | List recurring schedules, pause state, and next/last run times |
| `jobs_pause` | Pause a recurring schedule by key and cancel its pending run |
| `jobs_resume` | Resume a recurring schedule by key at its next future run |

CLI commands without a current MCP surface (intentionally — not every CLI verb belongs in the agent toolbox): `parbaked init` (scaffolding ceremony), `parbaked admin migrate` (run automatically on app boot), `parbaked email setup` / `email test` (interactive Resend wizard), `parbaked tunnel` (cloudflared subprocess), `parbaked version` (read `parbaked.__version__` directly).

## Testing-only surface (stable but not public)

The following are **stable for tests** but **not** part of the application public API. Application code should use `create_app()` and the public surface above; reach for these only from test setup or internal CLI plumbing. The importable symbols (rows 1–2 of the table below) are listed in `parbaked.__test_api__` for discoverability; row 3 is a behaviour pattern, not a re-exported symbol, so it isn't in the tuple. We won't break any of them without a CHANGELOG note.

| Symbol | Module | What it's for |
|---|---|---|
| `Parbaked` | `parbaked.app` | The class behind `create_app()`. Tests construct it directly to pass a per-test `secrets_file` and `database_url` (and a `ConsoleEmail(buffer=...)` so the assertion can read sent mail). 20+ test files import this — `tests/test_eject.py`, `tests/test_migrations.py`, `tests/test_csrf.py`, `tests/test_admin.py`, etc. |
| `SchemaVersion` | `parbaked.auth.models` | The single-row migration marker (`_parbaked_schema_version` table — see [`docs/data-format-guarantees.md`](docs/data-format-guarantees.md#schema-version)). Tests read it to assert migrations applied; `parbaked.eject` exports it as part of the off-boarding archive. |
| `load_config()` returns a **mutable** `ParbakedConfig` | `parbaked.cli._db` | After construction, `load_config()` writes auto-generated secrets back onto the returned `ParbakedConfig` (`config.jwt_secret = stored["jwt_secret"]`) so the CLI subcommands see the same secrets the running app uses. Mutating a pydantic-settings object after construction is non-obvious; this pattern is intentional and the CLI subcommands depend on it. Don't refactor it away without auditing every `cli/` consumer. |

If `parbaked.testing` ever lands (issue #232 option (b) — a proper test-helper module), this section retires. Until then, tests reach into these paths and that's by design.

## Cookie sessions (advanced)

parbaked's default session shape is **JWT in `localStorage`, sent as `Authorization: Bearer <token>`**. The starter's `web/index.html` does `localStorage.setItem('parbaked_token', …)` after `/auth/login` and adds the header on every fetch. That's the simplest workable thing — no CORS gymnastics, no double-submit cookie, no SameSite decisions — and matches what every static-served SPA tutorial assumes. For the PoC / internal-tool / agent-built-utility tier parbaked targets, it's the right default.

The trade-off: any XSS gets the JWT. `document.cookie` with `HttpOnly` is unreadable from JS; `localStorage` is not. Issue #171 flagged this; Lovable's April 2026 incident demonstrated it in production. If your threat model warrants `HttpOnly` cookie sessions, this section is the copy-pasteable recipe. **parbaked won't ship cookie-sessions as a config flag** — the right shape (CSRF strategy, SameSite policy, refresh-token rotation) depends on your frontend and threat model, and we don't make that decision for you. Same posture as the `EmailTransport` protocol: the framework owns the contract, the consumer owns the implementation.

### When to switch

Cookie-sessions are worth the friction when any of these hold:

- The app handles user-uploaded HTML, Markdown, or rich content — anywhere an XSS bug would land third-party content in your DOM.
- Sensitive operations (financial, healthcare, multi-user data with strong isolation requirements) are gated by the session token, where an XSS bug would be catastrophic rather than embarrassing.
- A compliance / security review requires `HttpOnly` session storage.
- You can't audit every npm dep that touches the DOM, and the dependency surface is large enough that an XSS in any one of them would compromise sessions.

If none of the above, the default is fine. Don't pay the CSRF tax for a threat that isn't yours.

### The swap recipe

**1. Server side — issue the cookie via middleware.** You can't shadow `/auth/login` from a `routes/` file: parbaked's discovery converts `routes/auth_cookie.py` to the prefix `/auth_cookie` (so the route would mount at `/auth_cookie/auth/login`), and the collision detector (`_collides_with_parbaked` in `src/parbaked/runtime.py`) reserves the entire `/auth/*` subtree so no user route can land there. Use **middleware** instead — intercept the kernel's `/auth/login` response, extract the JWT, and re-emit it as an `HttpOnly` cookie. The JWT body is unchanged; only the transport differs.

```python
# routes/_cookie_middleware.py
import json
from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

class CookieIssuingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if request.url.path == "/auth/login" and response.status_code == 200:
            body = b""
            async for chunk in response.body_iterator:
                body += chunk
            payload = json.loads(body)
            response = Response(
                content=body,
                status_code=200,
                media_type="application/json",
            )
            response.set_cookie(
                key="parbaked_session",
                value=payload["access_token"],
                httponly=True,
                secure=True,         # required in production; flip off only for localhost
                samesite="lax",      # "strict" if you don't need cross-site magic links
                max_age=payload["expires_in"],
            )
        return response
```

Register it by wrapping `create_app` in an `asgi.py` (or `wsgi.py`) at your project root — `parbaked.toml`'s `hooks.py` only auto-discovers user-lifecycle callables (`on_signup` / `on_verify` / `on_approve` / `on_reject` / `on_delete`), not middleware, so the wiring lives one level up:

```python
# asgi.py — point your ASGI server / `parbaked dev`'s factory here
from parbaked.runtime import create_app
from routes._cookie_middleware import CookieIssuingMiddleware

app = create_app()
app.add_middleware(CookieIssuingMiddleware)
```

This leaves the JWT in the response body as well, so any Bearer-token client (CLI, API integration) still works — but the SPA can ignore the body and rely on the cookie. If you want the body stripped, replace `content=body` with `content=b'{"ok":true}'` and adjust the JSON. The kernel's `/auth/login` stays the primary login surface; nothing about the existing starter's POST URL changes.

**2. Server side — bridge the cookie to a Bearer header.** No custom dependency needed. The kernel's `current_user` (from `parbaked`) already decodes the JWT with the right secret (loaded from `.parbaked.json` in dev or `$PARBAKED_JWT_SECRET` in prod), checks `revoked_at`, and returns 401 vs 403 correctly. The recipe just needs to make `current_user` see the cookie. Add a one-way middleware that copies `parbaked_session` into `Authorization: Bearer …` before route dispatch:

```python
# routes/_cookie_middleware.py — add alongside CookieIssuingMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

class CookieToBearerMiddleware(BaseHTTPMiddleware):
    """Copy the ``parbaked_session`` cookie into the
    ``Authorization: Bearer`` header so the kernel's existing
    ``current_user`` dependency works without changes. Only fires
    when the header isn't already set — Bearer-token API clients
    (CLI, integration scripts) keep working unchanged.
    """
    async def dispatch(self, request, call_next):
        cookie = request.cookies.get("parbaked_session")
        if cookie and b"authorization" not in dict(request.scope["headers"]):
            # Starlette exposes ``scope["headers"]`` as a mutable list
            # of (name, value) byte-tuples; append rather than rebuild.
            request.scope["headers"].append(
                (b"authorization", f"Bearer {cookie}".encode())
            )
        return await call_next(request)
```

Register it alongside the issuing middleware in `asgi.py`:

```python
# asgi.py
from parbaked.runtime import create_app
from routes._cookie_middleware import (
    CookieIssuingMiddleware,
    CookieToBearerMiddleware,
)

app = create_app()
app.add_middleware(CookieIssuingMiddleware)   # sets the cookie on /auth/login response
app.add_middleware(CookieToBearerMiddleware)  # copies cookie to header for inbound requests
```

Routes use the existing `current_user` from `parbaked` — no changes:

```python
# routes/api.py
from fastapi import APIRouter, Depends
from parbaked import current_user

router = APIRouter()

@router.get("/me")
def me(user = Depends(current_user)):
    return {"email": user.email}
```

The bridge is one-way (cookie → header) and only fires when no `Authorization` header is already present, so Bearer-token API clients keep working unchanged. The kernel's `current_user` then does the rest — JWT decode with the configured secret, `revoked_at` check (admin reject + password reset both bump it), 401 for missing / invalid / revoked tokens, 403 for "token is fine, account isn't active yet". The starter's anon / pending / me state machine keeps working because the kernel's status-code distinction is preserved.

**3. Client side — drop the header, the cookie rides along.** In `web/index.html`, remove the `localStorage.setItem('parbaked_token', …)` after login and drop `Authorization: Bearer …` from every fetch. Add `credentials: 'include'` if your frontend is served from a different origin than the API (same-origin deployments don't need it).

```js
// before
const r = await fetch('/auth/me', { headers: { Authorization: 'Bearer ' + token } });
// after
const r = await fetch('/auth/me', { credentials: 'same-origin' });
```

**4. CSRF tax — required for any state-changing endpoint.** Cookies auto-attach, so any `POST` / `PUT` / `DELETE` is now CSRF-reachable from a third-party page. Use the double-submit pattern the admin dashboard already uses: see `_mint_csrf` / `_check_csrf` / `_set_csrf_cookie` in `src/parbaked/admin.py` for the working implementation. Mint a token on first response, set it as a non-`HttpOnly` cookie, require the SPA to echo it back as an `X-CSRF-Token` header (or a `_csrf` form field), and `secrets.compare_digest` the two on the server. `SameSite=Lax` blocks the common cross-site-form-POST vector but does **not** cover same-site iframes or fetch-with-credentials from a compromised subdomain — the double-submit token is the belt to SameSite's braces.

### Trade-offs you're accepting

- **CORS gets harder.** `credentials: 'include'` everywhere, no wildcard `Access-Control-Allow-Origin`, every origin you serve from has to be enumerated.
- **CSRF tokens have to be threaded through every form / fetch.** Every state-changing endpoint, every consumer route, no exceptions.
- **`SameSite=Lax` breaks magic links served from a different origin.** Email-clicked verify / approve / reset links land on the same origin in parbaked's default setup, so this is usually fine — but if you serve magic links from a different domain (custom email-tracking subdomain, etc.) you'll need `SameSite=None; Secure` and accept that the cross-site default is now open.
- **Refresh-token rotation isn't free.** Cookie sessions with long `Max-Age` widen the window an exfiltrated cookie is usable; short `Max-Age` means you need a refresh flow. parbaked doesn't ship one.

You're trading XSS impact for development friction. Most apps don't make that trade well — that's why it's not the default.

### What doesn't change

- The JWT itself — same `sub` / `iat` / `exp` / `iss` claims, same HS256 algorithm, same `PARBAKED_JWT_SECRET`. See [`docs/data-format-guarantees.md`](docs/data-format-guarantees.md#session-tokens).
- The `users` table, user-extension tables, the audit-event JSON shape.
- The `parbaked eject` contract — the export still works, the JWT is still validatable by any RFC 7519 library.
- Magic-link flows (verify-email, approval, password reset) — they're already cookie-less single-use tokens with their own `aud` claim.

## Things to NOT do

- **DON'T define your own `User` model.** parbaked owns the `users` table. For per-user data, use a related table keyed on `users.id`.
- **DON'T call `SQLModel.metadata.create_all` yourself.** `create_app()` already does that.
- **DON'T import `Parbaked` from `parbaked` top-level.** It's gone from the public surface as of v1.0. If you really need it (rare — usually for tests), use `from parbaked.app import Parbaked`.
- **DON'T write a `main.py` to wire FastAPI by hand.** `parbaked dev` runs `parbaked.runtime:create_app` as a factory. There's no `main.py` in the kernel project.
- **DON'T check `Dockerfile` / `fly.toml` into your repo.** `parbaked deploy` generates them from `parbaked.toml`. If you want to take ownership, `parbaked eject`.
- **DON'T add a `shutil.rmtree` / `os.unlink` / `os.remove` / `Path.unlink` in `src/parbaked/cli/` or `src/parbaked/operations/` without a `# safety: ...` comment within 3 lines above it** naming the guard (sentinel-or-force / lifetime / user-confirm / sandbox). The audit test in `tests/test_destructive_calls_audit.py` enforces this. See #397 / #389 / #402 for the motivating data-loss incidents — the bug class lives in the *absence* of a guard, so static review alone doesn't reliably catch it.

## CodeQL alert triage

parbaked runs GitHub CodeQL (`security-and-quality` pack) on every push to `main` and every PR — see `.github/workflows/codeql.yml`. The rules that survive the triage in #940 (v1.4.1a5) reflect real findings; everything else is filtered repo-wide in `.github/codeql-config.yml` with per-rule rationale at the top of that file.

The patterns CodeQL is most likely to *false-positive* on inside parbaked, and the canonical response when a new alert lands:

- **HTML escaping via `html.escape`.** parbaked HTML responses (admin dashboard, auth router, transactional email templates) interpolate user-supplied values through `html.escape(value, quote=True)` before they ever reach an `HTMLResponse`. CodeQL recognises this pattern as a sanitizer **only when imported under its own name** — the old `from html import escape as _esc` alias defeated the sanitizer model and produced `py/reflective-xss` / `py/stack-trace-exposure` false positives (#940). Always import as `from html import escape` and call `escape(...)` directly.

- **CLI banner output of dev-mode auto-generated secrets is intentional.** `src/parbaked/app.py`'s dev banner (`print(...)` to stdout) prints the auto-generated Admin password the first time it's created so the developer can copy it; `src/parbaked/cli/cmd_status.py` echoes the structured `tool_status()` payload (which lists the *names* of secret keys, never their values); `src/parbaked/cli/users.py` echoes a reset URL. These are **CLI-to-terminal** writes (`print`, `console.print`), never `logger.info()`, and they're the dev-mode UX. CodeQL flags them as `py/clear-text-logging-sensitive-data`; the four alerts (`app.py:960`, `cmd_status.py:79`, `cmd_status.py:81`, `users.py:528`) are explicitly dismissed in the Security tab with `false-positive` + the rationale "CLI-intentional: stdout, not log file". A new such alert should follow the same pattern: confirm the destination is `print()` / `console.print()` / `typer.echo` (not `logger.*` / file handle / `journald`), then dismiss.

- **MCP `_port_bindable` probe binds to `127.0.0.1`.** Mirrors what `tool_dev` actually launches uvicorn against (`--host 127.0.0.1`). The pre-#940 probe used `0.0.0.0`, which would also catch `py/bind-socket-all-network-interfaces` without a meaningful accuracy gain — uvicorn never asks for the wildcard interface from this code path.

- **Test-domain notes.** Five `py/incomplete-url-substring-sanitization` / `py/overly-permissive-file` alerts in `tests/` are pytest fixtures that intentionally exercise the URL substring / permissive-mode code paths (`tests/test_cli.py`, `tests/test_banner_width.py`, `tests/test_db_permissions.py`); dismissed as `false-positive` rather than fixed. Five `py/unreachable-statement` alerts on `pytest.raises(...)` blocks (CodeQL doesn't model the context manager catching the raise) are dismissed the same way.

When a new CodeQL alert lands on a PR, classify it against this list before reaching for a code change. If it's a genuinely new family, treat it as a real finding and fix it — that's the whole point of keeping the lint-domain filter narrow.
