"""JSON+Bearer admin API (#359).

Programmatic counterpart to the CSRF-gated HTML admin form posts in
:mod:`parbaked.admin`. Same operations — approve / reject / list / show /
issue reset link — but called as JSON over ``Authorization: Bearer <jwt>``
instead of cookie-session + double-submit form posts.

**Why a second admin surface.** The HTML form admin is right for a
browser-driven operator; the CSRF dance (GET to plant the cookie, then
form POST with the matching token) is essentially impossible for
non-browser callers — CI harnesses, ChatOps bots, AI agents driving
parbaked from another service, a custom React admin panel sitting on
top of parbaked. Pre-#359 those callers had two unfriendly choices:
``subprocess.run(["parbaked", "users", "approve", email])`` (needs the
binary on PATH + a writable DB path on the calling host), or a fragile
script that establishes the admin cookie session then extracts the
CSRF token out of a follow-up GET. Neither pattern survives contact
with real test automation. The JSON+Bearer surface is the third leg
the existing CLI / MCP / HTTP triad implied — same operations layer
(``parbaked.auth.service`` for the state transitions,
``parbaked.operations.users`` for the user projections) so audit events,
hook firings, and idempotency guarantees are byte-for-byte identical
to the other two surfaces (the three-surface parity pinned by #332 +
#356).

**Auth shape.** The Bearer token is the same admin session JWT the
admin cookie carries today — minted by
:func:`create_admin_session_token`, verified by
:func:`verify_admin_session_token`. We deliberately don't introduce a
separate "admin Bearer JWT" type: one signing surface, one revocation
table (``_parbaked_admin_revocations``), one TTL knob.

**Status codes for unauthed callers.**

- No ``Authorization`` header → 401 ``Not authenticated``.
- ``Authorization: Bearer <admin-token>`` that decodes + audience-matches
  → admin, request proceeds.
- ``Authorization: Bearer <user-token>`` (regular ``/auth/login`` JWT)
  → 403 ``Admin role required``. The distinction matters: a regular
  user JWT is a *valid* credential, just not the right one for this
  surface, so the caller knows they have to swap the token — not
  refresh it.
- Anything else (garbage, expired admin token, wrong audience) → 401
  ``Invalid or expired admin token``.
"""

from __future__ import annotations

from base64 import b64decode, urlsafe_b64encode
from collections.abc import Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, StrictInt, field_validator
from slowapi import Limiter
from sqlmodel import Session, col, select

from parbaked._clientip import client_ip

# ``_is_revoked`` lives in ``parbaked.admin`` — same revocation table
# (``_parbaked_admin_revocations``) the HTML admin and the cookie-
# logout endpoint use. The leading underscore is a soft "internal"
# signal but it's load-bearing for the security contract; importing
# from the canonical location keeps the two surfaces consistent.
from parbaked.admin import _is_revoked, _revoke_jti
from parbaked.auth.jwt import InvalidTokenError, decode_jwt
from parbaked.auth.models import User, UserStatus
from parbaked.auth.tokens import (
    InvalidAdminSession,
    create_password_reset_token,
    verify_admin_session_token,
)
from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailTransport
from parbaked.email.templates import Templates
from parbaked.hooks import Hooks
from parbaked.logging import log_event
from parbaked.maintenance import MaintenanceOptions, MaintenanceState
from parbaked.operations.api_keys import (
    ApiKeyLimitExceededError,
    ApiKeyNotFoundError,
    api_key_view_dict,
    authenticate_api_key,
    create_api_key,
    is_api_key_format,
    list_api_keys,
    revoke_api_key,
)
from parbaked.operations.users import (
    ApproveOutcome,
    InviteLinkAlreadyUsedError,
    InviteLinkNotFoundError,
    RejectOutcome,
    approve_user,
    create_invite_link,
    reject_user,
    revoke_invite_link,
)

# #1009: the user-view projections moved to
# ``parbaked.operations.users`` — the docstring contract was always
# "field names + value types in lock-step with the MCP / CLI surfaces",
# but the three surfaces each carried their OWN copy, and all three
# emitted tz-NAIVE timestamps (the missed sibling of the #1005 jobs-
# projection fix). One shared, ``as_utc``-coercing projection now
# serves all six sites; bound under the historical names so the route
# code below (and any pinned tests) read unchanged.
from parbaked.operations.users import (
    user_list_item_dict as _user_list_item_dict,
)
from parbaked.operations.users import (
    user_view_dict as _user_view_dict,
)
from parbaked.realtime import close_realtime_owner

# Bearer credential extractor. ``auto_error=False`` so we can produce
# the parbaked-standard 401 detail string instead of FastAPI's default
# ``Not authenticated`` with the ``WWW-Authenticate`` header dance.
_bearer = HTTPBearer(
    scheme_name="AdminBearer",
    description="Admin session JWT (from admin_bearer or /auth/admin/login).",
    auto_error=False,
)


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------


class _ApproveRejectBody(BaseModel):
    """Optional body for approve / reject. Default ``email_user=True``
    matches the CLI / HTML admin default — the welcome / rejection email
    fires unless the caller opts out. Set ``email_user=False`` when the
    caller has its own notification channel (Slack bot pinging the user
    in-app) or when moderating obvious junk where re-emailing would only
    irritate a spam target."""

    email_user: bool = Field(
        default=True,
        description=(
            "Whether to send the approval / rejection email to the user. "
            "Defaults to True — set False to suppress, e.g. when the caller "
            "has its own notification channel."
        ),
    )


class _InviteBody(BaseModel):
    email: str | None = Field(default=None, max_length=254)
    expires_hours: int | None = Field(default=None, ge=1, le=720)


class _CreateApiKeyBody(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=list)
    expires_in_days: StrictInt | None = Field(default=None, ge=1)

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class _UserListItem(BaseModel):
    id: str
    email: str
    name: str
    status: UserStatus
    email_verified: bool
    created_at: str | None


class _UserListPage(BaseModel):
    ok: bool
    users: list[_UserListItem]
    next_cursor: str | None = Field(
        description="Pass as cursor for the next page; null on the last page."
    )


def _decode_user_cursor(cursor: str) -> UUID:
    try:
        decoded = b64decode(cursor, altchars=b"-_", validate=True).decode("ascii")
        user_id = UUID(decoded)
        if str(user_id) != decoded.lower():
            raise ValueError
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid cursor: expected a base64-encoded user UUID",
        ) from exc
    return user_id


class _NullTransport:
    """No-op transport for the ``email_user=False`` branch.

    Mirrors the CLI's ``_NullEmail`` and the MCP ``tool_users_reject``'s
    inline equivalent — accepts ``send(...)`` and silently drops the
    message. Used when the caller wants the state transition without
    the user-facing email (e.g. moderating obvious junk where the
    rejection notice would only irritate a spam target).
    """

    def send(self, message) -> None:  # noqa: ARG002 — protocol stub
        return None


def _find_user_by_email(session: Session, email: str) -> User:
    """Resolve a user by email (case-insensitive). Raises 404 on miss.

    Emails are stored lower-cased at signup (#164), so a caller passing
    ``Foo@x.com`` resolves the same row as ``foo@x.com`` — same
    discipline the CLI ``_find_user`` and MCP ``tool_users_show`` use,
    so the three surfaces never disagree about whether a user exists.

    Shape guard (#981). Before the DB lookup, the ``{email}`` path-param
    is run through the single shared
    :func:`parbaked.auth._email_shape.email_shape_error_envelope` helper
    that the CLI ``users`` verbs (#965) and the MCP ``tool_users_*``
    tools (#934/#957) already consume. A malformed shape
    (``not-an-email``, ``@``, ``foo@``) is rejected with a structured
    400 carrying the canonical ``invalid email format: '<value>'`` core
    message — byte-consistent with the other two surfaces — INSTEAD of
    falling through to the misleading ``no user with email ...`` 404 a
    well-formed-but-absent address gets. This is the third consumer of
    the shared helper; the invariant is that EVERY email-input surface
    validates shape via that one helper and rejects identically (locked
    by ``test_email_shape_parity_all_surfaces.py``).

    400 (not 422) matches the sibling input-validation error in this
    module — the ``invalid status_filter`` 400 on ``GET /users`` (#569)
    — so the admin API's own validation-failure status code stays
    consistent across its routes.

    The canonical message embeds the offending value via ``repr`` (the
    ``!r`` in the shared helper), which is the same sanitisation the CLI
    / MCP envelopes apply: control bytes / newlines are escaped, so the
    path-param can't inject raw bytes into the JSON ``detail`` (the
    Phase 2G log-injection concern). The response is ``application/json``
    + ``X-Content-Type-Options: nosniff`` so there is no HTML-render /
    XSS surface either way.
    """
    from parbaked.auth._email_shape import (
        email_shape_error_envelope,
        normalize_email,
    )

    # #1001: whitespace-normalize BEFORE validating — pydantic accepts
    # a padded address and validates the stripped form, so without this
    # rebind a ``/users/alice@x.com%20`` path-param passes the shape
    # guard and then misses the lookup below as a confusing 404.
    email = normalize_email(email)
    shape_error = email_shape_error_envelope(email)
    if shape_error is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=shape_error["error"],
        )

    user = session.exec(select(User).where(User.email == email.lower())).first()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no user with email {email!r}",
        )
    return user


# ---------------------------------------------------------------------------
# Bearer-admin dependency
# ---------------------------------------------------------------------------


def _make_admin_bearer(
    config: ParbakedConfig,
    get_session: Callable[..., Session],
) -> Callable[..., dict]:
    """Build the FastAPI dependency that authorises an admin Bearer token.

    Two failure modes, deliberately distinguished by status code:

    - 401 when the caller didn't present a usable credential at all
      (no header, garbage token, expired admin token, wrong signature),
      OR when the token's JTI has been revoked via the cookie-flow
      logout (``_parbaked_admin_revocations`` table — #424).
    - 403 when the caller presented a *valid* user JWT — they're
      authenticated as a normal user but this surface requires the
      admin token. Surfaces as ``Admin role required`` so the caller
      knows they have to swap the credential, not refresh it.

    Takes ``get_session`` because revocation lookup needs a DB session.
    """

    def _require_admin_bearer(
        creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
        session: Session = Depends(get_session),
    ) -> dict:
        if creds is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated",
            )

        token = creds.credentials

        # Happy path: the token decodes as an admin session JWT
        # (audience-scoped, minted by ``create_admin_session_token``).
        # The Bearer-presented token IS the same admin session JWT
        # the cookie carries — an admin can copy it out of their
        # browser DevTools to drive the JSON API. So a logout via the
        # cookie-flow (which writes the jti into
        # ``_parbaked_admin_revocations``) MUST also invalidate the
        # Bearer token. Without this check, a stolen-then-revoked
        # token still works against ``/admin/api/*`` until JWT exp
        # (Devin caught — #359 review, regression of #424's restart-
        # safe logout-revocation contract).
        try:
            payload = verify_admin_session_token(token, config)
            jti = payload.get("jti")
            if not jti or not _is_revoked(session, str(jti)):
                return payload
            # Falls through to the 401 path below — revoked token is
            # functionally indistinguishable from an expired one from
            # the caller's perspective.
        except InvalidAdminSession:
            pass

        # The token isn't an admin token. Is it a *valid user* token or API key?
        # If so, the caller is authenticated but not as admin — that's
        # the 403 branch.
        if is_api_key_format(token):
            resolved = authenticate_api_key(session, token, touch_last_used=False)
            if resolved is not None and resolved[1].status == UserStatus.active:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Admin role required",
                )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired admin token",
            )

        try:
            payload = decode_jwt(token, config)
        except InvalidTokenError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired admin token",
            ) from exc

        if not payload.get("sub"):
            # Decoded but no subject — treat as an unusable credential
            # rather than a non-admin user JWT (the parbaked user JWT
            # contract pins ``sub`` as a UUID, see
            # docs/data-format-guarantees.md).
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired admin token",
            )

        # Valid user JWT — authenticated, but not as admin.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role required",
        )

    return _require_admin_bearer


# ---------------------------------------------------------------------------
# Router builder
# ---------------------------------------------------------------------------


def build_admin_api_router(
    config: ParbakedConfig,
    get_session: Callable[..., Session],
    email_transport: EmailTransport,
    templates: Templates,
    *,
    hooks: Hooks | None = None,
    limiter: Limiter | None = None,
    prefix: str = "/admin/api",
) -> APIRouter:
    """Construct the JSON+Bearer admin API router (#359).

    Mounted at ``/admin/api`` by default so it sits beside the existing
    ``/auth/admin`` HTML form surface without overlapping it. The
    JSON routes are published in OpenAPI; the HTML routes stay hidden.
    User transitions and projections are shared with the other admin
    surfaces so audit events, hook firings, and field shapes stay aligned.
    """
    hooks = hooks or Hooks()
    router = APIRouter(
        prefix=prefix,
        tags=["admin-api"],
        include_in_schema=True,
    )

    require_admin = _make_admin_bearer(config, get_session)

    # slowapi requires the decorator at definition time, so we resolve
    # to a no-op when no limiter is provided (tests, framework-internal
    # callers). Approve / reject / list / show / logout use ``ratelimit_admin_login``
    # (default 5/minute) — a leaked Bearer token shouldn't be able to
    # fire approve / reject faster than the HTML form would. Reset-password
    # is special: its response body carries a full account-takeover URL,
    # so it uses the tighter ``ratelimit_admin_reset`` (default 10/hour)
    # bucket instead — see config doc for the asymmetry (#450 tester).
    def _limit(rule: str) -> Callable[[Callable], Callable]:
        if limiter is None:
            return lambda f: f
        return limiter.limit(rule)

    def _pick_transport(suppress: bool) -> EmailTransport:
        """Return :class:`_NullTransport` when the caller asked to suppress
        the user-facing email, otherwise the real transport injected at
        router build time. Mirrors the CLI ``--no-email`` plumbing.
        """
        if suppress:
            return _NullTransport()  # type: ignore[return-value]
        return email_transport

    @router.get("/maintenance", dependencies=[Depends(require_admin)])
    def get_maintenance(request: Request) -> MaintenanceState:
        """Return the current maintenance mode."""
        return request.app.state.maintenance.read()

    @router.post("/maintenance", dependencies=[Depends(require_admin)])
    def set_maintenance(request: Request, options: MaintenanceOptions) -> MaintenanceState:
        """Update the maintenance mode without restarting the server."""
        try:
            state = request.app.state.maintenance.update(options)
        except OSError as exc:
            raise HTTPException(
                status_code=500, detail="Could not update maintenance mode."
            ) from exc
        log_event(
            "admin.maintenance.update",
            redact_pii=config.log_redact_pii,
            ip=client_ip(request, config),
            extra={"mode": state.mode, "via": "api"},
        )
        return state

    @router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
    @_limit(config.ratelimit_admin_login)
    def logout_route(
        request: Request,
        claims: dict = Depends(require_admin),
        session: Session = Depends(get_session),
    ) -> Response:
        """Revoke the presented admin Bearer token until its expiry."""
        jti = claims.get("jti")
        exp = claims.get("exp")
        if not jti or exp is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired admin token",
            )
        _revoke_jti(session, str(jti), float(exp))
        log_event(
            "admin.logout",
            redact_pii=config.log_redact_pii,
            ip=client_ip(request, config),
            success=True,
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # ----- GET /users ------------------------------------------------
    @router.get(
        "/users",
        dependencies=[Depends(require_admin)],
        response_model=_UserListPage,
        responses={400: {"description": "Invalid cursor or status_filter"}},
    )
    @_limit(config.ratelimit_admin_login)
    def list_users_route(
        request: Request,  # noqa: ARG001 — slowapi key
        response: Response,  # noqa: ARG001 — slowapi injects rate-limit headers
        status_filter: str | None = None,
        include_deleted: bool = False,
        limit: int = Query(default=100, ge=1, description="Page size; clamped to 1000."),
        cursor: str | None = Query(
            default=None, description="Cursor from the previous page; omit or leave empty to start."
        ),
        session: Session = Depends(get_session),
    ) -> dict:
        """List users in ascending ID order. Pass ``next_cursor`` as
        ``cursor`` to continue; null means there are no more rows.
        The optional ``status_filter`` is pending, active, or rejected.

        Soft-deleted users (GDPR Article 17, #275) are filtered out of
        the default listing — their scrubbed rows are noise for the
        common "show me my users" call. Pass ``include_deleted=true``
        to surface them (#572).

        Unknown ``status_filter`` values raise 400 rather than silently
        returning the empty list — caller typos shouldn't masquerade as
        "no matching users" (#569).
        """
        query = select(User)
        if status_filter is not None:
            try:
                user_status = UserStatus(status_filter)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"invalid status_filter {status_filter!r}; "
                        f"expected one of {sorted(s.value for s in UserStatus)}"
                    ),
                ) from exc
            query = query.where(col(User.status) == user_status)
        if not include_deleted:
            # Soft-deleted rows are tombstoned with the poisoned
            # password_hash sentinel (see ``delete_user`` in
            # parbaked.auth.service).
            query = query.where(col(User.password_hash) != "!deleted!")
        if cursor:
            query = query.where(col(User.id) > _decode_user_cursor(cursor))

        effective_limit = min(limit, 1000)
        rows = session.exec(query.order_by(col(User.id)).limit(effective_limit + 1)).all()
        next_cursor = None
        if len(rows) > effective_limit:
            rows = rows[:effective_limit]
            next_cursor = urlsafe_b64encode(str(rows[-1].id).encode("ascii")).decode("ascii")
        return {
            "ok": True,
            "users": [_user_list_item_dict(u) for u in rows],
            "next_cursor": next_cursor,
        }

    # ----- GET /users/{email} ---------------------------------------
    @router.get(
        "/users/{email}",
        dependencies=[Depends(require_admin)],
    )
    @_limit(config.ratelimit_admin_login)
    def show_user_route(
        request: Request,  # noqa: ARG001 — slowapi key
        response: Response,  # noqa: ARG001 — slowapi injects rate-limit headers
        email: str,
        session: Session = Depends(get_session),
    ) -> dict:
        """Get a single user. Mirrors :func:`tool_users_show`."""
        user = _find_user_by_email(session, email)
        return {"ok": True, "user": _user_view_dict(user)}

    # ----- POST /users/{email}/approve -------------------------------
    @router.post(
        "/users/{email}/approve",
        dependencies=[Depends(require_admin)],
    )
    @_limit(config.ratelimit_admin_login)
    def approve_route(
        request: Request,
        response: Response,  # noqa: ARG001 — slowapi injects rate-limit headers
        email: str,
        body: _ApproveRejectBody | None = None,
        session: Session = Depends(get_session),
    ) -> dict:
        """Approve a user. Idempotent — already-active users return 200
        with ``fired_hooks=[]`` and no welcome email is re-sent (#336).
        """
        # Body is optional; fall back to default when the caller omits
        # it (``POST .../approve`` with no body should work — the most
        # common shape for a CI script).
        body = body or _ApproveRejectBody()
        user = _find_user_by_email(session, email)
        outcome = approve_user(
            user,
            session,
            config=config,
            email=_pick_transport(not body.email_user),
            templates=templates,
            hooks=hooks,
            via="api",
            ip=client_ip(request, config),
        )
        if outcome is ApproveOutcome.erased:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot approve an erased account",
            )
        changed = outcome is ApproveOutcome.approved
        return {
            "ok": True,
            "user": _user_view_dict(user),
            "fired_hooks": ["on_approve"] if changed else [],
        }

    # ----- POST /users/{email}/reject --------------------------------
    @router.post(
        "/users/{email}/reject",
        dependencies=[Depends(require_admin)],
    )
    @_limit(config.ratelimit_admin_login)
    def reject_route(
        request: Request,
        response: Response,  # noqa: ARG001 — slowapi injects rate-limit headers
        email: str,
        body: _ApproveRejectBody | None = None,
        session: Session = Depends(get_session),
    ) -> dict:
        """Reject a user. Symmetric to approve — idempotent, side-effects
        gated by the transition (#336).
        """
        body = body or _ApproveRejectBody()
        user = _find_user_by_email(session, email)
        owner_id = str(user.id)
        outcome = reject_user(
            user,
            session,
            config=config,
            email=_pick_transport(not body.email_user),
            templates=templates,
            hooks=hooks,
            via="api",
            ip=client_ip(request, config),
            on_revoked=lambda: close_realtime_owner(request.app, owner_id),
        )
        changed = outcome is RejectOutcome.rejected
        return {
            "ok": True,
            "user": _user_view_dict(user),
            "fired_hooks": ["on_reject"] if changed else [],
        }

    @router.post("/users/invite", dependencies=[Depends(require_admin)])
    @_limit(config.ratelimit_admin_reset)
    def invite_user_route(
        request: Request,  # noqa: ARG001 — slowapi key
        response: Response,
        body: _InviteBody | None = None,
        session: Session = Depends(get_session),
    ) -> dict:
        body = body or _InviteBody()
        try:
            invite = create_invite_link(
                session, config, email=body.email, expiry_hours=body.expires_hours
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        response.headers["Cache-Control"] = "no-store"
        return {
            "ok": True,
            "jti": invite["jti"],
            "email": invite["email"],
            "invite_url": invite["invite_url"],
            "expires_at": invite["expires_at"],
        }

    @router.delete("/users/invite/{jti}", dependencies=[Depends(require_admin)])
    @_limit(config.ratelimit_admin_reset)
    def revoke_invite_route(
        request: Request,  # noqa: ARG001 — slowapi key
        response: Response,
        jti: str,
        session: Session = Depends(get_session),
    ) -> dict:
        try:
            invite = revoke_invite_link(session, jti=jti)
        except InviteLinkNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except InviteLinkAlreadyUsedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        response.headers["Cache-Control"] = "no-store"
        return {"ok": True, **invite}

    # ----- POST /users/{email}/reset-password ------------------------
    @router.post(
        "/users/{email}/reset-password",
        dependencies=[Depends(require_admin)],
    )
    @_limit(config.ratelimit_admin_reset)
    def reset_password_route(
        request: Request,  # noqa: ARG001 — slowapi key
        response: Response,  # noqa: ARG001 — slowapi injects rate-limit headers
        email: str,
        include_url: bool = False,
        session: Session = Depends(get_session),
    ) -> dict:
        """Mint a one-shot password-reset token for the user.

        Mirrors the CLI's ``parbaked users issue-reset`` and the MCP's
        ``tool_users_issue_reset`` — same token shape
        (:func:`create_password_reset_token`), same TTL (the configured
        ``password_reset_expiry_hours``), same fingerprint-binding so a
        subsequent password rotation invalidates the URL.

        Useful when the deployment is in dashboard-only mode (no email
        transport) or when the real reset email bounced and an admin
        wants to hand the link to the user over Slack / etc.

        **Response shape (#790).** By default the response is just
        ``{"ok": true, "email": ..., "token_issued": true, "valid_for_hours": N}``
        — the token / URL are NOT included. The pre-#790 default surfaced
        the full ``reset_url`` (containing the one-shot token) in the
        JSON body, which got plaintext-logged by observability layers and
        captured by MCP agent-trace recorders — a one-shot
        full-account-takeover credential leaking into log aggregators.
        Callers who genuinely need the URL (the documented "hand-the-
        link-to-the-user-over-Slack-when-email-bounced" flow) opt in via
        ``?include_url=true``, which returns ``reset_url`` + ``token``
        alongside the default fields.
        """
        user = _find_user_by_email(session, email)
        token = create_password_reset_token(
            user.id,
            user.password_hash,
            config,
            email=user.email,
            email_changed_at=user.email_changed_at,
        )
        payload: dict = {
            "ok": True,
            "email": user.email,
            "token_issued": True,
            "valid_for_hours": config.password_reset_expiry_hours,
        }
        if include_url:
            reset_url = f"{config.app_url.rstrip('/')}/auth/reset/{token}"
            payload["reset_url"] = reset_url
            payload["token"] = token
        return payload

    # ----- Per-user API keys (/users/{email}/api-keys, #1028) ---------
    @router.get(
        "/users/{email}/api-keys",
        dependencies=[Depends(require_admin)],
    )
    def list_user_api_keys_route(
        response: Response,
        email: str,
        include_revoked: bool = False,
        session: Session = Depends(get_session),
    ) -> dict:
        user = _find_user_by_email(session, email)
        rows = list_api_keys(session, user.id, include_revoked=include_revoked)
        keys = [api_key_view_dict(row) for row in rows]
        response.headers["Cache-Control"] = "no-store"
        return {"ok": True, "email": user.email, "keys": keys, "count": len(keys)}

    @router.post(
        "/users/{email}/api-keys",
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(require_admin)],
        responses={
            status.HTTP_429_TOO_MANY_REQUESTS: {
                "description": "Rate limit exceeded. See the X-RateLimit-* headers.",
            },
        },
    )
    @_limit(config.ratelimit_admin_reset)
    def create_user_api_key_route(
        request: Request,
        response: Response,
        email: str,
        body: _CreateApiKeyBody,
        session: Session = Depends(get_session),
    ) -> dict:
        user = _find_user_by_email(session, email)
        try:
            api_key, raw_key = create_api_key(
                session,
                user,
                name=body.name,
                scopes=body.scopes,
                expires_in_days=body.expires_in_days,
                config=config,
                ip=client_ip(request, config),
                via="admin_api",
            )
        except ApiKeyLimitExceededError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        response.headers["Cache-Control"] = "no-store"
        return {
            "ok": True,
            "email": user.email,
            "api_key": api_key_view_dict(api_key, raw_key=raw_key),
        }

    @router.delete(
        "/users/{email}/api-keys/{key_id}",
        dependencies=[Depends(require_admin)],
    )
    @_limit(config.ratelimit_admin_reset)
    def revoke_user_api_key_route(
        request: Request,
        response: Response,
        email: str,
        key_id: UUID,
        session: Session = Depends(get_session),
    ) -> dict:
        user = _find_user_by_email(session, email)
        try:
            api_key, changed = revoke_api_key(
                session,
                key_id=key_id,
                user_id=user.id,
                config=config,
                ip=client_ip(request, config),
                via="admin_api",
            )
        except ApiKeyNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        response.headers["Cache-Control"] = "no-store"
        view = api_key_view_dict(api_key)
        return {
            "ok": True,
            "email": user.email,
            "id": view["id"],
            "revoked": True,
            "already_revoked": not changed,
            "revoked_at": view["revoked_at"],
        }

    return router
