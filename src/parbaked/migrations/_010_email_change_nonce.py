"""Migration 0010: add ``users.email_change_nonce`` (#542).

Pre-fix, ``complete_email_change`` defended only the "current email
already matches the token's destination" branch — so issuing T1 →
typo-email, then T2 → correct-email left T1 valid for the password-
hash-fingerprint TTL. A user clicking T1 after T2 verified would
silently revert their account to the typo address (the revert lands
on a row whose ``email`` no longer equals T1's claim, so the
already-completed guard misses).

The fix mirrors the per-admin ``_parbaked_admin_signin_nonce`` table
from #205, but per-user: a column on ``users`` rotated on every
``request_email_change`` call. Tokens carry the current value as a
``nonce`` claim; the verify path rejects any token whose claim no
longer matches the live row.

Idempotent — PRAGMA-guarded ``ALTER TABLE ADD COLUMN``. Safe against:

- a brand-new DB where ``create_all`` already planted the column from
  the updated :class:`parbaked.auth.models.User` (this migration is a
  no-op then).
- an existing DB that booted before this migration shipped (this
  migration plants the column with empty-string default).
- a DB that already ran this migration (PRAGMA check skips the ALTER).

Empty-string default rather than NULL: the verify path compares the
token's ``nonce`` claim against the user's stored value with a strict
equality check, and rejects empty / missing claims as a hard fail.
The default makes the "legacy row with no email-change activity yet"
state unambiguous — the first ``request_email_change`` rotates the
empty string into a real urlsafe nonce.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection

from parbaked.migrations._runner import existing_columns


def up(conn: Connection) -> None:
    cols = existing_columns(conn)
    if "email_change_nonce" not in cols:
        conn.execute(
            text(
                "ALTER TABLE users "
                "ADD COLUMN email_change_nonce VARCHAR(64) NOT NULL DEFAULT ''"
            )
        )
