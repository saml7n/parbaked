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


# ---------------------------------------------------------------------------
# #842 — bypass of #815: pydantic ``missing``-type 422s emit the WHOLE
# parent dict as ``input``, so ``loc[-1]`` names the missing field (NOT
# a password), and the #815 leaf-name check never fires. The parent
# dict still contains the cleartext password. Fix: recursive walk over
# every error's ``input`` value, scrubbing any password-named key at
# any depth.
# ---------------------------------------------------------------------------


def test_missing_field_422_does_not_leak_password_in_parent_dict(client) -> None:
    """Headline #842 repro: POST signup with ``name`` MISSING and a
    password present → 422 → response body must NOT contain the
    cleartext password anywhere.

    Pre-fix: pydantic emits one entry per missing field, each with
    ``loc = ["body", "name"]`` and ``input`` = the whole parent dict
    ``{"email": "...", "password": "<cleartext>"}``. #815's leaf-name
    check sees ``loc[-1] = "name"`` and skips redaction; the cleartext
    password leaks verbatim into ``detail[0].input.password``.

    Post-fix: the recursive walk in :func:`_redact_password_inputs`
    sees the nested ``password`` key inside ``input`` and replaces
    its value with the redacted placeholder. The cleartext never
    leaves the server.
    """
    secret = "literal-cleartext-XYZ-842"  # distinctive — easy to grep
    r = client.post(
        "/auth/signup",
        json={"email": "a@example.com", "password": secret},  # name missing
    )
    assert r.status_code == 422, r.text
    # The cleartext password MUST NOT appear anywhere in the response.
    # This is the only assertion that matters for the security gate —
    # browser DevTools / Sentry / LogRocket capture the response body
    # as a single blob, so any stray echo anywhere is a leak.
    assert secret not in r.text, r.text


def test_missing_field_422_other_fields_in_parent_dict_preserved(client) -> None:
    """The recursive scrub is field-name-keyed: ``email`` (and any
    other non-secret field) in the same parent dict stays visible so
    the user can still see the input shape that triggered the missing-
    field error. Only password-typed keys are redacted.
    """
    r = client.post(
        "/auth/signup",
        json={
            "email": "visible@example.com",
            "password": "some-cleartext-842",
        },  # name missing
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    # Find the ``missing``-type entry for ``name`` — its input is the
    # parent dict.
    missing_entries = [e for e in detail if e.get("type") == "missing"]
    assert missing_entries, detail
    for entry in missing_entries:
        inp = entry.get("input")
        if not isinstance(inp, dict):
            continue  # belt-and-braces; pydantic shape may differ
        # email stays visible
        assert inp.get("email") == "visible@example.com", inp
        # password is redacted, not the cleartext
        if "password" in inp:
            assert inp["password"] == _REDACTED_PLACEHOLDER, inp


def test_nested_password_in_input_dict_redacted() -> None:
    """Direct unit test: an error entry whose ``input`` is a nested
    dict containing a password key (e.g. ``{"creds": {"password":
    "x"}}``) gets the nested ``password`` value redacted by the
    recursive walk. Pin the depth-N case so a future flattening
    refactor of :func:`_redact_password_in_value` can't silently
    regress it.
    """
    from parbaked.auth.validators import _redact_password_inputs

    secret = "deep-cleartext-pw"
    errors = [
        {
            "loc": ["body", "creds"],  # loc[-1] is NOT a password name
            "msg": "Field required",
            "type": "missing",
            "input": {
                "user": "alice",
                "creds": {
                    "username": "alice",
                    "password": secret,  # buried two levels deep
                },
            },
        }
    ]
    redacted = _redact_password_inputs(errors)
    inp = redacted[0]["input"]
    # Cleartext gone everywhere.
    assert secret not in str(inp), inp
    # Non-secret siblings preserved.
    assert inp["user"] == "alice"
    assert inp["creds"]["username"] == "alice"
    # Nested password redacted.
    assert inp["creds"]["password"] == _REDACTED_PLACEHOLDER


def test_list_of_inputs_with_password_dicts_redacted() -> None:
    """Bulk-endpoint shape: ``input`` is a list of dicts (each a
    record being created/updated). Every dict's ``password`` key gets
    redacted, list ordering preserved, non-password fields untouched.
    """
    from parbaked.auth.validators import _redact_password_inputs

    secret_a = "list-secret-A"
    secret_b = "list-secret-B"
    errors = [
        {
            "loc": ["body", 1, "name"],  # loc[-1] is "name", not a pw field
            "msg": "Field required",
            "type": "missing",
            "input": [
                {"email": "a@example.com", "password": secret_a},
                {"email": "b@example.com", "password": secret_b},
            ],
        }
    ]
    redacted = _redact_password_inputs(errors)
    inp = redacted[0]["input"]
    assert isinstance(inp, list)
    assert len(inp) == 2
    # No cleartext anywhere.
    assert secret_a not in str(inp), inp
    assert secret_b not in str(inp), inp
    # Email visible, password redacted, ordering preserved.
    assert inp[0]["email"] == "a@example.com"
    assert inp[0]["password"] == _REDACTED_PLACEHOLDER
    assert inp[1]["email"] == "b@example.com"
    assert inp[1]["password"] == _REDACTED_PLACEHOLDER


def test_recursive_redact_covers_full_field_name_allowlist() -> None:
    """The recursive walker shares :data:`_PASSWORD_FIELD_NAMES` with
    the leaf-name pass, so every name in the allowlist
    (``password`` / ``password_confirmation`` / ``new_password`` /
    ``current_password`` / ``confirm``) gets scrubbed at any depth.
    Pin this so a future split into two allowlists can't drift.
    """
    from parbaked.auth.validators import (
        _PASSWORD_FIELD_NAMES,
        _redact_password_in_value,
    )

    secret = "field-name-coverage-secret"
    payload = {name: secret for name in _PASSWORD_FIELD_NAMES}
    payload["email"] = "preserved@example.com"
    scrubbed = _redact_password_in_value(payload)
    assert scrubbed["email"] == "preserved@example.com"
    for name in _PASSWORD_FIELD_NAMES:
        assert scrubbed[name] == _REDACTED_PLACEHOLDER, (name, scrubbed)
    # No secret anywhere in the scrubbed payload.
    assert secret not in str(scrubbed), scrubbed


def test_recursive_redact_scalar_input_is_noop() -> None:
    """Cheap path: scalar ``input`` values that don't carry a
    ``password=value`` shape (the common case — every error from a
    non-``missing`` JSON validation) pass through verbatim. The
    recursive walk allocates a new dict/list only when it has to, and
    the regex sub on strings with no match returns the same object.
    """
    from parbaked.auth.validators import _redact_password_in_value

    assert _redact_password_in_value("hello") == "hello"
    assert _redact_password_in_value(42) == 42
    assert _redact_password_in_value(None) is None
    assert _redact_password_in_value(True) is True
    assert _redact_password_in_value(3.14) == 3.14


# ---------------------------------------------------------------------------
# a31 / #842-scalar — scalar-string form-encoded password leak
# ---------------------------------------------------------------------------
#
# Pre-fix the dict-walker handled the ``missing``-type ``input``-as-dict
# case but passed scalar strings through verbatim. When a client POSTed
# ``Content-Type: application/x-www-form-urlencoded`` or ``text/plain``
# to a JSON-only endpoint, pydantic emitted ``input`` as the raw body
# string — ``"email=a@b.com&password=CLEARTEXT-BARE"`` — which the
# walker couldn't touch. The fix extends the walker to scrub
# ``password=VALUE`` patterns inside scalar strings, with a
# boundary-anchored regex that avoids over-matching keys that contain
# password as a substring.


def test_walker_scrubs_password_in_form_encoded_scalar_string() -> None:
    """The empirical repro TESTER posted in the a29 Phase 2B finding.
    A form-encoded body sent to a JSON endpoint comes back as a
    scalar string inside ``input``; the walker must scrub the
    ``password=`` value."""
    from parbaked.auth.validators import _redact_password_in_value

    body = "email=a%40b.com&password=CLEARTEXT-BARE"
    result = _redact_password_in_value(body)
    assert "CLEARTEXT-BARE" not in result, result
    assert "password=<redacted>" in result, result
    # Email survives — only password value redacted.
    assert "email=a%40b.com" in result


def test_walker_scrubs_bare_password_only_form_string() -> None:
    """``Content-Type: text/plain`` with a raw ``password=VALUE`` body
    (no preceding ``&``) — boundary regex must catch start-of-string."""
    from parbaked.auth.validators import _redact_password_in_value

    body = "password=BARE-SECRET"
    result = _redact_password_in_value(body)
    assert "BARE-SECRET" not in result, result
    assert result == "password=<redacted>"


def test_walker_scrubs_every_allowlisted_field_name_in_scalar() -> None:
    """Sibling-sweep: every name in :data:`_PASSWORD_FIELD_NAMES` must
    be scrubbed in scalar-string form-encoded bodies. Consumer apps
    extending the allowlist get scalar-scrub for free."""
    from parbaked.auth.validators import (
        _PASSWORD_FIELD_NAMES,
        _redact_password_in_value,
    )

    for name in _PASSWORD_FIELD_NAMES:
        body = f"name=Alice&{name}=PER-FIELD-SECRET&country=US"
        result = _redact_password_in_value(body)
        assert "PER-FIELD-SECRET" not in result, (name, result)
        assert f"{name}=<redacted>" in result, (name, result)
        # Adjacent fields untouched.
        assert "name=Alice" in result
        assert "country=US" in result


def test_walker_does_not_overmatch_forgot_password_key() -> None:
    """Sam 2026-05-25 regex-direction case: ``forgot_password=X``
    must NOT be scrubbed — the key is ``forgot_password``, not
    ``password``. The ``_`` before ``password`` is not a boundary."""
    from parbaked.auth.validators import _redact_password_in_value

    body = "forgot_password=X&email=user@example.com"
    result = _redact_password_in_value(body)
    # Value of ``forgot_password`` must be unchanged.
    assert "forgot_password=X" in result, result
    assert "<redacted>" not in result


def test_walker_does_not_overmatch_reset_password_link_key() -> None:
    """Sam 2026-05-25 regex-direction case: ``reset_password_link=Y``
    must NOT match. ``password`` is mid-key; there's no boundary char
    on its left."""
    from parbaked.auth.validators import _redact_password_in_value

    body = "reset_password_link=Y"
    result = _redact_password_in_value(body)
    assert result == "reset_password_link=Y"


def test_walker_does_not_overmatch_password_strength_meter_key() -> None:
    """Sam 2026-05-25 regex-direction case:
    ``password_strength_meter=on`` must NOT scrub. The key is
    ``password_strength_meter``, not in the allowlist; the
    ``_`` after ``password`` breaks the key match."""
    from parbaked.auth.validators import _redact_password_in_value

    body = "password_strength_meter=on&email=a@b.com"
    result = _redact_password_in_value(body)
    assert result == body  # untouched


def test_walker_scrubs_multiple_password_occurrences_in_one_string() -> None:
    """Mixed body shape: more than one ``password=`` in a single
    scalar string — every match scrubbed. Empirical shape is the
    ``&``-separated form-encoded body case."""
    from parbaked.auth.validators import _redact_password_in_value

    body = "email=a@b.com&password=FIRST-SECRET&note=x&password=SECOND-SECRET"
    result = _redact_password_in_value(body)
    assert "FIRST-SECRET" not in result
    assert "SECOND-SECRET" not in result
    assert result.count("password=<redacted>") == 2
    assert "email=a@b.com" in result


def test_walker_scalar_input_inside_pydantic_errors_payload() -> None:
    """Integration: pydantic emits ``input`` as a scalar string when a
    form-encoded body hits a JSON-only endpoint. ``_redact_password_inputs``
    routes this through the walker (which now has the str branch);
    the cleartext password disappears from the response payload."""
    from parbaked.auth.validators import (
        _REDACTED_PLACEHOLDER,
        _redact_password_inputs,
    )

    # Pydantic-shaped error: ``loc`` doesn't end in a password field
    # name (so the #815 leaf-name pass doesn't fire), ``input`` is a
    # raw form-encoded scalar string (the a29 finding).
    errors = [
        {
            "loc": ["body"],
            "msg": "Input should be a valid dictionary",
            "type": "dict_type",
            "input": "email=user@example.com&password=DEFINITELY-SECRET",
        }
    ]
    result = _redact_password_inputs(errors)
    assert "DEFINITELY-SECRET" not in str(result), result
    assert _REDACTED_PLACEHOLDER in str(result)
    # Non-password key survives.
    assert "email=user@example.com" in result[0]["input"]


def test_walker_scrubs_password_in_semicolon_separated_string() -> None:
    """Cookie-shaped bodies: ``;`` is a valid query-string separator
    in some encodings. The boundary regex includes ``;`` so a
    cookie-like string with ``password=`` somewhere gets scrubbed."""
    from parbaked.auth.validators import _redact_password_in_value

    body = "sid=abc123; password=COOKIE-PASS; csrf=xyz"
    result = _redact_password_in_value(body)
    assert "COOKIE-PASS" not in result
    assert "password=<redacted>" in result


def test_walker_does_not_overmatch_mypassword_substring() -> None:
    """Defensive: ``mypassword=X`` (key starts with ``my``, not a
    boundary on the left of ``password``) must NOT scrub. Pins the
    boundary anchor — a future refactor that switches to a naive
    ``in`` check would break this test."""
    from parbaked.auth.validators import _redact_password_in_value

    body = "mypassword=X"
    result = _redact_password_in_value(body)
    assert result == "mypassword=X"


def test_815_simple_case_still_redacted_alongside_842() -> None:
    """Sanity: the original #815 leaf-name path is preserved
    end-to-end. A too-short password (which sets ``loc[-1] = "password"``
    and ``input`` = the cleartext string) still gets the entire input
    replaced — NOT the recursive walk, the leaf-name pass. Pins the
    ``continue`` after the leaf-name branch so a future refactor that
    drops the early-out and tries to walk the string would no-op
    instead of crashing.
    """
    from parbaked.auth.validators import _redact_password_inputs

    secret = "8char-pw-too-short-but-not-this-test"
    errors = [
        {
            "loc": ["body", "password"],
            "msg": "String should have at least 8 characters",
            "type": "string_too_short",
            "input": secret,
            "ctx": {"min_length": 8},
        }
    ]
    redacted = _redact_password_inputs(errors)
    assert redacted[0]["input"] == _REDACTED_PLACEHOLDER
    assert secret not in str(redacted), redacted
