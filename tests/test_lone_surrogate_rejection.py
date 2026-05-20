"""Reject lone-surrogate strings on auth endpoints with 422, not 500 (#414).

A JSON body containing a lone UTF-16 surrogate code point (e.g.
``"\\ud800"`` without a matching low surrogate) used to crash any auth
route with ``UnicodeEncodeError: surrogates not allowed`` and surface as
HTTP 500 + traceback in stderr. The crash happened in FastAPI's default
``RequestValidationError`` handler: pydantic echoes the bad input back
inside ``exc.errors()``, FastAPI builds a ``JSONResponse(content=...)``
around that, and Starlette's ``JSONResponse.render`` tries to
``.encode("utf-8")`` the dump — which can't represent a lone surrogate.

These tests pin the fix: every user-controlled string field on every
auth request model returns a clean 422 + structured detail for a
lone-surrogate input, and the sanitizing exception handler scrubs the
echoed input so the response itself never carries a raw surrogate.

The body is constructed via ``.encode("utf-8", "surrogatepass")`` so the
test wire bytes match the on-the-wire bytes that triggered the production
report — JSON parsers accept those because UTF-8 doesn't forbid the byte
sequence at decode time (only at encode time).
"""

from __future__ import annotations


def _post_raw(client, path: str, body_with_surrogate: str) -> object:
    """POST a JSON body that contains a lone surrogate. Returns the response."""
    raw = body_with_surrogate.encode("utf-8", "surrogatepass")
    return client.post(
        path,
        content=raw,
        headers={"Content-Type": "application/json"},
    )


def test_signup_lone_surrogate_in_name_returns_422(client) -> None:
    """The headline #414 repro: lone surrogate in ``name`` → 422, not 500."""
    r = _post_raw(
        client,
        "/auth/signup",
        '{"email":"a@example.com","password":"Pw12345!","name":"\ud800"}',
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    # The error names the offending field so the client can show a
    # field-targeted message instead of a generic "bad request".
    assert any(e["loc"][-1] == "name" for e in detail), detail
    # No lone surrogate survives in the response body — the handler
    # scrubs them to U+FFFD (the Unicode replacement character) before
    # encoding. The raw response text being a valid UTF-8 string is the
    # load-bearing assertion: if a surrogate had leaked through,
    # ``r.text`` would have raised in TestClient's decode step. We also
    # pin the substitute glyph explicitly so a future encoder swap can't
    # silently change the rendered character (Devin caught this on the
    # first pass — encode-with-replace uses "?", not "�").
    assert "\ud800" not in r.text
    assert "�" in r.text  # U+FFFD, as the docstring promises


def test_signup_lone_surrogate_in_password_returns_422(client) -> None:
    """Same defence applies to ``password`` — the field is user-typed str."""
    r = _post_raw(
        client,
        "/auth/signup",
        '{"email":"a@example.com","password":"abc\ud800xyz","name":"Alice"}',
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert any(e["loc"][-1] == "password" for e in detail), detail
    assert "\ud800" not in r.text


def test_signup_lone_surrogate_in_email_returns_422(client) -> None:
    """EmailStr-typed fields also surface 422 instead of 500 — the
    sanitizing handler is what catches them, not a per-field validator
    (pydantic's EmailStr already rejects the value, the bug is that
    the rejection message echoes the bad input through JSONResponse).
    """
    r = _post_raw(
        client,
        "/auth/signup",
        '{"email":"\ud800@example.com","password":"Pw12345!","name":"Alice"}',
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert any(e["loc"][-1] == "email" for e in detail), detail
    assert "\ud800" not in r.text


def test_signup_with_valid_unicode_still_works(client) -> None:
    """Regression guard: emoji, accented chars, and RTL scripts must still
    flow through the new validator. Only the lone-surrogate path is
    blocked; everything else is unchanged.
    """
    for name in (
        "Sam Leighton",           # plain ASCII
        "Sam 😀",                 # emoji (well-formed surrogate pair on the wire)
        "Café Müller",            # accented Latin
        "محمد",                   # RTL Arabic
        "山田 太郎",              # CJK
    ):
        r = client.post(
            "/auth/signup",
            json={
                "email": f"{abs(hash(name))}@example.com",
                "password": "correcthorsebatterystaple",
                "name": name,
            },
        )
        assert r.status_code == 201, (name, r.status_code, r.text)


def test_login_lone_surrogate_in_password_returns_422(client) -> None:
    """``/auth/login`` is the second public attack surface — same defence."""
    r = _post_raw(
        client,
        "/auth/login",
        '{"email":"a@example.com","password":"abc\ud800xyz"}',
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert any(e["loc"][-1] == "password" for e in detail), detail
    assert "\ud800" not in r.text


def test_login_lone_surrogate_in_email_returns_422(client) -> None:
    """EmailStr defence on ``/auth/login`` (same path as signup)."""
    r = _post_raw(
        client,
        "/auth/login",
        '{"email":"\ud800@example.com","password":"correcthorse"}',
    )
    assert r.status_code == 422, r.text
    assert "\ud800" not in r.text


def test_forgot_password_lone_surrogate_in_email_returns_422(client) -> None:
    """``/auth/forgot-password`` also takes a JSON body — same defence."""
    r = _post_raw(
        client,
        "/auth/forgot-password",
        '{"email":"\ud800@example.com"}',
    )
    assert r.status_code == 422, r.text
    assert "\ud800" not in r.text


def test_signup_rejected_input_never_writes_user_or_email(
    client, email_buffer, session_factory
) -> None:
    """The 422 must fire BEFORE any side-effect runs. A rejected request
    must not:

    - Create a row in ``users`` (the audit log writer would format the
      name into a JSON stdout line; the welcome-email template would
      interpolate it into a verify-link body — both of those would re-
      trip the UTF-8 encoder).
    - Emit a verify email into the ConsoleEmail buffer.

    A 500 in production would have at minimum logged the traceback (log
    spam DoS); this test pins that the validator-then-handler path
    short-circuits cleanly.
    """
    from sqlmodel import select

    from parbaked.auth.models import User

    pre_buffer = email_buffer.getvalue()

    r = _post_raw(
        client,
        "/auth/signup",
        '{"email":"surrogate@example.com","password":"Pw12345!","name":"\ud800"}',
    )
    assert r.status_code == 422, r.text

    # No user row created. ``session_factory`` is a generator (FastAPI's
    # dep-injection shape); consume it with a one-shot ``next`` to grab
    # the live ``Session``, query, then close the generator.
    gen = session_factory()
    session = next(gen)
    try:
        existing = session.exec(
            select(User).where(User.email == "surrogate@example.com")
        ).first()
    finally:
        gen.close()
    assert existing is None, (
        "lone-surrogate signup must not create a user row — the 422 fires "
        "before signup_user runs"
    )

    # No new email was buffered. (We compare to the pre-call snapshot so an
    # email-mode test fixture that pre-populates the buffer doesn't break
    # this assertion.)
    assert email_buffer.getvalue() == pre_buffer, (
        "lone-surrogate signup must not put anything in the email buffer"
    )
