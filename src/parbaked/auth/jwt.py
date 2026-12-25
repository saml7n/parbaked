"""JWT issuance and verification.

Stateless session tokens keyed on the JWT secret from :class:`ParbakedConfig`.
"""

from __future__ import annotations

import secrets
from datetime import timedelta
from uuid import UUID

import jwt

from parbaked.auth._tokens_core import _issuer, mint, verify
from parbaked.config import ParbakedConfig

# Re-export ``_issuer`` from this module for backwards-source compatibility
# (#755 Lift 3). Pre-lift, ``auth/tokens.py`` and other call-sites imported
# ``_issuer`` from ``parbaked.auth.jwt``; the canonical home is now
# ``parbaked.auth._tokens_core`` but the re-export keeps the old import path
# working so the diff stays minimal.
__all__ = ["InvalidTokenError", "create_jwt", "decode_jwt", "_issuer"]


class InvalidTokenError(Exception):
    """Raised when a JWT can't be decoded or is expired."""


_EPHEMERAL_SECRET: str | None = None


def _resolve_secret(config: ParbakedConfig) -> str:
    """Return the JWT secret, generating an ephemeral one if unset.

    A warning-worthy fallback: when no secret is configured, sessions reset
    on every process restart. Callers should set ``PARBAKED_JWT_SECRET`` in
    production.
    """
    global _EPHEMERAL_SECRET
    if config.jwt_secret:
        return config.jwt_secret
    # In-process fallback so dev works out of the box.
    if _EPHEMERAL_SECRET is None:
        _EPHEMERAL_SECRET = secrets.token_urlsafe(32)
    return _EPHEMERAL_SECRET


def create_jwt(user_id: UUID, config: ParbakedConfig, *, pwd_iat: int | None = None) -> str:
    """Mint a session JWT for ``user_id``.

    The optional ``pwd_iat`` claim records the user's password generation.
    ``iss`` is the per-
    deployment identifier ``parbaked:{app_name}`` (#537), checked on decode
    so a token minted by another deployment can't be replayed here even if
    ``jwt_secret`` is accidentally shared. Profile fields like email and
    name are intentionally NOT carried in the token; consumers that need
    them should call ``GET /auth/me`` or look the user up in the DB by
    ``sub``.

    The mint mechanics (``iss`` / ``iat`` / ``exp`` overlay + HS256 encode)
    are delegated to :func:`parbaked.auth._tokens_core.mint` so the
    issuer-binding is structurally enforced for every parbaked token type
    (#755 Lift 3). The session JWT is the only token type that passes
    ``audience=None`` — it deliberately carries no ``aud`` claim, since
    audience separation is enforced at the token-type level.
    """
    claims: dict[str, str | int] = {"sub": str(user_id)}
    if pwd_iat is not None:
        claims["pwd_iat"] = pwd_iat
    return mint(
        claims,
        secret=_resolve_secret(config),
        audience=None,
        expiry=timedelta(days=config.jwt_expiry_days),
        config=config,
    )


def decode_jwt(token: str, config: ParbakedConfig) -> dict:
    """Decode a session JWT, raising :class:`InvalidTokenError` on failure.

    Delegates the decode mechanics (issuer binding + HS256 verify) to
    :func:`parbaked.auth._tokens_core.verify` so every parbaked token
    type goes through the same verify path (#755 Lift 3). The exception
    translation stays here so the session-JWT verify path keeps its
    public exception contract.
    """
    try:
        payload = verify(
            token,
            secret=_resolve_secret(config),
            audience=None,
            config=config,
        )
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError) as exc:
        raise InvalidTokenError(str(exc)) from exc
    if "pwd_iat" in payload and type(payload["pwd_iat"]) is not int:
        raise InvalidTokenError("Invalid password generation claim")
    return payload
