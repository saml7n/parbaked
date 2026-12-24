"""Shared mint/verify helpers for every parbaked token type (#755 Lift 3).

The #537 / #747 family pinned ``iss=parbaked:{app_name}`` on every token type
to block the cross-app token-confusion attack where two deployments share an
HMAC secret. Pre-lift, that binding was duplicated across 12 sites in
``auth/jwt.py`` and ``auth/tokens.py`` (6 mint + 6 verify pairs, plus the
session JWT). A future 8th sibling token type added by a contributor who
forgot the pattern would have re-introduced the bug.

This module owns the mint/verify mechanics for every token type, so the
issuer-binding is structurally enforced — there is no longer a code path
that can mint a parbaked token without the issuer claim. The per-token-type
helpers in ``auth/jwt.py`` and ``auth/tokens.py`` are thin wrappers around
:func:`mint` and :func:`verify`.

The ``audience`` argument is what keeps each token type's identity-shape
distinct: a session JWT minted as ``parbaked-session`` (implicitly, by
having no ``aud`` claim) can never be replayed as an approval link, and
vice versa.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from parbaked.config import ParbakedConfig


def _issuer(config: ParbakedConfig) -> str:
    """Per-deployment issuer string baked into every parbaked token (#537, #747).

    Binding tokens to ``parbaked:{app_name}`` blocks the cross-app
    token-confusion attack where two deployments accidentally share their
    HMAC secret (e.g. an operator clones a PoC and copies ``.parbaked.json``
    into the new project): a token minted by App A no longer verifies
    against App B's config because the ``iss`` claim is checked on decode.
    """
    return f"parbaked:{config.app_name}"


def mint(
    claims: dict[str, Any],
    *,
    secret: str,
    audience: str | None,
    expiry: timedelta,
    config: ParbakedConfig,
) -> str:
    """Mint a parbaked token. ALWAYS embeds ``iss=_issuer(config)``.

    The caller passes the token-type-specific claims (``sub``, ``action``,
    ``nonce``, ``new_email``, ``fp``, ``jti``, etc.) via ``claims``. This
    helper unconditionally overlays the ``iss``, ``iat``, and ``exp``
    claims and, if ``audience`` is non-``None``, the ``aud`` claim.

    ``audience=None`` is the session JWT case — the session token
    deliberately carries no ``aud`` claim, so callers that need it can
    pass ``None`` to opt out. Every other token type passes a per-type
    string.

    The structural lift is: there is no path through this helper that
    skips ``iss``. A future 8th sibling token type cannot be added
    without going through this function, and adding it through this
    function automatically picks up the issuer-binding.
    """
    now = datetime.now(UTC)
    payload: dict[str, Any] = dict(claims)
    if audience is not None:
        payload["aud"] = audience
    payload["iss"] = _issuer(config)
    # Preserve sub-second precision on ``iat`` (RFC 7519 NumericDate allows
    # fractional seconds) so a login immediately following a password reset
    # within the same wall-clock second strictly exceeds ``user.revoked_at``.
    payload["iat"] = now.timestamp()
    payload["exp"] = (now + expiry).timestamp()
    return jwt.encode(payload, secret, algorithm="HS256")


def verify(
    token: str,
    *,
    secret: str,
    audience: str | None,
    config: ParbakedConfig,
) -> dict[str, Any]:
    """Verify a parbaked token. ALWAYS passes ``issuer=_issuer(config)``.

    Returns the decoded payload on success. Raises ``jwt.ExpiredSignatureError``
    / ``jwt.InvalidTokenError`` (or subclasses) on failure — callers are
    expected to catch those and re-raise as their per-token-type
    ``Invalid*Token`` exception. We intentionally do NOT translate the
    exception here so each token-type's verify path keeps full control over
    its public exception contract (which is part of the byte-identical
    behaviour promise of the #755 Lift 3 refactor).

    ``audience=None`` matches :func:`mint`'s session-JWT case: pyjwt
    accepts a missing-aud token when no ``audience=`` kwarg is passed.
    """
    decode_kwargs: dict[str, Any] = {
        "algorithms": ["HS256"],
        "issuer": _issuer(config),
    }
    if audience is not None:
        decode_kwargs["audience"] = audience
    return jwt.decode(token, secret, **decode_kwargs)
