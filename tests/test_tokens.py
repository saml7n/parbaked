import tempfile
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from sqlmodel import Session, create_engine

from parbaked import ParbakedConfig
from parbaked.auth.tokens import (
    InvalidApprovalToken,
    create_approval_token,
    verify_approval_token,
)
from parbaked.migrations import apply_migrations


def _cfg(**over) -> ParbakedConfig:
    defaults = {
        "admin_email": "a@example.com",
        "jwt_secret": "jwt-test-secret-at-least-32-bytes-long",
        "approval_token_secret": "approval-test-secret-at-least-32-bytes-long",
    }
    defaults.update(over)
    return ParbakedConfig(**defaults)


@pytest.fixture
def db_session() -> Iterator[Session]:
    """A fresh, migrated DB for tests that touch admin-signin state (#205).

    Tests calling ``create_admin_signin_token`` / ``verify_admin_signin_token``
    need the ``_parbaked_admin_signin_nonce`` row available; the fixture
    runs migrations on a tmp SQLite file so the helper finds (or seeds)
    that row on first call.
    """
    with tempfile.TemporaryDirectory() as tmp:
        engine = create_engine(f"sqlite:///{Path(tmp) / 'pb.db'}")
        apply_migrations(engine)
        with Session(engine) as session:
            yield session


def test_approve_token_roundtrip() -> None:
    cfg = _cfg()
    uid = uuid4()
    token = create_approval_token(uid, "approve", "nonce-test-value", cfg)
    decoded_uid, action, nonce = verify_approval_token(token, cfg)
    assert decoded_uid == uid
    assert action == "approve"
    assert nonce == "nonce-test-value"


def test_reject_token_roundtrip() -> None:
    cfg = _cfg()
    uid = uuid4()
    token = create_approval_token(uid, "reject", "nonce-test-value", cfg)
    decoded_uid, action, nonce = verify_approval_token(token, cfg)
    assert decoded_uid == uid
    assert action == "reject"
    assert nonce == "nonce-test-value"


def test_token_signed_with_other_secret_is_rejected() -> None:
    cfg1 = _cfg(approval_token_secret="secret-one-padded-to-32-bytes-aaaa")
    cfg2 = _cfg(approval_token_secret="secret-two-padded-to-32-bytes-bbbb")
    token = create_approval_token(uuid4(), "approve", "nonce-x", cfg1)
    with pytest.raises(InvalidApprovalToken):
        verify_approval_token(token, cfg2)


def test_session_jwt_cannot_be_replayed_as_approval_token() -> None:
    """Approval tokens have audience ``parbaked-approval``; session JWTs don't."""
    from parbaked.auth.jwt import create_jwt

    cfg = _cfg()
    session_token = create_jwt(uuid4(), cfg)
    with pytest.raises(InvalidApprovalToken):
        verify_approval_token(session_token, cfg)


def test_garbled_token_is_rejected() -> None:
    with pytest.raises(InvalidApprovalToken):
        verify_approval_token("not-a-real-token", _cfg())


# -------------------- admin-signin audience (#130) --------------------


def test_admin_signin_token_roundtrip(db_session) -> None:
    from parbaked.auth.tokens import (
        create_admin_signin_token,
        verify_admin_signin_token,
    )

    cfg = _cfg()
    token = create_admin_signin_token(cfg, db_session)
    # No raise = valid
    verify_admin_signin_token(token, cfg, db_session)


def test_admin_signin_token_signed_with_other_secret_is_rejected(db_session) -> None:
    from parbaked.auth.tokens import (
        InvalidAdminSigninToken,
        create_admin_signin_token,
        verify_admin_signin_token,
    )

    cfg1 = _cfg(approval_token_secret="signin-secret-padded-to-32-bytes-aaa")
    cfg2 = _cfg(approval_token_secret="signin-secret-padded-to-32-bytes-bbb")
    token = create_admin_signin_token(cfg1, db_session)
    with pytest.raises(InvalidAdminSigninToken):
        verify_admin_signin_token(token, cfg2, db_session)


def test_admin_signin_token_cannot_be_replayed_as_approval(db_session) -> None:
    """Audience isolation: a signin token must not pass approval verify."""
    from parbaked.auth.tokens import create_admin_signin_token

    cfg = _cfg()
    token = create_admin_signin_token(cfg, db_session)
    with pytest.raises(InvalidApprovalToken):
        verify_approval_token(token, cfg)


def test_approval_token_cannot_be_replayed_as_admin_signin(db_session) -> None:
    from uuid import uuid4

    from parbaked.auth.tokens import (
        InvalidAdminSigninToken,
        verify_admin_signin_token,
    )

    cfg = _cfg()
    approval = create_approval_token(uuid4(), "approve", "nonce-x", cfg)
    with pytest.raises(InvalidAdminSigninToken):
        verify_admin_signin_token(approval, cfg, db_session)


def test_admin_session_cannot_be_replayed_as_admin_signin(db_session) -> None:
    """The cookie-session token shares no audience with the magic
    sign-in token. Forging one from the other must fail.
    """
    from parbaked.auth.tokens import (
        InvalidAdminSigninToken,
        create_admin_session_token,
        verify_admin_signin_token,
    )

    cfg = _cfg()
    session = create_admin_session_token(cfg, ttl_hours=12)
    with pytest.raises(InvalidAdminSigninToken):
        verify_admin_signin_token(session, cfg, db_session)


def test_admin_signin_garbled_token_is_rejected(db_session) -> None:
    from parbaked.auth.tokens import (
        InvalidAdminSigninToken,
        verify_admin_signin_token,
    )

    with pytest.raises(InvalidAdminSigninToken):
        verify_admin_signin_token("garbled.not.a.jwt", _cfg(), db_session)


def test_admin_signin_expired_token_is_rejected(db_session) -> None:
    """0-minute TTL → token is already expired by the time it's signed."""
    import time

    from parbaked.auth.tokens import (
        InvalidAdminSigninToken,
        create_admin_signin_token,
        verify_admin_signin_token,
    )

    cfg = _cfg()
    token = create_admin_signin_token(cfg, db_session, ttl_minutes=0)
    time.sleep(0.01)  # JWT exp resolution is whole seconds; nudge past it
    with pytest.raises(InvalidAdminSigninToken):
        verify_admin_signin_token(token, cfg, db_session)


def test_verify_and_approval_tokens_share_the_documented_ttl_knob() -> None:
    """Pin the documented conflation in ``approval_token_expiry_hours``.

    Both ``create_approval_token`` and ``create_verify_token`` read the
    same config field for their ``exp`` claim — the field docstring on
    ``approval_token_expiry_hours`` calls this out. If a future refactor
    splits the two semantics, this test should fail and force a real
    decision rather than silently changing one TTL without the other.
    """
    import jwt as pyjwt

    from parbaked.auth.tokens import create_verify_token

    cfg = _cfg(approval_token_expiry_hours=11)
    uid = uuid4()
    secret = cfg.effective_approval_secret()

    approval = create_approval_token(uid, "approve", "nonce-x", cfg)
    verify = create_verify_token(uid, cfg)

    approval_claims = pyjwt.decode(
        approval, secret, algorithms=["HS256"], audience="parbaked-approval"
    )
    verify_claims = pyjwt.decode(
        verify, secret, algorithms=["HS256"], audience="parbaked-verify"
    )

    # Both TTLs are derived from the same knob — exp - iat should match,
    # modulo the sub-second drift between the two ``datetime.now()`` calls
    # inside the create_* functions.
    approval_ttl = approval_claims["exp"] - approval_claims["iat"]
    verify_ttl = verify_claims["exp"] - verify_claims["iat"]
    assert approval_ttl == verify_ttl
    assert approval_ttl == 11 * 3600


def test_session_jwt_carries_per_deployment_issuer() -> None:
    """Session JWTs MUST be issuer-bound to ``parbaked:{app_name}`` (#537).

    Mint a token under ``app_name="foo"`` and decode it under the same
    config: it round-trips and the verified ``iss`` claim matches the
    deployment string. This pins the contract documented in
    ``docs/data-format-guarantees.md``.
    """
    from parbaked.auth.jwt import create_jwt, decode_jwt

    cfg = _cfg(app_name="foo")
    token = create_jwt(uuid4(), cfg)
    payload = decode_jwt(token, cfg)
    assert payload["iss"] == "parbaked:foo"


def test_session_jwt_minted_by_other_deployment_is_rejected() -> None:
    """Cross-app token confusion: a JWT minted by App A's config must NOT
    verify under App B's config, even when the HMAC secret is shared
    (#537). Pre-fix, ``decode_jwt`` happily returned the payload because
    no ``iss`` claim was checked.
    """
    from parbaked.auth.jwt import InvalidTokenError, create_jwt, decode_jwt

    shared_secret = "shared-jwt-secret-at-least-32-bytes-long-aaa"
    cfg_a = _cfg(app_name="App A", jwt_secret=shared_secret)
    cfg_b = _cfg(app_name="App B", jwt_secret=shared_secret)

    token = create_jwt(uuid4(), cfg_a)
    # Same secret → signature would verify. Issuer mismatch is what blocks.
    with pytest.raises(InvalidTokenError):
        decode_jwt(token, cfg_b)


def test_session_jwt_without_iss_claim_is_rejected() -> None:
    """A legacy/forged token missing the ``iss`` claim is refused (#537).

    PyJWT's ``issuer=`` option also rejects tokens with no ``iss`` at all,
    so pre-upgrade session tokens won't decode against a fixed deployment —
    documented in the CHANGELOG as a re-login requirement.
    """
    import jwt as pyjwt

    from parbaked.auth.jwt import InvalidTokenError, decode_jwt

    cfg = _cfg(app_name="foo")
    legacy = pyjwt.encode({"sub": str(uuid4())}, cfg.jwt_secret, algorithm="HS256")
    with pytest.raises(InvalidTokenError):
        decode_jwt(legacy, cfg)


def test_resolve_secret_caches_ephemeral_value() -> None:
    """When no ``jwt_secret`` is configured, ``_resolve_secret`` mints one
    and reuses it for the lifetime of the process — otherwise every JWT
    issued in that process would be signed with a fresh key and instantly
    invalid (#184)."""
    from parbaked.auth import jwt as jwt_module

    # Reset the module-level cache so the test is independent of order.
    jwt_module._EPHEMERAL_SECRET = None

    cfg = ParbakedConfig(
        admin_email="a@example.com",
        approval_token_secret="approval-test-secret-at-least-32-bytes-long",
        # Intentionally omit jwt_secret to exercise the ephemeral path.
    )
    assert not cfg.jwt_secret

    first = jwt_module._resolve_secret(cfg)
    second = jwt_module._resolve_secret(cfg)
    assert first == second
    assert len(first) > 0


# -------------------- #747: iss-claim sweep across 6 sibling token types --
#
# #537 added the ``iss`` claim + ``issuer=`` binding to the session JWT path
# only (``auth/jwt.py``). The six sibling token types in ``auth/tokens.py``
# minted and verified without an ``iss`` claim, so a token minted under
# ``app_name=replayapp`` verified cleanly under ``app_name=ejectapp`` as
# long as the shared HMAC secret was equal. Realistic exploit: an operator
# copies ``.parbaked.json`` between forked PoCs and admin-session cookies
# (or any of the 6 sibling magic links) become cross-app valid.
#
# These tests pin the contract for every token type: ``iss=parbaked:{app_name}``
# is embedded at mint, and verify rejects cross-app issuers as InvalidTokenError
# subclasses.

import jwt as pyjwt  # noqa: E402  (intentionally below the test helpers)


def _decoded_iss(token: str, *, audience: str | None = None) -> str:
    """Decode a token without signature/issuer checks; return its ``iss`` claim."""
    return pyjwt.decode(
        token,
        options={"verify_signature": False, "verify_aud": False, "verify_iss": False},
        audience=audience,
    )["iss"]


# ---- 1. Approval token -----------------------------------------------------


def test_approval_includes_iss_claim_on_mint() -> None:
    cfg = _cfg(app_name="replayapp")
    token = create_approval_token(uuid4(), "approve", "n-1", cfg)
    assert _decoded_iss(token, audience="parbaked-approval") == "parbaked:replayapp"


def test_approval_rejects_cross_app_issuer() -> None:
    shared = "shared-secret-padded-to-32-bytes-cross-app"
    cfg_a = _cfg(app_name="replayapp", approval_token_secret=shared)
    cfg_b = _cfg(app_name="ejectapp", approval_token_secret=shared)
    token = create_approval_token(uuid4(), "approve", "n-1", cfg_a)
    with pytest.raises(InvalidApprovalToken):
        verify_approval_token(token, cfg_b)


# ---- 2. Verify-signup token ------------------------------------------------


def test_verify_signup_includes_iss_claim_on_mint() -> None:
    from parbaked.auth.tokens import create_verify_token

    cfg = _cfg(app_name="replayapp")
    token = create_verify_token(uuid4(), cfg)
    assert _decoded_iss(token, audience="parbaked-verify") == "parbaked:replayapp"


def test_verify_signup_rejects_cross_app_issuer() -> None:
    from parbaked.auth.tokens import (
        InvalidVerifyToken,
        create_verify_token,
        verify_verify_token,
    )

    shared = "shared-secret-padded-to-32-bytes-cross-app"
    cfg_a = _cfg(app_name="replayapp", approval_token_secret=shared)
    cfg_b = _cfg(app_name="ejectapp", approval_token_secret=shared)
    token = create_verify_token(uuid4(), cfg_a)
    with pytest.raises(InvalidVerifyToken):
        verify_verify_token(token, cfg_b)


# ---- 3. Admin-session token (the exploit's headline path) ------------------


def test_admin_session_includes_iss_claim_on_mint() -> None:
    from parbaked.auth.tokens import create_admin_session_token

    cfg = _cfg(app_name="replayapp")
    token = create_admin_session_token(cfg, ttl_hours=12)
    assert (
        _decoded_iss(token, audience="parbaked-admin-session")
        == "parbaked:replayapp"
    )


def test_admin_session_rejects_cross_app_issuer() -> None:
    """The headline #747 exploit: clone-and-copy-`.parbaked.json` between
    two parbaked apps, then a captured admin-session cookie from App A
    becomes admin on App B. Issuer-binding makes the cross-app verify fail.
    """
    from parbaked.auth.tokens import (
        InvalidAdminSession,
        create_admin_session_token,
        verify_admin_session_token,
    )

    shared = "shared-secret-padded-to-32-bytes-cross-app"
    cfg_a = _cfg(app_name="replayapp", approval_token_secret=shared)
    cfg_b = _cfg(app_name="ejectapp", approval_token_secret=shared)
    token = create_admin_session_token(cfg_a, ttl_hours=12)
    with pytest.raises(InvalidAdminSession):
        verify_admin_session_token(token, cfg_b)


# ---- 4. Admin-signin token -------------------------------------------------


def test_admin_signin_includes_iss_claim_on_mint(db_session) -> None:
    from parbaked.auth.tokens import create_admin_signin_token

    cfg = _cfg(app_name="replayapp")
    token = create_admin_signin_token(cfg, db_session)
    assert (
        _decoded_iss(token, audience="parbaked-admin-signin")
        == "parbaked:replayapp"
    )


def test_admin_signin_rejects_cross_app_issuer(db_session) -> None:
    from parbaked.auth.tokens import (
        InvalidAdminSigninToken,
        create_admin_signin_token,
        verify_admin_signin_token,
    )

    shared = "shared-secret-padded-to-32-bytes-cross-app"
    cfg_a = _cfg(app_name="replayapp", approval_token_secret=shared)
    cfg_b = _cfg(app_name="ejectapp", approval_token_secret=shared)
    token = create_admin_signin_token(cfg_a, db_session)
    with pytest.raises(InvalidAdminSigninToken):
        verify_admin_signin_token(token, cfg_b, db_session)


# ---- 5. Password-reset token -----------------------------------------------


def test_password_reset_includes_iss_claim_on_mint() -> None:
    from parbaked.auth.tokens import create_password_reset_token

    cfg = _cfg(app_name="replayapp")
    token = create_password_reset_token(uuid4(), "bcrypt-hash-prefix-aaaa", cfg)
    assert (
        _decoded_iss(token, audience="parbaked-password-reset")
        == "parbaked:replayapp"
    )


def test_password_reset_fp_claim_does_not_leak_bcrypt_salt() -> None:
    """#819 — pre-fix, the ``fp`` JWT claim was ``password_hash[:16]``
    which on a bcrypt hash is ``$2b$12$<8-salt-chars>``: the salt
    prefix, per-user-stable until next password rotation. Anyone who
    captured two reset-link JWTs (Sentry, proxy logs, browser
    DevTools) could correlate them and recognise the same user across
    resets.

    Post-fix the ``fp`` claim is HMAC-SHA256 of ``password_hash[:16]``
    keyed by the app's approval_token_secret. The salt prefix is no
    longer recoverable from the public token.
    """
    import jwt as _jwt

    from parbaked.auth.tokens import create_password_reset_token

    cfg = _cfg(app_name="replayapp")
    pw_hash = "$2b$12$abcdefgh.therestdoesntmatter"
    token = create_password_reset_token(uuid4(), pw_hash, cfg)
    # Decode WITHOUT verifying audience — we want the raw claims.
    payload = _jwt.decode(
        token,
        cfg.effective_approval_secret(),
        algorithms=["HS256"],
        audience="parbaked-password-reset",
        issuer=f"parbaked:{cfg.app_name}",
    )
    fp = payload["fp"]
    # The bcrypt salt prefix MUST NOT appear in the claim.
    assert "$2b$12$" not in fp, (
        f"Salt prefix leaked into reset-token fp claim: {fp!r} "
        f"(was the #819 raw substring)."
    )
    assert pw_hash[:16] not in fp
    # Shape: hex-encoded HMAC-SHA256 truncated to 32 chars.
    assert len(fp) == 32
    assert all(c in "0123456789abcdef" for c in fp)


def test_password_reset_fp_changes_after_password_rotation() -> None:
    """#819 control: the HMAC fp shape MUST preserve the one-shot
    replay defence — a different password_hash MUST produce a
    different fp, otherwise verify would accept a reset link after
    the password has rotated."""
    import jwt as _jwt

    from parbaked.auth.tokens import create_password_reset_token

    cfg = _cfg(app_name="replayapp")
    uid = uuid4()
    token_before = create_password_reset_token(uid, "$2b$12$saltbefore", cfg)
    token_after = create_password_reset_token(uid, "$2b$12$saltafterX", cfg)

    def _fp(tok: str) -> str:
        return _jwt.decode(
            tok,
            cfg.effective_approval_secret(),
            algorithms=["HS256"],
            audience="parbaked-password-reset",
            issuer=f"parbaked:{cfg.app_name}",
        )["fp"]

    assert _fp(token_before) != _fp(token_after)


def test_password_reset_verify_accepts_unchanged_password() -> None:
    """#819 control: the HMAC fp MUST round-trip — mint with hash H,
    verify with hash H, expect success. Without this, every reset
    link would 400 immediately and the feature breaks outright."""
    from parbaked.auth.tokens import (
        create_password_reset_token,
        verify_password_reset_token,
    )

    cfg = _cfg(app_name="replayapp")
    uid = uuid4()
    pw_hash = "$2b$12$saltprefix.rest"
    token = create_password_reset_token(uid, pw_hash, cfg)
    assert verify_password_reset_token(token, pw_hash, cfg) == uid


def test_password_reset_fp_isolated_across_apps() -> None:
    """#819: two apps with DIFFERENT approval_token_secret MUST
    produce different fp claims for the same password_hash. Without
    this, a captured reset-token fp from app A would still be
    correlate-able by anyone with knowledge of app B's hashing of
    the same hash — which weakens the opacity goal."""
    import jwt as _jwt

    from parbaked.auth.tokens import create_password_reset_token

    cfg_a = _cfg(app_name="app_a", approval_token_secret="secret-AAAA" + "x" * 22)
    cfg_b = _cfg(app_name="app_b", approval_token_secret="secret-BBBB" + "x" * 22)
    uid = uuid4()
    pw_hash = "$2b$12$identicalsalt.rest"

    def _fp_with(cfg) -> str:
        token = create_password_reset_token(uid, pw_hash, cfg)
        return _jwt.decode(
            token,
            cfg.effective_approval_secret(),
            algorithms=["HS256"],
            audience="parbaked-password-reset",
            issuer=f"parbaked:{cfg.app_name}",
        )["fp"]

    assert _fp_with(cfg_a) != _fp_with(cfg_b)


def test_password_reset_rejects_cross_app_issuer() -> None:
    from parbaked.auth.tokens import (
        InvalidPasswordResetToken,
        create_password_reset_token,
        verify_password_reset_token,
    )

    shared = "shared-secret-padded-to-32-bytes-cross-app"
    cfg_a = _cfg(app_name="replayapp", approval_token_secret=shared)
    cfg_b = _cfg(app_name="ejectapp", approval_token_secret=shared)
    pw_hash = "bcrypt-hash-prefix-aaaa"
    token = create_password_reset_token(uuid4(), pw_hash, cfg_a)
    with pytest.raises(InvalidPasswordResetToken):
        verify_password_reset_token(token, pw_hash, cfg_b)


# ---- 6. Email-change token -------------------------------------------------


def test_email_change_includes_iss_claim_on_mint() -> None:
    from parbaked.auth.tokens import create_email_change_token

    cfg = _cfg(app_name="replayapp")
    token = create_email_change_token(
        uuid4(), "new@example.com", "bcrypt-hash-prefix-aaaa", "nonce-x", cfg
    )
    assert (
        _decoded_iss(token, audience="parbaked-email-change")
        == "parbaked:replayapp"
    )


def test_email_change_rejects_cross_app_issuer() -> None:
    from parbaked.auth.tokens import (
        InvalidEmailChangeToken,
        create_email_change_token,
        verify_email_change_token,
    )

    shared = "shared-secret-padded-to-32-bytes-cross-app"
    cfg_a = _cfg(app_name="replayapp", approval_token_secret=shared)
    cfg_b = _cfg(app_name="ejectapp", approval_token_secret=shared)
    pw_hash = "bcrypt-hash-prefix-aaaa"
    token = create_email_change_token(
        uuid4(), "new@example.com", pw_hash, "nonce-x", cfg_a
    )
    with pytest.raises(InvalidEmailChangeToken):
        verify_email_change_token(token, pw_hash, cfg_b)


# ---- Same-app round-trip sanity check across all six -----------------------


def test_all_six_token_types_round_trip_within_same_app(db_session) -> None:
    """Sanity: with ``app_name`` consistent between mint and verify, every
    token type verifies cleanly. The iss-claim sweep MUST NOT break the
    happy path — only cross-app verification.
    """
    from parbaked.auth.tokens import (
        create_admin_session_token,
        create_admin_signin_token,
        create_email_change_token,
        create_password_reset_token,
        create_verify_token,
        verify_admin_session_token,
        verify_admin_signin_token,
        verify_email_change_token,
        verify_password_reset_token,
        verify_verify_token,
    )

    cfg = _cfg(app_name="sameapp")
    uid = uuid4()
    pw_hash = "bcrypt-hash-prefix-aaaa"

    # 1. approval
    approval = create_approval_token(uid, "approve", "n-1", cfg)
    decoded_uid, action, nonce = verify_approval_token(approval, cfg)
    assert decoded_uid == uid and action == "approve" and nonce == "n-1"

    # 2. verify-signup
    verify = create_verify_token(uid, cfg)
    assert verify_verify_token(verify, cfg) == uid

    # 3. admin-session
    session = create_admin_session_token(cfg, ttl_hours=12)
    payload = verify_admin_session_token(session, cfg)
    assert payload["sub"] == "admin"

    # 4. admin-signin
    signin = create_admin_signin_token(cfg, db_session)
    verify_admin_signin_token(signin, cfg, db_session)  # no raise

    # 5. password-reset
    reset = create_password_reset_token(uid, pw_hash, cfg)
    assert verify_password_reset_token(reset, pw_hash, cfg) == uid

    # 6. email-change
    change = create_email_change_token(uid, "new@example.com", pw_hash, "nx", cfg)
    decoded_uid2, new_email, decoded_nonce = verify_email_change_token(
        change, pw_hash, cfg
    )
    assert decoded_uid2 == uid
    assert new_email == "new@example.com"
    assert decoded_nonce == "nx"
