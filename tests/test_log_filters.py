"""Tests for the uvicorn-access log redaction filter (#814).

Covers:
  * Each token-bearing path family — reset, verify, admin/signin,
    me/email/verify, approve, reject — produces a redacted form in
    the rendered log message.
  * ``Authorization: Bearer <jwt>`` header values are redacted.
  * Non-token paths (``/auth/login``, ``/health``) pass through
    unchanged.
  * Integration: an actual app boot installs the filter on the
    ``uvicorn.access`` logger, a synthetic access-log record carrying
    the raw token does NOT leak the token to the handler's stream,
    and DOES surface the ``<redacted>`` form.
"""

from __future__ import annotations

import logging
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI

from parbaked._log_filters import (
    AccessLogRedactionFilter,
    _reset_for_tests,
    install_access_log_redaction,
    redact_token_paths,
)
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail

# ---------------------------------------------------------------------------
# Pure-function level — every parbaked token-bearing path family.
# ---------------------------------------------------------------------------


_SAMPLE_TOKEN = (
    "eyJhbGciOiJIUzI1NiJ9."
    "eyJzdWIiOiJ1QGV4YW1wbGUuY29tIiwiZXhwIjo5OTk5OTk5OTk5fQ."
    "abc-def_ghijklmnopqrstuvwxyz0123456789"
)


def _make_record(msg: str, args: tuple = ()) -> logging.LogRecord:
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=0,
        msg=msg,
        args=args,
        exc_info=None,
    )


def test_filter_redacts_reset_token_in_access_log_message() -> None:
    flt = AccessLogRedactionFilter()
    msg_fmt = '%s - "%s %s HTTP/1.1" 200'
    args = ("127.0.0.1:54312", "GET", f"/auth/reset/{_SAMPLE_TOKEN}")
    record = _make_record(msg_fmt, args)
    assert flt.filter(record) is True
    rendered = record.getMessage()
    assert _SAMPLE_TOKEN not in rendered
    assert "/auth/reset/<redacted>" in rendered


def test_filter_redacts_verify_token() -> None:
    flt = AccessLogRedactionFilter()
    record = _make_record(
        '%s - "%s %s HTTP/1.1" %d',
        ("10.0.0.1", "GET", f"/auth/verify/{_SAMPLE_TOKEN}", 200),
    )
    flt.filter(record)
    rendered = record.getMessage()
    assert _SAMPLE_TOKEN not in rendered
    assert "/auth/verify/<redacted>" in rendered


def test_filter_redacts_admin_signin_token() -> None:
    flt = AccessLogRedactionFilter()
    record = _make_record(
        '%s - "%s %s HTTP/1.1" %d',
        ("10.0.0.1", "GET", f"/auth/admin/signin/{_SAMPLE_TOKEN}", 200),
    )
    flt.filter(record)
    rendered = record.getMessage()
    assert _SAMPLE_TOKEN not in rendered
    # Critically: the shorter ``/auth/admin/signin`` prefix must NOT be
    # mis-redacted as ``/auth/admin/...`` — the regex's longest-prefix
    # ordering keeps the full prefix intact.
    assert "/auth/admin/signin/<redacted>" in rendered


def test_filter_redacts_me_email_verify_token() -> None:
    flt = AccessLogRedactionFilter()
    record = _make_record(
        '%s - "%s %s HTTP/1.1" %d',
        ("10.0.0.1", "GET", f"/auth/me/email/verify/{_SAMPLE_TOKEN}", 200),
    )
    flt.filter(record)
    rendered = record.getMessage()
    assert _SAMPLE_TOKEN not in rendered
    assert "/auth/me/email/verify/<redacted>" in rendered


def test_filter_redacts_approve_token() -> None:
    flt = AccessLogRedactionFilter()
    record = _make_record(
        '%s - "%s %s HTTP/1.1" %d',
        ("10.0.0.1", "GET", f"/auth/approve/{_SAMPLE_TOKEN}", 200),
    )
    flt.filter(record)
    rendered = record.getMessage()
    assert _SAMPLE_TOKEN not in rendered
    assert "/auth/approve/<redacted>" in rendered


def test_filter_redacts_reject_token() -> None:
    flt = AccessLogRedactionFilter()
    record = _make_record(
        '%s - "%s %s HTTP/1.1" %d',
        ("10.0.0.1", "GET", f"/auth/reject/{_SAMPLE_TOKEN}", 200),
    )
    flt.filter(record)
    rendered = record.getMessage()
    assert _SAMPLE_TOKEN not in rendered
    assert "/auth/reject/<redacted>" in rendered


def test_filter_redacts_bearer_authorization_header() -> None:
    """The Authorization-header redaction has to cover both the canonical
    spelling and the lowercase ``bearer`` some clients emit."""
    cases = [
        f"Authorization: Bearer {_SAMPLE_TOKEN}",
        f"authorization: bearer {_SAMPLE_TOKEN}",
        f"Got header Authorization=Bearer {_SAMPLE_TOKEN}",
    ]
    for inp in cases:
        out = redact_token_paths(inp)
        assert _SAMPLE_TOKEN not in out, inp
        assert "<redacted>" in out, inp


def test_filter_passes_through_non_token_paths() -> None:
    """``/auth/login`` and ``/health`` are not token-bearing; redacting
    them would make access logs useless for debugging."""
    flt = AccessLogRedactionFilter()
    for path in (
        "/auth/login",
        "/auth/logout",
        "/auth/me",
        "/health",
        "/openapi.json",
        "/admin/api/users",
        "/api/notes/abc-123",
    ):
        record = _make_record(
            '%s - "%s %s HTTP/1.1" %d',
            ("127.0.0.1", "GET", path, 200),
        )
        flt.filter(record)
        rendered = record.getMessage()
        assert path in rendered, f"{path!r} got rewritten unexpectedly: {rendered!r}"
        assert "<redacted>" not in rendered, (
            f"{path!r} got <redacted>'d unexpectedly: {rendered!r}"
        )


def test_filter_preserves_query_string_after_token() -> None:
    """Token is redacted but the ``?next=`` parameter behind it stays
    visible — the URL prefix is debugging-useful, only the secret
    segment needs to go."""
    record = _make_record(
        '%s - "%s %s HTTP/1.1" %d',
        (
            "127.0.0.1",
            "GET",
            f"/auth/reset/{_SAMPLE_TOKEN}?next=/dashboard",
            200,
        ),
    )
    AccessLogRedactionFilter().filter(record)
    rendered = record.getMessage()
    assert _SAMPLE_TOKEN not in rendered
    assert "/auth/reset/<redacted>" in rendered
    assert "?next=/dashboard" in rendered


def test_filter_redacts_url_embedded_in_format_string() -> None:
    """Custom ``access_log_format`` that embeds the URL literally in
    ``msg`` (rather than via ``%(r)s``) is also covered."""
    record = _make_record(f"raw request to /auth/verify/{_SAMPLE_TOKEN}")
    AccessLogRedactionFilter().filter(record)
    rendered = record.getMessage()
    assert _SAMPLE_TOKEN not in rendered
    assert "/auth/verify/<redacted>" in rendered


# ---------------------------------------------------------------------------
# Integration — boot a real app, install fires, uvicorn.access logger
# carries the filter, an access-log-shaped record is redacted before
# the StreamHandler attached to the logger writes it.
# ---------------------------------------------------------------------------


@pytest.fixture
def booted_app(tmp_path: Path):
    """Boot a Parbaked app the same way ``parbaked dev`` does — verifies
    the filter installation is wired into the boot path, not just the
    unit-level filter behaviour."""
    from parbaked import ParbakedConfig

    # Reset the install sentinel so this test can verify a fresh
    # install — other tests in this module might have triggered it
    # already via ``install_access_log_redaction()`` direct calls.
    _reset_for_tests()
    # Also strip any filters from previous boots in this process so the
    # "logger has the redaction filter" assertion is honest.
    uvicorn_access = logging.getLogger("uvicorn.access")
    for flt in list(uvicorn_access.filters):
        if isinstance(flt, AccessLogRedactionFilter):
            uvicorn_access.removeFilter(flt)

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
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return app, pb


def test_boot_installs_filter_on_uvicorn_access_logger(booted_app) -> None:
    """The filter must be present on the ``uvicorn.access`` logger
    after ``Parbaked.__init__`` runs — this is the wire-up the OWASP
    fix depends on, separately from the filter logic."""
    uvicorn_access = logging.getLogger("uvicorn.access")
    filters = [f for f in uvicorn_access.filters if isinstance(f, AccessLogRedactionFilter)]
    assert len(filters) == 1, (
        f"expected exactly one AccessLogRedactionFilter on uvicorn.access; "
        f"found {len(filters)}: {uvicorn_access.filters!r}"
    )


def test_boot_redacts_synthetic_access_log_record(booted_app) -> None:
    """End-to-end: an access-log-shaped record carrying the raw token
    does NOT reach a StreamHandler attached to ``uvicorn.access`` —
    confirming the filter is installed AT the logger (so every handler
    downstream sees the redacted form), not just on one handler."""
    uvicorn_access = logging.getLogger("uvicorn.access")
    buf = StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logging.Formatter("%(message)s"))
    uvicorn_access.addHandler(handler)
    prev_level = uvicorn_access.level
    uvicorn_access.setLevel(logging.INFO)
    # Make sure messages don't propagate to root and accidentally
    # appear twice (or get suppressed by a parent filter).
    prev_propagate = uvicorn_access.propagate
    uvicorn_access.propagate = False
    try:
        uvicorn_access.info(
            '%s - "%s %s HTTP/1.1" %d',
            "127.0.0.1:54312",
            "GET",
            f"/auth/reset/{_SAMPLE_TOKEN}",
            200,
        )
    finally:
        uvicorn_access.removeHandler(handler)
        uvicorn_access.setLevel(prev_level)
        uvicorn_access.propagate = prev_propagate

    captured = buf.getvalue()
    assert _SAMPLE_TOKEN not in captured, (
        f"raw token leaked to uvicorn.access stream: {captured!r}"
    )
    assert "/auth/reset/<redacted>" in captured


def test_install_is_idempotent() -> None:
    """Re-calling the installer must not double-attach the filter —
    test runs reuse the process and double-attachment would mean every
    record gets redacted twice (harmless) and the install sentinel
    leaks state."""
    _reset_for_tests()
    uvicorn_access = logging.getLogger("uvicorn.access")
    for flt in list(uvicorn_access.filters):
        if isinstance(flt, AccessLogRedactionFilter):
            uvicorn_access.removeFilter(flt)

    install_access_log_redaction()
    install_access_log_redaction()
    install_access_log_redaction()
    filters = [f for f in uvicorn_access.filters if isinstance(f, AccessLogRedactionFilter)]
    assert len(filters) == 1
