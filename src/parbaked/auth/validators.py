"""Shared input validators + sanitizing validation-error handler (#414, #430, #815).

A JSON body containing a lone Unicode surrogate (e.g. ``"\\ud800"``)
or a non-finite float (``NaN``, ``Infinity``, ``-Infinity``) used to
crash any auth route with HTTP 500 instead of the usual 422. Both have
the same shape: Python's ``json.loads`` happily accepts the malformed
value (the JSON parser is lenient about surrogates AND has
``allow_nan=True`` by default), pydantic then echoes the offending
input back inside :class:`pydantic.ValidationError`'s ``errors()``
payload, FastAPI's default ``request_validation_exception_handler``
hands that to :func:`fastapi.encoders.jsonable_encoder`, and Starlette's
:class:`JSONResponse.render` finally tries to JSON-encode + UTF-8-encode
the result — which can't represent either class of value:

* Lone surrogates (D800-DFFF) have no valid UTF-8 byte sequence:
  ``.encode("utf-8")`` raises ``UnicodeEncodeError: surrogates not
  allowed``.
* Non-finite floats: Starlette's :class:`JSONResponse` calls
  ``json.dumps(..., allow_nan=False)``, which raises ``ValueError: Out
  of range float values are not JSON compliant`` on ``NaN``/``inf``.

Either path results in an unhandled exception mid-response: HTTP 500 +
traceback in stderr.

Public-API impact: any unauthenticated client could trip the 500 + log
spam by POSTing ``$'{"email":"a@b.com","password":"Pw12345!","name":"\\xed\\xa0\\x80"}'``
or ``'{"name": NaN, "email":"a@b.com", "password":"Pw12345!"}'`` to
``/auth/signup`` (and ditto for every other auth endpoint with a
JSON body). Low-cost log-pollution DoS; violates parbaked's contract
that malformed bodies always 422.

Two-layer fix:

1. :func:`reject_lone_surrogates` — a ``mode="before"`` field validator
   used on user-controlled string fields on the auth request models.
   Catches surrogate-bearing values up front with a clear error message
   before any downstream str-to-bytes encoder runs (audit-log writer,
   email-template renderer, JSON response builder).

2. :func:`install_validation_error_handler` — a sanitizing
   :class:`fastapi.exceptions.RequestValidationError` handler that
   scrubs from the echoed ``input`` value the two classes of values
   :class:`JSONResponse` can't render: lone surrogates (replaced with
   U+FFFD) and non-finite floats (replaced with ``None``). The field
   validator is the right answer when the bad value is in a known
   string field; the sanitizing handler is the belt-and-braces that
   catches any other shape (e.g. pydantic's own internal validators
   echoing back, or future numeric / non-str-typed bodies a contributor
   forgets to gate). Same 422-with-clean-detail response shape every
   other malformed body gets.

Third layer (#815, STABLE-BLOCKER): the same handler now also redacts
the echoed ``input`` value for any error whose ``loc[-1]`` names a
password-typed field (``password`` / ``password_confirmation`` /
``new_password`` / ``current_password``). Pre-fix, a too-short password
on ``/auth/signup``, ``/auth/reset/{token}`` or ``/auth/admin/login``
surfaced the user's cleartext password verbatim in
``detail[*].input`` — captured by browser DevTools history, Sentry,
LogRocket, reverse proxies, and any other middleware on the response
path. OWASP-flagged "never echo passwords" pattern. The redaction is
field-name based (not value-shape based) so the user's actual password
characters never enter the redact-decision branch; the ``msg`` /
``type`` / ``loc`` fields stay untouched so the user can still see
*what* failed (too short / missing / mismatched) without the cleartext
leaking.
"""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from parbaked.auth.passwords import (
    PWNED_PASSWORD_ERROR_MESSAGE,
    is_pwned_password,
)


def reject_lone_surrogates(v: Any) -> Any:
    """``mode="before"`` field validator that rejects lone-surrogate strings.

    Returns ``v`` unchanged for non-str inputs (pydantic will then run
    its usual type coercion / refusal) and for valid UTF-8-encodable
    strings. Raises ``ValueError`` — pydantic's documented protocol for
    "this value is bad" — for strings that contain at least one lone
    surrogate code point (U+D800-U+DFFF without a matching pair), because
    those can't be ``.encode("utf-8")``'d and would later blow up in any
    of: the welcome-email template renderer, the audit-log JSON writer,
    or the JSON response builder for the eventual error path.

    Apply via ``@field_validator(..., mode="before")`` on auth request
    models — see :class:`parbaked.auth.router.SignupRequest`,
    :class:`LoginRequest`, :class:`ChangeEmailRequest`,
    :class:`ForgotPasswordRequest`.
    """
    if not isinstance(v, str):
        return v
    try:
        v.encode("utf-8")
    except UnicodeEncodeError as exc:
        # Be specific about *what* is wrong without echoing the bad
        # input back in the ValueError message — the same encoding
        # problem would re-trip on the way out otherwise.
        raise ValueError(
            "contains characters that cannot be encoded as UTF-8 "
            "(lone surrogate)"
        ) from exc
    return v


def reject_format_category_unicode(v: Any) -> Any:
    """``mode="before"`` field validator that rejects Unicode ``Cf`` ("Format")
    characters on user-supplied name fields (#772).

    Unicode's ``Cf`` general category is the bucket of invisible /
    formatting code points: bidi-overrides (U+202A-U+202E, U+2066-U+2069),
    zero-width spacing (U+200B ZWSP / U+200C ZWNJ / U+200D ZWJ /
    U+FEFF BOM / U+2060 WORD JOINER), interlinear annotation marks, and
    similar non-glyph control characters. They render as zero visible
    pixels but reshape neighbouring text — the canonical attack is RLO
    (U+202E) flipping the rendering of a trailing substring so a name
    stored as ``"Bob ‮elppa‬"`` appears as ``"Bob apple"`` in the admin
    dashboard and welcome email, while the underlying string is
    ``"Bob elppa"`` with an embedded RLO. Same family enables ZWSP
    homograph attacks where ``"alice"`` and ``"al​ice"`` look
    identical to a moderator scanning the user list but are distinct rows.

    Reject the whole ``Cf`` category up front rather than enumerating
    individual code points — the bidi-override / zero-width family is
    closed by definition, and rejecting the category keeps the validator
    forward-compatible with any new Cf code points Unicode ships later.

    What is NOT rejected (preserved on purpose):

    * Emoji and emoji modifiers (``So`` / ``Sk`` / ``Mn`` joiner sequences):
      ``"🦄 unicorn"``, ``"👨‍👩‍👧"``. (ZWJ inside an emoji ZWJ sequence is
      ``Cf`` — but pasting raw ZWJ into a name field is the attack
      surface, and parbaked's user-supplied ``name`` is a display string,
      not an emoji sequence canvas. Names that need a ZWJ sequence will
      hit this validator; that's a rare-edge tradeoff documented here.)
    * Combining marks for accents (``Mn``): ``"José"``, ``"Müller"``.
    * CJK ideographs (``Lo``): ``"李雷"``, ``"山田 太郎"``.
    * Right-to-left scripts that don't need overrides (Arabic ``Lo``):
      ``"محمد"``. The script renders RTL natively from its character
      properties; only the explicit bidi-override formatting codes are
      blocked.

    Apply via ``@field_validator(..., mode="before")`` on user-supplied
    ``name`` fields — see :class:`parbaked.auth.router.SignupRequest`.
    Pairs with :func:`reject_lone_surrogates` (#414) and the
    whitespace/control-char guard already on ``SignupRequest._name_not_whitespace``
    (#212) to lock the name surface against three orthogonal injection
    classes: UTF-8-unencodable strings, control-character newline
    injection, and bidi-spoof / invisible-character spoofing.

    Returns ``v`` unchanged for non-str inputs (pydantic will then run
    its usual type coercion / refusal) and for strings containing no
    ``Cf`` code points. Raises ``ValueError`` — pydantic's documented
    protocol for "this value is bad" — for any string with at least one
    ``Cf`` character. The error message is the user-facing copy
    requested in #772 verbatim so the same string ships in 422 detail,
    audit logs, and any consumer-app re-render.
    """
    if not isinstance(v, str):
        return v
    for ch in v:
        if unicodedata.category(ch).startswith("Cf"):
            raise ValueError(
                "Name contains invisible or formatting characters "
                "that aren't allowed."
            )
    return v


def _scrub_for_json(obj: Any) -> Any:
    """Recursively scrub a JSON-able tree of values the stdlib encoder rejects.

    Walks dicts / lists / tuples / strings / floats; anything else is
    returned verbatim. Used to sanitize the ``exc.errors()`` payload
    before :class:`JSONResponse` tries to render it.

    Two classes of values are substituted (each documented at the call
    site):

    * **Lone surrogates in strings** (#414) → U+FFFD. Starlette's
      ``JSONResponse.render`` calls ``.encode("utf-8")`` on the dumped
      string, which can't represent a lone surrogate (no valid UTF-8
      byte sequence encodes a code point in D800-DFFF). U+FFFD is the
      Unicode replacement character — operators eyeballing the 422
      response see a visible "something's wrong here" glyph instead of
      ``\\ud800``. ``encode("utf-8", "replace")`` substitutes with ``?``
      (U+003F), not U+FFFD as docs reserve the latter for the DECODE
      direction (Devin caught this — #414 review). Walk the string
      explicitly so the observable substitute matches the documented
      glyph (``"\\ufffd"`` / ``"�"``).
    * **Non-finite floats** (#430) → ``None``. Starlette's
      ``JSONResponse`` calls ``json.dumps(..., allow_nan=False)``, which
      raises ``ValueError`` on ``NaN``/``+inf``/``-inf``. We substitute
      ``None`` rather than a string repr (``"NaN"``) so the response
      stays type-honest — pydantic's error ``msg`` already names the
      offending field, and the field having been a non-representable
      numeric is what ``input: null`` conveys. Same precedent as how
      missing fields look in 422 payloads.

    Pydantic's error ``msg`` already names the problem so the user-
    facing message stays clear without us quoting the raw bad value.
    """
    if isinstance(obj, str):
        # Fast-path: if the string encodes cleanly, no work to do. Pay
        # the per-character substitute cost only on bad input.
        try:
            obj.encode("utf-8")
        except UnicodeEncodeError:
            return "".join(
                "�" if "\ud800" <= ch <= "\udfff" else ch
                for ch in obj
            )
        return obj
    if isinstance(obj, bool):
        # ``bool`` is a subclass of ``int`` in Python; without this
        # early exit a future change to the float branch (e.g. coercing
        # to ``float`` for the isfinite check) could accidentally
        # rewrite booleans. Return verbatim.
        return obj
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if isinstance(obj, dict):
        return {_scrub_for_json(k): _scrub_for_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_scrub_for_json(x) for x in obj]
    return obj


#: Field names whose ``input`` value MUST NOT be echoed back in a 422
#: validation error response (#815). Any error entry whose ``loc[-1]``
#: matches one of these has its ``input`` replaced with the literal
#: ``"<redacted>"`` before the response goes out — same ``msg`` /
#: ``type`` / ``loc`` shape, just the cleartext value scrubbed.
#:
#: Match is on the leaf field name regardless of where it sits in the
#: ``loc`` path (``("body", "password")`` for JSON bodies,
#: ``("body", "password")`` for ``Form(...)`` parameters, ``("query",
#: "password")`` for the unlikely query-string case — all match on the
#: trailing ``"password"``). FastAPI nests form fields under ``"body"``
#: the same way it does JSON, so the leaf check covers both transports.
#:
#: Names chosen to cover every parbaked auth surface AND the common
#: shapes consumer apps add on top:
#:   * ``password`` — the canonical name used by
#:     :class:`parbaked.auth.router.SignupRequest`,
#:     :class:`LoginRequest`, the ``/auth/reset/{token}`` form, and the
#:     ``/auth/admin/login`` form.
#:   * ``password_confirmation`` / ``confirm`` — common signup /
#:     reset-form sibling that asks for the password twice.
#:   * ``new_password`` / ``current_password`` — the conventional names
#:     a change-password endpoint takes (parbaked doesn't ship one in
#:     v1.4 but consumer apps frequently bolt one on, and the redaction
#:     should cover them for free).
_PASSWORD_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "password",
        "password_confirmation",
        "new_password",
        "current_password",
        "confirm",
        "invite_token",
        "token",
    }
)

#: Literal string substituted for redacted ``input`` values. Stable
#: identifier so tests, log scrapers, and future security audits have a
#: single token to grep for. Wrapped in angle brackets so it can't be
#: mistaken for a legitimate user-typed password value of the form
#: ``"redacted"``.
_REDACTED_PLACEHOLDER: str = "<redacted>"

#: Regex matching ``<password-field-name>=<value>`` patterns inside a
#: form-encoded / query-string-shaped string body (a31 / #842-scalar).
#: Used by the ``str`` branch of :func:`_redact_password_in_value`.
#:
#: Pre-fix, when a client POSTed ``Content-Type: application/x-www-
#: form-urlencoded`` or ``text/plain`` to a JSON-only endpoint,
#: pydantic's 422 echoed the raw body as a *scalar string* in
#: ``error.input``. The dict/list walker passed scalars through
#: verbatim, so ``"email=a@b.com&password=CLEARTEXT-BARE"`` landed
#: unredacted in the response. This pattern catches the form-encoded
#: shape; the dict-key branch still catches the structured-body shape.
#:
#: Anchored on **boundary chars** (start-of-string, ``&``, ``;``,
#: whitespace) so it doesn't over-match keys that contain one of the
#: allowlist names as a substring. Must NOT match:
#:
#: * ``forgot_password=X`` — key is ``forgot_password``; the ``_``
#:   before ``password`` is not a boundary char.
#: * ``reset_password_link=Y`` — ``password`` is mid-key; ``password=``
#:   never appears with a boundary on its left.
#: * ``password_strength_meter=on`` — key is ``password_strength_meter``,
#:   not in allowlist; harmless value.
_PASSWORD_QUERY_PATTERN = re.compile(
    r"(?P<boundary>^|[&;\s])"
    r"(?P<key>" + "|".join(re.escape(n) for n in sorted(_PASSWORD_FIELD_NAMES)) + r")"
    r"=(?P<value>[^&;\s]*)"
)


def _scrub_password_in_string(text: str) -> str:
    """Scrub ``<allowlisted-name>=<value>`` patterns from a form-encoded
    / query-string scalar string (a31 / #842-scalar). Leaves the key
    name + ``=`` delimiter visible so the redaction is unambiguous in
    logs; only the value is replaced.

    No-op on strings that don't match — the common JSON-body case
    (``"input": "the_password"`` with no ``key=`` prefix) flows through
    unchanged because the regex requires the ``key=value`` shape.
    Pydantic emits raw form bodies inside ``input`` in three shapes:

    * ``"email=a@b.com&password=BARE"`` (form-urlencoded)
    * ``"password=BARE"`` (text/plain raw body)
    * ``"...embedded password=BARE somewhere..."`` (mixed)

    All three are caught by the boundary-anchored regex. Multiple
    matches in one string are all scrubbed in a single pass.
    """
    return _PASSWORD_QUERY_PATTERN.sub(
        lambda m: f"{m.group('boundary')}{m.group('key')}={_REDACTED_PLACEHOLDER}",
        text,
    )


def _redact_password_in_value(value: Any) -> Any:
    """Recursively walk a JSON-able value and redact any password-field
    key (#842 + a31 scalar extension).

    Used by :func:`_redact_password_inputs` to scrub ``input`` payloads
    of every shape pydantic emits in a 422 error. Three branches cover
    the empirical leak sites:

    1. ``dict`` (#842 original) — pydantic ``missing``-type errors emit
       the whole parent dict as ``input`` (the missing field name lives
       in ``loc[-1]`` instead), so the #815 leaf-name check sees
       ``loc[-1] = "name"`` and never redacts. This walker catches
       password keys at any depth.
    2. ``list`` — nested list-of-dicts shapes (bulk endpoints).
    3. ``str`` (a31 / #842-scalar) — form-encoded / text/plain body
       sent to a JSON endpoint comes back as a scalar string. The
       boundary-anchored regex scrubs ``password=VALUE`` patterns
       without over-matching ``forgot_password=`` etc.

    Other scalar types (``int``, ``None``, ``UUID``, ``datetime``,
    ``bytes``) pass through verbatim — none is a realistic carrier
    for cleartext credential material in a 422 error path, and
    converting them would change the response shape unnecessarily.

    Single source of truth for "scrub passwords from anywhere in this
    value": dict keys matching :data:`_PASSWORD_FIELD_NAMES` get their
    value replaced with the placeholder; matching ``key=value``
    patterns inside scalar strings get their value replaced; everything
    else recurses or passes through.

    Cheap no-op for the JSON-body common case — the regex is only
    evaluated against strings, and a string with no ``=`` triggers no
    substitutions.
    """
    if isinstance(value, dict):
        return {
            k: (
                _REDACTED_PLACEHOLDER
                if isinstance(k, str) and k in _PASSWORD_FIELD_NAMES
                else _redact_password_in_value(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_password_in_value(item) for item in value]
    if isinstance(value, str):
        return _scrub_password_in_string(value)
    return value


def _redact_password_inputs(errors: list[Any]) -> list[Any]:
    """Walk a ``RequestValidationError.errors()`` payload and replace
    the ``input`` value with ``"<redacted>"`` for any entry whose
    trailing ``loc`` segment names a password field (#815), AND
    recursively scrub any password-named key inside the ``input``
    payload itself (#842).

    Operates on the jsonable-encoded shape (list of dicts with ``loc``
    / ``msg`` / ``type`` / ``input`` / ``ctx`` keys). Non-dict entries
    and entries with missing ``loc`` / non-iterable ``loc`` pass
    through unchanged — defensive: if pydantic ever ships a payload
    shape change, we'd rather echo the bad value than crash the
    handler mid-response. The 500 that would replace the 422 would be
    a strictly worse failure mode.

    Two passes, both keyed on the SAME field-name allowlist
    (:data:`_PASSWORD_FIELD_NAMES`) so consumers only have one place
    to extend:

    1. **Leaf-name pass** (#815, original): if ``loc[-1]`` names a
       password field, the entire ``input`` is replaced with the
       redacted placeholder. Covers ``string_too_short`` /
       ``string_too_long`` / ``string_pattern_mismatch`` on the
       password field — pydantic sets ``loc[-1] = "password"`` and
       echoes the cleartext value as ``input``.

    2. **Recursive walk pass** (#842): every error's ``input`` value
       is walked via :func:`_redact_password_in_value`, replacing any
       nested ``password`` (or sibling-named) key's value with the
       redacted placeholder. Closes the ``missing``-type bypass:
       when the request body is missing a required field (e.g.
       ``name`` on signup), pydantic sets ``loc[-1]`` to the missing
       field's NAME and emits the entire parent dict — which still
       contains the cleartext ``password`` key — as ``input``. The
       leaf-name check never fires (loc[-1] is ``"name"``, not
       ``"password"``); the recursive walk catches it. Also covers
       bulk endpoints where ``input`` is a list of dicts.

    Only the ``input`` key is rewritten. ``msg`` / ``type`` / ``loc`` /
    ``ctx`` are preserved verbatim so the user still sees *what* failed
    validation (too short, missing, mismatch, etc.) — just not their
    cleartext password. ``ctx`` is left alone because pydantic uses it
    for structured constraint metadata (``{"min_length": 8}``) — the
    cleartext password would never end up there for the bug class this
    fix targets.

    Returns the same list (mutated in place) for ergonomics — the
    caller already wraps it in the JSONResponse payload anyway.
    """
    if not isinstance(errors, list):
        return errors
    for entry in errors:
        if not isinstance(entry, dict):
            continue
        loc = entry.get("loc")
        if not isinstance(loc, (list, tuple)) or not loc:
            continue
        leaf = loc[-1]
        if isinstance(leaf, str) and leaf in _PASSWORD_FIELD_NAMES:
            # Always replace, even if ``input`` is missing — the
            # presence of the redacted marker in a response is the
            # observable signal that the password-redaction layer ran,
            # and a future pydantic version that started shipping
            # ``input=None`` would otherwise silently bypass the gate.
            entry["input"] = _REDACTED_PLACEHOLDER
            continue
        # #842 recursive pass: the leaf-name check didn't fire, but
        # the input itself may be a dict/list containing a password
        # key (pydantic ``missing``-type errors echo the whole parent
        # dict; bulk endpoints echo a list of dicts). Walk and scrub.
        # Cheap no-op for scalar inputs.
        if "input" in entry:
            entry["input"] = _redact_password_in_value(entry["input"])
    return errors


async def _validation_error_handler(
    request: Request,  # noqa: ARG001 — FastAPI handler signature
    exc: Exception,
) -> JSONResponse:
    """Sanitizing replacement for FastAPI's default
    ``request_validation_exception_handler`` (#414, #430, #815).

    Same 422 + ``{"detail": [...]}`` response shape FastAPI's stock
    handler produces — three sanitization passes run over the
    ``errors()`` payload before it goes out:

    1. :func:`_scrub_for_json` — substitutes lone surrogates and
       non-finite floats so :class:`JSONResponse.render`'s
       ``json.dumps(..., allow_nan=False)`` / ``.encode("utf-8")``
       pipeline can serialise the result.
    2. :func:`_redact_password_inputs` — replaces the echoed ``input``
       value with ``"<redacted>"`` for any error whose ``loc[-1]``
       names a password field (#815). Order matters: the scrub runs
       first so a password field carrying a lone surrogate still gets
       the surrogate replaced (the redaction wipes the whole value
       anyway, so a second pass over a redacted entry is a no-op).

    Fast-path: clean payloads (no surrogates, no non-finite floats, no
    password-typed fields in the error list) are returned
    byte-identically to the default handler.
    """
    # ``exc`` is typed Exception so the registered handler signature
    # matches FastAPI's contract; in practice this is always a
    # RequestValidationError because that's what we register against.
    assert isinstance(exc, RequestValidationError)
    errors = jsonable_encoder(exc.errors())
    sanitized = _scrub_for_json(errors)
    sanitized = _redact_password_inputs(sanitized)
    return JSONResponse(
        status_code=422,
        content={"detail": sanitized},
    )


def reject_pwned_password(v: Any) -> Any:
    """``mode="after"`` field validator that rejects breached passwords (#824).

    Returns ``v`` unchanged for non-str inputs (pydantic's prior
    type-coercion / length / composition checks have already accepted
    the value at this point — the ``mode="after"`` ordering means we
    only see well-formed strings) and for passwords NOT in the bundled
    top-10K breached set. Raises ``ValueError`` — pydantic's documented
    "this value is bad" protocol — for passwords found in the list,
    with the canonical anti-enumeration message
    :data:`parbaked.auth.passwords.PWNED_PASSWORD_ERROR_MESSAGE`.

    Apply via ``@field_validator("password")`` on auth request models —
    see :class:`parbaked.auth.router.SignupRequest`. The reset-form
    POST surface enforces the same gate at the service layer (the
    ``Form(...)`` parameters there don't go through a pydantic model
    we own — see :func:`parbaked.auth.service.complete_password_reset`
    and the ``ResetOutcome.pwned_password`` outcome).

    Pairs with :func:`reject_lone_surrogates` (#414) as a ``mode="after"``
    follow-up: surrogate guards run ``mode="before"`` (refusing
    un-encodable values up front), the pwned check runs after pydantic
    has confirmed the string parses + meets length bounds so we only
    pay the O(1) frozenset probe for plausible candidates.
    """
    if not isinstance(v, str):
        return v
    if is_pwned_password(v):
        raise ValueError(PWNED_PASSWORD_ERROR_MESSAGE)
    return v


def install_validation_error_handler(app: FastAPI) -> None:
    """Register the sanitizing :class:`RequestValidationError` handler on ``app``.

    Idempotent for the common "called once per app" use case; calling it
    twice on the same app just re-binds the handler to the same callable.
    Safe to install before or after routers are mounted — exception
    handlers are looked up at request-handling time.

    Both :class:`parbaked.app.Parbaked` (the production install path)
    and the test ``app`` fixture wire this. Consumers building a
    FastAPI app directly without going through ``create_app`` /
    ``Parbaked`` can call this themselves to get the same defence —
    though they would normally just use ``create_app``.
    """
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
