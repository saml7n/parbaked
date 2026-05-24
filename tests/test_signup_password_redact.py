"""422 validation responses must NOT echo cleartext passwords (#815).

FastAPI's stock ``RequestValidationError`` handler embeds the offending
field's value in ``detail[*].input``. For a password field that's a
cleartext password — captured by browser DevTools network history,
Sentry, LogRocket, reverse proxies, and any other middleware on the
response path. OWASP-flagged "never echo passwords" class.

Fix lives in :mod:`parbaked.auth.validators` — the same sanitizing
handler that already scrubs lone surrogates (#414) and non-finite
floats (#430) now also replaces ``input`` with ``"<redacted>"`` for
any error whose ``loc[-1]`` names a password field. Non-password
fields (email, name) are unaffected so the user still sees *what*
failed validation.

Surfaces covered:

- ``POST /auth/signup`` — JSON body, password is ``Field(min_length=8,
  max_length=128)``. Too-short / too-long password → 422 → password
  field's ``input`` must be ``"<redacted>"``.
- ``POST /auth/reset/{token}`` — form-encoded body, ``password`` and
  ``confirm`` fields are ``Form(..., min_length=8, max_length=128)``.
  Same redaction.
- ``POST /auth/admin/login`` — form-encoded body, ``password`` field is
  optional in no-email mode. We force a 422 by sending a too-long
  body shape that pydantic rejects, and assert the password isn't
  echoed if it appears at all.

The "other field errors unaffected" test pins the field-name-based
nature of the redaction: a request with both an invalid email and a
too-short password produces a 422 with two entries; only the password
entry has its ``input`` scrubbed.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.validators import _REDACTED_PLACEHOLDER
from parbaked.email import ConsoleEmail

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def setup(tmp_path: Path):
    """Spin up a full Parbaked app — needed for the reset-flow test that
    exercises the real ``/auth/reset/{token}`` form. The other tests
    work fine against the lighter ``conftest.client`` fixture, but
    using a single shared fixture keeps the test surface uniform.
    """
    buf = StringIO()
    config = ParbakedConfig(
        # admin_email left unset → no-email mode so /auth/admin/login
        # takes a password form rather than a magic-link form (#130).
        # The admin password 422 path only exists in this mode.
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        password_reset_expiry_hours=1,
        ratelimit_signup="1000/minute",
        ratelimit_login="1000/minute",
        ratelimit_admin_login="1000/minute",
        ratelimit_reset_token="1000/minute",
        ratelimit_password_reset="1000/minute",
        ratelimit_global="10000/minute",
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
    return TestClient(app), buf, pb


# ---------------------------------------------------------------------------
# /auth/signup — JSON body, headline finding
# ---------------------------------------------------------------------------


def test_signup_422_redacts_password_in_detail(client) -> None:
    """Headline #815 repro: too-short password → 422 → password field's
    ``input`` is the redacted placeholder, not the cleartext password.
    """
    secret = "Pa$$w0rd-short"  # < 8 chars? No — it's 14. Use a real-short one.
    # A genuinely too-short password the user would have actually typed.
    # Using a value that's distinctive (not "abc") so a leaked input
    # would be unambiguous in the assertion.
    secret = "Tr0ub4d"  # 7 chars — under the min_length=8 floor.
    r = client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "Alice", "password": secret},
    )
    assert r.status_code == 422, r.text

    detail = r.json()["detail"]
    pw_entries = [e for e in detail if e["loc"][-1] == "password"]
    assert pw_entries, f"no password entry in detail: {detail}"
    for entry in pw_entries:
        assert entry["input"] == _REDACTED_PLACEHOLDER, entry
    # And belt-and-braces: the raw secret must NOT appear anywhere in
    # the response body. The browser DevTools / Sentry capture vector
    # is the response body itself, so a stray echo anywhere is a fail.
    assert secret not in r.text, r.text


def test_signup_422_does_not_redact_email(client) -> None:
    """Sanity: a 422 caused by a bad email value still shows the raw
    email in ``detail[*].input``. The email is not a secret — keeping
    it visible lets the consumer's UI show "you typed 'foo@bar' which
    isn't a valid email address". Only password-typed fields get the
    redaction.
    """
    r = client.post(
        "/auth/signup",
        json={"email": "not-an-email", "name": "Alice", "password": "Pw12345!"},
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    email_entries = [e for e in detail if e["loc"][-1] == "email"]
    assert email_entries, f"no email entry in detail: {detail}"
    for entry in email_entries:
        # The raw bad value is echoed back — that's the existing
        # behaviour we want to preserve, since email isn't a secret.
        assert entry["input"] == "not-an-email", entry


def test_signup_422_other_field_errors_unaffected(client) -> None:
    """Multi-field 422: bad email + too-short password. Password entry
    is redacted; email entry keeps its raw value. The redaction is
    field-name based, not whole-body.
    """
    secret = "tiny"  # both too short AND a value we can grep for
    r = client.post(
        "/auth/signup",
        json={"email": "bad-email", "name": "Alice", "password": secret},
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]

    by_field = {e["loc"][-1]: e for e in detail if isinstance(e.get("loc"), list)}
    assert "password" in by_field, detail
    assert "email" in by_field, detail
    assert by_field["password"]["input"] == _REDACTED_PLACEHOLDER
    assert by_field["email"]["input"] == "bad-email"
    # The msg / type fields for password are preserved so the client
    # can still tell the user *what* went wrong with their password.
    assert by_field["password"]["msg"]  # non-empty
    assert by_field["password"]["type"]  # non-empty
    # Cleartext password value must not survive anywhere in the body.
    assert secret not in r.text, r.text


def test_signup_422_too_long_password_redacted(client) -> None:
    """The other end of the length gate: a 200-char password → 422 →
    same redaction. Catches a future regression where a contributor
    adds a length-specific branch that handles ``string_too_short``
    but skips ``string_too_long``.
    """
    secret = "x" * 200  # over max_length=128
    r = client.post(
        "/auth/signup",
        json={"email": "a@example.com", "name": "Alice", "password": secret},
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    pw_entries = [e for e in detail if e["loc"][-1] == "password"]
    assert pw_entries, detail
    for entry in pw_entries:
        assert entry["input"] == _REDACTED_PLACEHOLDER, entry
    assert secret not in r.text, r.text


# ---------------------------------------------------------------------------
# /auth/reset/{token} — form-encoded body
# ---------------------------------------------------------------------------


def test_password_reset_422_redacts_new_password(setup) -> None:
    """The reset form takes ``password`` + ``confirm`` as
    ``Form(..., min_length=8, max_length=128)``. Submit a too-short
    value → 422 → both ``password`` and ``confirm`` are redacted (both
    are in the password-field allowlist; ``confirm`` is the common
    "type it twice" sibling that signup / reset forms use).
    """
    client, _buf, _pb = setup
    # The reset endpoint validates the token before hitting the form
    # validators, but the form validators fire FIRST on a body parse —
    # they're declared in the function signature. A garbage-token GET
    # already 400s, but the POST with too-short password bodies trips
    # the body-parse 422 on the password/confirm fields before the
    # token-decode branch runs, which is exactly the redaction surface
    # we want to test.
    secret = "shrt"  # 4 chars — under min_length=8
    r = client.post(
        "/auth/reset/some-token",
        data={"password": secret, "confirm": secret},
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    targets = [e for e in detail if e["loc"][-1] in ("password", "confirm")]
    assert targets, detail
    for entry in targets:
        assert entry["input"] == _REDACTED_PLACEHOLDER, entry
    assert secret not in r.text, r.text


# ---------------------------------------------------------------------------
# /auth/admin/login — form-encoded body, no-email mode
# ---------------------------------------------------------------------------


def test_admin_login_422_redacts_password(setup) -> None:
    """No-email mode admin login takes ``password`` as
    ``Form(default=None)``. The login endpoint itself doesn't enforce
    a length cap (a wrong password → 401, not 422), but a request that
    omits the CSRF field — or any other 422-triggering shape — must
    not echo the password back. Force the 422 by omitting the required
    ``_csrf`` form field.
    """
    client, _buf, _pb = setup
    # GET first to plant the CSRF cookie, then POST without ``_csrf``
    # so FastAPI's form validator rejects the request shape.
    client.get("/auth/admin/login")
    secret = "supers3cretpw"
    r = client.post("/auth/admin/login", data={"password": secret})
    # Missing required form field → 422.
    assert r.status_code == 422, r.text
    # The password field MAY or MAY NOT appear in the detail (depends
    # on FastAPI's body parse), but whichever way: the cleartext value
    # must not appear in the response. Two paths cover both shapes:
    #   - if the detail contains a "password" entry, its ``input`` is
    #     the redacted placeholder;
    #   - if it doesn't, the secret string is just absent from the
    #     body altogether (FastAPI didn't echo it because it only
    #     errored on the missing _csrf field).
    detail = r.json()["detail"]
    pw_entries = [e for e in detail if e["loc"][-1] == "password"]
    for entry in pw_entries:
        assert entry["input"] == _REDACTED_PLACEHOLDER, entry
    assert secret not in r.text, r.text


# ---------------------------------------------------------------------------
# Direct handler unit test — covers the new_password / current_password /
# password_confirmation field names that no current parbaked route exposes
# but consumer change-password endpoints commonly do.
# ---------------------------------------------------------------------------


def test_redact_password_inputs_covers_full_field_name_allowlist() -> None:
    """The redaction helper is keyed on a frozenset of field names. Pin
    every name in the allowlist so a future drop / rename can't silently
    regress one of the consumer-bolted-on shapes (``new_password`` /
    ``current_password`` / ``password_confirmation``).
    """
    from parbaked.auth.validators import (
        _PASSWORD_FIELD_NAMES,
        _redact_password_inputs,
    )

    # Build a synthetic ``errors()`` payload — one entry per name.
    secret = "literal-cleartext-password-XYZ"
    errors = [
        {
            "loc": ["body", name],
            "msg": "String should have at least 8 characters",
            "type": "string_too_short",
            "input": secret,
            "ctx": {"min_length": 8},
        }
        for name in _PASSWORD_FIELD_NAMES
    ]
    # Add a non-password entry to confirm it isn't touched.
    errors.append(
        {
            "loc": ["body", "email"],
            "msg": "value is not a valid email address",
            "type": "value_error.email",
            "input": "not-an-email",
        }
    )

    redacted = _redact_password_inputs(errors)

    # Same length, same order — only ``input`` keys are rewritten.
    assert len(redacted) == len(errors)
    for entry in redacted[:-1]:
        assert entry["input"] == _REDACTED_PLACEHOLDER, entry
        # msg / type / loc / ctx untouched.
        assert entry["msg"] == "String should have at least 8 characters"
        assert entry["type"] == "string_too_short"
        assert entry["ctx"] == {"min_length": 8}
    # Email entry: ``input`` preserved verbatim.
    assert redacted[-1]["input"] == "not-an-email"


def test_redact_password_inputs_handles_missing_input_key() -> None:
    """Defensive: an error entry without an ``input`` key still gets
    one added (set to the redacted placeholder). The presence of the
    marker is the observable signal that the password layer ran — a
    future pydantic version that started shipping payloads without
    ``input`` would otherwise silently bypass the gate.
    """
    from parbaked.auth.validators import _redact_password_inputs

    errors = [
        {
            "loc": ["body", "password"],
            "msg": "Field required",
            "type": "missing",
            # no "input" key
        }
    ]
    redacted = _redact_password_inputs(errors)
    assert redacted[0]["input"] == _REDACTED_PLACEHOLDER


def test_redact_password_inputs_passes_through_malformed_payloads() -> None:
    """Defensive: if pydantic ever ships an entry shape we don't
    recognise (non-dict, missing ``loc``, non-iterable ``loc``), the
    redactor leaves it alone rather than crashing the response handler.
    A 500 in place of a 422 would be a strictly worse failure mode.
    """
    from parbaked.auth.validators import _redact_password_inputs

    errors = [
        "not a dict at all",
        {"msg": "loose error", "type": "x"},  # no loc
        {"loc": "string-loc", "msg": "x"},  # loc not a list
        {"loc": [], "msg": "x"},  # empty loc
        {"loc": ["body", "password"], "input": "cleartext"},  # the canonical case
    ]
    redacted = _redact_password_inputs(errors)
    assert redacted[0] == "not a dict at all"
    assert "input" not in redacted[1]
    assert redacted[2]["loc"] == "string-loc"
    assert redacted[3]["loc"] == []
    assert redacted[4]["input"] == _REDACTED_PLACEHOLDER
