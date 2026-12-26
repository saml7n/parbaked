"""Content-Type guard middleware — JSON-only endpoints reject non-JSON
bodies with HTTP 415 (TESTER a31 Phase 2B, structural fix for the
multipart-leak family).

**The bug.** Pre-fix, POSTing ``multipart/form-data`` (or
``application/x-www-form-urlencoded``, or ``text/plain``) to a
JSON-only endpoint like ``/auth/signup``, ``/auth/login``,
``/auth/forgot-password`` produced a **422** whose ``input`` field
echoed the raw request body — including the bare password value in
plaintext. The a31 walker (#856) handles ``password=VALUE`` shapes
inside *scalar string* ``input`` values, but multipart bodies have no
``=`` boundary and the walker passed them through verbatim.

The broader root cause: JSON-only endpoints accept and echo non-JSON
content types. ``422 Unprocessable Entity`` also has the wrong HTTP
semantics — 422 means "valid request, failed validation"; a
content-type mismatch is "client sent the wrong shape entirely," which
is what ``415 Unsupported Media Type`` is for.

**The fix.** ASGI middleware mounted at :class:`parbaked.app.Parbaked`
install time inspects every POST / PUT / PATCH to a
parbaked-reserved subtree (``/auth/*`` or ``/admin/api/*``). If the
request carries a body AND the ``Content-Type`` header isn't
``application/json``, short-circuit to **HTTP 415** with a
parbaked-standard error envelope (``{"detail": "..."}``) BEFORE
pydantic ever touches the body. Closes form-encoded, multipart,
text/plain, and every future content-type variant in one move — a
future agent-added JSON route under ``/auth/*`` or ``/admin/api/*``
inherits the rejection without thinking about it.

**Scoping.** The guard fires only on parbaked-reserved subtrees
(``/auth/*`` and ``/admin/api/*``), matching the same prefix surface
:mod:`parbaked.body_limit` uses for its chunked-transfer reject (#533).
Consumer-owned routes outside those prefixes (``routes/api/*.py``,
custom mounts, webhooks) keep accepting whatever content-type the
consumer wires.

**Exemptions.** These parbaked routes under ``/auth/*`` are
intentionally form-based — see :data:`_FORM_BASED_PATH_PATTERNS`:

  * ``POST /auth/admin/login`` — admin password / email login form
  * ``POST /auth/admin/logout`` — admin logout (CSRF-only form)
  * ``POST /auth/admin/maintenance`` — maintenance mode form
  * ``POST /auth/admin/jobs/recurring/{pause,resume}`` — recurring schedule form
  * ``POST /auth/admin/api/jobs/{job_id}/{retry,cancel,purge}`` — job actions
  * ``POST /auth/admin/{user_id}/approve`` — admin action form
  * ``POST /auth/admin/{user_id}/reject`` — admin action form
  * ``POST /auth/reset/{token}`` — password reset form
  * ``POST /auth/invite/{token}`` — invite signup form
  * ``POST /auth/magic-link/{token}`` — magic-link confirmation form

These are exempted from the 415-reject. They use FastAPI ``Form(...)``
parameters and read ``application/x-www-form-urlencoded`` bodies by
design; rejecting them would break browser-driven flows + the password-
reset link the user clicks from their inbox.

The exempt list is path-pattern based (not content-type based), which
means a form-based route still rejects a ``text/plain`` or
``multipart/form-data`` body if FastAPI's own ``Form`` parser rejects
it — that's the existing 422 path and isn't a leak surface (the
``Form``-parameter route's ``input`` echo is governed by the same
:func:`parbaked.auth.validators._redact_password_inputs` walker that
handles JSON 422s).

**Why ASGI-level middleware vs FastAPI dependency.** Mounting once at
``Parbaked.install()`` time means a future-added router (consumer
plugin, a v1.5 admin tree split-out) automatically inherits the
guard. A FastAPI dependency-per-route would require every new
JSON-body route to remember to declare it — exactly the failure mode
the structural fix is supposed to close.

**Invariant.** JSON-only endpoints under ``/auth/*`` and
``/admin/api/*`` MUST return HTTP 415 for any non-``application/json``
Content-Type with a body, BEFORE pydantic touches the body. The
exempt list of form-based routes (above) is the only crack and is
pinned by per-route tests.
"""

from __future__ import annotations

import re

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp

from parbaked._kernel_routes import get_reserved_route_prefixes

#: HTTP methods that can carry a body and whose body-bearing variant we
#: want to gate. GET / HEAD / DELETE / OPTIONS are passed through —
#: even when a client illegally attaches a body to one, FastAPI ignores
#: it and the route handler never sees it.
_BODY_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH"})

#: URL prefixes parbaked owns end-to-end. Matches the route-reservation
#: contract in :mod:`parbaked._reserved_paths` (single source of truth
#: in :mod:`parbaked._kernel_routes` post-#877): the auth router lives
#: under ``/auth/`` (including its ``/auth/admin/*`` HTML surface) and
#: the JSON admin API under ``/admin/api/``. Consumer-owned routes are
#: deliberately outside this set — a consumer who wires a
#: ``multipart/form-data`` upload route on ``routes/api/upload.py``
#: shouldn't get rejected by parbaked's JSON-only gate.
_PARBAKED_OWNED_PREFIXES: tuple[str, ...] = get_reserved_route_prefixes()

#: Path patterns for the parbaked routes that legitimately accept
#: ``application/x-www-form-urlencoded`` bodies (form-based admin and
#: password-reset routes). The middleware skips the 415-reject for any
#: request whose path matches one of these patterns.
#:
#: Patterns are anchored regexes so a partial match (e.g. a consumer
#: route at ``/auth/admin/login/extra``) can't accidentally inherit the
#: exemption. ``{user_id}`` is matched as a UUID-shaped segment;
#: ``{token}`` is matched as any non-slash segment (tokens are
#: opaque URL-safe base64 strings, not constrained to UUID shape).
#:
#: KEEP IN SYNC with the form-based route declarations in
#: :func:`parbaked.admin.build_admin_router` and
#: :func:`parbaked.auth.router.build_auth_router`. If another
#: form-based parbaked route is ever added, append it here and add a
#: ``test_<route>_form_post_still_works`` regression test.
_FORM_BASED_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    # POST /auth/admin/login — admin password / email login form
    re.compile(r"^/auth/admin/login/?$"),
    # POST /auth/admin/logout — admin logout (CSRF-only form)
    re.compile(r"^/auth/admin/logout/?$"),
    re.compile(r"^/auth/admin/maintenance/?$"),
    re.compile(r"^/auth/admin/jobs/recurring/(?:pause|resume)/?$"),
    re.compile(r"^/auth/admin/api/jobs/-?[0-9]+/(?:retry|cancel|purge)/?$"),
    # POST /auth/admin/{user_id}/approve — admin action form. UUID match
    # is intentionally generous (8-4-4-4-12 hex) so any well-formed UUID
    # path landing on the route is exempted; the FastAPI router still
    # enforces the actual UUID type at param-parse time.
    re.compile(
        r"^/auth/admin/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
        r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/approve/?$"
    ),
    # POST /auth/admin/{user_id}/reject — admin action form
    re.compile(
        r"^/auth/admin/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
        r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/reject/?$"
    ),
    # POST /auth/reset/{token} — password reset form. Token is opaque
    # URL-safe text (alphanumerics + ``-`` + ``_`` + ``.`` for JWT-shape
    # dots). Match any non-slash segment so a future token-format change
    # doesn't silently start 415-rejecting the reset form.
    re.compile(r"^/auth/reset/[^/]+/?$"),
    re.compile(r"^/auth/invite/[^/]+/?$"),
    re.compile(r"^/auth/magic-link/(?!request(?:/|$)|verify(?:/|$))[^/]+/?$"),
)


def _path_is_parbaked_owned(path: str) -> bool:
    """True if ``path`` falls under a parbaked-reserved subtree.

    Mirrors :func:`parbaked.body_limit.BodySizeLimitMiddleware._path_is_parbaked_owned`'s
    contract — a single ``startswith()`` sweep over the prefix tuple,
    case-sensitive (matches Starlette's case-sensitive route matching).
    """
    return any(path.startswith(prefix) for prefix in _PARBAKED_OWNED_PREFIXES)


def _path_is_form_exempt(path: str) -> bool:
    """True if ``path`` matches one of the form-based exempt routes.

    Case-sensitive regex match against :data:`_FORM_BASED_PATH_PATTERNS`.
    Returns False for any path the middleware should subject to the
    JSON Content-Type check.
    """
    return any(pattern.match(path) for pattern in _FORM_BASED_PATH_PATTERNS)


def _content_type_is_json(content_type_header: str | None) -> bool:
    """True if ``content_type_header`` declares ``application/json``.

    Tolerates the standard ``application/json; charset=utf-8`` suffix
    and ignores leading / trailing whitespace. Returns False for the
    empty / missing header (an empty Content-Type with a body is
    treated as a content-type mismatch — clients sending a JSON body
    MUST declare it, per the parbaked contract).

    JSON variants like ``application/vnd.api+json`` are deliberately
    NOT accepted — parbaked's JSON routes are vanilla
    ``application/json``, and accepting a ``+json`` suffix would let
    an attacker slip a non-vanilla content-type past the gate that
    pydantic might then fail to parse differently.
    """
    if not content_type_header:
        return False
    # Take the part before the first ``;`` (parameter separator) and
    # case-fold for comparison — RFC 7231 §3.1.1.1 makes the media-type
    # name case-insensitive.
    media_type = content_type_header.split(";", 1)[0].strip().lower()
    return media_type == "application/json"


def _request_carries_body(request: Request) -> bool:
    """True if the request appears to carry a body.

    We treat the presence of either ``Content-Length`` > 0 or any
    ``Transfer-Encoding`` value as "carries a body." A POST with
    ``Content-Length: 0`` and no Content-Type (the curl-no-d shape)
    is treated as bodyless and passes through — same precedent as
    :class:`parbaked.body_limit.BodySizeLimitMiddleware`'s
    missing-header tolerance after #489.

    Returns False on a malformed (non-int) ``Content-Length`` —
    :class:`parbaked.body_limit.BodySizeLimitMiddleware` will reject
    that request with its own 400 before this middleware's decision
    matters, but defending in depth here keeps the guard's contract
    independent of the body-limit middleware's ordering.
    """
    content_length_raw = request.headers.get("content-length")
    if content_length_raw is not None:
        try:
            declared = int(content_length_raw)
        except ValueError:
            return False
        if declared > 0:
            return True
    transfer_encoding = request.headers.get("transfer-encoding", "")
    return bool(transfer_encoding.strip())


class ContentTypeGuardMiddleware(BaseHTTPMiddleware):
    """Reject non-JSON bodies on JSON-only parbaked routes with HTTP 415.

    Scope: POST / PUT / PATCH requests to paths under ``/auth/*`` or
    ``/admin/api/*`` that aren't on the form-based exempt list (see
    :data:`_FORM_BASED_PATH_PATTERNS`). A request that carries a body
    AND declares a non-``application/json`` Content-Type is
    short-circuited to 415 BEFORE the body is read.

    Response shape: ``{"detail": "Content-Type must be application/json."}``
    in a :class:`JSONResponse` — matches every other parbaked error
    envelope (HTTPException default, 422 validation errors, 413
    body-too-large) so callers can parse the error uniformly.

    Pass-through cases (all return ``await call_next(request)``):

    1. GET / HEAD / DELETE / OPTIONS — methods that don't carry bodies
       in the parbaked contract.
    2. Path outside ``/auth/*`` and ``/admin/api/*`` — consumer
       territory.
    3. Path matches a form-based exempt pattern — admin login /
       logout / approve / reject form, password-reset and signup invite forms.
    4. No body declared (Content-Length absent or zero, no
       Transfer-Encoding) — empty-body POSTs to admin JSON endpoints
       (e.g. ``POST /admin/api/users/<email>/approve`` with no body)
       are the documented curl shape and must keep working.
    5. Content-Type is ``application/json`` (with or without a
       parameter suffix like ``; charset=utf-8``).
    """

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(self, request: Request, call_next):
        if request.method not in _BODY_METHODS:
            return await call_next(request)
        path = request.url.path
        if not _path_is_parbaked_owned(path):
            return await call_next(request)
        if _path_is_form_exempt(path):
            return await call_next(request)
        if not _request_carries_body(request):
            return await call_next(request)
        if _content_type_is_json(request.headers.get("content-type")):
            return await call_next(request)
        # Body present, route is JSON-only, content-type isn't JSON →
        # 415 Unsupported Media Type before pydantic sees the body.
        return JSONResponse(
            {"detail": "Content-Type must be application/json."},
            status_code=415,
        )
