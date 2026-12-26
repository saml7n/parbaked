"""Redaction filter for the ``uvicorn.access`` logger (#814).

Pre-fix, uvicorn's access logger writes every request URL to stdout —
including the token-bearing paths parbaked mints for one-shot
account-recovery and admin-signin flows::

    INFO:     127.0.0.1:54312 - "GET /auth/reset/<JWT> HTTP/1.1" 200 OK
    INFO:     127.0.0.1:54313 - "GET /auth/verify/<token> HTTP/1.1" 200 OK
    INFO:     127.0.0.1:54314 - "GET /auth/admin/signin/<token> HTTP/1.1" 200 OK
    INFO:     127.0.0.1:54315 - "GET /auth/me/email/verify/<token> HTTP/1.1" 200 OK

External log aggregators (CloudWatch / Datadog / Fly logs / Sentry
breadcrumbs) capture stdout verbatim, so the live 1-hour
account-takeover credential is now sitting in a third-party log store
the moment the user clicks the email link. OWASP-class attacker
primitive against any deployment with external log shipping.

The fix:

  * :class:`AccessLogRedactionFilter` — :class:`logging.Filter` subclass
    that rewrites ``record.args`` and ``record.msg`` so the token
    segment of any parbaked token-bearing URL becomes the literal
    string ``<redacted>``. Also redacts ``Authorization: Bearer <jwt>``
    from any header value that might be logged.

  * :func:`install_access_log_redaction` — idempotent installer. The
    boot path (:func:`parbaked.runtime.create_app`) calls it once;
    subsequent calls are no-ops.

The filter is intentionally narrow — it only matches the four
parbaked-minted token paths plus ``/auth/approve/<token>`` and
``/auth/reject/<token>`` (audited per
``parbaked._reserved_paths``). Consumer-defined routes that happen to
embed a token segment are NOT redacted: the contract is that consumer
code should not put secrets in URLs, and over-broad redaction would
make access logs useless for debugging legitimate routes.
"""

from __future__ import annotations

import logging
import re

#: Regex matching every parbaked token-bearing path. The token segment
#: is the part the redaction substitutes — keeping the path prefix
#: intact so operators can still see WHICH endpoint was hit (rate-limit
#: forensics, traffic-shape analysis), just not the live credential.
#:
#: Paths covered:
#:   - ``/auth/reset/<token>``         — password-reset (mint in
#:     ``operations.password_reset``, route in ``auth/router.py``)
#:   - ``/auth/verify/<token>``        — signup email-verify
#:     (``auth/service.py`` send_verify_email, ``auth/router.py``)
#:   - ``/auth/admin/signin/<token>``  — admin break-glass signin
#:     (``operations.admin.admin_signin_request``, ``admin.py``)
#:   - ``/auth/me/email/verify/<token>`` — change-email verify
#:     (``auth/service.py`` email-change flow, ``auth/router.py``)
#:   - ``/auth/approve/<token>``       — admin approval one-shot
#:     (``auth/service.py`` approve flow, ``auth/router.py``)
#:   - ``/auth/reject/<token>``        — admin rejection one-shot
#:     (``auth/service.py`` reject flow, ``auth/router.py``)
#:   - ``/auth/invite/<token>``        — pre-approved signup
#:   - ``/auth/magic-link/<token>``    — end-user sign-in
#:
#: Order in the alternation: longest-prefix first (``admin/signin``,
#: ``me/email/verify``) before the shorter sibling prefixes — so the
#: regex matches the most specific segment boundary even though
#: Python's ``re`` engine is leftmost-greedy on alternatives (it picks
#: the FIRST alternative that matches at a position, not the longest,
#: which would otherwise let ``/auth/admin`` shadow ``/auth/admin/signin``
#: if the order were reversed).
#:
#: The trailing ``[^/?#\s"]+`` matches one-or-more non-delimiter
#: characters — enough for both the URL-safe-base64 reset/verify tokens
#: AND the JWT shape of admin/signin (which contains ``.``). The
#: terminator set excludes ``?``, ``#``, and whitespace so a query
#: string or trailing log noise after the token doesn't get swallowed
#: into the redaction.
_TOKEN_PATH_RE = re.compile(
    r"(?P<prefix>/auth/(?:admin/signin|me/email/verify|reset|verify|approve|reject|invite|"
    r"magic-link(?!/(?:request|verify)(?:[/?#\s\"]|$))))/"
    r"(?P<token>[^/?#\s\"]+)"
)

#: Regex matching ``Authorization: Bearer <token>`` (any case for the
#: ``Bearer`` keyword, since header casing in log messages is up to
#: whatever logger emitted them). The lookbehind on ``Bearer `` (with
#: the trailing space) is what we anchor on — the redaction replaces
#: just the token, leaving the header name + scheme intact so
#: operators can see "an Authorization header was sent" without seeing
#: the bearer value.
_BEARER_TOKEN_RE = re.compile(r"(?i)(?P<scheme>Bearer)\s+(?P<token>[A-Za-z0-9._\-+/=]+)")

#: Regex matching raw parbaked per-user API keys (``pbk_<token>``) anywhere in
#: a log line (e.g. ``X-API-Key: pbk_...`` or accidental query-string echo).
_API_KEY_RE = re.compile(r"\bpbk_[A-Za-z0-9_\-]{8,}")

#: Regex matching signed upload URL signatures in ``/uploads/...`` query strings (#705).
_UPLOAD_SIG_RE = re.compile(r"(?P<prefix>/uploads/[^?\s\"]+\?[^#\s\"]*?\bsig=)(?P<sig>[^&#\s\"]+)")
#: The literal we substitute in place of any matched token. Bracketed
#: so it's visually distinct from a real token in log output.
_REDACTED = "<redacted>"


def redact_token_paths(text: str) -> str:
    """Return ``text`` with every parbaked token-bearing URL path's
    token segment replaced by ``<redacted>``, and every
    ``Authorization: Bearer <token>`` header value similarly redacted.

    Pure function — used by :class:`AccessLogRedactionFilter` against
    formatted log messages and individual ``record.args`` items. Safe
    to call on non-matching input (returns the string unchanged).
    """
    text = _TOKEN_PATH_RE.sub(lambda m: f"{m.group('prefix')}/{_REDACTED}", text)
    text = _BEARER_TOKEN_RE.sub(lambda m: f"{m.group('scheme')} {_REDACTED}", text)
    text = _API_KEY_RE.sub(_REDACTED, text)
    text = _UPLOAD_SIG_RE.sub(lambda m: f"{m.group('prefix')}{_REDACTED}", text)
    return text


class AccessLogRedactionFilter(logging.Filter):
    """Strip token segments + Bearer header values from access log records.

    Installed on the ``uvicorn.access`` logger by
    :func:`install_access_log_redaction` at app boot. Filters every
    record by rewriting ``record.msg`` (the format string) and
    ``record.args`` (the positional args the format string interpolates
    over) so the rendered message has token segments replaced with
    ``<redacted>``.

    Why rewrite both: uvicorn's access logger calls ``logger.info(fmt,
    *args)`` where ``fmt`` is the ``access_log_format`` template (the
    default carries ``%(r)s`` for the request line) and ``args`` is a
    tuple containing the request line itself. The URL with the token
    lives inside an element of ``args``, not in ``msg``. Rewriting
    only ``msg`` would miss it; rewriting only ``args`` would miss the
    rare case where a custom format string embeds the URL literally.
    Both paths are covered.

    Always returns ``True`` — this is a redaction filter, not a
    suppression filter; every record continues to be emitted, just
    with the dangerous bits scrubbed.
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D401
        # Rewrite each positional arg that's a string. Non-string args
        # (status codes, byte counts) are left alone — they can't carry
        # token shapes.
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_token_paths(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (redact_token_paths(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
        # Rewrite the format string itself, in case a custom uvicorn
        # access_log_format embeds the URL literally (rare, but
        # possible). The ``%`` formatting still works because the
        # substitution preserves any ``%(...)s`` tokens — the regex
        # only matches ``/auth/...`` slug shapes.
        if isinstance(record.msg, str):
            record.msg = redact_token_paths(record.msg)
        return True


#: Module-level sentinel so :func:`install_access_log_redaction` is
#: idempotent across multiple ``create_app()`` calls in the same
#: process (test suites, dev-mode reload cycles). Tracks the loggers
#: we've already attached the filter to, by name.
_INSTALLED_ON: set[str] = set()


def install_access_log_redaction(
    logger_names: tuple[str, ...] = ("uvicorn.access",),
) -> AccessLogRedactionFilter:
    """Attach :class:`AccessLogRedactionFilter` to the named loggers.

    Default target is ``uvicorn.access`` — the logger uvicorn ships
    every request line through. Idempotent: re-calling with the same
    logger name is a no-op (the filter is only attached once per
    logger per process).

    Returns the filter instance so callers (test fixtures) can assert
    on it.
    """
    flt = AccessLogRedactionFilter()
    for name in logger_names:
        if name in _INSTALLED_ON:
            continue
        logging.getLogger(name).addFilter(flt)
        _INSTALLED_ON.add(name)
    return flt


def _reset_for_tests() -> None:
    """Clear the install sentinel so a test can re-install the filter
    against a fresh logger. Test-only."""
    _INSTALLED_ON.clear()
