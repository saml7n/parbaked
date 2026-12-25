"""Admin-domain cross-surface operations (#427).

Companion to :mod:`parbaked.operations.users` for admin-only flows
that run from CLI, MCP, AND HTTP. Today only the email-mode admin
sign-in request lives here — pre-#427 it sat in
:mod:`parbaked.auth.service` despite being called from all three
surfaces; #427 moves it in so the ``operations/`` layer is applied
consistently.

:mod:`parbaked.auth.service` keeps a re-export shim
(``from parbaked.operations.admin import admin_signin_request``) so any
existing import path resolves. New code should import from here
directly.

Contract:

- Functions take an injected ``Session`` and explicit kwargs; they
  never read module-level state.
- No imports of typer / FastAPI / mcp here — the package stays
  framework-agnostic.
"""

from __future__ import annotations

import secrets as _secrets

from sqlmodel import Session

from parbaked.auth.tokens import create_admin_signin_token
from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailTransport
from parbaked.email.templates import Templates
from parbaked.logging import log_event


def admin_signin_request(
    submitted_email: str | None,
    session: Session,
    *,
    config: ParbakedConfig,
    email_transport: EmailTransport,
    templates: Templates,
    signin_url_prefix: str,
    ip: str | None = None,
) -> bool:
    """Process an email-mode admin sign-in request. Returns whether the
    submitted address matched the configured ``admin_email``.

    The boolean is for the audit/observability path only — callers MUST
    NOT echo it in the response, because doing so would let an attacker
    enumerate the admin address (same no-enumeration discipline the
    forgot-password endpoint has used since v0.8, see #130). The route
    handler renders the same "If that's the admin address, a sign-in
    link is on its way" page regardless.

    Only a matching address ever triggers a token mint + email send.
    The configured admin email is the *only* destination; we never mail
    whatever the operator typed in.

    ``session`` is threaded through to :func:`create_admin_signin_token`
    so the minted token embeds the current per-admin signin nonce — see
    #205 and the model docstring for the one-shot mechanics.
    """
    # Lazy import of ``safe_send`` — see
    # :func:`parbaked.operations.users.approve_user` for the rationale
    # (#427 shim cycle break).
    from parbaked.auth.service import safe_send

    submitted = (submitted_email or "").strip().lower()
    expected = (
        str(config.admin_email).strip().lower() if config.admin_email else ""
    )
    matched = bool(expected) and _secrets.compare_digest(submitted, expected)
    if matched:
        token = create_admin_signin_token(config, session)
        signin_url = f"{config.app_url.rstrip('/')}{signin_url_prefix}/signin/{token}"
        # ``safe_send`` returns False when the transport raises (Resend
        # 403, bad key, network blip). Thread that result into the audit
        # event so operators reading logs later can see when no email
        # left the building — mirrors signup's email_sent shape (#206
        # item 4, ported into the service function during #227 rebase).
        sent = safe_send(email_transport, templates.admin_signin(signin_url, config))
        log_event(
            "admin.signin.request",
            redact_pii=config.log_redact_pii,
            ip=ip,
            success=sent,
            extra={"matched": True, "email_sent": sent},
        )
    else:
        # Don't leak which email is configured. Don't send a magic link
        # to whoever the operator typed in either — only the address
        # baked into config gets messages.
        log_event(
            "admin.signin.request",
            redact_pii=config.log_redact_pii,
            ip=ip,
            success=False,
            extra={"reason": "no_match"},
        )
    return matched
