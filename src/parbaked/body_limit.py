"""Request-body size limit middleware (#167).

FastAPI does not cap incoming JSON bodies by default — an attacker can
POST a multi-MB body to any endpoint (``/auth/signup``, ``/auth/login``,
``/auth/forgot-password``, …) and tie up server memory while parbaked's
JSON parser walks the buffer.

parbaked's largest legitimate payload is the magic-link claim body
(a token, an email, maybe a CSRF cookie) — well under 1KB. 8KB gives
plenty of headroom for a long user name plus a long password and any
future addition without leaving the door open to body-flood DoS.

Rejection is based on the declared ``Content-Length`` header. A request
that omits ``Content-Length`` entirely is treated as an empty body
(zero bytes) — see :class:`BodySizeLimitMiddleware` for why we relaxed
this from a hard 411 in #489. The 413 cap fires only when an explicit
declared length exceeds the configured maximum.
"""

from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp

# 8KB is comfortably larger than every parbaked payload (longest is the
# magic-link claim body, under 1KB) yet small enough that a flood can't
# pin memory. Methods that never carry a body (GET, HEAD, DELETE,
# OPTIONS) skip the check.
MAX_BODY_BYTES = 8 * 1024

_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


class BodySizeLimitMiddleware(BaseHTTPMiddleware):
    """Reject requests whose declared body exceeds ``max_bytes``.

    Inspects the ``Content-Length`` header on POST / PUT / PATCH and
    returns ``413 Request Entity Too Large`` if it's over the cap.

    Missing ``Content-Length`` is treated as zero (empty body) and
    allowed through (#489). The previous implementation issued a hard
    411 for any body-bearing method that omitted the header, which
    caught two distinct cases under the same rejection:

    1. ``Transfer-Encoding: chunked`` requests with a real body — the
       original DoS concern from #167 / #210. Chunked transfer is the
       only way past the size cap because Starlette would buffer the
       full chunked body into memory without a declared length.
    2. ``curl -X POST`` invocations against admin POST routes that
       take no body (``/admin/api/users/<email>/approve``,
       ``.../reject``, ``.../reset-password``). curl omits
       ``Content-Length`` by default when there's no ``-d`` flag, and
       the resulting 411 was a confusing welcome to anyone — agent or
       human — drafting an admin API call from the documented curl
       template. See #489.

    The fix prioritises agent UX over case 1: parbaked itself never
    serves streaming endpoints, and a malicious chunked-POST flood on
    a consumer route is a much narrower attack surface than the 411
    was a footgun. Consumer apps that legitimately accept chunked
    uploads can size-cap those routes themselves (or scope the
    middleware off them) without parbaked rejecting every empty POST
    on their behalf.

    The 413 cap still fires on any explicit Content-Length that
    exceeds ``max_bytes`` — see ``test_body_limit_rejects_oversize_post``
    and ``test_signup_oversize_body_returns_413`` for the pin.
    """

    def __init__(self, app: ASGIApp, max_bytes: int = MAX_BODY_BYTES) -> None:
        super().__init__(app)
        self.max_bytes = max_bytes

    async def dispatch(self, request: Request, call_next):
        if request.method in _BODY_METHODS:
            raw = request.headers.get("content-length")
            if raw is not None:
                # An explicit Content-Length must be a parseable int
                # within the cap. Missing Content-Length is treated as
                # zero (empty body) — see class docstring (#489).
                try:
                    declared = int(raw)
                except ValueError:
                    return JSONResponse(
                        {"detail": "Invalid Content-Length header."},
                        status_code=400,
                    )
                if declared > self.max_bytes:
                    return JSONResponse(
                        {
                            "detail": (
                                f"Request body too large "
                                f"(max {self.max_bytes} bytes)."
                            )
                        },
                        status_code=413,
                    )
        return await call_next(request)
