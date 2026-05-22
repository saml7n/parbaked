"""Migration 0011: add ``users.approval_decision_nonce`` (#629).

Pre-fix, the admin notification email's approve + reject magic links
both carried ``aud=parbaked-approval`` and were verified by the same
:func:`verify_approval_token` — there was nothing tying them together
on the user row. After clicking "Approve", the still-outstanding
"Reject" link from the SAME email was fully valid: clicking it flipped
the user to ``rejected`` and sent them a rejection notice. Same
security family as #205 admin-signin and #542 email-change.

The fix mirrors #542's per-user nonce design: a column on ``users``
that is minted into BOTH the approve and the reject token at the same
time (the email that ships them shares one nonce by design). The
verify path checks the token's nonce against the live column; the
first successful decision rotates the column, burning the peer.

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
The default makes the "legacy row that hasn't yet had an approval
email sent" state unambiguous — the first ``verify_email`` call that
mints the admin notification rotates the empty string into a real
urlsafe nonce.

**Pre-upgrade approval tokens (mid-flight from old wheels) will fail
with "superseded" after the upgrade** — acceptable because operators
rolling a fresh approval email handle this; documented in the
CHANGELOG entry as a breaking-change note.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection

from parbaked.migrations._runner import existing_columns


def up(conn: Connection) -> None:
    cols = existing_columns(conn)
    if "approval_decision_nonce" not in cols:
        conn.execute(
            text(
                "ALTER TABLE users "
                "ADD COLUMN approval_decision_nonce VARCHAR(64) NOT NULL DEFAULT ''"
            )
        )
