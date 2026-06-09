"""Shared CLI-side email-arg guard (#998 hoist of the #965 helper).

One owner for the "normalize → shape-validate → emit canonical
rejection on both output modes" sequence every email-taking CLI verb
runs before doing anything with the address. Lived as
``parbaked.cli.users._reject_invalid_email_shape`` from #965 until
#998 found ``parbaked email test`` re-living the original sin: a 5th
email-arg verb with NO shape guard at all, crashing on a surrogate
recipient with a raw ``UnicodeEncodeError`` traceback. Hoisting the
guard to a module neither verb-family owns means the next email-taking
verb imports it instead of re-implementing (or forgetting) it.

``parbaked.cli.users`` re-exports the helper under its original name
so the #965 parity pin (and any other source-level consumer) keeps
resolving.
"""

from __future__ import annotations

import json as _json
import sys as _sys

import typer

from parbaked.cli._console import error


def reject_invalid_email_shape(email: str, *, as_json: bool) -> str:
    """Normalize ``email``, reject it if malformed, return the canonical form.

    #965: enforce email-format up-front on the CLI's email-taking verbs
    (``users show/approve/reject/issue-reset``; ``email test`` joined
    in #998). Mirrors the MCP-side ``tool_users_*`` shape guard added
    in PR #957 (#934). Pre-fix, ``parbaked users approve not-an-email``
    reached the DB lookup and surfaced ``✗ no user with email
    'not-an-email'`` — the same shape a non-existent (but well-formed)
    address gets. That confused agents into chasing a "missing user"
    when the real issue was an argv shape error.

    #1001: the value is first run through
    :func:`parbaked.auth._email_shape.normalize_email` (whitespace
    strip) and the NORMALIZED form is returned — callers must rebind
    (``email = _reject_invalid_email_shape(email, ...)``) so the value
    they look up is the value that was validated. Pydantic accepts a
    whitespace-padded address, so without the rebind the raw padded
    string reaches the DB and misses.

    On rejection:

    - ``--json`` mode: emit ``{"ok": False, "error": "invalid email
      format: '<value>'"}`` envelope to stderr (matches MCP byte-for-
      byte; the parity test asserts this) and raise ``typer.Exit(1)``.
    - Plain mode: emit ``✗ invalid email format: '<value>'`` via
      ``error()`` to stderr and raise ``typer.Exit(1)``.

    Called BEFORE any DB / network I/O so an invalid argv never reaches
    the session or an outbound HTTP call.
    """
    # Import lazily so cold CLI import doesn't pay the pydantic
    # validator construction cost on verbs that don't take an email
    # (``users list``, ``users --help``).
    from parbaked.auth._email_shape import (
        email_shape_error_envelope,
        normalize_email,
    )

    email = normalize_email(email)
    envelope = email_shape_error_envelope(email)
    if envelope is None:
        return email
    if as_json:
        print(_json.dumps(envelope), file=_sys.stderr)
        raise typer.Exit(1)
    # Plain mode: surface the same error string the JSON envelope
    # carries, prefixed by the standard ✗ glyph via ``error()``. The
    # parity test asserts the substring is identical across CLI plain /
    # CLI --json / MCP surfaces — don't reword without updating the
    # test and the shared envelope helper in lockstep.
    error(envelope["error"])
    raise typer.Exit(1)
