"""Timestamp coercion shared across surfaces (#1009 hoist).

One owner for the "naive datetimes read back from SQLite are UTC"
rule. The helper was born in :mod:`parbaked.queue` (the scheduling
filter, then the #1005 jobs projection); #1009 found the SAME naive
emission on the user-view projections (admin API + MCP + CLI), so the
function moves to a neutral home both domains import.
``parbaked.queue._as_utc`` remains as a re-import so queue-internal
call sites and any pinned tests keep resolving.
"""

from __future__ import annotations

from datetime import UTC, datetime


def as_utc(dt: datetime) -> datetime:
    """Return ``dt`` as an aware UTC datetime.

    SQLite's TIMESTAMP adapter drops ``tzinfo`` on round-trip through
    the ORM, so a column written as an aware ``datetime.now(UTC)``
    re-emerges naive. parbaked's stored timestamps are documented
    UTC-only on both ends, so re-attaching ``UTC`` is the correct
    interpretation rather than a guess. Used by the queue's scheduling
    filters, the jobs CLI/MCP projection (#1005), and the user-view
    projections (#1009) so naive column values compare and serialize
    consistently tz-aware.
    """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt
