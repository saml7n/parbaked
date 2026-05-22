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
