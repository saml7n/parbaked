"""Request-body size limit middleware (#167, #489, #533).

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
(zero bytes) for non-parbaked-owned routes — see
:class:`BodySizeLimitMiddleware` for why we relaxed this from a hard
411 in #489. The 413 cap fires only when an explicit declared length
exceeds the configured maximum.

The chunked-transfer bypass that #489's relaxation opened up
(``Transfer-Encoding: chunked`` with no ``Content-Length`` lets an
attacker stream an arbitrarily large body past the cap) is closed for
parbaked-owned paths in #533: any request to ``/auth/*`` or
``/admin/*`` that uses chunked transfer encoding is refused with a 411
before the body is consumed. Consumer-owned routes outside those
prefixes still accept **chunked-transfer-encoded** streaming uploads
if the consumer wires them — the 411 chunked-refusal is the
parbaked-owned-only carve-out (#944). A declared ``Content-Length``
above the 8KB cap still trips the 413 globally on EVERY path,
including consumer routes; the cap is not scoped to parbaked-owned
prefixes. So "streaming uploads on consumer routes" specifically
means ``Transfer-Encoding: chunked`` without a declared
``Content-Length``, never a large declared-length body.
"""

from __future__ import annotations

from starlette.datastructures import UploadFile
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Match
from starlette.types import ASGIApp

from parbaked._kernel_routes import (
    ClaimKind,
    ClaimResult,
    claim_check,
    get_kernel_owned_prefixes,
)


def _upload_file_slots(ann: object) -> int:
    """Return how many upload-file slots an annotation represents (0 if not an UploadFile)."""
    import types
    from collections.abc import Sequence
    from typing import Union, get_args, get_origin

    if isinstance(ann, type) and issubclass(ann, UploadFile):
        return 1
    origin = get_origin(ann)
    args = get_args(ann)
    if origin in (Union, types.UnionType):
        return max((_upload_file_slots(a) for a in args), default=0)
    if (
        isinstance(origin, type)
        and issubclass(origin, (list, tuple, set, Sequence))
        and any(_upload_file_slots(a) > 0 for a in args)
    ):
        return 10
    return 0


def _count_dependant_upload_files(dependant: object) -> int:
    count = 0
    for param in getattr(dependant, "body_params", None) or ():
        field_info = getattr(param, "field_info", None)
        ann = getattr(field_info, "annotation", None)
        count += _upload_file_slots(ann)
    for sub in getattr(dependant, "dependencies", None) or ():
        count += _count_dependant_upload_files(sub)
    return count


def _count_upload_file_params(request: Request) -> int:
    """Count ``UploadFile`` parameters on the route matching ``request``."""
    app = getattr(request, "app", None)
    routes = getattr(app, "routes", None)
    if not routes:
        return 0
    for route in routes:
        match, _ = route.matches(request.scope)
        if match != Match.FULL:
            continue
        dependant = getattr(route, "dependant", None)
        return _count_dependant_upload_files(dependant) if dependant is not None else 0
    return 0


# 8KB is comfortably larger than every parbaked payload (longest is the
# magic-link claim body, under 1KB) yet small enough that a flood can't
# pin memory. Methods that never carry a body (GET, HEAD, DELETE,
# OPTIONS) skip the check.
MAX_BODY_BYTES = 8 * 1024

_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})

#: URL prefixes parbaked owns end-to-end and for which the body-size
#: cap is the load-bearing defence against unauthenticated body-flood
#: DoS (#533). The auth router lives under ``/auth/`` (its
#: ``/auth/admin/*`` HTML surface included), the admin tree under
#: ``/admin/`` (broader than the route-reservation contract — the cap
#: is defence-in-depth over the whole kernel-route surface, including
#: any consumer ``/admin/foo`` HTML POST). Consumer-owned routes
#: outside ``/auth/`` and ``/admin/`` (``routes/api/*.py``,
#: ``routes/webhooks/*.py``, custom mounts) are deliberately outside
#: this set — a consumer who wants streaming uploads on their own
#: routes shouldn't be forced into the parbaked-shaped rejection
#: contract.
#:
#: Single source of truth post-#877: :mod:`parbaked._kernel_routes`
#: (``get_kernel_owned_prefixes()``). This is the BROADER kernel-owned
#: surface — superset of the reservation surface used by
#: :mod:`parbaked._reserved_paths` and
#: :mod:`parbaked.content_type_guard`.
#:
#: Kept as a tuple so the membership check is a single startswith()
#: sweep rather than a regex; the prefix list is short and stable, and
#: the middleware runs on every request.
_PARBAKED_OWNED_PREFIXES = get_kernel_owned_prefixes()


class BodySizeLimitMiddleware(BaseHTTPMiddleware):
    """Reject requests whose declared body exceeds ``max_bytes``.

    Inspects the ``Content-Length`` header on POST / PUT / PATCH and
    returns ``413 Request Entity Too Large`` if it's over the cap.

    Missing ``Content-Length`` is treated as zero (empty body) and
    allowed through (#489) for routes outside the parbaked-owned
    prefix set. The previous implementation issued a hard 411 for any
    body-bearing method that omitted the header, which caught two
    distinct cases under the same rejection:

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

    #489 traded case 1 away to fix the case-2 UX. #533 (this fix)
    splits the difference back the right way: we still want the empty-
    body POST to ``/admin/api/users/<email>/approve`` to succeed
    (curl's documented template), and we still don't want to second-
    guess a consumer's chunked upload on their own routes — but a
    ``Transfer-Encoding: chunked`` POST to ``/auth/signup`` with a
    multi-MB body is unambiguously an attack: the auth router doesn't
    accept streaming input, parbaked's own routes never legitimately
    receive chunked bodies, and pre-#533 the 8KB cap was silently
    bypassed because the middleware checked ``Content-Length`` only
    while Starlette happily buffered the full chunked body into memory
    before the JSON parser tripped a 422. With concurrent connections
    that's a memory-exhaustion vector requiring no authentication.

    The fix is scoped to paths under ``/auth/*`` and ``/admin/*`` —
    the prefixes parbaked owns end-to-end. Within those prefixes any
    chunked POST / PUT / PATCH is refused with 411 before the body is
    read; outside them (consumer ``routes/api/*.py``, custom mounts,
    SPA static-asset POSTs) the post-#489 behaviour is unchanged so
    legitimate **chunked-transfer-encoded** streaming uploads keep
    working (#944 docstring scope-fix — only the chunked-TE path is
    consumer-route-permissive; a declared ``Content-Length`` above
    ``max_bytes`` still trips the 413 globally on every path,
    including consumer routes). Operators who want a different policy
    — e.g. reject chunked across the board — can subclass the
    middleware and override the prefix tuple.

    The middleware runs at ASGI-level, before FastAPI's route matching,
    so the prefix check is a path-string match against
    ``request.url.path`` rather than a route-table lookup. Acceptable
    because the parbaked-owned prefixes are stable: ``/auth/*`` /
    ``/admin/*`` are the documented kernel-route surface and consumer
    apps are barred from claiming the subset reserved by the
    route-reservation contract (``/auth/*`` and ``/admin/api/*`` —
    authoritative source: :func:`parbaked._reserved_paths.is_reserved_path`
    / #789). The body-cap prefix set here is intentionally broader
    than the reservation contract: ``/admin/*`` (not just
    ``/admin/api/*``) is body-capped because parbaked-owned admin HTML
    POSTs also live under ``/auth/admin/*`` and the cap is a
    defence-in-depth wrapper around the whole kernel-route surface.
    The narrower reservation surface — what a consumer's
    ``routes/*.py`` file may not claim — is the
    ``_reserved_paths`` set.

    The 413 cap still fires on any explicit Content-Length that
    exceeds ``max_bytes`` — see ``test_body_limit_rejects_oversize_post``
    and ``test_signup_oversize_body_returns_413`` for the pin.
    """

    def __init__(
        self,
        app: ASGIApp,
        max_bytes: int = MAX_BODY_BYTES,
        *,
        upload_max_bytes: int | None = None,
    ) -> None:
        super().__init__(app)
        self.max_bytes = max_bytes
        self.upload_max_bytes = upload_max_bytes

    def _path_is_parbaked_owned(self, path: str) -> bool:
        """True if ``path`` falls under a parbaked-owned URL prefix.

        Module-level helper rather than a class constant lookup so a
        subclass that wants to extend the prefix set (e.g. a consumer
        who has a streaming-upload route outside ``/auth/*`` /
        ``/admin/*``) can override one method instead of monkey-patching
        a tuple.

        Post-#929 the membership check delegates to the unified
        :func:`parbaked._kernel_routes.claim_check` registry with
        :attr:`ClaimKind.BODY_CAP` — same broad-surface semantic
        (``/auth/*``, ``/admin/*``) as the pre-#929 inline
        ``startswith`` sweep, but routed through the single source of
        truth alongside the reservation check
        (:func:`parbaked._reserved_paths.is_reserved_path`), the
        runtime autoloader collision check, and the MCP
        ``tool_add_route``. The BODY_CAP / RESERVATION asymmetry —
        ``/admin/foo`` is body-capped but consumer-territory for
        routing — is the documented behaviour the registry's kind
        axis makes explicit.
        """
        return claim_check(path, kind=ClaimKind.BODY_CAP) is ClaimResult.KERNEL_OWNED

    async def dispatch(self, request: Request, call_next):
        if request.method in _BODY_METHODS:
            # ``Transfer-Encoding: chunked`` on a parbaked-owned path is
            # refused before the body is consumed (#533). The cap is
            # declared-length-only on the wire; chunked transfer has no
            # ``Content-Length`` so the previous check let an
            # arbitrarily large streamed body land in memory. Scoping
            # to ``/auth/*`` / ``/admin/*`` keeps the rejection
            # narrowly on the prefixes parbaked owns end-to-end —
            # consumer routes outside that set still accept streaming
            # bodies if the consumer wires them.
            transfer_encoding = request.headers.get("transfer-encoding", "")
            # ``Transfer-Encoding`` can be a comma-separated list of
            # codings (``gzip, chunked``) — match the token, not an
            # exact-equal compare. ASGI lowercases header names but
            # values keep their on-wire case; lowercase for the
            # comparison so ``Chunked`` / ``CHUNKED`` are caught too.
            tokens = {tok.strip().lower() for tok in transfer_encoding.split(",")}
            if "chunked" in tokens and self._path_is_parbaked_owned(request.url.path):
                return JSONResponse(
                    {
                        "detail": (
                            f"Transfer-Encoding: chunked is not accepted "
                            f"on parbaked-owned routes (max body "
                            f"{self.max_bytes} bytes; declare "
                            f"Content-Length instead)."
                        )
                    },
                    status_code=411,
                )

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
                effective_max = self.max_bytes
                if (
                    self.upload_max_bytes is not None
                    and not self._path_is_parbaked_owned(request.url.path)
                    and request.headers.get("content-type", "")
                    .lower()
                    .startswith("multipart/form-data")
                ):
                    file_count = _count_upload_file_params(request)
                    if file_count > 0:
                        effective_max = max(self.max_bytes, self.upload_max_bytes * file_count)
                if declared > effective_max:
                    return JSONResponse(
                        {"detail": (f"Request body too large (max {effective_max} bytes).")},
                        status_code=413,
                    )
        return await call_next(request)
