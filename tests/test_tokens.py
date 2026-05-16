from uuid import uuid4

import pytest

from parbaked import ParbakedConfig
from parbaked.auth.tokens import (
    InvalidApprovalToken,
    create_approval_token,
    verify_approval_token,
)


def _cfg(**over) -> ParbakedConfig:
    defaults = {
        "admin_email": "a@example.com",
        "jwt_secret": "jwt-test-secret-at-least-32-bytes-long",
        "approval_token_secret": "approval-test-secret-at-least-32-bytes-long",
    }
    defaults.update(over)
    return ParbakedConfig(**defaults)


def test_approve_token_roundtrip() -> None:
    cfg = _cfg()
    uid = uuid4()
    token = create_approval_token(uid, "approve", cfg)
    decoded_uid, action = verify_approval_token(token, cfg)
    assert decoded_uid == uid
    assert action == "approve"


def test_reject_token_roundtrip() -> None:
    cfg = _cfg()
    uid = uuid4()
    token = create_approval_token(uid, "reject", cfg)
    decoded_uid, action = verify_approval_token(token, cfg)
    assert decoded_uid == uid
    assert action == "reject"


def test_token_signed_with_other_secret_is_rejected() -> None:
    cfg1 = _cfg(approval_token_secret="secret-one-padded-to-32-bytes-aaaa")
    cfg2 = _cfg(approval_token_secret="secret-two-padded-to-32-bytes-bbbb")
    token = create_approval_token(uuid4(), "approve", cfg1)
    with pytest.raises(InvalidApprovalToken):
        verify_approval_token(token, cfg2)


def test_session_jwt_cannot_be_replayed_as_approval_token() -> None:
    """Approval tokens have audience ``parbaked-approval``; session JWTs don't."""
    from parbaked.auth.jwt import create_jwt

    cfg = _cfg()
    session_token = create_jwt(uuid4(), "e@e.e", "n", cfg)
    with pytest.raises(InvalidApprovalToken):
        verify_approval_token(session_token, cfg)


def test_garbled_token_is_rejected() -> None:
    with pytest.raises(InvalidApprovalToken):
        verify_approval_token("not-a-real-token", _cfg())
