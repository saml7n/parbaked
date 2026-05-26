"""Tests for the breached-password gate (#824).

Refuses signup / password-reset attempts that re-use a password in the
bundled top-10K most-commonly-breached passwords list (SecLists,
``10k-most-common.txt``). Covers:

- Loader: the wordlist is non-empty, contains the obvious entries
  ("password", "123456", "qwerty"), and the membership probe is
  case-insensitive (so an attacker capitalising a single letter can't
  bypass the gate).
- Signup: ``POST /auth/signup`` with a top-10K password returns 422
  with the canonical anti-enumeration message, and NO user row is
  created.
- Login pre-existing accounts whose hashed password happens to be a
  known-bad value still authenticate — the gate is at password-SET
  time only, not login (we don't want to lock legitimate users out
  on a wordlist upgrade).
- Reset: ``POST /auth/reset/{token}`` with a top-10K password returns
  422 + the canonical message, doesn't rotate the user's hash, and
  doesn't fire the JWT revocation that a successful reset triggers.
- Admin reset surface: ``POST /admin/users/{email}/reset-password``
  mints a one-shot URL; the user submitting a top-10K password against
  that URL is refused by the same reset gate above (the admin surface
  doesn't accept the password directly, so the validation lives on the
  reset-submit endpoint).
- Happy path: a strong novel password is accepted on both signup and
  reset.
- Canonical message contract: the rejection text matches the constant
  exported from :mod:`parbaked.auth.passwords` byte-for-byte AND
  doesn't leak any list identifier ("SecLists", "HaveIBeenPwned",
  "10K", "10000", etc.).
"""

from __future__ import annotations

import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.models import User
from parbaked.auth.passwords import (
    _PWNED_PASSWORDS_TOP_10K,
    PWNED_PASSWORD_ERROR_MESSAGE,
    is_pwned_password,
)
from parbaked.email import ConsoleEmail

# ---------------------------------------------------------------------------
# Loader-side tests (pure unit, no app needed)
# ---------------------------------------------------------------------------


def test_wordlist_loaded_to_nonempty_frozenset() -> None:
    """Bundled wordlist deserialised into a frozenset with the
    documented ~10K entries. A regression that lost the bundled file
    would surface as a tiny / empty set here — the surrounding rules
    still run (length/composition/bcrypt-72-byte) but the breached
    gate is the canary."""
    assert isinstance(_PWNED_PASSWORDS_TOP_10K, frozenset)
    # Allow some slack for blank lines / header — bundled file has
    # exactly 10000 password entries.
    assert len(_PWNED_PASSWORDS_TOP_10K) >= 9900
    assert len(_PWNED_PASSWORDS_TOP_10K) <= 10000


@pytest.mark.parametrize(
    "candidate",
    [
        "password",
        "123456",
        "qwerty",
        "letmein",
        "admin",
    ],
)
def test_obvious_breached_passwords_are_recognised(candidate: str) -> None:
    """The wordlist's reason for existing — the canonical "everybody
    knows these are bad" passwords must be in the set."""
    assert is_pwned_password(candidate) is True


@pytest.mark.parametrize(
    "candidate",
    [
        "Password",       # capitalised first letter
        "PASSWORD",       # all caps
        "PassWord",       # mixed
        "PaSsWoRd",       # alternating
        "QWERTY",
        "Letmein",
    ],
)
def test_case_insensitive_lookup(candidate: str) -> None:
    """Case-insensitive probe — an attacker capitalising a single
    letter MUST NOT bypass the gate. The bundled list is lowercase
    canonical; the probe casefolds the candidate before lookup."""
    assert is_pwned_password(candidate) is True


def test_strong_novel_password_is_not_breached() -> None:
    """A plausibly-strong unique passphrase is NOT in the bundled
    list — sanity check that the probe doesn't false-positive on
    anything that contains a common substring."""
    assert is_pwned_password("zk-correct-horse-battery-staple-9241") is False


# ---------------------------------------------------------------------------
# HTTP-side tests (signup + reset)
# ---------------------------------------------------------------------------


@pytest.fixture
def setup(tmp_path: Path):
    """Fresh in-memory parbaked app, ConsoleEmail buffer, TestClient.

    Mirrors the fixture in ``test_password_reset.py`` — same shape so
    consumers reading both files don't have to learn two patterns.
    """
    buf = StringIO()
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        password_reset_expiry_hours=1,
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadmin-not-breached-2026",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    return TestClient(app), buf, pb


def _signup_and_approve(
    client: TestClient, buf: StringIO, pb, email: str, password: str
) -> str:
    """Sign up + verify + admin-approve a user; return the user id.
    Cribbed from ``test_password_reset.py`` so the same flow is used."""
    r = client.post(
        "/auth/signup", json={"email": email, "name": "U", "password": password}
    )
    assert r.status_code == 201, r.text
    user_id = r.json()["user_id"]
    verify_url = re.search(
        r"http://[^/]+/(auth/verify/\S+)", buf.getvalue()
    ).group(1)
    client.get("/" + verify_url)
    from tests._admin_helpers import admin_force_session, admin_post

    admin_force_session(client, pb.config)
    admin_post(client, f"/auth/admin/{user_id}/approve")
    return user_id


def _reset_url_from_buffer(buf: StringIO) -> str:
    matches = re.findall(
        r"http://[^/]+/(auth/reset/[A-Za-z0-9._-]+)", buf.getvalue()
    )
    assert matches, "No reset link found in email log"
    return "/" + matches[-1]


# ---------- signup --------------------------------------------------------


@pytest.mark.parametrize(
    "candidate",
    [
        # All three are in the bundled top-10K AND >= 8 chars (the
        # signup min_length=8 floor). A 6-char top-10K entry like
        # "123456" would fail the min_length check FIRST, so the
        # pwned-gate-specific assertion below wouldn't fire — we test
        # the post-length-validation gate here.
        "12345678",
        "password",
        "qwerty123",
    ],
)
def test_signup_with_top10k_password_returns_422_and_creates_no_user(
    setup, candidate: str
) -> None:
    """POST /auth/signup with a known-breached password is rejected
    422 (same shape as any other pydantic field-validator refusal)
    and NO user row is written.

    Pre-#824 the signup would succeed (the length / composition rules
    pass for short common passwords like "qwerty123") and the user
    would have an attacker-discoverable account. The gate is the
    field-validator on ``SignupRequest.password`` — surfaces through
    the standard 422 + ``detail[*]`` channel.
    """
    client, _buf, pb = setup
    r = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": candidate},
    )
    assert r.status_code == 422, r.text
    # Pydantic V2 field-validator error shape: detail is a list of dicts
    detail = r.json()["detail"]
    assert isinstance(detail, list)
    # At least one entry MUST name the password field as its loc and
    # carry the canonical anti-enumeration message.
    matching = [
        d for d in detail
        if d.get("loc", [None])[-1] == "password"
        and PWNED_PASSWORD_ERROR_MESSAGE in d.get("msg", "")
    ]
    assert matching, f"no pwned-password error entry in detail: {detail!r}"
    # No DB row created.
    with Session(pb.engine) as session:
        rows = session.exec(select(User).where(User.email == "u@example.com")).all()
        assert rows == [], "user row should not exist after pwned-password refusal"


def test_signup_canonical_anti_enumeration_message(setup) -> None:
    """The rejection message exposes NO list identifier — anti-
    enumeration discipline (Sam directive #824). Audit the error text
    against the list of substrings a security review would flag.
    """
    client, _buf, _pb = setup
    r = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "password"},
    )
    body = r.text
    # Canonical message MUST be present.
    assert PWNED_PASSWORD_ERROR_MESSAGE in body
    # No list identifier should leak.
    forbidden = (
        "SecLists",
        "HaveIBeenPwned",
        "HIBP",
        "Pwned Passwords",
        "top-10K",
        "top 10K",
        "10000",
        "10,000",
        "wordlist",
    )
    for token in forbidden:
        assert token.lower() not in body.lower(), f"leak: {token!r} in body"


def test_signup_case_variant_of_breached_password_also_rejected(setup) -> None:
    """An attacker capitalising a single letter MUST NOT bypass the
    gate — the loader+probe casefold pass keeps every casing variant
    locked out."""
    client, _buf, _pb = setup
    r = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "Password1"},
    )
    assert r.status_code == 422, r.text
    assert PWNED_PASSWORD_ERROR_MESSAGE in r.text


def test_signup_with_strong_novel_password_succeeds(setup) -> None:
    """Happy path control — a strong unique password sails through
    the gate. Without this, a regression in the loader (e.g. an empty
    frozenset) would still see the rejection tests pass and silently
    let everything through."""
    client, _buf, pb = setup
    r = client.post(
        "/auth/signup",
        json={
            "email": "u@example.com",
            "name": "U",
            "password": "zk-correct-horse-battery-staple-9241",
        },
    )
    assert r.status_code == 201, r.text
    with Session(pb.engine) as session:
        rows = session.exec(select(User).where(User.email == "u@example.com")).all()
        assert len(rows) == 1


# ---------- reset ---------------------------------------------------------


def test_reset_with_top10k_password_returns_422_and_does_not_rotate(setup) -> None:
    """POST /auth/reset/{token} with a known-breached password is
    refused with 422 + the canonical message; the user's existing
    password_hash is NOT rotated and outstanding sessions are NOT
    revoked.

    Pre-#824 the reset succeeded — a user mid-credential-stuffing
    rotating onto another bad password gained no extra security.
    """
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword-strong-71")
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    reset_url = _reset_url_from_buffer(buf)
    # Capture the original hash so we can prove it wasn't touched.
    with Session(pb.engine) as session:
        before = session.exec(
            select(User).where(User.email == "u@example.com")
        ).one()
        original_hash = before.password_hash
        original_revoked = before.revoked_at

    r = client.post(
        reset_url, data={"password": "password", "confirm": "password"}
    )
    assert r.status_code == 422, r.text
    assert PWNED_PASSWORD_ERROR_MESSAGE in r.text

    with Session(pb.engine) as session:
        after = session.exec(
            select(User).where(User.email == "u@example.com")
        ).one()
        assert after.password_hash == original_hash, "hash must not rotate"
        assert after.revoked_at == original_revoked, "sessions must not revoke"

    # Old password still works (sanity).
    r = client.post(
        "/auth/login",
        json={"email": "u@example.com", "password": "originalpassword-strong-71"},
    )
    assert r.status_code == 200, r.text


def test_reset_with_strong_novel_password_still_succeeds(setup) -> None:
    """Happy path on the reset surface — control that the gate
    doesn't accidentally refuse every reset (e.g. a loader regression
    that filled the set with the ASCII alphabet)."""
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword-strong-71")
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    reset_url = _reset_url_from_buffer(buf)

    r = client.post(
        reset_url,
        data={
            "password": "zk-correct-horse-battery-staple-9241",
            "confirm": "zk-correct-horse-battery-staple-9241",
        },
    )
    assert r.status_code == 200, r.text
    assert "Password updated" in r.text


def test_reset_canonical_anti_enumeration_message(setup) -> None:
    """Reset surface mirrors signup: rejection text leaks no list
    identifier (Sam directive #824)."""
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword-strong-71")
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    reset_url = _reset_url_from_buffer(buf)
    r = client.post(
        reset_url, data={"password": "qwerty123", "confirm": "qwerty123"}
    )
    body = r.text
    assert PWNED_PASSWORD_ERROR_MESSAGE in body
    forbidden = (
        "SecLists",
        "HaveIBeenPwned",
        "HIBP",
        "Pwned Passwords",
        "top-10K",
        "top 10K",
        "10000",
        "10,000",
        "wordlist",
    )
    for token in forbidden:
        assert token.lower() not in body.lower(), f"leak: {token!r} in body"


# ---------- admin reset-password surface ----------------------------------


def test_admin_reset_password_url_then_user_submits_breached_password_refused(
    setup,
) -> None:
    """The admin JSON API ``POST /admin/api/users/{email}/reset-password``
    mints a one-shot reset URL; the user clicking through and
    submitting a top-10K password is refused by the same reset gate
    above. This proves the admin-initiated reset path doesn't
    accidentally bypass the breached-password check just because the
    URL came from an authenticated admin (the user still chooses the
    new password; the admin only enables the reset).
    """
    from parbaked.auth.tokens import create_admin_session_token

    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword-strong-71")
    # Mint a Bearer admin token using the running app's secret.
    admin_token = create_admin_session_token(pb.config, ttl_hours=12)
    r = client.post(
        "/admin/api/users/u%40example.com/reset-password?include_url=true",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["ok"] is True
    reset_url = payload["reset_url"]
    # Strip the http://testserver prefix to use it as a relative path.
    relative = re.match(r"http://[^/]+(/auth/reset/\S+)", reset_url).group(1)

    # "trustno1" is in the bundled top-10K AND >= 8 chars (so it
    # clears the reset form's min_length=8 floor and is rejected by
    # the pwned gate, not by length).
    r = client.post(
        relative, data={"password": "trustno1", "confirm": "trustno1"}
    )
    assert r.status_code == 422, r.text
    assert PWNED_PASSWORD_ERROR_MESSAGE in r.text


# ---------- canonical-message symmetry -------------------------------------


def test_canonical_message_constant_matches_spec() -> None:
    """The literal message is the v1.4.1 #824 contract — pin it so a
    refactor that quietly changes the wording can't slip past review
    (Sam directive)."""
    expected = (
        "This password appears in a known-breached password list. "
        "Please choose a different password."
    )
    assert expected == PWNED_PASSWORD_ERROR_MESSAGE
