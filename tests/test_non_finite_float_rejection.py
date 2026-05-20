"""Reject non-finite floats in JSON bodies on auth endpoints with 422, not 500 (#430).

Python's ``json.loads`` accepts the non-standard ``NaN``, ``Infinity``,
and ``-Infinity`` literals by default — they parse as Python floats.
Those floats reach pydantic's validator for a ``str`` / ``EmailStr``
field, pydantic rejects them with a type error and echoes the
offending float back inside ``exc.errors()["input"]``, and FastAPI's
default validation-error handler hands the payload to
:class:`JSONResponse`. Starlette's :class:`JSONResponse` calls
``json.dumps(..., allow_nan=False)`` — the stdlib encoder's
JSON-spec-strict mode — which raises ``ValueError: Out of range float
values are not JSON compliant`` on any non-finite. Result: HTTP 500 +
traceback in stderr, same DoS-noise shape as the #414 surrogate bug.

These tests pin the fix: the sanitizing :class:`RequestValidationError`
handler (#414's :func:`install_validation_error_handler`, extended in
this PR) substitutes ``None`` for non-finite floats before render. The
client sees a structured 422 with ``input: null`` in the offending
field, identical in shape to every other malformed-body response.

The body is constructed as a raw JSON string (not via ``json=``)
because Python's :func:`json.dumps` round-trips ``float("nan")`` as the
non-standard ``"NaN"`` literal — we want to send exactly the bytes a
real attacker would send.
"""

from __future__ import annotations

import math

import pytest


def _post_raw(client, path: str, body: str) -> object:
    """POST a raw JSON body string. Returns the response."""
    return client.post(
        path,
        content=body.encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )


@pytest.mark.parametrize(
    "literal",
    ["NaN", "Infinity", "-Infinity"],
)
def test_signup_non_finite_float_in_name_returns_422(client, literal: str) -> None:
    """The headline #430 repro: ``name`` field set to a non-finite float
    JSON literal returns 422, not 500. Parametrised over all three
    literals Python's ``json.loads`` accepts.
    """
    r = _post_raw(
        client,
        "/auth/signup",
        f'{{"email":"a@example.com","password":"Pw12345!","name":{literal}}}',
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    # The error names the offending field so the client can target a
    # field-specific message.
    assert any(e["loc"][-1] == "name" for e in detail), detail
    # The non-finite value was substituted with ``null`` before render —
    # that's what makes the body JSON-spec compliant. Pydantic's error
    # ``msg`` still names the problem ("Input should be a valid
    # string"), so the user-facing diagnostic stays clear.
    name_error = next(e for e in detail if e["loc"][-1] == "name")
    assert name_error["input"] is None, name_error
    # The whole response is valid JSON + UTF-8. If the scrub had missed
    # anything, ``r.json()`` would have failed in the dump step or
    # ``r.text`` would have failed in the decode step.
    assert r.text  # truthy → decoded cleanly


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_signup_non_finite_float_in_password_returns_422(
    client, literal: str
) -> None:
    """Same defence applies to ``password`` — pydantic rejects the
    type, the sanitizer replaces the echoed value with ``null``.
    """
    r = _post_raw(
        client,
        "/auth/signup",
        f'{{"email":"a@example.com","password":{literal},"name":"Alice"}}',
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert any(e["loc"][-1] == "password" for e in detail), detail


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_signup_non_finite_float_in_email_returns_422(
    client, literal: str
) -> None:
    """``EmailStr`` field with a non-finite — covers the same path as
    the lone-surrogate test for ``email`` (pydantic's own validator
    rejects, the sanitizer catches the echoed input).
    """
    r = _post_raw(
        client,
        "/auth/signup",
        f'{{"email":{literal},"password":"Pw12345!","name":"Alice"}}',
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert any(e["loc"][-1] == "email" for e in detail), detail


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_login_non_finite_float_in_password_returns_422(
    client, literal: str
) -> None:
    """``/auth/login`` is the second public attack surface — same defence."""
    r = _post_raw(
        client,
        "/auth/login",
        f'{{"email":"a@example.com","password":{literal}}}',
    )
    assert r.status_code == 422, r.text


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_forgot_password_non_finite_float_returns_422(
    client, literal: str
) -> None:
    """``/auth/forgot-password`` also takes a JSON body — same defence."""
    r = _post_raw(
        client,
        "/auth/forgot-password",
        f'{{"email":{literal}}}',
    )
    assert r.status_code == 422, r.text


def test_signup_mixed_surrogate_and_nan_returns_422(client) -> None:
    """Belt-and-braces: a single payload combining BOTH bug classes —
    a lone surrogate in ``name`` AND a non-finite in ``email`` — must
    still scrub cleanly and return 422. Catches a regression where the
    walker handles one class but not the other in the same tree.
    """
    body = '{"email":NaN,"password":"Pw12345!","name":"\ud800"}'
    r = client.post(
        "/auth/signup",
        content=body.encode("utf-8", "surrogatepass"),
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 422, r.text
    # Body decoded as valid UTF-8 + JSON.
    detail = r.json()["detail"]
    # Both fields surfaced as errors.
    assert any(e["loc"][-1] == "name" for e in detail), detail
    assert any(e["loc"][-1] == "email" for e in detail), detail
    # No raw surrogate leaked into the rendered response.
    assert "\ud800" not in r.text


def test_signup_with_regular_floats_unaffected(client) -> None:
    """Regression guard: finite floats (legitimate API inputs that
    happen to be float-shaped) still hit pydantic's normal type-error
    path. The walker only substitutes non-finite floats — every other
    numeric value flows through untouched.
    """
    # These all fail pydantic's str-type check but the response renders
    # cleanly because the echoed input is JSON-representable.
    for value in ("3.14", "-0.5", "1e308", "0.0"):
        r = _post_raw(
            client,
            "/auth/signup",
            f'{{"email":"a@example.com","password":"Pw12345!","name":{value}}}',
        )
        assert r.status_code == 422, (value, r.text)
        # The original float is preserved in the echoed input —
        # finite values are safe to render.
        detail = r.json()["detail"]
        name_error = next(e for e in detail if e["loc"][-1] == "name")
        echoed = name_error["input"]
        assert isinstance(echoed, float), (value, name_error)
        assert math.isfinite(echoed), (value, name_error)


def test_scrub_for_json_preserves_booleans() -> None:
    """Unit test for the walker: ``bool`` is an ``int`` subclass in
    Python, so a sloppy ``isinstance(x, float)`` check that coerced
    could accidentally rewrite booleans. The explicit ``bool`` early
    exit pins this.
    """
    from parbaked.auth.validators import _scrub_for_json

    payload = {"a": True, "b": False, "c": [True, False, 1, 0]}
    assert _scrub_for_json(payload) == payload


def test_scrub_for_json_substitutes_non_finite() -> None:
    """Unit test for the walker: ``NaN`` / ``inf`` / ``-inf`` →
    ``None``; finite floats pass through.
    """
    from parbaked.auth.validators import _scrub_for_json

    out = _scrub_for_json(
        {
            "nan": float("nan"),
            "pinf": float("inf"),
            "ninf": float("-inf"),
            "ok": 3.14,
            "zero": 0.0,
            "nested": [float("nan"), 1.5, {"deep": float("inf")}],
        }
    )
    assert out == {
        "nan": None,
        "pinf": None,
        "ninf": None,
        "ok": 3.14,
        "zero": 0.0,
        "nested": [None, 1.5, {"deep": None}],
    }
