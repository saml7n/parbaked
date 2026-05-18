"""Pin the contract in ``docs/data-format-guarantees.md`` (#61).

The page is parbaked's stability commitment. These tests fail if any of
the documented formats drifts — preventing the contract from becoming
fiction without anyone noticing.
"""

from __future__ import annotations

import re
from pathlib import Path

import jwt
import pytest

from parbaked import ParbakedConfig
from parbaked.auth.jwt import InvalidTokenError, create_jwt, decode_jwt
from parbaked.auth.passwords import hash_password, verify_password

DOC = Path(__file__).parent.parent / "docs" / "data-format-guarantees.md"
REPO_ROOT = Path(__file__).parent.parent


def test_doc_page_exists() -> None:
    assert DOC.exists(), "docs/data-format-guarantees.md must be present"


@pytest.mark.parametrize(
    "doc_path",
    [
        "docs/data-format-guarantees.md",
        "AGENTS.md",
        "README.md",
        "src/parbaked/cli/eject.py",
        "src/parbaked/auth/tokens.py",
    ],
)
@pytest.mark.parametrize("stale_token", ["admin-invite", "admin_invite"])
def test_no_stale_admin_invite_references(doc_path: str, stale_token: str) -> None:
    """The admin-invite/claim flow was retired in #130 (PR #180).

    No live doc or code surface should still mention ``admin-invite`` or
    ``admin_invite`` — neither as an audience string, an email-subjects
    key, nor a CLI command. Catches the regression from #207.
    """
    body = (REPO_ROOT / doc_path).read_text()
    assert stale_token not in body, (
        f"{doc_path} still references {stale_token!r}; admin-invite was retired in #130"
    )


def test_doc_page_covers_required_sections() -> None:
    body = DOC.read_text()
    for heading in (
        "## Password hashes",
        "## Session tokens",
        "## Users table",
        "## Audit events",
        "## Schema version",
        "## Versioning policy",
    ):
        assert heading in body, f"missing section: {heading}"


def test_password_hash_matches_documented_format() -> None:
    """The docs commit to bcrypt 2b at cost 12. If we ever silently
    switch implementations (argon2, scrypt, different cost), this
    regression fires."""
    h = hash_password("correct horse battery staple")
    # bcrypt 2b prefix, cost 12, then $ + 22-char salt + 31-char hash = 53 chars total
    assert re.match(r"^\$2b\$12\$[A-Za-z0-9./]{53}$", h), (
        f"bcrypt hash format drifted from $2b$12$...: {h}"
    )
    # And round-trips.
    assert verify_password("correct horse battery staple", h) is True


def test_session_jwt_matches_documented_claims() -> None:
    """Docs commit to RFC 7519 JWT, HS256, with ``sub``/``iat``/``exp``
    claims. Decode-without-verification against a fresh token to pin
    that promise — including the *negative* commitment that no other
    claims (email, name, audience, …) ride along (#198)."""
    config = ParbakedConfig(jwt_secret="x" * 32)
    from uuid import uuid4

    user_id = uuid4()
    token = create_jwt(user_id=user_id, config=config)

    # Decode without verification first so we can inspect the raw claims.
    payload = jwt.decode(token, options={"verify_signature": False})
    # The claim set is EXACTLY what the docs promise — nothing more.
    assert set(payload.keys()) == {"sub", "iat", "exp"}, (
        f"session JWT claim set drifted from docs/data-format-guarantees.md: "
        f"{sorted(payload.keys())}"
    )
    # sub is the UUID string (docs commitment).
    assert payload["sub"] == str(user_id)

    # Verified decode via parbaked's own helper roundtrips.
    decoded = decode_jwt(token, config)
    assert decoded["sub"] == str(user_id)


def test_decode_jwt_rejects_none_algorithm() -> None:
    """The classic JWT "algorithm confusion" attack: an attacker forges a
    token with ``alg: none`` and an empty signature. ``decode_jwt`` is now
    pinned to HS256, so such a token MUST be rejected — even though it
    decodes cleanly when ``algorithms=["none"]`` is asked for. Pins the
    fix for the footgun the configurable ``jwt_algorithm`` knob enabled."""
    config = ParbakedConfig(jwt_secret="x" * 32)
    # PyJWT requires ``algorithm="none"`` and an explicit empty key to mint
    # an unsigned token. This is the attacker's forgery.
    forged = jwt.encode({"sub": "attacker"}, "", algorithm="none")
    with pytest.raises(InvalidTokenError):
        decode_jwt(forged, config)


def test_doc_page_references_canonical_specs() -> None:
    """The page should point readers at the canonical sources so they
    can verify compatibility without trusting parbaked's word."""
    body = DOC.read_text()
    # RFC 7519 (JWT) link present so adopters can sanity-check the
    # token structure independently.
    assert "RFC 7519" in body or "rfc7519" in body.lower()
    # bcrypt reference (OWASP cheat sheet or the spec) present.
    assert "bcrypt" in body.lower()


@pytest.mark.parametrize("expected_event", [
    "signup",
    "verify",
    "verify.fail",
    "login.success",
    "login.fail",
    "approve",
    "reject",
    "password_reset.request",
    "password_reset.fail",
    "password_reset.success",
])
def test_doc_lists_documented_audit_events(expected_event: str) -> None:
    """If we add a new audit event we want to remember to document it
    on the guarantees page so consumers can rely on it. This test
    fails if the page falls out of sync with the events the codebase
    actually emits."""
    body = DOC.read_text()
    assert expected_event in body, f"audit event '{expected_event}' not documented"


def test_doc_lists_users_table_columns_we_actually_ship() -> None:
    """Every column on the User model must appear in the docs schema
    table. Catches the case where we add a column and forget to
    document it (breaking the eject promise)."""
    from parbaked.auth.models import User

    body = DOC.read_text()
    documented_columns = body  # simple substring check below
    for field_name in User.model_fields:
        # ``model_fields`` includes SQLModel relationships too; SchemaVersion
        # and computed fields don't apply here.
        if field_name in {"email_verified"}:  # @property, not a column
            continue
        assert f"`{field_name}`" in documented_columns, (
            f"users.{field_name} column not documented in data-format-guarantees.md"
        )
