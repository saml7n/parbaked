"""Public ``@ratelimit`` per-route decorator (#916).

Consumer-facing wrapper around slowapi's per-IP rate limiter that
lets a custom route opt into the same bucket family the kernel's
auth/admin routes use, without the consumer having to reach into
``parbaked.ratelimit`` or ``app.state.limiter`` directly.

Usage::

    from fastapi import APIRouter, Request
    from parbaked import ratelimit

    router = APIRouter()

    @router.post("/")
    @ratelimit("5/minute")
    def submit(request: Request, body: ContactRequest):
        # Up to 5 requests in the minute window per client IP;
        # the 6th gets HTTP 429.
        return {"ok": True}

The argument is the standard slowapi rate-limit string — the same
syntax accepted by the ``PARBAKED_RATELIMIT_*`` environment variables.
``"5/minute"`` means **up to 5 requests in the minute window — the
6th gets 429** (slowapi's window-based semantics).

Keying model — per-IP, same bucket family as the kernel routes. See
:mod:`parbaked.ratelimit` for the IP-derivation rules (``X-Forwarded-For``
trust + the ``--no-proxy-headers`` contract). The decorator does NOT
introduce a parallel limiter; it binds against the per-app
:class:`slowapi.Limiter` created by
:func:`parbaked.ratelimit.install_rate_limiting`, accessed at request
time via ``request.app.state.parbaked.limiter`` (#793 Lift 6 — per-app
state, not module-level).

The route handler MUST accept a ``request: Request`` parameter —
slowapi reads the bucket key off the request. Without it the wrapper
raises ``RuntimeError`` at request time with a diagnostic that names
the fix.

Pre-#916 the AGENTS.md docs advertised this decorator but no
``ratelimit`` symbol was exported from ``parbaked`` — a user following
the docs hit ``ImportError`` or ``TypeError: 'module' object is not
callable`` immediately. Same shape as #873's ``require_admin``
paper-cut (advertised public surface that didn't exist). This module
is that gap's fix.

Implementation note — direct ``_check_request_limit`` call rather
than ``limiter.limit()`` wrapping. slowapi's stock decorator wraps
the handler in a sync-or-async function that, after the body returns,
tries to inject ``x-ratelimit-*`` headers onto the response by
reaching for a ``response: Response`` kwarg on the handler. That's
the contract the kernel's own auth handlers honour
(``signup(request, response, body)``). Consumer routes shouldn't have
to learn that contract just to apply a rate limit — the natural
shape is ``submit(request, body)`` returning a dict. We sidestep
the requirement by calling ``_check_request_limit`` directly: it
raises :class:`slowapi.errors.RateLimitExceeded` on the over-limit
case (slowapi's pre-registered exception handler builds the 429
response WITH the rate-limit headers attached), and on the
under-limit case we just call the handler and return its result —
no header injection on the 2xx, which mirrors how slowapi's own
header injection is a best-effort no-op when the handler doesn't
declare a Response param.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

from fastapi import Request


def _handler_accepts_request(func: Callable[..., Any]) -> bool:
    """Return True iff ``func``'s signature can receive a ``Request``.

    #940: a route handler that forgets the ``request: Request`` parameter
    pre-fix produced a request-time ``RuntimeError`` swallowed by
    FastAPI's exception handler into a silent HTTP 500 — no traceback in
    the server log unless the operator dug for it. The decorator's
    contract is exactly "give me a request", which is a STATIC property
    of the handler signature — there's no reason to wait for traffic to
    enforce it.

    We accept the param under either:

    - An explicit ``request: Request`` annotation on any positional or
      keyword param (the canonical, documented shape).
    - A param literally named ``request`` (regardless of annotation) —
      mirrors slowapi's own name-based lookup so a string-annotated
      ``request: "Request"`` (forward ref) or unannotated
      ``def handler(request, body)`` still satisfies the contract.
    - A ``**kwargs`` catch-all (we can't prove absence — fall through
      to the request-time check as defence in depth).

    Returns ``True`` iff at least one of those holds. ``False`` means
    the decorator should raise ``RuntimeError`` at decoration time.
    """
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        # Built-ins / C-implementations don't expose signatures. Fall
        # back to the request-time check rather than refusing to
        # decorate a callable we can't introspect.
        return True
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            # ``**kwargs`` could absorb a ``request=`` kwarg at call
            # time — can't statically disprove.
            return True
        if param.name == "request":
            return True
        # Annotation may be the class itself OR a string (under
        # ``from __future__ import annotations`` every annotation is
        # stringified until ``get_type_hints`` is called). Accept
        # either: the class identity for the runtime form, the bare
        # name ``"Request"`` for the stringified form. We deliberately
        # don't ``get_type_hints`` to resolve — that would import the
        # module's globals which the decorator runs at module-import
        # time, when those globals may not all be in place yet.
        annotation = param.annotation
        if annotation is Request:
            return True
        if isinstance(annotation, str) and annotation in (
            "Request",
            "fastapi.Request",
            "starlette.requests.Request",
        ):
            return True
    return False


def ratelimit(rate_str: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Return a FastAPI-route decorator that rate-limits the wrapped
    handler at ``rate_str`` per client IP.

    ``rate_str`` follows slowapi's standard rate-limit-string syntax —
    the same shape accepted by ``PARBAKED_RATELIMIT_*`` env vars.
    Examples: ``"5/minute"``, ``"20/hour"``, ``"5/2 minutes"``.
    Semantics are window-based: ``"5/minute"`` permits up to 5
    requests in the minute window; the 6th gets HTTP 429.

    The actual binding to the per-app :class:`slowapi.Limiter` is
    deferred to first-request time — the limiter is looked up off
    ``request.app.state.parbaked.limiter`` (per #793 Lift 6's
    app-isolation contract). slowapi's
    :meth:`~slowapi.Limiter.limit` is called once per (app, route)
    so the route is registered with the limiter's
    ``_route_limits`` table; subsequent requests hit the cached
    binding directly.

    The wrapped function MUST accept ``request: Request`` — slowapi
    needs it to extract the bucket key. The wrapper raises
    ``RuntimeError`` at request time if the parameter is missing
    rather than waiting for slowapi's lower-level "parameter
    `request` must be an instance of starlette.requests.Request"
    deep-stack error.

    Raises :class:`fastapi.HTTPException` (status 429) via slowapi's
    registered :class:`~slowapi.errors.RateLimitExceeded` handler when
    the bucket is exhausted. The 429 response carries the
    ``x-ratelimit-*`` headers slowapi sets so consumers can
    introspect the policy.
    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        # #940: enforce the ``request: Request`` parameter at decoration
        # time. Pre-fix the wrapper raised ``RuntimeError`` at request
        # time, which FastAPI's exception handler swallowed into a
        # silent HTTP 500 with no traceback in the server log. The
        # signature is a static property of the handler — there's no
        # reason to wait for traffic. Mirror @webhook's import-time
        # discipline (#940), but checked at the signature rather than
        # at the env-var level. Raised on import — the failing module
        # never finishes loading, so the bad route never registers.
        if not _handler_accepts_request(func):
            raise RuntimeError(
                f"@ratelimit-decorated handler {func.__name__!r} must "
                f"accept a ``request: Request`` parameter — slowapi "
                f"needs it to extract the per-IP bucket key. Add "
                f"``request: Request`` to the handler signature (any "
                f"position) and re-import the module."
            )
        # Per-limiter cache of "did we already register this func
        # with this limiter's ``_route_limits`` table". Registration
        # mutates the limiter, so we only do it once per (limiter,
        # func) pair. Keyed on ``id(limiter)`` so two parbaked apps
        # in one process (pytest fixtures, mounted multi-tenant) each
        # get an independent registration.
        registered: set[int] = set()

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            request = kwargs.get("request")
            if request is None:
                for arg in args:
                    if isinstance(arg, Request):
                        request = arg
                        break
            if request is None:
                raise RuntimeError(
                    "@ratelimit-decorated route must accept a "
                    "``request: Request`` parameter — slowapi needs it "
                    "to extract the bucket key. Add ``request: Request`` "
                    "to the handler signature."
                )

            # Late import — keep ``parbaked.auth.ratelimit`` cheap and
            # break the import cycle (the auth package is imported by
            # the kernel runtime).
            from parbaked.runtime import _pb_from_request

            pb = _pb_from_request(request)
            limiter = getattr(pb, "limiter", None)
            if limiter is None:
                raise RuntimeError(
                    "request.app.state.parbaked.limiter is not set — "
                    "this parbaked app didn't wire rate limiting. "
                    "The kernel installs it automatically; this only "
                    "fires if Parbaked.install was bypassed."
                )

            cache_key = id(limiter)
            if cache_key not in registered:
                # Register this function's rate-limit with the limiter's
                # ``_route_limits`` table. slowapi's stock ``.limit()``
                # decorator does this as a side effect of building its
                # response-wrapping closure; we want the registration
                # without the closure (see the module docstring on why).
                # Calling ``.limit(rate_str)(func)`` and discarding the
                # returned wrapper is the smallest way to reuse slowapi's
                # parsing + registration without re-implementing them
                # — the wrapper-build side effect is harmless because
                # we don't invoke it (we call func directly below).
                limiter.limit(rate_str)(func)
                registered.add(cache_key)

            # Check the per-IP bucket. ``_check_request_limit`` is
            # slowapi's own private hook the stock decorator calls; on
            # over-limit it raises ``RateLimitExceeded``, which the
            # app-level handler registered by ``install_rate_limiting``
            # converts to a 429 with the standard ``x-ratelimit-*``
            # headers. ``in_middleware=False`` mirrors the stock
            # decorator's call (we're at handler scope, not middleware).
            #
            # Skip when the pre-handler middleware
            # (:class:`parbaked.ratelimit._PreHandlerRateLimitMiddleware`,
            # #922) already counted this request — that's the
            # ASGI-scope counter the kernel installs to close the
            # pre-handler-rejection bypass. Double-counting would
            # halve the documented limit (the 6th request would 429
            # at the 4th hit). slowapi's own stock decorator honours
            # the same marker; we mirror that contract.
            if not getattr(request.state, "_rate_limiting_complete", False):
                limiter._check_request_limit(request, func, False)
                request.state._rate_limiting_complete = True

            return func(*args, **kwargs)

        return wrapper

    return decorator


__all__ = ["ratelimit"]
