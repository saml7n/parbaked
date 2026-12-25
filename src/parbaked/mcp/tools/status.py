"""``tool_status`` + ``tool_email_setup_status`` + ``tool_admin_bearer`` (#760 split).

The status-shaped read-only tools live here. ``server.py`` re-exports
each so ``from parbaked.mcp.server import tool_status`` still resolves.

``tool_admin_bearer`` groups with the read-only status family rather
than the admin/signin one because it's a non-DB mint that doesn't
touch the magic-link-nonce table — it only reads ``parbaked.toml`` +
the JWT secret. The other admin tool (``tool_admin_signin``) lives in
``tools/admin.py`` next to the nonce rotation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from parbaked.mcp._shared import with_config_error_envelope


@with_config_error_envelope
def tool_email_setup_status() -> dict[str, Any]:
    """Report whether Resend is configured and which email mode is active.

    Delegates to :func:`parbaked.operations.email_status.email_status_dict`
    so this surface and the CLI's ``parbaked email status`` command
    return the exact same shape (#338).
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project('email status')
    from parbaked.cli._db import load_config
    from parbaked.operations.email_status import email_status_dict

    return email_status_dict(load_config())


@with_config_error_envelope
def tool_status() -> dict[str, Any]:
    """Single-screen project state. Mirrors ``parbaked status`` output (#279).

    Today an agent has to call ``email_setup_status`` AND
    ``deploy_status`` separately and reassemble the picture. This one
    returns the same data sources the CLI's :func:`parbaked.cli.main.status`
    command pulls (load_config, .parbaked/deploy.json, SchemaVersion,
    .parbaked.json key list) in a single structured dict — no
    typer.echo / rich line formatting, no walls of color codes.

    Secret values are NEVER returned — only the *names* of keys present
    in ``.parbaked.json``. Even partial values give an attacker a head
    start on brute-forcing the rest, and tooling that prints secrets is
    how secrets leak into shell history / screenshots / pair sessions.
    The CLI status command has the same discipline.
    """
    import json as _json

    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project('status')

    from parbaked import __version__
    from parbaked.cli._db import load_config

    config = load_config()

    # Email block — same logic as tool_email_setup_status, returned as
    # a nested dict so the agent doesn't have to second-guess which
    # top-level keys are present in which mode.
    if not config.email_enabled:
        email_block: dict[str, Any] = {"mode": "disabled"}
    elif config.resend_key:
        email_block = {
            "mode": "resend",
            "from": config.effective_mail_from(),
            "admin_email": config.admin_email,
        }
    else:
        email_block = {
            "mode": "console",
            "admin_email": config.admin_email,
        }

    # Deploy block — same logic as tool_deploy_status. Always present
    # so the consumer can branch on ``deploy.deployed`` without
    # checking for key existence first.
    deploy_block: dict[str, Any] = {"deployed": False}
    state_path = Path(".parbaked/deploy.json")
    if state_path.exists():
        try:
            state = _json.loads(state_path.read_text())
        except (OSError, _json.JSONDecodeError):
            state = {}
        fly_app_name = state.get("fly_app_name")
        if fly_app_name:
            deploy_block = {
                "deployed": True,
                "fly_app_name": fly_app_name,
                "url": f"https://{fly_app_name}.fly.dev",
                "first_deploy_at": state.get("first_deploy_at"),
            }

    # Migration status — best-effort. A brand-new project that hasn't
    # booted yet has no DB. We mirror the CLI's "no DB yet" /
    # "applied N / latest M" shape but as structured fields so the
    # agent doesn't have to regex a free-form line.
    migrations_block: dict[str, Any] = {"state": "unknown"}
    try:
        from parbaked.migrations import LATEST_VERSION

        latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
    except ImportError:
        latest = None
    try:
        from sqlalchemy import inspect as _sa_inspect
        from sqlmodel import Session

        from parbaked.cli._db import open_engine
        from parbaked.migrations import MigrationStateCorrupt, current_version

        engine = open_engine()
        inspector = _sa_inspect(engine)
        if inspector.has_table("_parbaked_schema_version"):
            with Session(engine) as session:
                try:
                    current = current_version(session)
                except MigrationStateCorrupt as exc:
                    migrations_block = {
                        "state": "corrupt",
                        "error": f"schema_version corruption: {exc}",
                        "latest": latest,
                    }
                else:
                    migrations_block = {
                        "state": "applied",
                        "applied": current,
                        "latest": latest,
                        "up_to_date": (latest is not None and current == latest),
                    }
        else:
            migrations_block = {"state": "no_db"}
    except Exception as exc:  # noqa: BLE001 — status must never crash
        migrations_block = {"state": "error", "error_type": exc.__class__.__name__}

    # Secret names only — values are never returned. Same discipline as
    # the CLI's status command.
    secrets_block: dict[str, Any]
    secrets_path = Path(".parbaked.json")
    if secrets_path.exists():
        try:
            stored = _json.loads(secrets_path.read_text())
        except (OSError, _json.JSONDecodeError):
            stored = {}
        secrets_block = {"file": str(secrets_path), "names": sorted(stored.keys())}
    else:
        secrets_block = {"file": None, "names": []}

    return {
        "ok": True,
        "parbaked_version": __version__,
        "app_name": config.app_name,
        "app_url": config.app_url,
        "env": str(config.env),
        # ``database_url`` is a config field, not a secret in the
        # ``.parbaked.json`` sense — SQLite URLs are paths, Postgres
        # URLs are deploy-time configured. The CLI status prints it
        # verbatim and we mirror that.
        "database_url": str(config.database_url),
        "email": email_block,
        "deploy": deploy_block,
        "migrations": migrations_block,
        "secrets": secrets_block,
    }


@with_config_error_envelope
def tool_admin_bearer(
    ttl_hours: Annotated[int, Field(strict=True)] = 12,
) -> dict[str, Any]:
    """Mint an admin Bearer token for ``/admin/api/*`` (#562).

    Returns the same admin-session JWT the cookie carries — drop it
    straight into ``Authorization: Bearer <token>`` against the JSON
    admin API. No HTML CSRF dance, no cookie scraping; the canonical
    programmatic-admin handshake.

    Pre-#562 an agent that wanted to drive ``/admin/api/*`` had to
    either replay the HTML admin login form (scrape the CSRF token off
    a GET first) or shell out to ``parbaked admin signin`` and follow
    the magic link in a browser. Both unfriendly for AI-driven
    workflows. This tool closes the gap: one MCP call, one Bearer
    token, ready to go.

    Returns ``{"ok": True, "token": "...", "token_type": "Bearer",
    "valid_hours": N}``. The token is the same shape
    ``parbaked.auth.tokens.create_admin_session_token`` mints for the
    cookie — same secret, same audience claim, same revocation table.
    Logging the cookie-flow out (``POST /auth/admin/logout``) revokes
    this token too (#359 / #424).

    ``ttl_hours`` defaults to the cookie's 12-hour ceiling; pass a
    smaller value for short-lived CI tokens.
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        # WATCH-2C-1 (a31 LOWs) — route through the canonical post-#550
        # outside-project envelope helper so every MCP tool emits the
        # byte-identical "No parbaked.toml found. Run `parbaked <cmd>` at
        # your project root." string instead of the legacy inline copy.
        return _srv._outside_project("admin_bearer", mcp_only=True)

    from parbaked.auth.tokens import create_admin_session_token
    from parbaked.cli._db import load_config

    # #936: validate ``ttl_hours`` BEFORE the secret-missing branch so a
    # genuinely-invalid value (``0`` / ``-1`` / ``2**63``) is rejected
    # as the argv shape error it is, regardless of whether a JWT secret
    # is configured. Pre-fix the order was config-secret → ttl_hours
    # bounds, which meant a fresh project (no secret yet) returned the
    # secret-missing error for ``tool_admin_bearer(0)`` — masking the
    # underlying ``ttl_hours`` problem until the agent set up secrets.
    # Coerce + range-check ttl_hours (#598). Pre-fix, ``ttl_hours="abc"``
    # leaked a raw ``TypeError`` and ``ttl_hours=2**63`` leaked an
    # ``OverflowError`` from the JWT ``exp`` claim. Reject ``bool``/
    # ``float`` explicitly — ``int(True)`` is ``1`` and ``int(0.5)`` is
    # ``0`` — same rubric as ``_coerce_port`` (#601).
    # #1007: REJECT non-int outright — no string coercion. The
    # ``strict=True`` annotation declares the contract, and the jobs
    # tools (``tool_jobs_retry`` / ``tool_jobs_cancel``) already reject
    # the same shapes; pre-fix this tool silently accepted
    # ``ttl_hours="12"`` via an ``int(...)`` fallback, an intra-MCP
    # strict-int asymmetry (the #999/#765 surface-asymmetry family).
    # ``bool`` is rejected explicitly so ``True``/``False`` don't
    # silently coerce to ``1``/``0``.
    if isinstance(ttl_hours, bool) or not isinstance(ttl_hours, int):
        return {
            "ok": False,
            "error": f"ttl_hours must be an int, got {type(ttl_hours).__name__}",
        }
    # Cap at one week — anything longer and an agent-minted admin token
    # is a credential management problem, not a session. #936: this
    # lower bound (``>= 1``) is the canonical fix for the 0/-1 case
    # which previously fell through to the JWT ``exp`` claim and minted
    # an already-expired or perpetual-past bearer.
    if not (1 <= ttl_hours <= 168):
        return {
            "ok": False,
            "error": f"ttl_hours must be between 1 and 168 (got {ttl_hours})",
        }

    config = load_config()
    if not config.effective_approval_secret():
        return {
            "ok": False,
            "error": (
                "No JWT / approval-token secret configured. Set "
                "PARBAKED_JWT_SECRET (or PARBAKED_APPROVAL_TOKEN_SECRET) "
                "and try again."
            ),
        }

    token = create_admin_session_token(config, ttl_hours=ttl_hours)
    return {
        "ok": True,
        "token": token,
        "token_type": "Bearer",
        "valid_hours": ttl_hours,
    }
