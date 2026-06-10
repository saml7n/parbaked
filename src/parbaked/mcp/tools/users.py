"""``tool_users_*`` family — list / show / approve / reject / issue_reset (#760 split).

Pre-#760 these lived inside ``parbaked.mcp.server``; the split moves
the definitions here. ``server.py`` re-exports each function so
``from parbaked.mcp.server import tool_users_list`` (etc.) still
resolves for existing callers.

The console-email MCP-safe transport helpers
(``_mcp_safe_email_transport`` / ``_email_preview_from_buffer``) live
alongside the tool functions that use them — only approve/reject need
them, so co-location keeps the file self-contained.
"""

from __future__ import annotations

from io import StringIO
from typing import Any

from parbaked.mcp._shared import no_such_table_response, with_config_error_envelope


def _email_shape_error(email: str) -> dict[str, Any] | None:
    """Return an MCP error envelope if ``email`` doesn't parse as a valid
    address shape, else ``None``.

    Thin re-export of
    :func:`parbaked.auth._email_shape.email_shape_error_envelope` —
    extracted into the shared module by #965 so the CLI ``users`` verbs
    and the MCP ``tool_users_*`` tools call the same function and produce
    identical rejection envelopes for the same malformed input. The
    parity contract is locked by ``test_email_shape_parity_all_surfaces.py``.

    Pre-#965 background:

    #934: pre-fix, ``tool_users_show("not-an-email")`` /
    ``tool_users_approve("@")`` reached the DB lookup and surfaced
    ``no user with email '...'`` — the same shape a non-existent (but
    well-formed) address gets. That confused agents into chasing a
    "missing user" when the real issue was an argv shape error.

    Same discipline as #604 (app_name Cf/Cc rejection) / #716 (model
    identifier rejection) — push the argv-shape error to the boundary
    rather than letting it bleed into a domain-lookup miss.

    Called AFTER the existing ``isinstance(email, str)`` (#661) guard:
    that guards pydantic's non-str crash mode, while this helper runs
    the post-type structural check ``pydantic.EmailStr`` itself runs.

    #983: the surrogate-codepoint (#714/#727) rejection — previously a
    duplicated MCP-only inline pre-guard in each of the four
    ``tool_users_*`` tools — now lives inside
    :func:`~parbaked.auth._email_shape.email_shape_error_envelope` too,
    so a lone-surrogate email gets the same diagnostic message
    (``"email contains surrogate codepoints (not valid UTF-8)"``) on
    BOTH surfaces, while other malformed shapes stay ``"invalid email
    format: ..."``. The inline MCP pre-guards are removed in favour of
    this single owner.
    """
    from parbaked.auth._email_shape import email_shape_error_envelope

    return email_shape_error_envelope(email)


def _mcp_safe_email_transport(config):
    """Return an EmailTransport safe to use over the MCP stdio channel.

    MCP speaks newline-delimited JSON-RPC over stdout — anything a tool
    writes to ``sys.stdout`` that isn't a valid JSON-RPC frame breaks
    the transport (#330). The default ``ConsoleEmail`` returned by
    :func:`make_email_transport` writes the rendered email straight to
    stdout, which is fine for ``parbaked dev`` but catastrophic for the
    agent surface.

    We swap it for a ``StringIO``-backed ``ConsoleEmail`` that captures
    the rendered output in-memory instead of touching stdout. Real
    transports (``ResendEmail``) are passed through unchanged — they
    don't write to stdout.

    Returns ``(transport, buffer)`` — ``buffer`` is the ``StringIO`` we
    captured into when we swapped, or ``None`` when we passed a real
    transport through. The tool surfaces the captured preview to the
    agent so audit visibility isn't lost.
    """
    from parbaked.cli._db import make_email_transport
    from parbaked.email.console import ConsoleEmail

    transport = make_email_transport(config)
    if isinstance(transport, ConsoleEmail):
        buffer = StringIO()
        return ConsoleEmail(buffer=buffer, config=config), buffer
    return transport, None


def _email_preview_from_buffer(buffer) -> str | None:
    """Return a (possibly truncated) preview of a captured email buffer.

    Caps the response at 4 KiB so a multi-attachment HTML mail doesn't
    bloat the JSON-RPC frame. ``None`` if nothing was captured (real
    transport path, or the swap didn't fire).
    """
    if buffer is None:
        return None
    text = buffer.getvalue()
    if not text:
        return None
    limit = 4096
    if len(text) > limit:
        return text[:limit] + f"\n... [truncated, full size {len(text)} bytes]"
    return text


@with_config_error_envelope
def tool_users_list() -> dict[str, Any]:
    """Return every user as structured JSON. Wraps ``parbaked users list``
    but skips the formatted text — returns the same data raw.

    Shares the underlying query with the CLI surface via
    :func:`parbaked.operations.users.list_users` (#228). This tool's
    job is JSON-formatting + translating the "no users table yet"
    ``OperationalError`` into a friendly hint; the actual query lives
    in the operations layer.
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project('users list')
    from sqlalchemy.exc import OperationalError

    from parbaked.cli._db import open_session
    from parbaked.operations.users import list_users

    session = next(open_session())
    try:
        rows = list_users(session)
    except OperationalError as exc:
        # Fresh project that's never been booted has no schema yet —
        # surface a friendly hint instead of a raw SQLAlchemy traceback.
        if "no such table" in str(exc).lower():
            return {
                "ok": False,
                "error": (
                    "users table not initialized — run `parbaked dev` once "
                    "to apply migrations"
                ),
            }
        raise
    return {
        "ok": True,
        "users": [
            {
                "id": str(u.id),
                "email": u.email,
                "name": u.name,
                "status": u.status.value,
                "email_verified": u.email_verified_at is not None,
                "created_at": u.created_at.isoformat(),
            }
            for u in rows
        ],
    }


@with_config_error_envelope
def tool_users_show(email: str) -> dict[str, Any]:
    """Look up one user by email. Mirrors ``parbaked users show``.

    Returns the same per-row fields ``tool_users_list`` does — id,
    email, name, status, email_verified, created_at, plus the
    ``approved_at`` / ``revoked_at`` lifecycle timestamps callers
    inspecting a single user typically care about (#279). On miss
    returns ``{"ok": False, "error": "no user with email ..."}``.

    Saves the round trip of ``users_list`` + client-side filter when
    the agent already knows the address.
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project('users show')
    # #661: type-guard ``email`` up front. Pre-fix, a non-str argument
    # leaked raw ``AttributeError`` from ``email.lower()`` instead of
    # the standard envelope (same #642 family).
    if not isinstance(email, str):
        return {
            "ok": False,
            "error": f"email must be a str, got {type(email).__name__}",
        }
    # #934: enforce email-shape at the tool boundary so an obviously-
    # malformed argv (``"not-an-email"`` / ``"@"`` / ``"foo@"``) is
    # rejected as an argv shape error rather than masquerading as a
    # "no user with email ..." miss. #983: the surrogate-codepoint
    # rejection (#714) now lives inside this shared helper too, so the
    # MCP-only inline pre-guard is gone — the helper owns both the
    # surrogate message and the generic shape message, identically for
    # CLI + MCP.
    # #1001: whitespace-normalize BEFORE validating — pydantic accepts
    # a padded address and validates the stripped form, so without
    # this rebind the raw ``'alice@x.com '`` passes the shape guard
    # and then misses the lookup below. Shared rule owner:
    # ``parbaked.auth._email_shape.normalize_email``.
    from parbaked.auth._email_shape import normalize_email

    email = normalize_email(email)
    shape_error = _email_shape_error(email)
    if shape_error is not None:
        return shape_error
    from sqlalchemy.exc import OperationalError
    from sqlmodel import select

    from parbaked.auth.models import User
    from parbaked.cli._db import open_session

    session = next(open_session())
    try:
        # Emails are stored lower-cased at signup (#164); lower-case
        # the caller's argument so case variants resolve to the same
        # row — same discipline as tool_users_approve.
        user = session.exec(select(User).where(User.email == email.lower())).first()
    except OperationalError as exc:
        # Same friendly-hint translation as tool_users_list — a fresh
        # project that's never been booted has no users table yet.
        if "no such table" in str(exc).lower():
            return {
                "ok": False,
                "error": (
                    "users table not initialized — run `parbaked dev` once "
                    "to apply migrations"
                ),
            }
        raise
    if user is None:
        return {"ok": False, "error": f"no user with email {email!r}"}
    return {
        "ok": True,
        "user": {
            "id": str(user.id),
            "email": user.email,
            "name": user.name,
            "status": user.status.value,
            "email_verified": user.email_verified_at is not None,
            "email_verified_at": (
                user.email_verified_at.isoformat()
                if user.email_verified_at is not None
                else None
            ),
            "created_at": user.created_at.isoformat(),
            "approved_at": (
                user.approved_at.isoformat() if user.approved_at is not None else None
            ),
            "revoked_at": (
                user.revoked_at.isoformat() if user.revoked_at is not None else None
            ),
        },
    }


@with_config_error_envelope
def tool_users_approve(email: str) -> dict[str, Any]:
    """Wraps ``parbaked users approve``. Returns whether the row
    transitioned (False = was already active).

    Note: when the project is in console-email mode (no ``resend_key``
    configured), the rendered approval email is captured in-memory and
    returned in ``email_preview`` instead of being written to stdout —
    stdout is the MCP JSON-RPC transport and any non-frame bytes there
    corrupt the channel (#330).
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project('users approve')
    # #661: type-guard ``email`` up front. Pre-fix, a non-str argument
    # leaked raw ``AttributeError`` from ``email.lower()`` instead of
    # the standard envelope (same #642 family).
    if not isinstance(email, str):
        return {
            "ok": False,
            "error": f"email must be a str, got {type(email).__name__}",
        }
    # #934: shape-validate the address at the tool boundary so
    # ``tool_users_approve("not-an-email")`` returns ``invalid email
    # format`` rather than the misleading ``no user with email`` miss.
    # #983: surrogate-codepoint rejection (#714) folded into this shared
    # helper, replacing the former MCP-only inline pre-guard so CLI + MCP
    # emit identical core text for a surrogate-bearing email.
    # #1001: whitespace-normalize BEFORE validating — pydantic accepts
    # a padded address and validates the stripped form, so without
    # this rebind the raw ``'alice@x.com '`` passes the shape guard
    # and then misses the lookup below. Shared rule owner:
    # ``parbaked.auth._email_shape.normalize_email``.
    from parbaked.auth._email_shape import normalize_email

    email = normalize_email(email)
    shape_error = _email_shape_error(email)
    if shape_error is not None:
        return shape_error
    from sqlalchemy.exc import OperationalError
    from sqlmodel import select

    from parbaked.auth.models import User
    from parbaked.cli._db import load_config, open_session
    from parbaked.email.templates import Templates
    from parbaked.hooks import load_consumer_hooks
    from parbaked.operations.users import ApproveOutcome, approve_user

    config = load_config()
    transport, preview_buffer = _mcp_safe_email_transport(config)
    session = next(open_session())
    # Emails are stored lower-cased at signup (#164); lower-case the
    # caller's argument so case variants resolve to the same row.
    # A fresh-project-before-migrate state raises OperationalError("no
    # such table: users") off the select — translate to the same
    # friendly hint tool_users_list / tool_users_show use (#526).
    try:
        user = session.exec(select(User).where(User.email == email.lower())).first()
    except OperationalError as exc:
        translated = no_such_table_response(exc)
        if translated is not None:
            return translated
        raise
    if user is None:
        return {"ok": False, "error": f"no user with email {email!r}"}
    # Autoload the consumer's ``hooks.py`` so ``on_approve`` fires on the
    # MCP path too — fix for #356, the regression-after-#332 where the
    # CLI was patched but the MCP surface was missed. ``load_consumer_hooks``
    # lazy-imports ``parbaked.runtime`` so the FastAPI cost only lands when
    # an MCP tool actually needs it (boot stays slim).
    # ``_cli_active_scope`` installs a minimal active-Parbaked proxy so
    # consumer hooks calling ``session_scope()`` (the #636 contract)
    # don't hit "no active instance" on the MCP path. #663.
    from parbaked.runtime import _cli_active_scope
    with _cli_active_scope(session.bind):
        outcome = approve_user(
            user, session,
            config=config, email=transport,
            templates=Templates(), hooks=load_consumer_hooks(), via="mcp",
        )
        changed = outcome is ApproveOutcome.approved
    response: dict[str, Any] = {
        "ok": True,
        # Return the canonical (stored, lower-cased) form, not the caller's
        # input — downstream consumers want one address per user, not one
        # per case-variant. Devin Review on PR #215.
        "email": user.email,
        "status": "active",
        "changed": changed,
    }
    preview = _email_preview_from_buffer(preview_buffer)
    if preview is not None:
        response["email_preview"] = preview
    return response


@with_config_error_envelope
def tool_users_reject(email: str, *, no_email: bool = False) -> dict[str, Any]:
    """Reject a user by email. Symmetric to ``tool_users_approve``.

    Wraps :func:`parbaked.operations.users.reject_user` — the same function
    the CLI ``parbaked users reject`` and dashboard reject-button call,
    so the audit event, hook firing, and ``revoked_at`` rotation
    (#37) are identical across surfaces.

    Idempotent — re-rejecting a rejected user returns
    ``changed=False`` without touching the row or sending a
    duplicate notification email (#279).

    ``no_email=True`` swaps in a do-nothing transport so the rejection
    notice is suppressed. Useful when the agent is moderating a junk
    queue and doesn't want to re-send mail to addresses that are
    already obviously fake — mirrors the CLI's ``--no-email`` flag.

    When ``no_email=False`` and the project is in console-email mode,
    the rendered rejection email is captured in-memory and surfaced in
    ``email_preview`` rather than written to stdout — stdout is the MCP
    JSON-RPC transport (#330).
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project('users reject')
    # #661: type-guard ``email`` up front. Pre-fix, a non-str argument
    # leaked raw ``AttributeError`` from ``email.lower()`` instead of
    # the standard envelope (same #642 family).
    if not isinstance(email, str):
        return {
            "ok": False,
            "error": f"email must be a str, got {type(email).__name__}",
        }
    # #695: type-guard ``no_email`` BEFORE any DB write / email-send below.
    # Pre-fix, ``tool_users_reject("x@y", no_email=None)`` (and 42 / "true"
    # / []) was silently truthy-coerced — the rejection notification was
    # sent (or suppressed) opposite to what the agent intended. Same #601
    # family as ``_coerce_port``.
    if not isinstance(no_email, bool):
        return {
            "ok": False,
            "error": (
                f"no_email must be a bool, got {type(no_email).__name__}"
            ),
        }
    # #934: shape-validate the address at the tool boundary, mirroring
    # ``tool_users_approve`` / ``tool_users_show``. An invalid argv
    # ``"@"`` / ``"not-an-email"`` now returns the canonical
    # ``invalid email format`` envelope rather than the misleading
    # ``no user with email`` miss. #983: surrogate-codepoint rejection
    # (#714) folded into this shared helper, replacing the former
    # MCP-only inline pre-guard.
    # #1001: whitespace-normalize BEFORE validating — pydantic accepts
    # a padded address and validates the stripped form, so without
    # this rebind the raw ``'alice@x.com '`` passes the shape guard
    # and then misses the lookup below. Shared rule owner:
    # ``parbaked.auth._email_shape.normalize_email``.
    from parbaked.auth._email_shape import normalize_email

    email = normalize_email(email)
    shape_error = _email_shape_error(email)
    if shape_error is not None:
        return shape_error
    from sqlalchemy.exc import OperationalError
    from sqlmodel import select

    from parbaked.auth.models import User
    from parbaked.cli._db import load_config, open_session
    from parbaked.email.base import EmailTransport
    from parbaked.email.templates import Templates
    from parbaked.hooks import load_consumer_hooks
    from parbaked.operations.users import RejectOutcome, reject_user

    config = load_config()
    transport: EmailTransport
    preview_buffer: StringIO | None
    if no_email:
        # Local no-op transport — matches the CLI's _NullEmail. Defined
        # inline because this is the only MCP tool that needs it; if a
        # second tool ever wants the same skip-email switch we can hoist.
        class _NullTransport:
            def send(self, message):  # noqa: ARG002 — protocol stub
                return None

        transport = _NullTransport()  # type: ignore[assignment]
        preview_buffer = None
    else:
        transport, preview_buffer = _mcp_safe_email_transport(config)
    session = next(open_session())
    # Emails are stored lower-cased at signup (#164); lower-case the
    # caller's input so case variants resolve to the same row.
    # Fresh-project-before-migrate translates to a friendly hint instead
    # of leaking the raw SQLAlchemy traceback (#526).
    try:
        user = session.exec(select(User).where(User.email == email.lower())).first()
    except OperationalError as exc:
        translated = no_such_table_response(exc)
        if translated is not None:
            return translated
        raise
    if user is None:
        return {"ok": False, "error": f"no user with email {email!r}"}
    # Autoload the consumer's ``hooks.py`` so ``on_reject`` fires on the
    # MCP path too — symmetric with the approve fix above (#356).
    # ``_cli_active_scope``: same #663 rationale as ``tool_users_approve``.
    from parbaked.runtime import _cli_active_scope
    with _cli_active_scope(session.bind):
        outcome = reject_user(
            user, session,
            config=config, email=transport,
            templates=Templates(), hooks=load_consumer_hooks(), via="mcp",
        )
        changed = outcome is RejectOutcome.rejected
    response: dict[str, Any] = {
        "ok": True,
        # Return the canonical (lower-cased, stored) email — mirrors
        # tool_users_approve so consumers get one address per user
        # regardless of caller case (Devin Review on PR #215).
        "email": user.email,
        "status": "rejected",
        "changed": changed,
    }
    preview = _email_preview_from_buffer(preview_buffer)
    if preview is not None:
        response["email_preview"] = preview
    return response


@with_config_error_envelope
def tool_users_issue_reset(
    email: str, *, include_url: bool = False
) -> dict[str, Any]:
    """Mint a one-shot password-reset token for a user. Mirrors
    ``parbaked users issue-reset`` (#280) and the HTTP admin API's
    ``POST /admin/api/users/{email}/reset-password`` (#790).

    Useful when the app is running in dashboard-only mode (no email
    transport), or when the real reset email bounced and the admin
    needs to hand the link to the user over a trusted channel. The
    token is bound to the user's current ``password_hash`` (via
    :func:`parbaked.auth.tokens.create_password_reset_token`) — once
    the password changes, every outstanding reset URL for that
    account fails verification.

    **Response shape (#841).** By default the response is just
    ``{"ok": True, "email": ..., "token_issued": True, "valid_for_hours": N}``
    — the token / URL are NOT included. Pre-#841 the default surfaced
    the full reset URL (containing the one-shot token) in the
    envelope, which got captured plaintext by MCP agent-trace
    recorders — a one-shot full-account-takeover credential leaking
    into trace stores. Same fix-family as #790 on the HTTP admin API.
    Callers who genuinely need the URL (the documented "hand-the-
    link-to-the-user-over-Slack-when-email-bounced" flow) opt in via
    ``include_url=True``, which returns ``url`` + ``token`` alongside
    the default fields. Same token / same TTL / same fingerprint
    binding — only the default surface is safer.

    Mirrors the CLI's ``PARBAKED_APP_URL`` warning: if the base URL
    isn't configured anywhere parbaked respects (env, ``.env``, or
    ``parbaked.toml``) we include a ``warning`` field so the caller
    can surface it. The link is generated against ``config.app_url``
    either way — same shape as the CLI.
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project('users issue-reset')
    # #661: type-guard ``email`` up front. Pre-fix, a non-str argument
    # leaked raw ``AttributeError`` from ``email.lower()`` instead of
    # the standard envelope (same #642 family).
    if not isinstance(email, str):
        return {
            "ok": False,
            "error": f"email must be a str, got {type(email).__name__}",
        }
    # #841: type-guard ``include_url`` BEFORE any DB write so a non-bool
    # (``include_url="true"`` / ``None`` / ``1``) doesn't get truthy-
    # coerced and silently flip the opt-in surface. Same #601 / #695
    # family as ``tool_users_reject``'s ``no_email`` guard.
    if not isinstance(include_url, bool):
        return {
            "ok": False,
            "error": (
                f"include_url must be a bool, got {type(include_url).__name__}"
            ),
        }
    # #965: shape-validate the address at the tool boundary, mirroring
    # the three sibling ``tool_users_*`` tools (#934 / PR #957) — which
    # got this fix in v1.4.1a5 but missed this 4th tool. Pre-#965,
    # ``tool_users_issue_reset("not-an-email")`` reached the DB lookup
    # and surfaced ``no user with email 'not-an-email'``, the same
    # shape a non-existent (but well-formed) address gets. Confuses
    # agents into chasing a "missing user" when the real issue was an
    # argv shape error. Shared helper with the CLI ``users issue-reset``
    # verb so both surfaces return identical rejection envelopes (parity
    # contract pinned by ``test_email_shape_parity_all_surfaces.py``). #983:
    # surrogate-codepoint rejection (#727) folded into this shared helper,
    # replacing the former MCP-only inline pre-guard.
    # #1001: whitespace-normalize BEFORE validating — pydantic accepts
    # a padded address and validates the stripped form, so without
    # this rebind the raw ``'alice@x.com '`` passes the shape guard
    # and then misses the lookup below. Shared rule owner:
    # ``parbaked.auth._email_shape.normalize_email``.
    from parbaked.auth._email_shape import normalize_email

    email = normalize_email(email)
    shape_error = _email_shape_error(email)
    if shape_error is not None:
        return shape_error
    from sqlalchemy.exc import OperationalError
    from sqlmodel import select

    from parbaked.auth.models import User
    from parbaked.auth.tokens import create_password_reset_token
    from parbaked.cli._db import load_config, open_session
    from parbaked.cli.ops import (
        _read_dev_port,
        _user_set_app_url,
        resolved_localhost_base_url,
    )

    config = load_config()
    # Mirror tool_admin_signin's guard: without a signing secret,
    # ``create_password_reset_token`` raises ``RuntimeError`` and the
    # MCP call surfaces as an unhandled crash instead of a structured
    # error response (#280 Devin).
    if not config.effective_approval_secret():
        return {
            "ok": False,
            "error": (
                "No JWT / approval-token secret configured. Set "
                "PARBAKED_JWT_SECRET (or PARBAKED_APPROVAL_TOKEN_SECRET) "
                "and try again."
            ),
        }
    session = next(open_session())
    # Emails are stored lower-cased at signup (#164); lower-case the
    # caller's input so case variants resolve to the same row — same
    # discipline as tool_users_approve / tool_users_reject.
    # Fresh-project-before-migrate translates to a friendly hint instead
    # of leaking the raw SQLAlchemy traceback (#526).
    try:
        user = session.exec(select(User).where(User.email == email.lower())).first()
    except OperationalError as exc:
        translated = no_such_table_response(exc)
        if translated is not None:
            return translated
        raise
    if user is None:
        return {"ok": False, "error": f"no user with email {email!r}"}

    reset_token = create_password_reset_token(user.id, user.password_hash, config)
    # Resolve via the shared helper so the URL auto-targets a sibling
    # ``parbaked dev --port N`` via ``.parbaked/dev_port`` (#333) — same
    # behaviour as the CLI's ``users issue-reset``.
    base_url = resolved_localhost_base_url(config)

    response: dict[str, Any] = {
        "ok": True,
        "email": user.email,
        "token_issued": True,
        "valid_for_hours": config.password_reset_expiry_hours,
    }
    if include_url:
        # Opt-in legacy shape (#841): caller explicitly wants the URL +
        # bare token to hand off out-of-band. Same fields as pre-#841,
        # alongside the new ``token_issued`` / ``email`` defaults so
        # the envelope is a strict superset of the default surface.
        reset_url = f"{base_url}/auth/reset/{reset_token}"
        response["url"] = reset_url
        response["token"] = reset_token
    # Warn only when BOTH the explicit-config path AND the running-dev
    # path failed to anchor the URL — the link target is genuinely
    # ambiguous then. With ``.parbaked/dev_port`` (#333) we no longer
    # warn just because env/.env/parbaked.toml is unset. We surface the
    # warning regardless of ``include_url``: even on the default path,
    # the caller may follow up with ``include_url=True`` and the URL
    # they get back will be wrong for the same reason.
    if not _user_set_app_url() and _read_dev_port() is None:
        response["warning"] = (
            f"Generated reset URL for {base_url}. If your dev server is "
            "running on a different host/port, set "
            "PARBAKED_APP_URL=http://localhost:<port> before calling this tool."
        )
    return response
