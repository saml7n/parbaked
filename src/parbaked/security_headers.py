"""Defence-in-depth HTTP response headers (#200, #262, #567).

Modern browsers honour a small bouquet of response headers that turn off
implicit behaviours that hurt more than they help:

- ``X-Content-Type-Options: nosniff`` — disables MIME sniffing so a
  ``text/plain`` response can never be re-interpreted as ``text/html``.
- ``X-Frame-Options: DENY`` — blocks iframe embedding (clickjacking).
- ``Referrer-Policy: strict-origin-when-cross-origin`` — magic-link URLs
  in the ``Referer`` header don't leak across origins.
- ``Content-Security-Policy`` — restricts the origins from which the
  page may load scripts, styles, images.
- ``Strict-Transport-Security`` — tells browsers to use HTTPS on production
  deployments.

Universal-safe set (#567)
-------------------------

``X-Content-Type-Options: nosniff``, ``X-Frame-Options: DENY``, and
``Referrer-Policy: strict-origin-when-cross-origin`` are stamped on
**every** response regardless of content type. Before #567 the
middleware gated the entire bouquet on ``Content-Type: text/html``,
which left JSON API responses without ``nosniff`` — a browser fetching
``/admin/api/users`` and being served back JSON with a stray
``Content-Type: text/plain`` (or a sniff-friendly body shape) could
have the response re-interpreted as HTML, opening a stored-XSS lever
on the admin JSON surface. The universal-safe set is harmless on JSON
clients (curl / fetch / Python requests ignore the headers; the CSP is
the only directive that would noise up logs and it stays HTML-only).

CSP nonce contract (#262)
-------------------------

The middleware mints a fresh, cryptographically-random nonce per
response and:

1. exposes it on ``request.state.csp_nonce`` so HTML renderers (and the
   SPA static-files mount) can stamp ``nonce="..."`` onto inline
   ``<script>`` tags;
2. emits ``script-src 'self' 'nonce-{nonce}'`` in the CSP, so the
   browser only executes inline scripts that carry the matching nonce.

The starter ``web/index.html`` ships ``<script nonce="{{__CSP_NONCE__}}">``
and the SPA mount substitutes that placeholder with the per-request
nonce at serve-time. ``style-src 'self' 'unsafe-inline'`` is preserved
for now — admin pages inline their CSS and a nonce-for-stylesheets sweep
is out of scope for this fix; see the follow-up issue.

The ``Content-Security-Policy`` directive is HTML-only — a JSON body
never renders as a document, so the CSP would just noise up API
client logs. The :func:`add_security_headers` helper is wired into
:class:`parbaked.app.Parbaked` so every parbaked app gets the headers
for free.
"""

from __future__ import annotations

import secrets

from fastapi import FastAPI
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: Placeholder that starter HTML (and any other parbaked-served HTML)
#: uses for ``nonce="..."`` attributes on inline ``<script>`` tags. The
#: SPA static-files mount substitutes this with the per-response nonce
#: at serve-time.
CSP_NONCE_PLACEHOLDER = "{{__CSP_NONCE__}}"

#: Universal-safe headers stamped on every response regardless of
#: content type (#567). Harmless on JSON/text/binary responses (browsers
#: only consult them when rendering the body; API clients ignore them
#: entirely) and load-bearing on the JSON admin API: without
#: ``X-Content-Type-Options: nosniff`` a stray ``Content-Type`` slip
#: could let a browser sniff JSON as HTML and execute it as a document.
_STATIC_UNIVERSAL_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}


def _build_csp(nonce: str) -> str:
    """Build the CSP header value for a given per-response nonce.

    ``script-src`` is locked to same-origin + the nonce — inline
    ``<script>`` blocks must carry ``nonce="{nonce}"`` to execute.
    ``style-src`` keeps ``'unsafe-inline'`` because the admin
    dashboard's CSS lives inline; tightening that is a separate ticket.
    """
    return (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "frame-ancestors 'none'"
    )


class SecurityHeadersMiddleware:
    """ASGI middleware that mints a per-request CSP nonce and stamps
    defence-in-depth response headers (#200, #262, #567, #837).

    Mints a fresh nonce on ``scope["state"]["csp_nonce"]`` (exposed as
    ``request.state.csp_nonce``) before delegating downstream, then
    stamps the universal-safe headers on every HTTP response, HSTS when
    ``production=True``, and ``Content-Security-Policy`` on ``text/html``
    responses without clobbering headers already set by the route.
    """

    def __init__(self, app: ASGIApp, *, production: bool = False) -> None:
        self.app = app
        self._production = production

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        nonce = secrets.token_urlsafe(16)
        scope.setdefault("state", {})["csp_nonce"] = nonce

        async def _send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for key, value in _STATIC_UNIVERSAL_HEADERS.items():
                    if key.lower() not in headers:
                        headers[key] = value
                if self._production and "strict-transport-security" not in headers:
                    headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
                content_type = headers.get("content-type", "")
                if (
                    content_type.lower().startswith("text/html")
                    and "content-security-policy" not in headers
                ):
                    headers["Content-Security-Policy"] = _build_csp(nonce)
            await send(message)

        await self.app(scope, receive, _send_with_headers)


def add_security_headers(app: FastAPI, *, production: bool = False) -> None:
    """Attach :class:`SecurityHeadersMiddleware` to ``app``.

    Mints a fresh CSP nonce on every request (stored on
    ``request.state.csp_nonce``). Stamps the universal-safe bouquet
    (``X-Content-Type-Options``, ``X-Frame-Options``, ``Referrer-Policy``)
    on every response regardless of content type, and the HTML-only
    ``Content-Security-Policy`` on responses whose ``Content-Type``
    starts with ``text/html`` (#567).

    In production, also sets HSTS regardless of response content type.

    Idempotent in spirit — calling twice would double-stamp the headers,
    which is harmless but pointless. :class:`parbaked.app.Parbaked.install`
    guards against double-install at the call site.
    """
    app.add_middleware(SecurityHeadersMiddleware, production=production)
