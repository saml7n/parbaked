"""Best-effort client-IP extraction for audit logging.

Lives here, not in ``parbaked.logging``, because the FastAPI ``Request``
dependency shouldn't leak into the logging module — the logger needs to be
usable from non-HTTP contexts (e.g. background hooks) too.
"""

from __future__ import annotations

from fastapi import Request

from parbaked.config import ParbakedConfig


def client_ip(request: Request, config: ParbakedConfig) -> str | None:
    """Return the originating client IP for use in audit log records.

    When ``config.trust_proxy_headers`` is True, the leftmost entry of
    ``X-Forwarded-For`` wins — that's the original client when the app is
    behind fly.io, Cloudflare, or any HTTP reverse proxy. Falls back to
    ``request.client.host`` if the header is absent or proxy trust is off.

    WARNING (#794): the leftmost-XFF trust model is only safe when the
    upstream proxy OVERWRITES inbound XFF. If the proxy APPENDS (Fly's
    edge — see #726 — and many off-the-shelf reverse proxies), an
    attacker can spoof the client IP by injecting their own
    ``X-Forwarded-For`` and bypass per-IP rate limits + audit trails.
    ``ParbakedConfig`` documents this and the runtime emits a stderr
    WARN at boot when the knob is on. v1.5 will narrow the semantic to
    require an explicit trusted-proxy IP allowlist.
    """
    if config.trust_proxy_headers:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            first = fwd.split(",", 1)[0].strip()
            if first:
                return first
    if request.client is not None:
        return request.client.host
    return None
