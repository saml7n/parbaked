"""Admin approve/reject magic links from the SAME email burn together (#629).

Pre-fix, the admin notification email shipped two magic links:
``GET /auth/approve/{token}`` and ``GET /auth/reject/{token}``, both
carrying ``aud=parbaked-approval``. They verified independently — there
was nothing tying them together on the user row. After clicking
"Approve", the still-outstanding "Reject" link from the SAME email was
fully valid: clicking it flipped the user to ``rejected`` and sent
them a rejection notice. Same security family as #205 admin-signin and
#542 email-change.

The fix mirrors #542's per-user nonce pattern: a column on ``users``
(``approval_decision_nonce``) is minted into BOTH the approve and the
reject token at the same time. The first successful decision rotates
the column to empty-string, burning the peer.

This module pins the bug class — every test here would have FAILED
pre-fix and MUST stay green forever.
"""

from __future__ import annotations

import re
from io import StringIO
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.email import ConsoleEmail


@pytest.fixture
def setup(tmp_path):
    """A real Parbaked instance + a TestClient + the email buffer.

    Same shape as :mod:`test_account_self_service` / :mod:`test_token_revocation`
    — gives us the actual HTTP route under test, not the service alone,
    because the bug surfaces through the magic-link click path.
    """
    buf = StringIO()
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    return TestClient(app), pb, buf


def _signup_and_verify(client: TestClient, buf: StringIO) -> str:
    """Sign up + click the user's verify link. Returns the user_id.

    Leaves the user in ``verified+pending`` state, with the admin-
    notification email (carrying approve + reject magic links) sitting
    in ``buf``.
    """
    r = client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "longenoughpassword",
        },
    )
    user_id = r.json()["user_id"]
    verify_url = "/" + re.search(
        r"http://[^/]+/(auth/verify/\S+)", buf.getvalue()
    ).group(1)
    r = client.get(verify_url)
    assert r.status_code == 200
    return user_id


def _extract_link(buf: StringIO, segment: str) -> str:
    """Pull /auth/{segment}/{token} from the email buffer."""
    body = buf.getvalue()
    matches = re.findall(rf"http://[^/]+/(auth/{segment}/[A-Za-z0-9._-]+)", body)
    assert matches, f"no {segment} link in buffer:\n{body}"
    return "/" + matches[-1]


def _user_status(pb: Parbaked, user_id: str) -> UserStatus:
    with Session(pb.engine) as s:
        u = s.exec(select(User).where(User.id == UUID(user_id))).first()
        assert u is not None
        return u.status


# -------------------- the #629 contract --------------------


def test_approve_then_peer_reject_returns_opaque_and_status_stays_active(
    setup,
) -> None:
    """#629 verbatim: admin clicks Approve from the email, then the
    still-outstanding Reject link from the SAME email.

    Pre-fix: second click flipped the user to ``rejected`` and sent
    them a rejection email. Post-#629: 400 + the peer link is burned
    and the user's status STAYS ``active``. Post-#665: the response
    body is the opaque "Decision link has already been used or is
    invalid." (same as every other error branch) so the click can't
    be used to enumerate decision state.
    """
    client, pb, buf = setup
    user_id = _signup_and_verify(client, buf)
    approve_url = _extract_link(buf, "approve")
    reject_url = _extract_link(buf, "reject")

    # First click — approve lands.
    r = client.get(approve_url)
    assert r.status_code == 200, r.text
    assert _user_status(pb, user_id) == UserStatus.active

    # Second click — the PEER reject link from the same email. Must
    # 400 + the opaque body, status untouched.
    r = client.get(reject_url)
    assert r.status_code == 400, r.text
    assert "Decision link has already been used or is invalid." in r.text
    assert _user_status(pb, user_id) == UserStatus.active


def test_reject_then_peer_approve_returns_opaque_and_status_stays_rejected(
    setup,
) -> None:
    """Symmetric to the above — Reject first, then Approve must bounce."""
    client, pb, buf = setup
    user_id = _signup_and_verify(client, buf)
    approve_url = _extract_link(buf, "approve")
    reject_url = _extract_link(buf, "reject")

    # First click — reject lands.
    r = client.get(reject_url)
    assert r.status_code == 200, r.text
    assert _user_status(pb, user_id) == UserStatus.rejected

    # Second click — the PEER approve link from the same email.
    r = client.get(approve_url)
    assert r.status_code == 400, r.text
    assert "Decision link has already been used or is invalid." in r.text
    assert _user_status(pb, user_id) == UserStatus.rejected


def test_approve_link_clicked_twice_is_one_shot(setup) -> None:
    """Same-link replay also bounces (one-shot semantics) — same contract
    as :func:`verify_admin_signin_token`. Pre-#629 the second click
    returned 200 "Already approved"; post-#629 it returns 400 because
    the nonce was rotated on the first click. Post-#665 the body is
    the same opaque message as every other error branch.

    The user's status remains ``active`` either way — re-clicking has
    never had a behavioural side-effect, only a confirmation message.
    """
    client, pb, buf = setup
    user_id = _signup_and_verify(client, buf)
    approve_url = _extract_link(buf, "approve")

    r = client.get(approve_url)
    assert r.status_code == 200, r.text
    assert _user_status(pb, user_id) == UserStatus.active

    r = client.get(approve_url)
    assert r.status_code == 400, r.text
    assert "Decision link has already been used or is invalid." in r.text
    assert _user_status(pb, user_id) == UserStatus.active


def test_approval_decision_nonce_column_is_populated_on_admin_notify(
    setup,
) -> None:
    """The column is populated the moment the user verifies their email
    (which is when the admin notification email — and the approve/reject
    token pair — is minted). Pin the wiring contract: if a future
    refactor moves the mint without populating the column, the peer-
    burn defence silently disappears.
    """
    client, pb, buf = setup
    user_id = _signup_and_verify(client, buf)

    with Session(pb.engine) as s:
        u = s.exec(select(User).where(User.id == UUID(user_id))).first()
        assert u is not None
        assert u.approval_decision_nonce != "", (
            "approval_decision_nonce must be populated after the admin "
            "notification email is sent (verify_email path) — otherwise "
            "the peer-burn defence #629 is silently disabled."
        )


def test_approve_and_reject_tokens_share_the_same_nonce(setup) -> None:
    """The shared-nonce-between-approve-and-reject is the key insight
    behind #629 — both tokens minted in the same email burn together.
    Pin the property by decoding both tokens and asserting the ``nonce``
    claim matches.

    Don't replace this with separate nonces (that would break peer-
    burning — clicking Approve wouldn't kill the peer Reject link).
    """
    import jwt as pyjwt

    client, pb, buf = setup
    _signup_and_verify(client, buf)

    approve_token = _extract_link(buf, "approve").rsplit("/", 1)[1]
    reject_token = _extract_link(buf, "reject").rsplit("/", 1)[1]

    secret = pb.config.effective_approval_secret()
    a_payload = pyjwt.decode(
        approve_token, secret, algorithms=["HS256"], audience="parbaked-approval"
    )
    r_payload = pyjwt.decode(
        reject_token, secret, algorithms=["HS256"], audience="parbaked-approval"
    )

    assert a_payload["nonce"] == r_payload["nonce"]
    assert a_payload["action"] == "approve"
    assert r_payload["action"] == "reject"


def test_pre_upgrade_token_without_nonce_claim_is_rejected(setup) -> None:
    """A pre-#629 token (or anything missing the nonce claim) must be
    refused — the absence of the claim defeats the entire peer-burn
    mechanism, so the safe answer is to refuse it.

    Mid-flight approval tokens that operators sent BEFORE the upgrade
    will fail with this branch — acceptable because operators rolling a
    fresh approval email handle this. Documented in the CHANGELOG.
    """
    from datetime import UTC, datetime, timedelta

    import jwt as pyjwt

    client, pb, buf = setup
    user_id = _signup_and_verify(client, buf)

    secret = pb.config.effective_approval_secret()
    payload = {
        "sub": user_id,
        "aud": "parbaked-approval",
        "action": "approve",
        "iat": datetime.now(UTC),
        "exp": datetime.now(UTC) + timedelta(hours=24),
        # NOTE: deliberately no ``nonce`` claim — simulating a token
        # minted by a pre-#629 wheel still mid-flight.
    }
    legacy_token = pyjwt.encode(payload, secret, algorithm="HS256")

    r = client.get(f"/auth/approve/{legacy_token}")
    # Token validator rejects missing-nonce claim → InvalidApprovalToken
    # → router renders the generic "Link invalid or expired" page.
    assert r.status_code == 400, r.text
    # User's status unchanged.
    with Session(pb.engine) as s:
        u = s.exec(select(User).where(User.id == UUID(user_id))).first()
        assert u.status == UserStatus.pending
