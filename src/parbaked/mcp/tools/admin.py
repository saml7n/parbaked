"""``tool_admin_signin`` — break-glass admin sign-in URL (#760 split).

Pre-#760 this lived inside ``parbaked.mcp.server``; the split moves the
definition here. ``server.py`` re-exports the function so
``from parbaked.mcp.server import tool_admin_signin`` still resolves.

``tool_admin_bearer`` deliberately lives in :mod:`.status` (not here),
because it's a non-DB mint that doesn't touch the magic-link nonce
table — it groups more naturally with the read-only status tools.
``tool_admin_signin``, by contrast, rotates the per-admin nonce in
``_parbaked_admin_signin_nonce`` so it lives next to the DB-touching
helpers that need :func:`parbaked.mcp._shared.no_such_table_response`.
"""

from __future__ import annotations

from typing import Any

from parbaked.mcp._shared import no_such_table_response, with_config_error_envelope


@with_config_error_envelope
def tool_admin_signin() -> dict[str, Any]:
    """Mint a one-shot admin sign-in URL — break-glass recovery (#280).

    Mirrors ``parbaked admin signin``. Uses the project's local JWT
    secret via :func:`parbaked.auth.tokens.create_admin_signin_token`
    so the running app verifies the URL without any additional state.

    After #205, the token is bound to the current per-admin nonce
    stored in ``_parbaked_admin_signin_nonce``; the first verify
    rotates the nonce, so the URL is genuinely one-shot — any second
    use (or any peer URL minted off the same prior nonce) fails the
    rotation check.

    Returns ``{"ok": True, "url": "...", "valid_minutes": 15}``. The
    URL carries the signin token by design — same security shape as
    the CLI command. Anyone holding the URL becomes admin until exp
    (or until another signin burns the nonce).
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project('admin signin')
    from sqlalchemy.exc import OperationalError
    from sqlmodel import Session

    from parbaked.auth.tokens import (
        _ADMIN_SIGNIN_TTL_MINUTES,
        create_admin_signin_token,
    )
    from parbaked.cli._db import load_config, open_engine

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

    # Fresh-project-before-migrate raises OperationalError("no such
    # table: _parbaked_admin_signin_nonce") off create_admin_signin_token
    # (#205). Translate to the same friendly hint the user-mutating
    # tools use (#526) instead of leaking the raw SQLAlchemy traceback.
    engine = open_engine()
    try:
        with Session(engine) as session:
            token = create_admin_signin_token(config, session)
    except OperationalError as exc:
        translated = no_such_table_response(exc)
        if translated is not None:
            return translated
        raise
    # Match the CLI: auto-detect a sibling ``parbaked dev``'s bound port
    # via ``.parbaked/dev_port`` so the minted URL actually resolves to
    # the running server even when ``--port`` differs from 8000 (#333).
    from parbaked.cli.ops import resolved_localhost_base_url

    base_url = resolved_localhost_base_url(config)
    url = f"{base_url}/auth/admin/signin/{token}"

    return {
        "ok": True,
        "url": url,
        "valid_minutes": _ADMIN_SIGNIN_TTL_MINUTES,
    }
