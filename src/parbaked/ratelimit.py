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

from fastapi import FastAPI, Request
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request as StarletteRequest
from starlette.responses import Response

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


def install_rate_limiting(app: FastAPI, config: ParbakedConfig) -> Limiter:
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
        app.add_middleware(_RateLimitPolicyHeaderMiddleware)
    return limiter
