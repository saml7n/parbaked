"""Direct tests for the shared ``_tokens_core`` helper (#755 Lift 3).

The existing ``tests/test_tokens.py`` exercises every token type's public
``mint_*``/``verify_*`` wrappers — those tests are the safety net for
byte-identical behaviour. This file targets the helper itself: it
documents the contract that EVERY token type structurally inherits
(``iss`` claim from config + audience separation + round-trip), so a
future 8th sibling token type wired through the helper picks the
contract up automatically.
"""

from __future__ import annotations

from datetime import timedelta

import jwt as pyjwt
import pytest

from parbaked import ParbakedConfig
from parbaked.auth._tokens_core import _issuer, mint, verify


def _cfg(**over) -> ParbakedConfig:
    defaults = {
        "admin_email": "a@example.com",
        "jwt_secret": "jwt-test-secret-at-least-32-bytes-long",
        "approval_token_secret": "approval-test-secret-at-least-32-bytes-long",
    }
    defaults.update(over)
    return ParbakedConfig(**defaults)


def test_mint_includes_iss_from_config() -> None:
    """The whole point of #755 Lift 3: the helper structurally embeds
    ``iss=parbaked:{app_name}`` on every mint, without the caller having
    to remember to set it. A future 8th sibling token type that goes
    through this helper gets the issuer-binding for free.
    """
    cfg = _cfg(app_name="someapp")
    secret = cfg.effective_approval_secret()
    token = mint(
        {"sub": "test-subject"},
        secret=secret,
        audience="parbaked-test-aud",
        expiry=timedelta(minutes=5),
        config=cfg,
    )
    # Decode without verifying signature/iss/aud — just inspect the claims.
    decoded = pyjwt.decode(
        token,
        options={"verify_signature": False, "verify_aud": False, "verify_iss": False},
        audience="parbaked-test-aud",
    )
    assert decoded["iss"] == "parbaked:someapp"
    assert decoded["iss"] == _issuer(cfg)
    # Claims the caller supplied round-trip through ``claims``.
    assert decoded["sub"] == "test-subject"


def test_verify_rejects_cross_app_issuer() -> None:
    """The cross-app token-confusion attack the #537 / #747 family blocks.
    Two deployments share an HMAC secret (operator clones ``.parbaked.json``);
    a token minted under App A's ``app_name`` must NOT verify under App B's.
    """
    shared_secret = "shared-test-secret-padded-to-32-bytes-aaaa"
    cfg_a = _cfg(
        app_name="appA",
        approval_token_secret=shared_secret,
    )
    cfg_b = _cfg(
        app_name="appB",
        approval_token_secret=shared_secret,
    )
    token = mint(
        {"sub": "test-subject"},
        secret=shared_secret,
        audience="parbaked-test-aud",
        expiry=timedelta(minutes=5),
        config=cfg_a,
    )
    # Same secret + same audience → signature would verify. The issuer
    # mismatch is what blocks the cross-app replay.
    with pytest.raises(pyjwt.InvalidIssuerError):
        verify(token, secret=shared_secret, audience="parbaked-test-aud", config=cfg_b)


def test_mint_verify_round_trip_preserves_claims() -> None:
    """The happy path: tokens minted under config X verify under config X
    and the caller-supplied claims survive unchanged. The helper only
    OVERLAYS ``iss`` / ``iat`` / ``exp`` (+ optional ``aud``) — it must
    not strip or rewrite claims the caller passes through ``claims``.
    """
    cfg = _cfg(app_name="roundtrip")
    secret = cfg.effective_approval_secret()
    claims = {
        "sub": "round-trip-subject",
        "action": "approve",
        "nonce": "n-42",
        "custom": "preserved-value",
    }
    token = mint(
        claims,
        secret=secret,
        audience="parbaked-test-aud",
        expiry=timedelta(minutes=5),
        config=cfg,
    )
    decoded = verify(token, secret=secret, audience="parbaked-test-aud", config=cfg)
    assert decoded["sub"] == "round-trip-subject"
    assert decoded["action"] == "approve"
    assert decoded["nonce"] == "n-42"
    assert decoded["custom"] == "preserved-value"
    # The helper-managed claims are also present.
    assert decoded["iss"] == "parbaked:roundtrip"
    assert decoded["aud"] == "parbaked-test-aud"
    assert "iat" in decoded
    assert "exp" in decoded


def test_mint_respects_audience_separation() -> None:
    """Audience-scoping is the OTHER half of the safety net: a session
    JWT can never be replayed as a magic link, an approval token can
    never verify an email, etc. The helper must reject a verify whose
    audience doesn't match the mint-side audience — pyjwt's
    ``InvalidAudienceError`` is the surface.
    """
    cfg = _cfg(app_name="audience-test")
    secret = cfg.effective_approval_secret()
    token = mint(
        {"sub": "test-subject"},
        secret=secret,
        audience="parbaked-aud-a",
        expiry=timedelta(minutes=5),
        config=cfg,
    )
    # Cross-audience verify must reject.
    with pytest.raises(pyjwt.InvalidAudienceError):
        verify(token, secret=secret, audience="parbaked-aud-b", config=cfg)
    # Sanity: same-audience verify succeeds.
    decoded = verify(token, secret=secret, audience="parbaked-aud-a", config=cfg)
    assert decoded["sub"] == "test-subject"
