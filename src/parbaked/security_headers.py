"""Defence-in-depth HTTP response headers for HTML-serving endpoints (#200).

Modern browsers honour a small bouquet of response headers that turn off
implicit behaviours that hurt more than they help:

- ``X-Content-Type-Options: nosniff`` — disables MIME sniffing so a
  ``text/plain`` response can never be re-interpreted as ``text/html``.
- ``X-Frame-Options: DENY`` — blocks iframe embedding (clickjacking).
- ``Referrer-Policy: strict-origin-when-cross-origin`` — magic-link URLs
  in the ``Referer`` header don't leak across origins.
- ``Content-Security-Policy: default-src 'self'; ...`` — restricts the
  origins from which the page may load scripts, styles, images. The
  admin dashboard inlines its CSS, so ``style-src 'self' 'unsafe-inline'``
  is in the allow-list; everything else is locked down.

The middleware only stamps the headers when the response's
``Content-Type`` starts with ``text/html`` — JSON API responses don't
need (and shouldn't carry) a CSP. The :func:`add_security_headers`
helper is wired into :class:`parbaked.app.Parbaked` so every parbaked
app gets the headers for free.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response

# TODO(#262): swap ``'unsafe-inline'`` on ``script-src`` for a per-response
# CSP nonce. The starter ``web/index.html`` and the admin pages inline their
# JS, so the strict ``default-src 'self'`` fallback that landed in #200
# silently broke the 30-second quickstart (Refused-to-execute-inline-script
# console errors, signup form dead). The symmetric fix — explicit
# ``script-src 'self' 'unsafe-inline'`` to match the existing
# ``style-src 'self' 'unsafe-inline'`` — restores the quickstart immediately
# at the cost of CSP's inline-script XSS mitigation. parbaked's threat
# model is single-instance PoCs with already-extensive input validation
# and ``_esc`` escaping in admin.py, so this is acceptable for now. The
# follow-up is to mint a nonce per response, stamp ``<script nonce="...">``
# into every HTML route (starter + admin), and tighten the directive back
# to ``script-src 'self' 'nonce-...'``.
_HTML_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "frame-ancestors 'none'"
    ),
}


def add_security_headers(app: FastAPI) -> None:
    """Attach the HTML-response security-header middleware to ``app``.

    Idempotent in spirit — calling twice would double-stamp the headers,
    which is harmless but pointless. :class:`parbaked.app.Parbaked.install`
    guards against double-install at the call site.
    """

    @app.middleware("http")
    async def _security_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        content_type = response.headers.get("content-type", "")
        if content_type.lower().startswith("text/html"):
            for key, value in _HTML_HEADERS.items():
                # Don't clobber headers a route already set explicitly —
                # consumer code wins on conflict.
                response.headers.setdefault(key, value)
        return response
