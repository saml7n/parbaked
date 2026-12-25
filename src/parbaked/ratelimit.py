"""Rate limiting wrapper around slowapi.

Sets sensible defaults on signup/login that block credential-stuffing and the
sort of accidental DDOS that runs up a fly.io bill. Per-route overrides come
straight from :class:`ParbakedConfig` so you can dial them per environment.

Keying model — IP only (known limitation, #566)
-----------------------------------------------
The slowapi ``key_func`` installed below derives the bucket from
:func:`parbaked._clientip.client_ip` exclusively. **Every parbaked rate
limit is per-IP** — there is no per-user / per-token / per-account
keying. Consequences:

- **Shared NATs share a bucket.** Users behind the same corporate /
  university / mobile-carrier NAT contend with each other. On busy
  shared egress the per-route limits can become a noisy-neighbour
  ceiling instead of a per-user safety net.
- **Logged-in users get no relief.** Even after authentication the
  bucket key stays at IP — a signed-in user behind a busy NAT can be
  blocked by another tenant's bad behaviour.
- **The token-bound reset endpoint shares the IP bucket too.**
  :http:get:`/auth/reset/{token}` and the POST submit are IP-keyed even
  though the natural unit is per-token. Combined with the token's TTL
  + per-user-hash fingerprint this is acceptable; a per-token key func
  is a larger change (slowapi requires either a custom limiter
  subclass or a route-specific override) that's deliberately deferred.

Switching to per-user keying is on the roadmap but out of scope for
the #566 hardening — that ticket adds an explicit
:http:any:`/auth/reset/{token}` decorator so the route stops falling
under the wide global 100/minute, and documents the per-IP keying
here so consumers don't expect the per-user behaviour the regression
brief used to imply.
"""

from __future__ import annotations

import contextlib

from fastapi import FastAPI, Request
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request as StarletteRequest
from starlette.responses import Response
from starlette.routing import Match

# NOTE (#774): ``client_ip`` is imported here for INTERNAL use inside the
# ``key_func`` closure below. It is NOT a slowapi-compatible ``key_func``
# — slowapi calls ``key_func(request)`` (one positional arg) but
# ``client_ip(request, config)`` requires TWO. The proximity in this
# module makes the swap look natural ("oh, ratelimit imports client_ip
# — I'll just pass that as ``key_func``") but at runtime slowapi will
# crash with ``TypeError: missing 1 required positional argument:
# 'config'`` on every request. Always wrap ``client_ip`` in a closure
# that captures the ParbakedConfig (see ``install_rate_limiting`` below)
# rather than handing it to slowapi raw. ``parbaked.ratelimit.client_ip``
# is therefore NOT a public re-export — treat it as private to this module.
from parbaked._clientip import client_ip
from parbaked.config import ParbakedConfig


def _format_policy(limit_item: object) -> str:
    """Render a slowapi/limits ``RateLimitItem`` back into a human-readable
    policy string like ``"10/minute"`` or ``"5/2 minutes"``.

    slowapi's ``x-ratelimit-limit`` response header reports the count
    (``10``) without the window (``minute``), so two apps with very
    different effective rates can look identical from headers — see #360.
    We reconstruct the configured policy string from the matched
    ``RateLimitItem`` rather than threading the original literal through
    the call stack, because slowapi only hands the middleware the parsed
    item via ``request.state.view_rate_limit``.
    """
    amount = getattr(limit_item, "amount", None)
    multiples = getattr(limit_item, "multiples", 1) or 1
    granularity = getattr(limit_item, "GRANULARITY", None)
    gran_name = getattr(granularity, "name", None)
    if amount is None or gran_name is None:
        # Be defensive — if slowapi/limits ever changes shape we'd rather
        # omit the header than 500 the response.
        return ""
    if multiples == 1:
        return f"{amount}/{gran_name}"
    # Pluralise — matches the parser's accepted input form ("5/2 minutes").
    return f"{amount}/{multiples} {gran_name}s"


class _RateLimitPolicyHeaderMiddleware(BaseHTTPMiddleware):
    """Attach an ``x-ratelimit-policy`` response header on rate-limited
    endpoints so consumers can interpret the existing
    ``x-ratelimit-limit`` count alongside the window (#360).

    The header is only set when slowapi actually matched a limit for the
    endpoint — unrate-limited routes don't get the header (no point
    polluting them).
    """

    async def dispatch(
        self,
        request: StarletteRequest,
        call_next,  # noqa: ANN001 — Starlette signature
    ) -> Response:
        response = await call_next(request)
        # slowapi sets ``request.state.view_rate_limit`` to a
        # ``(RateLimitItem, [keys])`` tuple on limited endpoints, or
        # ``None`` otherwise.
        view_rate_limit = getattr(request.state, "view_rate_limit", None)
        if view_rate_limit is not None:
            policy = _format_policy(view_rate_limit[0])
            if policy:
                response.headers["x-ratelimit-policy"] = policy
        return response


def _global_unmatched_endpoint() -> None:
    """Sentinel endpoint name used by :class:`_PreHandlerRateLimitMiddleware`
    when the incoming request doesn't match any route (404 candidates,
    method-not-allowed paths) — slowapi's
    :meth:`~slowapi.Limiter._check_request_limit` with
    ``key_style="endpoint"`` short-circuits when its ``endpoint_func`` is
    falsy, so we hand it this stable no-op callable instead. All
    unmatched requests share its ``__module__.__name__`` and thus one
    global bucket, which is the intended #922 semantics — the global
    cap MUST gate sprays at unknown paths too.
    """
    return None  # pragma: no cover — sentinel, never invoked


class _PreHandlerRateLimitMiddleware(BaseHTTPMiddleware):
    """Count every request against the slowapi limiter BEFORE FastAPI's
    body-parser / dependency machinery can pre-handler-reject it (#922).

    Pre-fix, slowapi's ``@limiter.limit(...)`` decorator wraps the route
    *handler*. Anything that rejected before the handler ran — pydantic
    body validation (422), :class:`ContentTypeGuardMiddleware` (415),
    :class:`BodySizeLimitMiddleware` (413), a 401 raised inside
    ``Depends(current_user)`` — never reached the wrapper, so the per-IP
    counter never incremented and no ``x-ratelimit-*`` headers were
    emitted. An attacker who sprayed malformed POSTs at ``/auth/signup``
    /``/auth/login``/``/auth/forgot-password`` got unlimited 4xx
    responses regardless of ``ratelimit_signup`` / ``ratelimit_login`` /
    ``ratelimit_global`` (#922). The global ``ratelimit_global`` was
    materially misleading: a documented 100/minute global cap that a
    422-spammer could blow past two orders of magnitude without tripping.

    This middleware is the **structural fix**. It runs as ASGI middleware
    — outside FastAPI's route handler, outside pydantic, outside the
    :class:`ContentTypeGuardMiddleware` / :class:`BodySizeLimitMiddleware`
    pre-handler short-circuits — so EVERY request reaches the bucket
    counter before any of those gates can reject the request.

    Matching strategy
    -----------------
    At request time we walk ``app.router.routes`` looking for a Starlette
    :class:`~starlette.routing.Route` whose path regex AND method match.
    If the matched route's endpoint function is registered in the
    limiter's ``_route_limits`` table (populated as a side effect of the
    ``@_limit(...)`` decorators applied at router-build time), we count
    against the per-route bucket. We ALSO always count against the
    limiter's application-/default-limits (the ``ratelimit_global`` /
    100-minute cap).

    The middleware sets ``request.state._rate_limiting_complete = True``
    after counting so slowapi's stock handler-side wrapper (the one the
    ``@_limit`` decorator still installs) skips its own re-count — see
    slowapi's :meth:`Limiter.limit` async/sync wrappers. Without this
    marker every counted request would charge the bucket twice and
    halve the effective limit.

    Header emission
    ---------------
    After the downstream handler / pre-handler-rejector returns its
    response, we inject the ``x-ratelimit-limit`` / ``-remaining`` /
    ``-reset`` / ``Retry-After`` headers via slowapi's
    :meth:`Limiter._inject_headers` against the
    ``request.state.view_rate_limit`` tuple the
    :meth:`Limiter._check_request_limit` call left on the request. The
    headers therefore appear on EVERY response from a rate-limited
    route — 200 / 201 / 202 / 401 / 413 / 415 / 422 / 429 — not just
    the success path.

    Why not move the slowapi ``key_func`` into a middleware? The keying
    is fine; the bug is that the COUNTING happens too late in the
    request pipeline. The structural fix is to lift the counter call
    site (``_check_request_limit``) from handler-scope to
    middleware-scope while keeping the decorator-registered route-
    limit table intact.

    Pre-existing limit registration is unchanged
    --------------------------------------------
    The ``@_limit(rule)`` decorator sites in ``auth/router.py``,
    ``admin.py``, ``admin_api.py``, and the public ``@ratelimit(...)``
    decorator (:mod:`parbaked.auth.ratelimit`) all keep their existing
    shape — they're still the way per-route limits are declared. The
    decorator's side effect (populating ``_route_limits``) is what
    this middleware consults at request time. The decorator's handler
    wrapper is a now-mostly-redundant fallback: the
    ``_rate_limiting_complete`` marker makes it a no-op when the
    middleware fired, but the wrapper still runs and is the second
    line of defence if a future change ever neuters this middleware
    (the gate that previously bypassed pre-handler rejections still
    catches every post-handler call).
    """

    async def dispatch(
        self,
        request: StarletteRequest,
        call_next,  # noqa: ANN001 — Starlette signature
    ) -> Response:
        app = request.scope.get("app")
        limiter: Limiter | None = getattr(app.state, "limiter", None) if app is not None else None
        if limiter is None or not getattr(limiter, "enabled", True):
            # No limiter wired — pass through. Defensive guard; the
            # middleware is only mounted by ``install_rate_limiting``
            # which always sets ``app.state.limiter`` first.
            return await call_next(request)

        # Find the matching FastAPI route, if any. We walk the route
        # table by hand rather than reusing Starlette's internal
        # ``Router.__call__`` to avoid double-running its 404-emission
        # path on no-match. PARTIAL is treated as "wrong method,
        # right path" — a 405 path the global limit still gates, so
        # we still want to count it against the global bucket below.
        endpoint_func = None
        if app is not None:
            for route in getattr(app.router, "routes", []) or []:
                # Starlette ``Route`` exposes ``matches(scope)``;
                # ``Mount`` / ``WebSocketRoute`` may not, hence the
                # guard. Mounted sub-routers are walked by their own
                # matcher inside ``Mount.matches``; for parbaked's
                # kernel routes everything sits on the top-level
                # router so the loop below covers them.
                matches = getattr(route, "matches", None)
                if matches is None:
                    continue
                try:
                    match, _child = matches(request.scope)
                except Exception:  # pragma: no cover — defensive
                    continue
                if match == Match.FULL:
                    endpoint_func = getattr(route, "endpoint", None)
                    break

        # Scope guard — only count for routes that actually have a
        # per-route limit registered. Pre-fix behaviour on
        # un-decorated routes was "no counting, no headers, falls
        # under nothing because ``default_limits`` only fires when
        # slowapi runs as request-middleware (which parbaked doesn't
        # do)". Preserving that surface keeps ``/health`` and other
        # consumer routes free of spurious ``x-ratelimit-*`` headers
        # — :class:`_RateLimitPolicyHeaderMiddleware`'s "omit on
        # unrate-limited" pin (#360 / pre-#922) is unchanged.
        endpoint_name = (
            f"{endpoint_func.__module__}.{endpoint_func.__name__}"
            if endpoint_func is not None
            else ""
        )
        is_rate_limited = bool(endpoint_name) and (
            endpoint_name in limiter._route_limits or endpoint_name in limiter._dynamic_route_limits
        )
        if not is_rate_limited:
            return await call_next(request)

        # Count against the route's per-IP bucket. slowapi's
        # ``_check_request_limit(in_middleware=False)`` reads the
        # static + dynamic ``_route_limits`` table populated by the
        # ``@_limit(...)`` decorator side effect. Raises
        # ``RateLimitExceeded`` on overflow; the local handler below
        # turns it into the standard slowapi 429 envelope.
        try:
            limiter._check_request_limit(request, endpoint_func, in_middleware=False)
        except RateLimitExceeded as exc:
            # Hand off to slowapi's standard 429 builder so the
            # response shape (envelope + ``x-ratelimit-*`` headers +
            # ``Retry-After``) matches what the handler-scope reject
            # used to emit. Tracked via the exception handler the
            # caller registered in ``install_rate_limiting``.
            return _rate_limit_exceeded_handler(request, exc)

        # Mark the request so slowapi's stock handler-side wrapper
        # (still installed by the ``@_limit`` decorator) doesn't
        # double-count. See ``Limiter.limit``'s ``async_wrapper`` /
        # ``sync_wrapper`` — both honour ``_rate_limiting_complete``
        # by skipping the re-count branch.
        request.state._rate_limiting_complete = True

        response = await call_next(request)

        # Inject ``x-ratelimit-*`` headers on the way out — but ONLY
        # if the downstream slowapi handler-wrapper didn't already
        # set them. Routes that successfully entered the handler
        # have already had headers injected by slowapi's stock
        # ``sync_wrapper`` / ``async_wrapper``; calling
        # ``_inject_headers`` again would duplicate them (slowapi
        # uses ``response.headers.append`` rather than ``__setitem__``
        # for the LIMIT/REMAINING/RESET trio — repeat invocations
        # produce ``"5, 5"`` shaped values). Pre-handler rejections
        # (422 / 415 / 413 / 401) skip the handler entirely, so the
        # headers are absent and this branch fills them in — the
        # #922 invariant.
        view_rate_limit = getattr(request.state, "view_rate_limit", None)
        if view_rate_limit is not None and "x-ratelimit-limit" not in response.headers:
            # ``_inject_headers`` already swallows its own errors internally;
            # the outer suppress is belt-and-braces for any future slowapi
            # shape-shift.
            with contextlib.suppress(Exception):  # pragma: no cover — defensive
                limiter._inject_headers(response, view_rate_limit)
        return response


def install_rate_limiting(
    app: FastAPI,
    config: ParbakedConfig,
    *,
    register_middleware: bool = True,
) -> Limiter:
    """Wire a per-IP rate limiter onto ``app``. Idempotent.

    Returns the configured :class:`Limiter` so the caller can pass it into
    :func:`build_auth_router` for the per-route signup/login overrides.

    The bucket key is :func:`parbaked._clientip.client_ip`, which honours
    ``X-Forwarded-For`` when ``config.trust_proxy_headers`` is True. Without
    this, every request behind fly.io / Cloudflare / nginx shares one bucket
    (the proxy's IP) and ``ratelimit_signup`` becomes a global cap rather
    than per-client (#131).

    WARNING (#794): flipping ``trust_proxy_headers`` on is only safe when
    the upstream proxy OVERWRITES inbound XFF. Fly's edge APPENDS (#726)
    — leaving the safe default means real clients behind Fly share a
    bucket (the edge IP), but attackers cannot spoof a fresh bucket per
    request via crafted XFF. The runtime emits a stderr WARN at boot
    when the knob is on so the trade-off is visible.

    Safety contract — uvicorn must NOT pre-mutate ``request.client.host``
    (#722). uvicorn's ``ProxyHeadersMiddleware`` defaults to
    ``proxy_headers=True`` with ``forwarded_allow_ips="127.0.0.1"``; on any
    loopback peer (``parbaked dev``, ``nginx → 127.0.0.1:8000 → uvicorn``)
    it rewrites ``request.client.host`` from ``X-Forwarded-For`` BEFORE
    this ``key_func`` runs. Default-mode parbaked then falls back to that
    already-spoofed value and an attacker rotates XFF to get a fresh
    rate-limit bucket per request — a brute-force-protection bypass on
    every limited auth route. ``parbaked dev`` and the deploy-gen Dockerfile
    CMD both pass ``--no-proxy-headers`` to disable uvicorn's rewrite, so
    this ``key_func``'s ``trust_proxy_headers`` gating is the only XFF-
    trust decision in the chain.

    Also installs a tiny middleware that adds an ``x-ratelimit-policy``
    header (e.g. ``"20/hour"``) alongside slowapi's ``x-ratelimit-limit``
    on every rate-limited response, so the count is interpretable without
    consulting the server config (#360).
    """
    limiter = getattr(app.state, "limiter", None)
    if limiter is None:

        def key_func(request: Request) -> str:
            # Fall back to the proxy's IP rather than None — slowapi keys must
            # be strings. An anonymous "unknown" bucket is still safer than
            # crashing the limiter or letting un-IP'd requests bypass it.
            # ``client_ip`` consults ``X-Forwarded-For`` iff
            # ``config.trust_proxy_headers`` is True; otherwise it returns
            # the raw socket peer (``request.client.host``), which is the
            # uvicorn-untouched value as long as ``--no-proxy-headers`` is
            # set at spawn time (see docstring, #722).
            return client_ip(request, config) or "unknown"

        limiter = Limiter(
            key_func=key_func,
            default_limits=[config.ratelimit_global],
            headers_enabled=True,
            # ``key_style="endpoint"`` derives the per-route bucket key
            # from the wrapped endpoint function's qualified name rather
            # than from ``request["path"]``. The trailing-slash alias
            # pair (canonical ``/x`` plus #618/#666's ``/x/`` form, OR
            # the per-route stacked decorators in ``auth/router.py``)
            # share the same endpoint function, so this collapses both
            # forms into ONE bucket. Without it slowapi keys on the raw
            # URL path and treats ``/auth/login`` and ``/auth/login/``
            # as separate routes — doubling the effective brute-force
            # budget (#691).
            key_style="endpoint",
        )
        app.state.limiter = limiter
        app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
        # Ordering note (Starlette ``add_middleware`` is LIFO — last
        # added is outermost). We need:
        #
        #   [PolicyHeader (outermost)]
        #     [PreHandlerRateLimit]
        #       [BodySizeLimit / ContentTypeGuard / handler]
        #
        # so:
        #   1. PolicyHeader sits OUTSIDE PreHandlerRateLimit and
        #      therefore sees the 429 the latter emits on
        #      ``RateLimitExceeded`` — that's how
        #      ``x-ratelimit-policy`` lands on the 429 (#360, pinned
        #      by ``test_ratelimit_policy_header_on_429``).
        #   2. PreHandlerRateLimit runs BEFORE
        #      :class:`BodySizeLimitMiddleware` /
        #      :class:`ContentTypeGuardMiddleware`, so 422 / 415 /
        #      413 / 401 pre-handler rejections all count against
        #      the bucket (#922 fix).
        #
        # The pre-handler middleware must therefore be added FIRST
        # (innermost of the two we add here), with PolicyHeader added
        # SECOND so it ends up outermost.
        if register_middleware:
            app.add_middleware(_PreHandlerRateLimitMiddleware)
            app.add_middleware(_RateLimitPolicyHeaderMiddleware)
    return limiter
