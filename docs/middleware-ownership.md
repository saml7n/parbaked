# Middleware Stack Ownership

This document is the canonical specification for parbaked's ASGI middleware stack (`parbaked.runtime._MIDDLEWARE_STACK`). It defines every kernel middleware, whether it is mandatory or optional, the required execution order and why that order is security-critical, where consumers may extend the stack, and what breaks if any layer is removed.

## Complete Middleware Stack

Starlette's `app.add_middleware(...)` is LIFO (last registered is outermost). `parbaked.runtime._MIDDLEWARE_STACK` lists entries in **registration order** (innermost to outermost); incoming requests traverse them in **execution order** (outermost to innermost):

| Execution order | Registration order | Middleware class | Owner | Mandatory / Optional | Purpose |
|---|---|---|---|---|---|
| 1 (outermost) | 7 | `SecurityHeadersMiddleware` | Kernel (`parbaked.security_headers`) | **Mandatory** | Mints a per-request CSP nonce (`scope["state"]["csp_nonce"]`) on the way in; stamps `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy` (plus production `Strict-Transport-Security`) on all responses — including short-circuited `429`s — and `Content-Security-Policy` on `text/html` responses on the way out (#200, #262, #567). |
| 2 | 6 | `_RateLimitPolicyHeaderMiddleware` | Kernel (`parbaked.ratelimit`) | **Mandatory** | Stamps `x-ratelimit-policy` on all responses, including 429s emitted by `_PreHandlerRateLimitMiddleware`. |
| 3 | 5 | `MaintenanceModeMiddleware` | Kernel (`parbaked.maintenance`) | **Mandatory** | Returns HTTP 503 for affected requests while maintenance is enabled, without reading the request body or touching SQLite. |
| 4 | 4 | `_PreHandlerRateLimitMiddleware` | Kernel (`parbaked.ratelimit`) | **Mandatory** | Enforces per-IP rate limits before body parsing or validation so rejected requests still count against brute-force buckets (#922). |
| 5 | 3 | `ContentTypeGuardMiddleware` | Kernel (`parbaked.content_type_guard`) | **Mandatory** | Rejects non-`application/json` bodies on JSON-only `/auth/*` and `/admin/api/*` endpoints with HTTP 415 before Pydantic parses or echoes the body. |
| 6 | 2 | `BodySizeLimitMiddleware` | Kernel (`parbaked.body_limit`) | **Mandatory** | Enforces chunked-encoding-safe request body byte caps (`config.max_body_kb`) and rejects oversize payloads with HTTP 413 (#533). |
| 7 (innermost) | 1 | `SPAFallbackMiddleware` | Kernel (`parbaked.runtime`) | **Optional** | Only installed when `[frontend]` is configured and its static directory exists. Passes non-HTTP scopes (WebSocket, lifespan) and backend-reserved paths straight to FastAPI; intercepts unmatched `404`/`405` on `GET`/`HEAD` for non-reserved paths to serve static files or `index.html` with CSP nonce substitution (#797). |

## Required Ordering and Why

Every adjacent ordering boundary is load-bearing. Reordering any pair reintroduces a concrete security or correctness bug:

1. **`SecurityHeadersMiddleware` outermost (outside `_RateLimitPolicyHeaderMiddleware`, `_PreHandlerRateLimitMiddleware`, `ContentTypeGuardMiddleware`, `BodySizeLimitMiddleware`, and `SPAFallbackMiddleware`)**
   - *Why:* (a) Every response — including short-circuited `429` rate-limit rejections, `415`, `413`, and `404` — must receive `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy`, and (in production) `Strict-Transport-Security` on the way out (#567); (b) `SecurityHeadersMiddleware` mints `scope["state"]["csp_nonce"]` before `SPAFallbackMiddleware` serves `index.html` so the nonce placeholder can be substituted (#262).
   - *Attack / regression example:* If `SecurityHeadersMiddleware` sat inside `_PreHandlerRateLimitMiddleware`, `429` responses would lose HSTS and `X-Content-Type-Options: nosniff`; if `SPAFallbackMiddleware` sat outside `SecurityHeadersMiddleware`, `scope["state"]["csp_nonce"]` would not exist yet, leaving `{{__CSP_NONCE__}}` unreplaced in `index.html` and breaking every inline script under CSP.

2. **`_RateLimitPolicyHeaderMiddleware` outside `MaintenanceModeMiddleware` and `_PreHandlerRateLimitMiddleware`**
   - *Why:* When `_PreHandlerRateLimitMiddleware` short-circuits a request with HTTP `429 Too Many Requests`, only middlewares outside it see the response.
   - *Attack / regression example:* If reversed, `429` responses lose their `x-ratelimit-policy` header, breaking client backoff and the #360 contract.

3. **`MaintenanceModeMiddleware` outside `_PreHandlerRateLimitMiddleware`**
   - *Why:* Requests paused for maintenance must receive HTTP 503 instead of a rate-limit or body-validation rejection. Exempt requests still traverse the normal stack.

4. **`_PreHandlerRateLimitMiddleware` outside `ContentTypeGuardMiddleware` and `BodySizeLimitMiddleware`**
   - *Why:* Brute-force and DoS probes must consume rate-limit tokens even when they send malformed Content-Types (`415`) or oversize bodies (`413`).
   - *Attack / regression example:* An attacker sending `multipart/form-data` or 100 KB payloads to `/auth/login` would get `415`/`413` responses without ever tripping the per-IP rate limit (#922).

5. **`ContentTypeGuardMiddleware` outside `BodySizeLimitMiddleware`**
   - *Why:* Requests with disallowed Content-Types (`multipart/form-data`, `text/plain`) on JSON-only auth endpoints are rejected immediately with `415` before buffering the request body.
   - *Attack / regression example:* A multipart request carrying a plaintext password against `/auth/signup` would otherwise be buffered and passed to Pydantic, risking plaintext credential echo in `422` validation errors.

6. **`SPAFallbackMiddleware` innermost (wrapping the FastAPI router directly)**
   - *Why:* FastAPI routes (kernel `/auth/*`, `/admin/api/*`, `/health`, and consumer `routes/*.py`) run first; `SPAFallbackMiddleware` only intervenes on `404` for `GET`/`HEAD` requests outside `_BACKEND_PREFIXES` / `_BACKEND_EXACT`. Non-HTTP scopes (`websocket`, `lifespan`) pass straight through without touching Starlette's `StaticFiles` HTTP-only assertion (#737, #797).
   - *Attack / regression example:* If `SPAFallbackMiddleware` sat outside `SecurityHeadersMiddleware` or bypassed FastAPI routing, consumer routes would be shadowed by `index.html` and WebSocket probes would crash with `AssertionError` 500s.

## Consumer Extension Boundary

parbaked is a kernel-style framework: `create_app()` owns the FastAPI instance and registers `_MIDDLEWARE_STACK` automatically.

- **Where consumers MAY extend:**
  - Route-level dependencies (`Depends(current_user)`, `Depends(require_admin)`) and per-route `@ratelimit(...)` decorators inside `routes/*.py`.
  - If an advanced consumer wraps the ASGI app returned by `create_app()` (see `AGENTS.md` → "Advanced: running under a different ASGI server"), they may wrap **outside** the returned app for observability (e.g. request-ID or tracing middleware that does not mutate security headers or strip client IPs).
- **Where consumers MAY NOT modify:**
  - Consumers must **not** remove, reorder, or monkey-patch any mandatory entry in `parbaked.runtime._MIDDLEWARE_STACK`.
  - Consumers must **not** disable `BodySizeLimitMiddleware`, `ContentTypeGuardMiddleware`, `SecurityHeadersMiddleware`, or the rate-limit middlewares via config; `_install_middleware_stack` enforces that mandatory entries are always registered.

## What Breaks If You Remove X

| Removed middleware | Concrete breakage / security regression |
|---|---|
| `_RateLimitPolicyHeaderMiddleware` | `x-ratelimit-policy` header disappears from responses (including `429`), breaking #360 client rate-limit visibility. |
| `_PreHandlerRateLimitMiddleware` | Pre-handler `413`/`415`/`422`/`401` rejections stop counting against per-IP rate-limit buckets (#922), enabling unthrottled brute-force and DoS probes. |
| `SecurityHeadersMiddleware` | All responses lose `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy` (opening MIME-sniffing XSS on `/admin/api/*` and clickjacking); HTML pages lose `Content-Security-Policy` and `scope["state"]["csp_nonce"]`, leaving `{{__CSP_NONCE__}}` unreplaced in `index.html`. |
| `ContentTypeGuardMiddleware` | Non-JSON `POST`/`PUT`/`PATCH` payloads to `/auth/*` and `/admin/api/*` reach Pydantic instead of returning `415`, risking plaintext password echo in `422` validation errors. |
| `BodySizeLimitMiddleware` | Chunked and `Content-Length` oversize request bodies are buffered unboundedly in memory, reopening the #533 chunked-encoding memory DoS vector. |
| `SPAFallbackMiddleware` | Frontend static assets and client-side SPA routes return `404` (safe when an app is API-only with no `[frontend]` block). |
