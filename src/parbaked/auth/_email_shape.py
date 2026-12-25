"""Shared email-shape predicate + envelope for CLI/MCP parity (#965).

Single source of truth for "is this string a syntactically-valid email
address?". Before #965 this lived as:

- ``parbaked.auth.tokens._is_valid_email_shape`` — the predicate, used
  on the HTTP boundary (``verify_email_change_token`` defense-in-
  depth) and indirectly by the MCP wrapper below.
- ``parbaked.mcp.tools.users._email_shape_error`` — wrapped the
  predicate into an MCP error envelope, applied to 3 of the 4
  email-arg MCP tools in PR #957 (the #934 fix).

That split bit us in v1.4.1a5 (#965): the #934 fix landed only on
the MCP surface, and the parallel CLI ``parbaked users
show/approve/reject/issue-reset`` verbs never got the same shape
guard. An agent that shape-validated via MCP but acted via CLI saw
divergent error text for the same malformed input — breaking the
CLI/MCP parity contract the surfaces' docstrings explicitly assert.

The fix is structural per [[feedback-structural-over-spot-fix]]: hoist
the predicate and the envelope helper into one shared module that
BOTH surfaces consume. The accompanying parity regression test
(``test_email_shape_parity_all_surfaces.py``) asserts every email-arg verb
across both surfaces produces an equivalent rejection envelope on the
same malformed input, locking the contract against future drift.

Public API:

- :func:`is_valid_email_shape` — the predicate. ``True`` iff the
  string parses cleanly as a pydantic ``EmailStr`` and is <= 254
  chars (RFC 5321 ceiling).
- :func:`has_surrogate_codepoints` — sub-predicate. ``True`` iff the
  string contains a lone Unicode surrogate (U+D800–U+DFFF), which is
  a valid Python ``str`` but has no valid UTF-8 byte sequence. Such a
  value crashes the downstream SQLAlchemy / JSON-encode path with a
  raw ``UnicodeEncodeError`` past the envelope contract, so it gets
  rejected at the boundary with a distinct, more-diagnostic message.
- :func:`email_shape_error_envelope` — MCP-style envelope. Returns
  ``{"ok": False, "error": "<canonical message>"}`` if the shape is
  invalid, ``None`` if it's fine. The canonical message is:

  * ``"email contains surrogate codepoints (not valid UTF-8)"`` when
    the value carries a lone surrogate (more diagnostic — tells the
    caller *why* it's not a transmittable address);
  * ``"invalid email format: '<value>'"`` for any other malformed
    shape.

  The CLI emits the same string via its ``error()`` helper / ``--json``
  stderr envelope, so the two surfaces' rejection text matches
  byte-for-byte (see the parity test).

#983: the surrogate-codepoint message used to live as an MCP-only
pre-guard (added by #714/#727) inline in the four ``tool_users_*``
tools, while the CLI fell through to the generic ``invalid email
format`` string for the same lone-surrogate input — a CLI/MCP error-
*text* divergence on a path the #965 parity test didn't cover. Per
[[feedback-structural-over-spot-fix]], the surrogate detection +
canonical message now live HERE, in the one shared helper every
surface consumes, so the four MCP pre-guards collapse into a single
owner and the CLI/HTTP surfaces get the diagnostic message for free.

The legacy ``parbaked.auth.tokens._is_valid_email_shape`` symbol is
kept as a thin re-export so HTTP-layer callers (and any pinned tests)
continue to work unchanged.
"""

from __future__ import annotations

from typing import Any

# Pydantic's ``EmailStr`` validator is the same one the HTTP signup /
# change-email surfaces use via ``SignupRequest`` / ``ChangeEmailRequest``.
# Sharing it here keeps the four entrypoints (HTTP, CLI, MCP, plus the
# token-verify defense-in-depth path) on a single definition of "valid
# email" — RFC 5321 length + RFC 5322 grammar, as pydantic interprets it.
#
# Lazy-built at first call so importing this module doesn't pay the
# pydantic-validator construction cost during cold imports.
_EMAIL_MAX_LENGTH = 254  # RFC 5321 §4.5.3.1.3 — local + "@" + domain
_EMAIL_VALIDATOR: Any = None

# Canonical rejection messages — the parity contract pinned by
# ``test_email_shape_parity_cli_mcp.py``. Don't reword either string
# without updating the test (and any consumer matching on the
# substring) in lockstep.
SURROGATE_EMAIL_ERROR = "email contains surrogate codepoints (not valid UTF-8)"

#: #1011: name-addr / angle-bracket forms get their own diagnostic —
#: the value LOOKS acceptable to a human ("Spoof <a@b.com>" contains a
#: perfectly valid address), so the generic ``invalid email format``
#: would read as a false rejection. Same precedent as the surrogate
#: branch: a distinct message for a distinct failure mechanism.
# NOTE: ASCII-only on purpose — the string rides inside JSON envelopes
# (``ensure_ascii`` escapes non-ASCII to ``\uXXXX``), and consumers /
# the parity tests substring-match the literal text across surfaces.
DISPLAY_NAME_EMAIL_ERROR = (
    "email must be a bare address - display-name forms "
    "(Name <addr>) are composed by parbaked, not passed in"
)


def normalize_email(value: str) -> str:
    """Strip leading/trailing whitespace from a caller-supplied email.

    #1001: pydantic's ``EmailStr`` validator ACCEPTS a whitespace-padded
    address and validates the *stripped* form — but every surface that
    used :func:`is_valid_email_shape` as a predicate kept the RAW
    string for the DB lookup. ``'alice@x.com '`` (trailing space —
    the classic copy-paste artifact) therefore sailed past shape
    validation and surfaced as a confusing ``no user with email``
    miss on the CLI ``users`` verbs, the MCP ``tool_users_*`` tools,
    AND the HTTP admin ``{email}`` handlers alike.

    Single owner of the normalization rule: every email-arg surface
    calls this BEFORE shape validation + lookup, so the value that is
    validated is byte-identical to the value that is looked up.
    Interior whitespace is NOT touched — ``'a lice@x.com'`` stays a
    shape-validation reject, not a silent mutation.

    Callers are expected to have already type-guarded ``value`` as
    ``str`` (the #661 guard each surface runs first).
    """
    return value.strip()


def has_surrogate_codepoints(value: str) -> bool:
    """Return ``True`` iff ``value`` contains a lone Unicode surrogate.

    A surrogate code point (U+D800–U+DFFF) is a valid Python ``str``
    element but has no valid UTF-8 byte sequence — ``.encode("utf-8")``
    raises ``UnicodeEncodeError``. Left to reach the downstream
    SQLAlchemy / JSON-encode path it surfaces a raw ``UnicodeEncodeError``
    past the envelope contract (#714/#727), so every email-arg surface
    rejects it at the boundary via :func:`email_shape_error_envelope`
    with the more-diagnostic :data:`SURROGATE_EMAIL_ERROR` message.

    Callers are expected to have already type-guarded ``value`` as
    ``str`` (the #661 guard each surface runs first).
    """
    return any(0xD800 <= ord(c) <= 0xDFFF for c in value)


def _get_validator() -> Any:
    """Lazy-init the pydantic ``EmailStr`` TypeAdapter.

    Avoids paying the pydantic-import cost (~30 ms cold) just to import
    ``parbaked.auth._email_shape`` — relevant for CLI command boot,
    where the email predicate is only needed once per invocation and
    only if an email-taking verb was actually called.
    """
    global _EMAIL_VALIDATOR
    if _EMAIL_VALIDATOR is None:
        from pydantic import EmailStr, TypeAdapter

        _EMAIL_VALIDATOR = TypeAdapter(EmailStr)
    return _EMAIL_VALIDATOR


def _validated_or_none(value: str) -> str | None:
    """Run pydantic's ``EmailStr`` validator; return the validated
    (extracted + domain-lowercased) address, or ``None`` on rejection.

    ValidationError is the only thing pydantic's validate_python
    raises on a malformed shape; any other exception is a genuine
    bug we want to surface.
    """
    from pydantic import ValidationError

    try:
        return _get_validator().validate_python(value)
    except ValidationError:
        return None


def is_valid_email_shape(value: str) -> bool:
    """Return ``True`` iff ``value`` IS a bare, <= 254-char address.

    Single source of truth shared by the HTTP boundary
    (:func:`parbaked.auth.tokens.verify_email_change_token` defense-in-
    depth), the CLI ``users`` / ``email`` verbs, and the MCP
    ``tool_users_*`` tools.

    #1011: "parses as ``EmailStr``" alone is NOT the invariant the
    consumers rely on. Pydantic's validator EXTRACTS the addr-spec
    from RFC 5322 name-addr form — ``"Spoof <attacker@evil.com>"``
    validates (returning ``"attacker@evil.com"``) — so a pure
    parse-check let the RAW display-name string flow on to the
    persist / lookup paths. On the ``--from`` path that nested into a
    spoofable ``"{app_name} <Spoof <attacker@evil.com>>"`` header.

    The predicate is therefore *valid AND bare*. "Bare" is detected
    STRUCTURALLY — no angle bracket in the value — rather than by
    round-trip-comparing pydantic's extracted form against the input:
    pydantic also case-folds the domain (``A@B.com`` → ``A@b.com``)
    and can normalize IDN domains, so an equality round-trip would
    falsely reject legitimately bare addresses parbaked preserves
    verbatim (case-preserving storage + ``COLLATE NOCASE`` lookup).
    RFC 5322 name-addr form REQUIRES the angle brackets, so the
    structural check is exact for the threat. Display-name forms get
    the diagnostic :data:`DISPLAY_NAME_EMAIL_ERROR` from
    :func:`email_shape_error_envelope`.

    Callers are expected to have already type-guarded ``value`` as
    ``str`` — passing a non-str (raises ``AttributeError`` somewhere
    deep in pydantic) is a programming error this helper does not
    paper over.
    """
    return (
        len(value) <= _EMAIL_MAX_LENGTH
        and not _has_angle_bracket(value)
        and _validated_or_none(value) is not None
    )


def _has_angle_bracket(value: str) -> bool:
    return "<" in value or ">" in value


def is_display_name_form(value: str) -> bool:
    """``True`` iff pydantic accepts ``value`` but only by extracting
    an embedded addr-spec from name-addr / angle-bracket form — i.e.
    NOT a bare address (#1011)."""
    return _has_angle_bracket(value) and _validated_or_none(value) is not None


def email_shape_error_envelope(email: str) -> dict[str, Any] | None:
    """Return the canonical ``{"ok": False, "error": ...}`` envelope
    if ``email`` doesn't parse as a valid address shape, else ``None``.

    Single source of truth shared by:

    - MCP ``tool_users_show`` / ``tool_users_approve`` /
      ``tool_users_reject`` / ``tool_users_issue_reset`` (returned
      directly as the tool response on rejection).
    - CLI ``parbaked users show`` / ``users approve`` /
      ``users reject`` / ``users issue-reset`` — under ``--json`` the
      same envelope is written to stderr with RC=1; under plain mode
      the envelope's ``error`` string is surfaced via ``error()``
      (red ✗ prefix) with RC=1.
    - (#981, when it lands) the HTTP admin API ``{email}`` handlers —
      a third consumer of this same helper.

    Canonical messages (the parity contract — see
    ``test_email_shape_parity_all_surfaces.py``):

    - lone-surrogate input → :data:`SURROGATE_EMAIL_ERROR`
      (``"email contains surrogate codepoints (not valid UTF-8)"``).
      Checked FIRST and as its own branch because it's the more
      diagnostic message (it names the actual problem) AND because a
      surrogate-bearing value would otherwise crash the downstream
      UTF-8 / JSON-encode path with a raw ``UnicodeEncodeError`` past
      the envelope contract (#714/#727).
    - any other malformed shape → ``"invalid email format: '<value>'"``.

    #983: the surrogate branch used to be an MCP-only inline pre-guard
    duplicated across the four ``tool_users_*`` tools; the CLI fell
    through to the generic ``invalid email format`` string for the same
    input, diverging the error TEXT across surfaces. Folding the branch
    in here makes this helper the sole owner, so CLI + MCP (+ HTTP)
    emit byte-identical core text. Don't reword either string without
    updating every consumer + the parity test in lockstep.

    Called AFTER any ``isinstance(email, str)`` (#661) guard — that
    guards a non-str crash mode this helper doesn't paper over.
    """
    # Surrogate branch first: it's the more diagnostic message AND a
    # surrogate-bearing value can't even be ``.encode("utf-8")``'d, so
    # the generic EmailStr path below would itself surface a confusing
    # crash rather than a clean rejection. ``is_valid_email_shape``
    # already returns False for surrogates (pydantic raises
    # ValidationError), so this branch only changes the *message*, not
    # the accept/reject decision.
    if has_surrogate_codepoints(email):
        return {
            "ok": False,
            "error": SURROGATE_EMAIL_ERROR,
        }
    # #1011: name-addr form gets its own diagnostic BEFORE the generic
    # message — the embedded address is valid, so "invalid email
    # format" would read as a false rejection; the actual problem is
    # the display-name wrapper, which parbaked composes itself
    # (``effective_mail_from_header()``) and must never be passed in.
    if is_display_name_form(email):
        return {
            "ok": False,
            "error": DISPLAY_NAME_EMAIL_ERROR,
        }
    if not is_valid_email_shape(email):
        return {
            "ok": False,
            "error": f"invalid email format: {email!r}",
        }
    return None
