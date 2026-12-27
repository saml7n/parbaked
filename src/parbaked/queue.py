"""Durable + retrying background job queue (#308 / #445 / #446 / #447).

The minimum viable durable queue for parbaked. Companion to FastAPI's
``BackgroundTasks`` (re-exported from ``parbaked`` for fire-and-forget
sub-second work) — but where ``BackgroundTasks`` is in-memory and
loses work the moment the worker crashes, this module is SQLite-backed
and retries on failure.

Use it when the job HAS to complete:

- Webhooks to third-party APIs that might be flaky (Stripe, GitHub,
  Slack — anything that occasionally 5xx's).
- Multi-second work that shouldn't block the response (image
  processing, PDF generation, report exports).
- Anything where "I crashed mid-task" should resume on the next boot
  rather than silently dropping the work.

Use ``BackgroundTasks`` (not this) for sub-second housekeeping where
loss-on-crash is acceptable — the analytics ping, the audit-log tail.

Recipe — define + enqueue in the same module (route file, ``app.py``,
wherever your handler lives)::

    # routes/contact.py
    from parbaked.queue import register, enqueue

    @register
    def send_followup(email: str, subject: str) -> None:
        ...  # the actual work — may raise; the worker retries

    @router.post("/contact")
    def submit(body: ContactRequest):
        enqueue(send_followup, email=body.email, subject="Hi")
        return {"ok": True}

**Where NOT to put ``@register`` — the ``hooks.py`` trap (#10).**
parbaked autoloads your project's ``hooks.py`` as the module
``parbaked_consumer_hooks`` so lifecycle hooks (``on_signup``, etc.)
fire on the HTTP path. If you also put a ``@register``\\'d function in
``hooks.py`` and try to enqueue it from an ad-hoc script via
``import hooks; enqueue(hooks.send_followup, ...)``, the recorded
dotted path is ``hooks.send_followup`` — but the worker only knows it
as ``parbaked_consumer_hooks.send_followup``. Pre-v1.4.0a31 the worker
would mark the row ``failed`` silently. From a31 :func:`enqueue`
canonicalises the dotted path when it can (proved by an
:func:`os.path.samefile` device+inode match between
``__code__.co_filename`` and the autoloaded module's source — string
equality, used in the initial a31 fix, silently missed the alias on
case-insensitive filesystems; the a32 ``samefile`` variant is immune
to APFS / NTFS case-folding) and refuses unregistered ``hooks.*``
paths up front. The
cleanest pattern is still to put queue functions in the same module as
the handler that enqueues them — or, if they belong in ``hooks.py``,
to enqueue from inside another hook (the in-process registration path
works fine).

The worker is a single daemon thread started by ``create_app()`` when
any function has been registered. It polls ``_parbaked_jobs`` (the
SQLite-backed table the migration in :mod:`parbaked.migrations._006_jobs`
creates) every two seconds, claims one pending row at a time via an
atomic ``UPDATE ... WHERE status='pending'`` (so a hypothetical second
worker against the same DB can't double-execute), and runs the
registered function with ``json.loads(args_json)`` as kwargs.

Retries are bounded — three attempts with exponential backoff by
default (``2 ** attempts`` seconds before the next pickup). After the
attempt budget is exhausted the row flips to ``failed`` and the worker
stops touching it; an operator inspects the queue via ``parbaked jobs
list``.

Per-function tuning (#447 / a5) — pass keyword arguments to
``@register`` to override the defaults::

    @register(max_attempts=5, backoff="linear", backoff_base=10, timeout=30)
    def send_followup(email: str) -> None:
        ...

The four knobs:

- ``max_attempts: int = 3`` — total attempts including the first.
- ``backoff: Literal["exponential","linear","fixed"] = "exponential"``.
- ``backoff_base: int = 2`` — base for exponential, multiplier for
  linear, fixed-interval for fixed.
- ``timeout: int | None = None`` — wall-clock ceiling. The worker
  marks the row failed and terminates the job if it runs in a process.

Policy is **snapshotted at enqueue time** into
``JobRecord.policy_json``. Changing ``@register(max_attempts=...)``
between enqueue and the worker's pickup does NOT retroactively re-tune
in-flight rows — the worker reads the per-row policy, not the live
decoration. Operators who need to re-tune already-enqueued work should
``parbaked jobs purge`` the rows and re-enqueue after the registry
update.

Idempotency keys (#447 / a5) — pass ``idempotency_key="..."`` to
:func:`enqueue` and a duplicate enqueue against an existing pending /
running / done row no-ops and returns the existing row::

    enqueue(send_welcome, user_id=user.id,
            idempotency_key=f"welcome-{user.id}")

Failed and cancelled rows do NOT immortalise the key — re-enqueuing
after a failure (operator fixed the upstream) writes a fresh row.

Operator surface (CLI + MCP share the same operations below):

- ``parbaked jobs list`` / ``tool_jobs_list`` — read-only visibility.
- ``parbaked jobs retry <id>`` / ``tool_jobs_retry`` — flip a
  terminal-status row (``done`` / ``failed`` / ``cancelled``) back to
  ``pending`` with a fresh attempt budget. Refuses to touch
  ``running`` (the worker's territory).
- ``parbaked jobs cancel <id>`` / ``tool_jobs_cancel`` — flip a
  ``pending`` row to the new ``cancelled`` terminal status so the
  worker skips it. Only ``pending`` is cancellable; running / already
  terminal rows are rejected.
- ``parbaked jobs purge`` / ``tool_jobs_purge`` — delete terminal
  rows (``done`` / ``failed`` / ``cancelled``) older than a cutoff so
  the table stays bounded. Defaults: ``status=done+failed``,
  ``older_than=7d``.

Scheduling: :func:`enqueue` accepts a ``run_after: datetime`` kwarg
(#446) that defers pickup until wall-clock has passed that instant. A
row with ``run_after=None`` keeps the a3 "run as soon as possible"
semantic so existing callers are back-compat.

What's deliberately NOT here:

- Multi-instance fan-out — out of scope forever; parbaked stays
  single-instance and the worker runs in-process. Eject is the
  upgrade path for horizontal scale.
- Cron-style recurring jobs, priority queues, worker concurrency
  knobs, job dependencies — explicitly out of #447 scope. Eject to
  Celery / RQ / Dramatiq if you need them.

The :class:`Clock` seam is load-bearing for the scheduling work too —
tests substitute a ``FakeClock`` that advances synthetically so the
suite stays sub-second even though the backoff + ``run_after`` logic
is time-based.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import math
import multiprocessing
import os
import pickle
import sys
import threading
import time
from collections.abc import Callable
from ctypes import c_ubyte
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from multiprocessing.connection import Connection, wait
from multiprocessing.process import BaseProcess
from typing import Any, Literal, Protocol

from pydantic import ValidationError as _PydValidationError
from sqlalchemy import Index, create_engine, delete, func, text, update
from sqlalchemy import inspect as inspect_db
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import InvalidRequestError as _InvalidRequestError
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import set_committed_value
from sqlmodel import Field, Session, SQLModel, select

# #1009 hoist: the canonical naive-is-UTC coercion moved to the
# neutral ``parbaked._time`` module once the user-view projections
# (admin API / MCP / CLI) needed the same rule the queue pioneered.
# Imported under the historical name so the queue's call sites and
# any pinned tests keep resolving unchanged.
from parbaked._job_schedule import next_run, parse_schedule, schedules_equivalent
from parbaked._time import as_utc as _as_utc
from parbaked.config import ParbakedConfig
from parbaked.exceptions import QueueFullError as QueueFullError

# Family of exceptions that fire when SQLAlchemy materialises a
# ``_parbaked_jobs`` row whose on-disk data was corrupted off the normal
# in-band write path (raw-sqlite ``INSERT`` / hand-edit). Mirrors
# :data:`parbaked.cli.jobs._CORRUPT_ROW_EXC` from #913 — kept in sync so
# the CLI / MCP / admin-dashboard / worker / eject surfaces collapse the
# same row-deserialisation-failure family at every materialisation site.
# Per [[feedback-structural-over-spot-fix]]: one shared catch family
# rather than per-site spot fixes. See the CLI module for the empirical
# verification of the three exception types under sqlalchemy 2.0 +
# pydantic 2.13.
_CORRUPT_ROW_EXC: tuple[type[Exception], ...] = (
    ValueError,
    _PydValidationError,
    _InvalidRequestError,
)

logger = logging.getLogger("parbaked.queue")


# ---------------------------------------------------------------- policy


#: Backoff modes the :class:`JobPolicy` accepts. ``Literal`` so type
#: checkers catch typos at the ``@register(backoff="...")`` call site
#: rather than at worker pickup time.
BackoffMode = Literal["exponential", "linear", "fixed"]


@dataclass(frozen=True)
class JobPolicy:
    """Per-function retry tuning (#447 / a5).

    Captured at enqueue time into :attr:`JobRecord.policy_json` and
    read back by the worker on every pickup — the **snapshot semantic**
    the spec explicitly calls out. A consumer that re-decorates
    ``send_followup`` with a different ``max_attempts`` between
    enqueue and pickup does NOT retroactively re-tune the in-flight
    row; the row keeps the policy it was enqueued with.

    Why a frozen dataclass:

    - ``frozen=True`` — once snapshotted, the policy is immutable. The
      worker reads it from JSON and never mutates; pinning the type
      catches "someone mutated row.policy.max_attempts after pickup"
      bugs at the boundary.
    - ``dataclass`` (not a SQLModel) — the policy is not a row; it's
      a value type that gets serialised into one column on
      :class:`JobRecord`. Mixing SQLModel sublasses for value types
      muddies "what's persisted directly" vs "what's encoded inside a
      column", and the JSON form is the on-disk shape regardless.

    Defaults match the a3 / a4 hardcoded values exactly so the bare
    ``@register`` decorator (no parens) behaves the same as before.
    """

    #: Total attempts including the first. The row flips to ``failed``
    #: once ``attempts`` reaches this value. Default 3 matches a3's
    #: ``JobWorker.DEFAULT_MAX_ATTEMPTS`` so the bare ``@register``
    #: decorator is a back-compat no-op.
    max_attempts: int = 3

    #: Backoff schedule. ``"exponential"`` uses ``base ** attempts``;
    #: ``"linear"`` uses ``attempts * base``; ``"fixed"`` uses ``base``
    #: regardless of attempt count. See :meth:`backoff_seconds`.
    backoff: BackoffMode = "exponential"

    #: Knob the three modes use differently — exponent base, linear
    #: multiplier, or fixed interval. Default 2 matches a3's
    #: ``JobWorker.BACKOFF_BASE``.
    backoff_base: int = 2

    #: Per-attempt wall-clock ceiling, or ``None`` to run inline.
    #: A timed-out process is terminated and the row goes straight to
    #: ``failed`` regardless of the remaining retry budget (#474).
    timeout: int | None = None

    def __post_init__(self) -> None:
        """Validate the policy at construction time (#475 (2)).

        Pre-fix, ``JobPolicy(max_attempts=0)`` constructed fine but the
        resulting row tripped the worker's ``attempts >= max_attempts``
        guard at attempts=0 and was silently filtered out of pickup
        forever — never executed, never flipped to ``failed``, zero
        observability for the operator who wrote ``@register(
        max_attempts=0)`` thinking "try once, then give up" (the right
        spelling for that is ``max_attempts=1``).

        The right place to catch the typo is at the dataclass
        constructor: that's where ``@register(...)`` builds the policy,
        so ``@register(max_attempts=0) def f(): ...`` raises at module
        import time and the operator sees the stack frame pointing at
        their own decoration. The :meth:`from_json` boundary tolerates
        the same bad input differently — it logs a WARNING and falls
        back to defaults — because crashing the worker on a hand-edited
        DB row is worse than running the row with the default budget.

        Same shape for ``backoff_base``: a non-positive base produces a
        backoff of zero (or negative) seconds, which makes the
        eligibility filter trivially-true and the worker burns CPU on a
        constantly-failing row. Reject at construction time.
        """
        if not isinstance(self.max_attempts, int) or isinstance(self.max_attempts, bool):
            # ``bool`` is a subclass of ``int`` in Python, so an
            # accidental ``max_attempts=True`` would pass an
            # ``isinstance(..., int)`` check. Reject it: True/False as a
            # retry budget is almost certainly a bug.
            raise ValueError(
                f"max_attempts must be an int (got {type(self.max_attempts).__name__}); "
                "the retry budget is an integer, not a boolean."
            )
        if self.max_attempts < 1:
            raise ValueError(
                f"max_attempts must be >= 1, got {self.max_attempts}. "
                "A budget of 0 (or negative) would strand the row in "
                "'pending' forever — the worker's eligibility filter "
                "skips rows whose attempts have already reached the "
                "budget, and attempts starts at 0. Use max_attempts=1 "
                "for 'try once, then give up'."
            )
        if not isinstance(self.backoff_base, int) or isinstance(self.backoff_base, bool):
            raise ValueError(
                f"backoff_base must be an int (got {type(self.backoff_base).__name__}); "
                "the backoff schedule is integer-valued, not a boolean."
            )
        if self.backoff_base <= 0:
            raise ValueError(
                f"backoff_base must be > 0, got {self.backoff_base}. "
                "A non-positive base produces a zero (or negative) "
                "backoff window, which makes a constantly-failing row "
                "spin the worker. Use 1 for 'retry immediately'."
            )

    def backoff_seconds(self, attempts: int) -> float:
        """Return the cooldown between attempt ``attempts`` and the next pickup.

        Called by the worker's eligibility filter — replaces the a3
        hardcoded ``2 ** attempts`` formula. The three modes:

        - ``exponential`` — ``backoff_base ** attempts``. Use for
          third-party API rate limits where a transient failure means
          "the upstream is hot; back off aggressively". The default.
        - ``linear`` — ``attempts * backoff_base``. Use for transient
          failures where the cooldown should grow predictably (no
          surprising 1024-second waits on attempt 10).
        - ``fixed`` — ``backoff_base`` constant. Use for periodic re-
          checks where every retry is the same kind of "is the upstream
          back yet?" probe.

        Returns ``float`` so the worker can stash it directly into a
        ``timedelta(seconds=...)`` without an extra int→float coercion.
        """
        if self.backoff == "exponential":
            return float(self.backoff_base) ** attempts
        if self.backoff == "linear":
            return float(attempts * self.backoff_base)
        # "fixed" — every retry is the same constant interval.
        return float(self.backoff_base)

    def to_json(self) -> str:
        """Serialise to the JSON shape stored in ``JobRecord.policy_json``.

        Symmetric with :meth:`from_json`. The on-disk shape is a flat
        object with one key per dataclass field — readable when an
        operator opens the SQLite file directly, and trivially
        round-trippable through any JSON consumer. ``asdict`` keeps the
        shape in sync if a future field is added: no need to update
        ``to_json`` and ``from_json`` independently and risk drift.
        """
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, payload: str | None) -> JobPolicy:
        """Deserialise from ``JobRecord.policy_json``; ``None`` → defaults.

        Backwards-compat path: rows enqueued under a3 / a4 (before
        ``policy_json`` existed) have ``policy_json IS NULL``, and the
        worker must treat them with the a3 hardcoded behaviour. We
        return the default policy in that case — which IS the a3
        behaviour by construction, since the defaults were chosen to
        match.

        Unknown JSON keys (forward-compat: an a6 policy field this code
        doesn't know about) are silently ignored rather than raising,
        so a partial-rollback of an a6 → a5 deploy doesn't take the
        queue offline. Unknown ``backoff`` values fall back to
        ``exponential`` for the same reason.

        Invalid-but-known fields are tolerated similarly: a row with
        ``max_attempts=0`` (the strand-the-row hazard from #475 (2)) or
        ``max_attempts=true`` (the bool-as-int hazard from #475 (4))
        logs a WARNING and the field falls back to the default. The
        public :meth:`__post_init__` validator catches these eagerly at
        decoration time — by the JSON boundary the row already exists
        and refusing to deserialise would crash the worker; logging +
        defaulting keeps the queue alive while still signalling the
        anomaly. Same shape as the unknown-key tolerance.
        """
        if payload is None or payload == "":
            return cls()
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            # Hand-edited row, partial write, encoding bug — log and
            # fall back to defaults rather than crashing the worker.
            logger.warning(
                "policy_json could not be decoded; falling back to defaults: %r",
                payload[:200],
            )
            return cls()
        if not isinstance(data, dict):
            return cls()
        # Filter to known fields only; tolerate forward-compat additions.
        kwargs: dict[str, Any] = {}
        # ``max_attempts`` — int, not bool (#475 (4): ``isinstance(True,
        # int)`` is True, so the naive check would accept booleans),
        # and >= 1 (#475 (2): zero or negative budgets strand the row).
        raw_max = data.get("max_attempts")
        if raw_max is not None:
            if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max >= 1:
                kwargs["max_attempts"] = raw_max
            else:
                logger.warning(
                    "policy_json: ignoring invalid max_attempts=%r "
                    "(must be int >= 1); falling back to default %d",
                    raw_max,
                    cls.__dataclass_fields__["max_attempts"].default,
                )
        backoff = data.get("backoff")
        if backoff in ("exponential", "linear", "fixed"):
            kwargs["backoff"] = backoff
        # ``backoff_base`` — same int-not-bool + must-be-positive
        # discipline as ``max_attempts``. A non-positive base produces a
        # zero/negative backoff window, which makes the eligibility
        # filter trivially-true and burns CPU on a constantly-failing
        # row.
        raw_base = data.get("backoff_base")
        if raw_base is not None:
            if isinstance(raw_base, int) and not isinstance(raw_base, bool) and raw_base > 0:
                kwargs["backoff_base"] = raw_base
            else:
                logger.warning(
                    "policy_json: ignoring invalid backoff_base=%r "
                    "(must be int > 0); falling back to default %d",
                    raw_base,
                    cls.__dataclass_fields__["backoff_base"].default,
                )
        timeout = data.get("timeout")
        # Type hint is ``int | None`` but JSON has no int/float
        # distinction once you round-trip through a hand-edited row, and
        # ``Process.join(timeout=...)`` accepts float natively. Tolerate
        # either at the JSON boundary; the @register signature still
        # type-checks as int for callers. ``bool`` is rejected for the
        # same reason as the other numeric fields (#475 (4)).
        if timeout is None:
            kwargs["timeout"] = None
        elif isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
            kwargs["timeout"] = timeout
        else:
            logger.warning(
                "policy_json: ignoring invalid timeout=%r "
                "(must be int|float|None); falling back to default None",
                timeout,
            )
        return cls(**kwargs)


# ---------------------------------------------------------------- clock seam


class Clock(Protocol):
    """Time abstraction the worker reads through.

    Carved out as a Protocol so tests can substitute a ``FakeClock``
    that auto-advances on ``sleep()`` — the backoff logic is
    time-based and naive ``time.sleep()`` calls would push the test
    suite into the multi-second range.

    This seam is also where a4's ``run_after`` scheduling will plug
    in: comparing ``run_after`` against ``clock.now()`` is the same
    pattern the backoff filter below already uses, so #446 inherits
    the same testability for free.
    """

    def now(self) -> datetime: ...
    def sleep(self, seconds: float) -> None: ...


class RealClock:
    """Default :class:`Clock` — wall-clock UTC + real ``time.sleep``."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


# ---------------------------------------------------------------- data model


def _utcnow() -> datetime:
    return datetime.now(UTC)


class JobRecord(SQLModel, table=True):
    """One row per enqueued unit of work.

    Lifecycle::

        pending  ── claimed  ──►  running  ── ok  ──►  done
           │                         │
           │                         └── raises ──►  pending (attempts<3)
           │                                            │
           │                                            └── attempts==3 ──►  failed
           │
           └── ``parbaked jobs cancel`` ──►  cancelled  (#446 / a4)

    Optional scheduling: a row with ``run_after`` set is held out of
    the worker's pickup until wall-clock has passed that instant
    (#446). ``run_after=None`` keeps the a3 "run as soon as possible"
    semantic.

    Columns are deliberately verbose: ``last_error`` and the
    timestamp trio (``enqueued_at`` / ``started_at`` / ``completed_at``)
    give an operator inspecting the queue via ``parbaked jobs list``
    enough signal to debug a misbehaving job without grepping the
    application log.

    ``function_ref`` is the dotted path ``<module>.<qualname>`` —
    what :func:`register` records. The worker resolves it against the
    in-memory registry; a row whose ``function_ref`` is unknown
    (consumer renamed the function between enqueue and pickup) is
    marked ``failed`` immediately — retrying a missing function is
    pointless.

    ``args_json`` is ``json.dumps(kwargs)``. JSON (rather than pickle)
    is the picklable-args contract: enqueue-time validation catches
    objects whose repr round-trips fine but whose state doesn't, and
    the on-disk shape is human-readable when an operator opens the
    SQLite file directly.

    Listed in ``parbaked.__test_api__`` so tests can import the model
    and assert on row state directly — same precedent as
    :class:`parbaked.auth.models.SchemaVersion`.
    """

    __tablename__ = "_parbaked_jobs"
    __table_args__ = (
        Index(
            "idx_jobs_recurring_active",
            "recurring_key",
            unique=True,
            sqlite_where=text(
                r"recurring_key IS NOT NULL AND recurring_key != '\N' "
                "AND status IN ('pending', 'running')"
            ),
            postgresql_where=text("recurring_key IS NOT NULL AND status IN ('pending', 'running')"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    function_ref: str = Field(
        max_length=512,
        description=(
            "Dotted path ``<module>.<qualname>`` of the function to run. "
            "Resolved against the in-memory registry at pickup time; "
            "unknown refs are marked ``failed`` immediately (no retry)."
        ),
    )
    args_json: str = Field(
        description=(
            "``json.dumps(kwargs)`` captured at enqueue time. The worker "
            "calls the resolved function with ``**json.loads(args_json)``."
        ),
    )
    enqueued_at: datetime = Field(
        default_factory=_utcnow,
        description="UTC wall-clock when ``enqueue()`` wrote the row.",
    )
    attempts: int = Field(
        default=0,
        description=(
            "How many times the worker has tried this row. Increments on "
            "every failed run; the row flips to ``failed`` once attempts "
            "hits the worker's ``max_attempts`` (default 3)."
        ),
    )
    status: str = Field(
        default="pending",
        max_length=16,
        description=(
            "Lifecycle state: ``pending`` (eligible), ``running`` "
            "(claimed by a worker), ``done`` (succeeded), ``failed`` "
            "(exhausted retries), ``cancelled`` (operator stopped a "
            "pending row before pickup — #446)."
        ),
    )
    last_error: str | None = Field(
        default=None,
        max_length=500,
        description=(
            "``repr(exc)[:500]`` captured on the most recent failure. "
            "Truncated so a pathological exception message can't bloat "
            "the row. The operator's first signal when debugging a "
            "``failed`` job."
        ),
    )
    started_at: datetime | None = Field(
        default=None,
        description=(
            "Wall-clock when the worker most recently claimed this row. "
            "Stays set across retries so the backoff filter "
            "(``started_at + 2**attempts < now()``) computes correctly."
        ),
    )
    completed_at: datetime | None = Field(
        default=None,
        description=(
            "Wall-clock when the row terminally landed on ``done``, "
            "``failed``, or ``cancelled``. ``parbaked jobs purge`` uses "
            "this as the cutoff anchor — rows whose ``completed_at`` is "
            "older than the threshold are eligible for deletion."
        ),
    )
    run_after: datetime | None = Field(
        default=None,
        description=(
            "Optional ISO 8601 instant before which the worker must not "
            "pick this row up (#446). ``None`` = run as soon as the "
            "worker's pickup query finds it (the a3 default). Used by "
            "``enqueue(fn, run_after=<datetime>)`` to defer execution. "
            "The worker's eligibility filter is "
            "``run_after IS NULL OR run_after <= now``."
        ),
    )
    policy_json: str | None = Field(
        default=None,
        description=(
            "JSON-serialised :class:`JobPolicy` captured at enqueue "
            "time (#447). Snapshot semantic: the worker reads this "
            "per-row policy, not the live ``@register(...)`` "
            "decoration, so a consumer that re-tunes the decorator "
            "between enqueue and pickup does NOT retroactively re-tune "
            "in-flight rows. ``None`` means 'pre-a5 row' / 'bare "
            "@register' and falls back to the default :class:`JobPolicy` "
            "in :meth:`JobPolicy.from_json`."
        ),
    )
    idempotency_key: str | None = Field(
        default=None,
        max_length=255,
        description=(
            "Operator-supplied dedupe key (#447). When ``enqueue`` is "
            "called with ``idempotency_key=`` and a row already exists "
            "with the same ``function_ref`` + ``idempotency_key`` and "
            "status in {pending, running, done}, the new call is a "
            "no-op and returns the existing row. Failed / cancelled "
            "rows do NOT immortalise the key — the operator may want "
            "to re-run after fixing the underlying cause. Backed by a "
            "composite index ``(function_ref, idempotency_key)`` so the "
            "lookup stays bounded as the table grows."
        ),
    )

    recurring_key: str | None = Field(default=None, max_length=256)

    def __repr__(self) -> str:
        """Compact one-line debug repr (#505).

        SQLModel's auto-generated ``__repr__`` dumps every column —
        including the full ``args_json`` payload, which can be
        arbitrarily large for jobs that capture rich kwargs. An
        operator doing the natural thing
        (``return {"job_id": str(enqueue(...))}``) — or any consumer
        that logs the return value of ``enqueue`` — gets an
        unreadable multi-field dump with the JSON payload spliced
        inline.
        Truncate ``args_json`` to the first 40 chars + ellipsis so the
        full repr stays well under 200 characters and the ID +
        function-ref + status — the three fields anyone actually
        wants — are immediately legible.
        """
        args_preview = self.args_json or ""
        if len(args_preview) > 40:
            args_preview = args_preview[:40] + "..."
        return (
            f"JobRecord(id={self.id!r}, function_ref={self.function_ref!r}, "
            f"status={self.status!r}, args_json={args_preview!r})"
        )


class RecurringJobRecord(SQLModel, table=True):
    __tablename__ = "_parbaked_jobs_recurring"

    recurring_key: str = Field(primary_key=True, max_length=256)
    function_ref: str
    schedule: str
    policy_json: str
    paused: bool = False
    next_run_at: datetime | None = None
    last_run_at: datetime | None = None
    updated_at: datetime = Field(default_factory=_utcnow)


class WorkerHeartbeat(SQLModel, table=True):
    __tablename__ = "_parbaked_worker_heartbeat"

    id: int = Field(default=1, primary_key=True)
    worker_last_polled_at: datetime = Field(default_factory=_utcnow, nullable=False)
    poll_interval_seconds: float = Field(default=2.0, nullable=False)
    worker_pid: int | None = Field(default=None, nullable=True)


def get_worker_heartbeat(session: Session) -> dict[str, Any] | None:
    """Return the latest worker heartbeat row, or ``None`` if absent/unreadable."""
    try:
        row = session.execute(
            text(
                "SELECT worker_last_polled_at, poll_interval_seconds, worker_pid "
                "FROM _parbaked_worker_heartbeat WHERE id = 1"
            )
        ).first()
    except Exception:  # noqa: BLE001 — table may not exist on unmigrated test DB
        return None
    if row is None or not row[0]:
        return None
    raw_ts, poll_interval, worker_pid = row[0], row[1], row[2]
    if isinstance(raw_ts, datetime):
        polled_at = _as_utc(raw_ts)
    elif isinstance(raw_ts, str):
        try:
            polled_at = _as_utc(datetime.fromisoformat(raw_ts))
        except ValueError:
            return None
    else:
        return None
    try:
        parsed_interval = float(poll_interval) if poll_interval is not None else None
        if parsed_interval is not None and not math.isfinite(parsed_interval):
            parsed_interval = None
    except (TypeError, ValueError):
        parsed_interval = None
    try:
        parsed_pid = int(worker_pid) if worker_pid is not None else None
    except (TypeError, ValueError):
        parsed_pid = None
    return {
        "worker_last_polled_at": polled_at,
        "poll_interval_seconds": parsed_interval,
        "worker_pid": parsed_pid,
    }


_ACTIVE_EXECUTING_WORKERS_LOCK = threading.Lock()
_ACTIVE_EXECUTING_WORKERS: set[tuple[str, threading.Thread]] = set()


def has_live_executing_worker(engine_url: str) -> bool:
    """Return True if an in-process worker thread is actively executing a job for ``engine_url``."""
    with _ACTIVE_EXECUTING_WORKERS_LOCK:
        return any(
            url == engine_url and thread.is_alive() for url, thread in _ACTIVE_EXECUTING_WORKERS
        )


# ---------------------------------------------------------------- registry


#: Dotted-path → callable. Populated by :func:`register` at import time;
#: read by the worker at pickup time. Module-level singleton because
#: parbaked is single-instance — see ``AGENTS.md`` → "Single-instance
#: contract."
_REGISTRY: dict[str, Callable[..., Any]] = {}
_RECURRING_REGISTRY: dict[str, tuple[str, JobPolicy]] = {}


def clear_registry() -> None:
    _REGISTRY.clear()
    _RECURRING_REGISTRY.clear()


def _recurring_key(path: str) -> str:
    module, sep, suffix = path.partition(".")
    if sep and module.startswith("parbaked_routes_"):
        return f"parbaked_routes.{suffix}"
    return path


def _resolve_registered_function(function_ref: str) -> Callable[..., Any] | None:
    """Look up ``function_ref`` in ``_REGISTRY``, with a backwards-compatible
    fallback for legacy ``parbaked_routes.<module>.<func>`` refs persisted
    before route-module isolation (#802)."""
    fn = _REGISTRY.get(function_ref)
    if fn is not None:
        return fn
    legacy_prefix = "parbaked_routes."
    if function_ref.startswith(legacy_prefix):
        suffix = "." + function_ref[len(legacy_prefix) :]
        matches = [
            registered_fn
            for key, registered_fn in _REGISTRY.items()
            if key.startswith("parbaked_routes_")
            and key.endswith(suffix)
            and "." not in key[: -len(suffix)]
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def _dotted_path(fn: Callable[..., Any]) -> str:
    """Return the canonical ``<module>.<qualname>`` for ``fn``.

    Centralised so :func:`register` and :func:`enqueue` can't drift —
    if they computed the path independently and disagreed about
    edge cases (``__qualname__`` on a closure, an unset ``__module__``)
    the registry lookup at worker pickup time would silently miss.
    """
    module = getattr(fn, "__module__", None)
    qualname = getattr(fn, "__qualname__", None)
    if not module or not qualname:
        raise TypeError(
            f"register() requires a function with __module__ and __qualname__; "
            f"got {fn!r} (module={module!r}, qualname={qualname!r}). "
            "Lambdas and partials don't carry the metadata we need to resolve "
            "the function back from a JobRecord row."
        )
    return f"{module}.{qualname}"


#: Module name parbaked imports the consumer's ``hooks.py`` under. Mirrors
#: the ``module_name`` literal in :func:`parbaked.runtime._autoload_consumer_hooks`;
#: kept here as a module-level constant so :func:`_canonicalise_dotted_path`
#: doesn't have to reach into the runtime module to know the autoload name.
_AUTOLOADED_HOOKS_MODULE = "parbaked_consumer_hooks"


def _canonicalise_dotted_path(fn: Callable[..., Any]) -> str:
    """Return the canonical dotted path, fixing up the script-bootstrap trap (#10).

    The trap:

    1. The HTTP path autoloads the consumer's ``hooks.py`` as the module
       ``parbaked_consumer_hooks`` (see
       :func:`parbaked.runtime._autoload_consumer_hooks`).
    2. A user's ad-hoc script then does ``import hooks; enqueue(hooks.fn, ...)``.
       In the script's process Python imports the same file as a fresh
       ``hooks`` module, so ``fn.__module__`` is ``hooks`` rather than
       ``parbaked_consumer_hooks``.
    3. The naive :func:`_dotted_path` records ``hooks.fn``. The worker
       autoloads ``parbaked_consumer_hooks`` and never finds ``hooks.fn``
       in its registry, so the row flips to ``failed`` silently — direct
       hit on parbaked's "agent-native" positioning.

    The fix: when the raw module name is ``hooks`` AND the autoloaded
    ``parbaked_consumer_hooks`` module exposes a callable with the same
    qualname loaded from the same source file, canonicalise the dotted
    path to ``parbaked_consumer_hooks.<qualname>`` so the worker resolves
    it from the autoload registry.

    Why not a plain ``is`` identity check: when Python imports the same
    file under two different module names (here, ``hooks`` and
    ``parbaked_consumer_hooks``), it compiles the source into TWO distinct
    function objects with distinct ``__code__`` identities. The robust
    aliasing test is the underlying source file — both copies were
    compiled from the same physical file, so a device+inode comparison
    on ``__code__.co_filename`` will agree. A name collision between an
    unrelated module and the consumer's ``hooks.py`` is implausible
    enough (the qualname AND the source file would have to match), and
    the alternative is leaving the user with a silent ``failed`` row.

    Why ``os.path.samefile`` and not string equality on ``co_filename``:
    on case-insensitive filesystems (macOS APFS, Windows NTFS) the
    recorded ``co_filename`` reflects the path *as the import statement
    saw it* — so an entry on ``sys.path`` whose casing differs from
    ``os.getcwd()`` (commonly when shell completions or symlinks alter
    one but not the other) yields two distinct path strings for the
    same on-disk file. Pre-a32 string equality silently missed the
    alias on those filesystems — which, since parbaked's primary
    vibe-coding target is macOS (per ``project_parbaked_agent_native``),
    re-opened the very silent-failure trap PR #859 was supposed to
    close. ``os.path.samefile`` compares ``(st_dev, st_ino)`` and is
    immune to case-folding. Empirical: ``Path.resolve()`` was NOT
    sufficient on APFS (TESTER subagent verified during a31 Phase 2F).

    See: PR #859 (original fix), TESTER a31 Phase 2F finding (silent
    no-op on case-insensitive filesystems), Sam directive 2026-05-25.

    Per Sam's 2026-05-25 directive: "refuse unknown ``_dotted_path`` at
    enqueue time AND canonicalise to the autoload module name. Surface the
    mismatch immediately, don't silently mark ``failed``."
    """
    raw = _dotted_path(fn)
    module_name = getattr(fn, "__module__", None)
    qualname = getattr(fn, "__qualname__", None)
    if module_name != "hooks" or not qualname:
        return raw
    autoloaded = sys.modules.get(_AUTOLOADED_HOOKS_MODULE)
    if autoloaded is None:
        return raw
    # Walk the qualname (handles nested cases like ``Outer.inner``); only
    # rewrite when every step resolves AND the leaf shares the same source
    # file as ``fn`` (proves the two import paths are aliasing the same
    # ``hooks.py``).
    candidate: Any = autoloaded
    for part in qualname.split("."):
        candidate = getattr(candidate, part, None)
        if candidate is None:
            return raw
    fn_filename = getattr(getattr(fn, "__code__", None), "co_filename", None)
    cand_filename = getattr(getattr(candidate, "__code__", None), "co_filename", None)
    if (
        fn_filename is not None
        and cand_filename is not None
        and _same_source_file(fn_filename, cand_filename)
    ):
        return f"{_AUTOLOADED_HOOKS_MODULE}.{qualname}"
    return raw


def _same_source_file(a: str, b: str) -> bool:
    """Return True iff ``a`` and ``b`` point at the same on-disk file.

    Uses :func:`os.path.samefile` (device + inode equality) so the test
    is immune to case-folding on macOS APFS and Windows NTFS — the
    silent-failure trap TESTER's a31 Phase 2F surfaced against PR #859.
    See :func:`_canonicalise_dotted_path` for the full rationale.

    Falls back to string equality (the pre-a32 behaviour) when
    ``samefile`` can't ``stat`` either path — rare but possible if the
    source was deleted between import time and enqueue time. The
    fallback preserves cross-platform correctness on case-sensitive
    filesystems where string equality is already sufficient.
    """
    try:
        return os.path.samefile(a, b)
    except (OSError, FileNotFoundError):
        # ``samefile`` raises if either side can't be ``stat``-ed (file
        # deleted, permission denied, etc.). Fall back to the pre-a32
        # string comparison rather than refusing the canonicalisation —
        # better to occasionally miss a case-folded alias than to
        # regress the cross-platform path PR #859 already shipped.
        return a == b


#: Attribute name the policy is stashed under on the decorated function.
#: Underscored prefix so it doesn't collide with caller-defined dunder /
#: attribute names — the registry is internal and this isn't part of
#: the consumer-facing surface.
_POLICY_ATTR = "__parbaked_policy__"


def register(
    fn: Callable[..., Any] | None = None,
    /,
    *,
    max_attempts: int = 3,
    backoff: BackoffMode = "exponential",
    backoff_base: int = 2,
    timeout: int | None = None,
    cron: str | None = None,
    every: str | None = None,
    at: str | None = None,
) -> Any:
    """Register ``fn`` so the worker can resolve it from a JobRecord row.

    Polymorphic — works as ``@register`` (bare) or
    ``@register(max_attempts=5, backoff="linear", timeout=30)``
    (parameterised). The standard Python idiom: dispatch on whether
    the first positional arg is callable.

    Bare usage (back-compat with a3 / a4)::

        @register
        def send_followup(email: str, subject: str) -> None:
            ...

    Parameterised usage (a5 / #447)::

        @register(max_attempts=5, backoff="linear", timeout=30)
        def send_followup(email: str, subject: str) -> None:
            ...

    The function is recorded under ``<module>.<qualname>``. The
    :func:`enqueue` call writes that dotted path into the row, and the
    worker reads it back and calls into ``_REGISTRY[path]`` at pickup
    time.

    Policy is stashed on the function object itself
    (``fn.__parbaked_policy__``) so :func:`enqueue` can read it and
    snapshot into ``JobRecord.policy_json`` at enqueue time. The worker
    then reads from the row, not from the live decoration — so a
    consumer that re-decorates with different parameters between
    enqueue and pickup does NOT retroactively re-tune in-flight rows.

    Idempotent: re-registering the same path is a no-op for the
    registry lookup. This matters because :mod:`parbaked.runtime` may
    re-import a consumer module in test scenarios that boot multiple
    parbaked apps in one process — raising on duplicate registration
    would make the second boot fail for no good reason. Note that
    re-decorating DOES overwrite the policy attribute on the function
    object — the most-recent decoration wins for any FUTURE enqueue,
    which matches the user's mental model ("the decorator on the
    function is what I see"). Already-enqueued rows are protected by
    the snapshot semantic.

    Returns ``fn`` unchanged so the decorated function is still
    callable directly (useful for unit tests that exercise the
    function body without going through the queue).

    A recurring job takes no arguments and uses either a five-field
    UTC ``cron`` expression or an ``every`` interval/calendar schedule.
    ``at`` optionally specifies the UTC time for a calendar schedule.
    Recurring jobs cannot be manually enqueued.

    Validation (#475 (2)): ``max_attempts < 1`` and ``backoff_base <= 0``
    raise :class:`ValueError` at decoration time via
    :meth:`JobPolicy.__post_init__`. Catching the typo at module import
    is far more debuggable than discovering at runtime that a row sat
    in ``pending`` forever because its ``max_attempts=0`` policy made
    every pickup ineligible.

    Timeout-bearing jobs normally run in a separate process. Timing out does
    not undo side effects the job already completed. Design jobs to be
    idempotent if an operator retries them after a timeout. Use importable
    functions and picklable email transports for portability. Jobs that
    cannot spawn fall back to fork, or to a thread that cannot be stopped
    if fork is unavailable. In-memory SQLite jobs also use a thread so
    they can access the same database as the worker.
    """
    schedule = parse_schedule(cron, every, at)
    policy = JobPolicy(
        max_attempts=max_attempts,
        backoff=backoff,
        backoff_base=backoff_base,
        timeout=timeout,
    )

    def _wrap(target: Callable[..., Any]) -> Callable[..., Any]:
        if not callable(target):
            raise TypeError(f"register() requires a callable; got {type(target).__name__}.")
        path = _dotted_path(target)
        if schedule is not None:
            if inspect.iscoroutinefunction(target) or inspect.isasyncgenfunction(target):
                raise ValueError("recurring jobs must be synchronous functions")
            try:
                inspect.signature(target).bind()
            except (TypeError, ValueError) as exc:
                raise ValueError("recurring jobs must be callable without arguments") from exc
            if len(_recurring_key(path)) > 256:
                raise ValueError("recurring job function path must be at most 256 characters")
            _RECURRING_REGISTRY[path] = (schedule, policy)
        else:
            _RECURRING_REGISTRY.pop(path, None)
        # Policy is set on every decoration — the latest decoration wins
        # for future enqueues. Already-enqueued rows keep their snapshot.
        # Builtins / C-implemented callables can refuse attribute writes;
        # the registry still records them and enqueue falls back to the
        # default policy via :func:`_policy_for`.
        with contextlib.suppress(AttributeError, TypeError):
            setattr(target, _POLICY_ATTR, policy)
        existing = _REGISTRY.get(path)
        if existing is None:
            _REGISTRY[path] = target
        # Idempotent: re-registering the exact same path is a no-op for
        # the registry even when the function object differs (e.g.
        # module re-import handed us a fresh callable for the same
        # source). The first registration wins for resolution; the
        # latest decoration's policy wins for the next enqueue.
        return target

    if fn is not None:
        # Bare ``@register`` — ``fn`` is the function being decorated.
        return _wrap(fn)
    # Parameterised ``@register(...)`` — return the decorator factory.
    return _wrap


def _policy_for(fn: Callable[..., Any]) -> JobPolicy:
    """Return the :class:`JobPolicy` stashed on ``fn`` by :func:`register`.

    Falls back to the default policy if the attribute isn't present —
    which happens when a builtin / C-implemented callable refused the
    attribute set in :func:`register`, or when a test constructs a
    function object outside the decorator path. The default matches the
    a3 hardcoded behaviour exactly so the fallback is a behavioural
    no-op.
    """
    stored = getattr(fn, _POLICY_ATTR, None)
    if isinstance(stored, JobPolicy):
        return stored
    return JobPolicy()


#: Statuses where an existing row with a matching ``idempotency_key``
#: deduplicates a new ``enqueue`` call. ``failed`` and ``cancelled`` are
#: deliberately absent — the spec is explicit that idempotency keys
#: don't immortalise failures; an operator who fixed the underlying
#: cause should be able to re-enqueue under the same key and get a
#: fresh row.
_IDEMPOTENT_STATUSES = frozenset({"pending", "running", "done"})


class _JobTimeoutError(Exception):
    """Distinguish non-retryable timeouts from raised job exceptions."""

    def __init__(self, function_ref: str, timeout: float) -> None:
        super().__init__(f"{function_ref!r} timed out after {timeout}s (non-retryable)")


class _JobProcessError(Exception):
    def __repr__(self) -> str:
        return str(self)


class _JobInterruptedError(Exception):
    """Report whether a shutdown-interrupted job may have run."""

    def __init__(
        self, function_started: c_ubyte | None = None, *, before_launch: bool = False
    ) -> None:
        self.function_started = function_started
        self.before_launch = before_launch


def _run_job_process(
    fn: Callable[..., Any],
    kwargs: dict[str, Any],
    sender: Connection,
    database_url: str | None,
    deadline: float,
    job_services: bytes | None = None,
    function_started: c_ubyte | None = None,
) -> None:
    from parbaked.app import _install_sqlite_fk_pragma
    from parbaked.runtime import _cli_active_scope

    def watch_parent() -> None:
        parent = multiprocessing.parent_process()
        remaining = max(0.0, deadline + 1 - time.monotonic())
        if parent is None:
            threading.Event().wait(remaining)
        else:
            parent.join(remaining)
        os._exit(1)

    def invoke() -> None:
        if function_started is not None:
            function_started.value = 1
        fn(**kwargs)

    threading.Thread(target=watch_parent, daemon=True).start()
    with sender:
        engine = None
        try:
            if database_url is None:
                invoke()
            else:
                engine = create_engine(database_url)
                _install_sqlite_fk_pragma(engine)
                services = pickle.loads(job_services) if job_services is not None else None
                with _cli_active_scope(engine, replace_engine=True, job_services=services):
                    invoke()
        except BaseException as exc:  # noqa: BLE001 — report consumer failures to the worker
            # Keep the payload within pipe capacity while the parent joins.
            sender.send_bytes(b"!" + repr(exc)[:500].encode("utf-8", errors="replace"))
        else:
            sender.send_bytes(b"")
        finally:
            if engine is not None:
                engine.dispose()


def enqueue(
    fn: Callable[..., Any],
    /,
    *,
    run_after: datetime | None = None,
    idempotency_key: str | None = None,
    **kwargs: Any,
) -> JobRecord:
    """Write a ``JobRecord(status='pending')`` for ``fn`` with ``kwargs``.

    Returns the persisted ``JobRecord`` so the caller can read its
    ``id`` (useful for logging "enqueued job <N>").

    ``fn`` must have been :func:`register`'d already — we look it up
    in the registry to validate the dotted path round-trips. Catching
    the typo at enqueue time (instead of at the worker's pickup) means
    the consumer's route handler is the surface that surfaces the
    error, which is the right place for it.

    ``kwargs`` must be JSON-encodable. ``json.dumps`` enforces this
    at enqueue time so a non-serialisable kwarg (a SQLModel instance,
    a datetime object, a class — anything not in JSON's value set)
    is caught at the route handler that called ``enqueue``, not
    several seconds later inside the worker thread where the failure
    would be invisible without grepping the log.

    ``run_after`` (added in #446) optionally defers pickup until
    wall-clock has passed that instant — the spec's scheduling recipe::

        from datetime import datetime, timedelta, UTC
        enqueue(send_followup,
                email=user.email,
                run_after=datetime.now(UTC) + timedelta(hours=1))

    A ``None`` value (the default) keeps the a3 "run as soon as
    possible" semantic so callers from a3 stay back-compat without any
    change. ``run_after`` is keyword-only so a future positional
    addition can't collide with a consumer's kwarg named ``run_after``.

    ``idempotency_key`` (added in #447) is an operator-supplied dedupe
    key. When set, :func:`enqueue` first checks for an existing row
    with the same ``function_ref`` AND ``idempotency_key`` whose status
    is one of ``pending`` / ``running`` / ``done``. If such a row
    exists, the call is a no-op and the existing :class:`JobRecord` is
    returned — same id, same args_json, no duplicate write. Failed and
    cancelled rows do NOT count as dedupe matches (the spec is
    explicit: keys don't immortalise failures; an operator who fixed
    the upstream may legitimately want to re-run under the same key).

    **The empty string is treated as no-key** (#475 (3)). Consumers who
    write ``enqueue(fn, idempotency_key=request.json.get("key", ""))``
    would otherwise foot-gun themselves into deduping every empty-key
    call into a single row. ``idempotency_key=""`` and
    ``idempotency_key=None`` are equivalent: both write a fresh row on
    every call. Pass a meaningful key or pass ``None``::

        # Welcome email — one per user no matter how many times we
        # accidentally re-trigger:
        enqueue(send_welcome, user_id=user.id,
                idempotency_key=f"welcome-{user.id}")

        # Webhook fanout — one per order regardless of webhook retries:
        enqueue(fanout_order, order_id=order.id,
                idempotency_key=f"order-{order.id}")

        # Periodic housekeeping — one per cron tick (replayable cron):
        enqueue(housekeeping_sweep,
                idempotency_key=f"housekeeping-{date.today().isoformat()}")

    The lookup + insert is protected by a partial UNIQUE index on
    ``(function_ref, idempotency_key) WHERE status IN ('pending',
    'running', 'done')`` (migration ``_009``, #475 (1)). A naive
    SELECT-then-INSERT is racy even on a single-instance deploy: two
    FastAPI request handlers (or a route plus a ``BackgroundTasks``
    enqueue) can both miss the SELECT and both INSERT before either
    commits. The constraint guarantees only one of the racing INSERTs
    wins; the loser catches ``IntegrityError`` and re-runs the lookup
    to observe the winning row. parbaked is single-instance so this
    matters mostly under the in-process concurrent-enqueue case (two
    threads), but the constraint also covers any future multi-writer
    scenario without us re-thinking the contract.

    If a new job would exceed the configured pending limit, raise
    :class:`QueueFullError`. Idempotency hits do not consume capacity,
    and a limit of zero disables the check.

    The function's policy (set by ``@register(max_attempts=...,
    backoff=...)``) is snapshotted into ``JobRecord.policy_json`` at
    enqueue time. The worker reads from the row, NOT from the live
    decoration — so changing ``@register`` between enqueue and pickup
    does not retroactively re-tune in-flight rows. This is the spec's
    explicit requirement for the policy-snapshot semantic.

    Requires :func:`parbaked.runtime._get_active` — i.e. there must be
    a live parbaked instance whose engine we can write through.
    Outside ``create_app()`` (e.g. ad-hoc scripts), pass the engine
    explicitly via :func:`enqueue_with_engine` (not yet implemented;
    file an issue if you need it).

    **Script-bootstrap canonicalisation + refusal (#10, v1.4.0a31).**
    Two complementary guards stop the silent-failed-row family. The
    trap: an ad-hoc script that does ``import hooks; enqueue(hooks.fn,
    ...)`` records ``function_ref="hooks.fn"`` because that's what
    ``fn.__module__`` says — but the worker autoloads the same file as
    the module ``parbaked_consumer_hooks`` and only knows the function
    by *that* name, so the row would flip to ``failed`` silently.

    - **Canonicalise**: if ``fn.__module__`` is ``hooks`` and
      :mod:`parbaked.runtime` has autoloaded the same source file as
      ``parbaked_consumer_hooks`` (proved by matching
      ``__code__.co_filename``), the recorded ``function_ref`` is
      rewritten to ``parbaked_consumer_hooks.<qualname>`` so the worker
      resolves it from the autoload registry.
    - **Refuse unregistered ``hooks.*`` paths**: if canonicalisation
      can't aliases-prove a match (e.g. the script imported ``hooks``
      before ``create_app`` autoloaded ``parbaked_consumer_hooks``),
      :func:`enqueue` raises :class:`LookupError` with a message that
      names the autoload convention so the consumer can fix the import
      shape immediately. Surfacing the mismatch at the enqueue call
      site beats letting the row silently flip to ``failed`` later. Per
      Sam's 2026-05-25 directive: "refuse unknown ``_dotted_path`` at
      enqueue time AND canonicalise to the autoload module name.
      Surface the mismatch immediately, don't silently mark ``failed``."
    """
    # #10: canonicalise before the registry lookup. An ad-hoc script that
    # does ``import hooks; enqueue(hooks.fn, ...)`` records
    # ``hooks.fn`` — but the HTTP/worker process autoloads the same file
    # as ``parbaked_consumer_hooks``, so the worker never finds
    # ``hooks.fn`` and the row flips to ``failed`` silently. Rewrite to
    # the canonical autoload name when we can prove (by identity) that
    # the two import paths are aliasing the same function object.
    raw_path = _dotted_path(fn)
    path = _canonicalise_dotted_path(fn)
    if path in _RECURRING_REGISTRY or raw_path in _RECURRING_REGISTRY:
        raise ValueError(f"recurring job {path!r} cannot be manually enqueued")
    if path != raw_path:
        logger.debug(
            "enqueue canonicalised %r -> %r (autoloaded hooks module alias)",
            raw_path,
            path,
        )
    if path not in _REGISTRY:
        # #10: refuse unknown ``_dotted_path`` at enqueue time. Pre-fix,
        # the script-bootstrap pattern (``import hooks;
        # enqueue(hooks.fn, ...)`` from an ad-hoc script that ALSO calls
        # ``create_app``) silently wrote a row whose ``function_ref`` was
        # ``hooks.fn``, but the worker only has ``parbaked_consumer_hooks.fn``
        # in its registry; the row flipped to ``failed`` with no breadcrumb.
        # Canonicalisation above handles the aliasing case; this guard
        # catches the *other* shapes (an explicit ``import hooks`` where
        # autoload hasn't run yet in the same process, a renamed function,
        # a typo) and surfaces them at the consumer's enqueue call site.
        # The error message names the autoload convention so an AI agent
        # reading the trace can fix the import shape immediately.
        if path.startswith("hooks."):
            raise LookupError(
                f"{path!r} is not registered. parbaked autoloads your "
                f"project's ``hooks.py`` as the module "
                f"``{_AUTOLOADED_HOOKS_MODULE}``; if you imported the file "
                f"directly as ``import hooks`` from a script, the dotted "
                f"path won't match what the worker resolves. Either call "
                f"enqueue from inside a lifecycle hook (``on_signup``, "
                f"etc.) where the autoload registers the function under "
                f"its canonical name, or import the autoloaded module via "
                f"``from {_AUTOLOADED_HOOKS_MODULE} import ...`` before "
                f"enqueueing."
            )
        raise LookupError(
            f"{path!r} is not registered. Decorate the function with "
            "``@parbaked.queue.register`` before calling ``enqueue()`` so "
            "the worker can resolve it back from the row."
        )
    # json.dumps validates at enqueue time — a TypeError here is the
    # picklable-args check the issue spec calls for. The traceback
    # points at the consumer's call site rather than the worker
    # thread's pickup, which is far more debuggable.
    try:
        args_json = json.dumps(kwargs)
    except TypeError as exc:
        raise TypeError(
            f"enqueue({path}, ...) got non-JSON-encodable kwargs: {exc}. "
            "The durable queue serialises kwargs as JSON so they survive a "
            "process restart — only str/int/float/bool/None/list/dict allowed."
        ) from exc

    # Snapshot the function's current policy. The worker reads from the
    # row, not from this function's ``__parbaked_policy__``, so a future
    # re-decoration with different parameters CANNOT retroactively
    # re-tune this row.
    policy = _policy_for(fn)
    policy_json = policy.to_json()

    # Late import to avoid the queue module importing runtime at module
    # load time (runtime imports queue from create_app — circular).
    from parbaked.runtime import _get_active

    # #475 (3): treat empty string as no-key. A consumer who writes
    # ``enqueue(fn, idempotency_key=request.json.get("key", ""))`` would
    # otherwise dedupe every empty-key call into a single row. Normalise
    # to ``None`` here so the persisted column is NULL — which is what
    # the partial UNIQUE index in ``_009`` excludes via ``WHERE
    # idempotency_key IS NOT NULL``. Doing the normalisation once at
    # the top of ``enqueue`` keeps every downstream condition
    # (``if idempotency_key:`` below, the row write, the log line)
    # consistent without each one having to reproduce the truthy check.
    if not idempotency_key:
        idempotency_key = None

    pb = _get_active()
    config = getattr(pb, "config", None)
    max_pending = (config if config is not None else ParbakedConfig()).queue_max_pending
    lock_capacity = max_pending > 0 and pb.engine.dialect.name == "sqlite"
    if lock_capacity and idempotency_key is not None:
        with Session(pb.engine) as read_session:
            existing = _lookup_idempotent_row(read_session, path, idempotency_key)
            if existing is not None:
                return existing

    with Session(pb.engine) as session:
        if lock_capacity:
            # Acquire SQLite's write lock before reading, even when the driver
            # already opened a deferred transaction.
            session.connection().exec_driver_sql("UPDATE _parbaked_jobs SET id = id WHERE 0")
        # Idempotency dedupe — look up before inserting. The lookup
        # window is "pending OR running OR done"; failed/cancelled rows
        # are deliberately excluded so an operator can re-enqueue under
        # the same key after fixing the underlying issue. The partial
        # UNIQUE index from ``_009`` matches the same predicate set, so
        # the DB-level constraint and this Python-level check agree on
        # the dedupe window by construction.
        if idempotency_key is not None:
            existing = _lookup_idempotent_row(session, path, idempotency_key)
            if existing is not None:
                logger.debug(
                    "enqueue dedupe hit: job %s (%s, key=%r) already %s",
                    existing.id,
                    path,
                    idempotency_key,
                    existing.status,
                )
                return existing

        _check_pending_capacity(session, max_pending, replace_future_at=_utcnow())

        job = JobRecord(
            function_ref=path,
            args_json=args_json,
            run_after=run_after,
            policy_json=policy_json,
            idempotency_key=idempotency_key,
        )
        session.add(job)
        try:
            session.commit()
        except IntegrityError:
            # #475 (1): the partial UNIQUE index from migration ``_009``
            # raised — a concurrent enqueue with the same
            # ``(function_ref, idempotency_key)`` won the race and
            # inserted between our SELECT (above) and our INSERT (just
            # now). Roll back, re-run the dedupe lookup, and return
            # whatever the winning row is. If the lookup STILL misses
            # something is genuinely wrong (the IntegrityError wasn't a
            # dedupe race — a real DB constraint violation we don't
            # understand), so re-raise rather than papering over it.
            session.rollback()
            if idempotency_key is None:
                # We can only end up here if a non-idempotency
                # constraint failed (the partial unique index excludes
                # NULL keys). Re-raise so the operator sees the real
                # error.
                raise
            existing = _lookup_idempotent_row(session, path, idempotency_key)
            if existing is None:
                # The constraint fired but the lookup misses — the
                # winning row must be in a status we don't dedupe
                # against (failed/cancelled — unlikely given the
                # partial-index predicate matches our SELECT, but
                # belt-and-braces). Re-raise so the caller sees the
                # underlying IntegrityError rather than getting a
                # silent retry forever.
                raise
            logger.info(
                "enqueue race resolved via UNIQUE constraint: job %s "
                "(%s, key=%r) won; the loser observed the winner.",
                existing.id,
                path,
                idempotency_key,
            )
            return existing
        session.refresh(job)
    logger.debug(
        "enqueued job %s (%s)%s%s",
        job.id,
        path,
        f" run_after={run_after.isoformat()}" if run_after else "",
        f" idempotency_key={idempotency_key!r}" if idempotency_key else "",
    )
    return job


def _lookup_idempotent_row(
    session: Session,
    function_ref: str,
    idempotency_key: str,
    *,
    legacy_compatible: bool = False,
) -> JobRecord | None:
    """Run the idempotency dedupe SELECT and return the row (expunged).

    The read-only fast path, write transaction, and recovery from a
    partial UNIQUE constraint violation all use the same status
    predicate and ordering.

    The returned row is fully loaded (every column the caller might
    project read while the session was open) and expunged from the
    session so the caller can read attributes after the session closes
    without ``DetachedInstanceError``. Mirrors the discipline in
    :meth:`JobWorker._pick_eligible_job`.
    """
    query = (
        select(JobRecord)
        .where(JobRecord.function_ref == function_ref)
        .where(JobRecord.idempotency_key == idempotency_key)
        .where(JobRecord.status.in_(list(_IDEMPOTENT_STATUSES)))  # type: ignore[attr-defined]
        .order_by(JobRecord.enqueued_at)
        .limit(1)
    )
    if legacy_compatible:
        existing = next(iter(_load_job_records(session, query)), None)
    else:
        existing = session.exec(query).first()
    if existing is None:
        return None
    # Force every column the projection might read to load while the
    # session is open. Mirrors :meth:`JobWorker._pick_eligible_job`.
    _ = (
        existing.id,
        existing.function_ref,
        existing.args_json,
        existing.status,
        existing.attempts,
        existing.last_error,
        existing.enqueued_at,
        existing.started_at,
        existing.completed_at,
        existing.run_after,
        existing.policy_json,
        existing.idempotency_key,
    )
    session.expunge(existing)
    return existing


# ---------------------------------------------------------------- projection


def _record_to_dict(job: JobRecord) -> dict[str, Any]:
    """Project a :class:`JobRecord` row into the CLI/MCP shared shape.

    Shared between ``parbaked jobs list --json``'s envelope and the
    MCP ``tool_jobs_list``'s envelope so the two surfaces can't drift —
    same field names, same value types, byte-for-byte interchangeable.

    Timestamps are emitted as ISO 8601 strings (or ``None``); JSON
    consumers parse those without a custom decoder. ``args_json``
    stays as the raw string the row stored — the consumer's job to
    ``json.loads`` it if they want the structured form.

    #1005: every timestamp is coerced through :func:`_as_utc` before
    ``isoformat`` so the emitted form is uniformly tz-aware
    (``+00:00``). The stored text varies by write path — ORM writes
    (``enqueued_at`` default, ``completed_at`` assignments) go through
    SQLAlchemy's sqlite DATETIME bind processor which STRIPS the
    offset, while the worker's raw ``conn.execute`` claim write
    (``started_at``) hits the sqlite3 driver adapter which KEEPS it —
    so a single record used to mix naive and aware strings. The queue
    is documented UTC-only on both ends; normalizing at this shared
    projection fixes both CLI ``--json`` and MCP at once without
    touching stored rows.
    """
    return {
        "id": job.id,
        "function_ref": job.function_ref,
        "args_json": job.args_json,
        "status": job.status,
        "attempts": job.attempts,
        "last_error": job.last_error,
        "enqueued_at": _as_utc(job.enqueued_at).isoformat() if job.enqueued_at else None,
        "started_at": _as_utc(job.started_at).isoformat() if job.started_at else None,
        "completed_at": (_as_utc(job.completed_at).isoformat() if job.completed_at else None),
        # Added in #446 alongside the scheduling work — emitted last
        # so existing consumers that read the dict positionally (none
        # ship today, but the discipline is cheap) aren't disturbed by
        # the column add.
        "run_after": _as_utc(job.run_after).isoformat() if job.run_after else None,
        # Added in #447 (a5). Same discipline as ``run_after`` above —
        # append at the end so positional consumers stay happy. The
        # ``policy_json`` field is the raw JSON string from the row;
        # consumers that want the structured form do
        # ``JobPolicy.from_json(out["policy_json"])`` themselves.
        "policy_json": job.policy_json,
        "idempotency_key": job.idempotency_key,
        "recurring_key": job.recurring_key,
    }


def _job_record_options(session: Session) -> tuple:
    db = inspect_db(session.connection())
    if db.has_table(JobRecord.__tablename__) and not any(
        col["name"] == "recurring_key" for col in db.get_columns(JobRecord.__tablename__)
    ):
        return (defer(JobRecord.recurring_key),)
    return ()


def _load_job_records(session: Session, query) -> list[JobRecord]:
    options = _job_record_options(session)
    rows = list(session.exec(query.options(*options)))
    if options:
        for row in rows:
            set_committed_value(row, "recurring_key", None)
    return rows


def _get_operator_job(session: Session, job_id: int) -> JobRecord | None:
    options = _job_record_options(session)
    row = session.get(JobRecord, job_id, options=options)
    if row is not None and options:
        set_committed_value(row, "recurring_key", None)
    return row


def _recurring_to_dict(record: RecurringJobRecord) -> dict[str, Any]:
    return {
        "recurring_key": record.recurring_key,
        "function_ref": record.function_ref,
        "schedule": record.schedule,
        "paused": record.paused,
        "next_run_at": _as_utc(record.next_run_at).isoformat() if record.next_run_at else None,
        "last_run_at": _as_utc(record.last_run_at).isoformat() if record.last_run_at else None,
    }


def list_recurring_jobs(session: Session) -> list[dict[str, Any]]:
    rows = session.exec(
        select(RecurringJobRecord)
        .where(RecurringJobRecord.function_ref != "")
        .order_by(RecurringJobRecord.recurring_key)
    )
    return [_recurring_to_dict(row) for row in rows]


def _active_recurring_run(session: Session, key: str) -> bool:
    query = (
        select(JobRecord.id)
        .where(JobRecord.recurring_key == key, JobRecord.status.in_(("pending", "running")))
        .limit(1)
    )
    return session.exec(query).first() is not None


def _check_pending_capacity(
    session: Session, max_pending: int, *, replace_future_at: datetime | None = None
) -> None:
    if not max_pending:
        return
    pending = session.exec(
        select(func.count()).select_from(JobRecord).where(JobRecord.status == "pending")
    ).one()
    if pending < max_pending:
        return
    if pending == max_pending and replace_future_at is not None:
        reservations = session.exec(
            select(JobRecord.id, JobRecord.run_after).where(
                JobRecord.status == "pending",
                JobRecord.recurring_key.is_not(None),
                JobRecord.run_after.is_not(None),
            )
        )
        latest = _as_utc(replace_future_at)
        replacement_id = None
        for job_id, run_after in reservations:
            run_at = _as_utc(run_after)
            if run_at > latest:
                latest, replacement_id = run_at, job_id
        if replacement_id is not None:
            session.execute(delete(JobRecord).where(JobRecord.id == replacement_id))
            return
    raise QueueFullError(f"Queue has {pending} pending jobs (limit: {max_pending})")


def _schedule_recurring(
    session: Session,
    record: RecurringJobRecord,
    now: datetime,
    *,
    max_pending: int,
    keep_next: bool = False,
) -> None:
    if record.paused or _active_recurring_run(session, record.recurring_key):
        return
    if not keep_next or record.next_run_at is None:
        record.next_run_at = next_run(record.schedule, now)
    _check_pending_capacity(
        session,
        max_pending,
        replace_future_at=now if _as_utc(record.next_run_at) <= _as_utc(now) else None,
    )
    session.add(
        JobRecord(
            function_ref=record.function_ref,
            args_json="{}",
            run_after=record.next_run_at,
            enqueued_at=now,
            policy_json=record.policy_json,
            recurring_key=record.recurring_key,
        )
    )


def _cancel_pending_recurring(session: Session, key: str, now: datetime) -> None:
    session.execute(
        update(JobRecord)
        .where(JobRecord.recurring_key == key, JobRecord.status == "pending")
        .values(status="cancelled", completed_at=now)
    )


def _retarget_pending_recurring(session: Session, key: str, function_ref: str) -> None:
    session.execute(
        update(JobRecord)
        .where(JobRecord.recurring_key == key, JobRecord.status == "pending")
        .values(function_ref=function_ref)
    )


def pause_recurring_job(session: Session, recurring_key: str) -> dict[str, Any]:
    return _set_recurring_paused(session, recurring_key, paused=True, now=_utcnow())


def resume_recurring_job(
    session: Session,
    recurring_key: str,
    *,
    clock: Clock | None = None,
    max_pending: int | None = None,
) -> dict[str, Any]:
    return _set_recurring_paused(
        session,
        recurring_key,
        paused=False,
        now=clock.now() if clock else _utcnow(),
        max_pending=ParbakedConfig().queue_max_pending if max_pending is None else max_pending,
    )


def _set_recurring_paused(
    session: Session, key: str, *, paused: bool, now: datetime, max_pending: int = 0
) -> dict[str, Any]:
    session.connection().exec_driver_sql(
        "UPDATE _parbaked_jobs_recurring SET paused = paused WHERE 0"
    )
    record = session.get(RecurringJobRecord, key, populate_existing=True)
    if record is None:
        session.rollback()
        return {"ok": False, "error": f"no recurring job with key {key!r}"}
    if not record.function_ref:
        session.rollback()
        return {"ok": False, "error": f"recurring job {key!r} is no longer registered"}
    changed = record.paused != paused
    record.paused = paused
    record.updated_at = now
    if paused:
        _cancel_pending_recurring(session, key, now)
        record.next_run_at = None
    else:
        try:
            _schedule_recurring(session, record, now, max_pending=max_pending)
        except QueueFullError:
            session.rollback()
            raise
    result = {"ok": True, **_recurring_to_dict(record), "changed": changed}
    session.commit()
    return result


# ---------------------------------------------------------------- worker


#: Sanity ceiling on the worker's SQL-side ``attempts < N`` filter
#: (#447). The per-row :class:`JobPolicy.max_attempts` is the actual
#: per-job budget; this SQL ceiling exists only to prevent a
#: pathological hand-edited row with ``attempts=10_000_000`` from
#: looping forever. Set high enough that no realistic policy will hit
#: it (1000 attempts on a row at one-per-second is over 16 minutes
#: just of attempt overhead, never mind the backoff).
_SQL_ATTEMPTS_CEILING = 1000


class JobWorker:
    """Single in-process polling worker for the durable job queue.

    One worker per parbaked instance. Spawns a daemon thread on
    :meth:`start`, polls ``_parbaked_jobs`` every ``poll_interval_seconds``,
    runs one eligible job per tick. Stop with :meth:`stop` (the FastAPI
    shutdown event already wires this).

    Single concurrency by design — parbaked stays single-instance per
    the project's positioning. Per-job retry / backoff / timeout
    parameters come from each row's ``policy_json`` snapshot (#447 /
    a5); the worker reads the per-row :class:`JobPolicy` and uses its
    ``backoff_seconds(attempts)`` / ``max_attempts`` / ``timeout`` so
    changing the live ``@register(...)`` decoration between enqueue
    and pickup doesn't retroactively re-tune in-flight rows. Rows
    enqueued under a3 / a4 (``policy_json IS NULL``) fall back to the
    default policy — which IS the a3 hardcoded behaviour by
    construction.

    The ``max_attempts`` constructor argument remains as the worker's
    upper bound on the pickup query (``attempts < max_attempts``). It's
    a coarse filter — the per-row policy refines the per-job ceiling
    after pickup. The default of 3 matches the a3 behaviour; in
    practice the worker-level value should be greater than or equal
    to any per-row ``policy.max_attempts``, otherwise pickup will skip
    rows whose policy budget hasn't been exhausted. The
    :func:`enqueue` surface doesn't expose this knob; a future a6
    refactor may either compute it from the registry or drop the
    coarse filter entirely.

    The pickup query is::

        SELECT * FROM _parbaked_jobs
        WHERE status='pending' AND attempts < max_attempts
        ORDER BY enqueued_at LIMIT 10

    We pull a small batch (10) rather than just 1 because the backoff
    filter (``started_at + 2**attempts >= now()``) skips rows in
    Python — pulling a single row can return only an ineligible one
    even when an eligible row is right behind it. The cost is
    negligible at parbaked's single-instance scale.

    Once a candidate is identified, the claim is atomic::

        UPDATE _parbaked_jobs SET status='running', started_at=?
        WHERE id=? AND status='pending'

    ``rowcount == 1`` confirms we got the row; ``rowcount == 0`` means
    a peer (hypothetical) worker beat us and we move on. parbaked is
    single-instance so this matters mostly for the multi-process tests
    — but the atomic-claim discipline is also what makes future a4
    visibility safe ("running" really means "a worker has this row").
    """

    #: Hardcoded retry ceiling per the #445 spec. Knob lands in a5.
    DEFAULT_MAX_ATTEMPTS = 3

    #: Default poll cadence. Two seconds is the spec's default — long
    #: enough that a quiet queue doesn't spin the CPU, short enough
    #: that a real job picks up "now-ish" from the operator's POV.
    DEFAULT_POLL_INTERVAL_SECONDS = 2.0

    #: Backoff base. ``2 ** attempts`` seconds between pickups so a
    #: transiently-down upstream gets time to recover.
    BACKOFF_BASE = 2

    def __init__(
        self,
        engine: Engine,
        *,
        clock: Clock | None = None,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        route_namespace: str | None = None,
        max_pending: int | None = None,
    ) -> None:
        self.engine = engine
        self.clock: Clock = clock if clock is not None else RealClock()
        self.poll_interval_seconds = poll_interval_seconds
        self.max_attempts = max_attempts
        self._route_namespace = route_namespace
        self._max_pending = (
            ParbakedConfig().queue_max_pending if max_pending is None else max_pending
        )
        self._has_recurring_table = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._timed_out_threads: dict[str, threading.Thread] = {}
        self._timed_out_threads_lock = threading.Lock()
        self._process_lock = threading.Lock()
        self._active_process: BaseProcess | None = None
        # #937 — last logged ``(exc_type, exc_message)`` signature for
        # the corrupt-row warning rate-limiter. ``None`` until the first
        # corrupt-row hit; updated by :meth:`_warn_corrupt_row` so
        # subsequent identical hits stay silent until either the
        # operator fixes the row or the signature changes.
        self._last_corrupt_signature: tuple[str, str] | None = None

    # -- lifecycle ----------------------------------------------------

    def start(self) -> None:
        """Spawn the daemon polling thread.

        Daemon = True so a CTRL-C / uvicorn shutdown can exit even if
        the worker thread is mid-sleep. The orderly path is
        :meth:`stop` (which the FastAPI shutdown event wires) but the
        daemon flag is the belt-and-braces against a hung sleep.

        Idempotent: calling ``start()`` twice on the same instance
        is a no-op rather than spawning two threads.

        Recovers orphaned ``running`` rows before spawning the thread
        — see :meth:`_recover_orphan_running`.
        """
        if self._thread is not None and self._thread.is_alive():
            return
        self._recover_orphan_running()
        self.sync_recurring_jobs()
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="parbaked-job-worker",
            daemon=True,
        )
        self._thread.start()
        logger.info("Job worker started (poll=%ss)", self.poll_interval_seconds)

    def sync_recurring_jobs(self) -> None:
        """Ensure each registered, unpaused schedule has an active run."""
        if not inspect_db(self.engine).has_table(RecurringJobRecord.__tablename__):
            return
        self._has_recurring_table = True
        registrations = {
            _recurring_key(path): (path, schedule, policy)
            for path, (schedule, policy) in _RECURRING_REGISTRY.items()
            if self._route_namespace is None
            or not path.startswith("parbaked_routes_")
            or path.startswith(f"parbaked_routes_{self._route_namespace}.")
        }
        now = self.clock.now()
        with Session(self.engine) as session:
            session.connection().exec_driver_sql(
                "UPDATE _parbaked_jobs_recurring SET paused = paused WHERE 0"
            )
            persisted = {row.recurring_key: row for row in session.exec(select(RecurringJobRecord))}
            for key, record in persisted.items():
                if key not in registrations and record.function_ref:
                    _cancel_pending_recurring(session, key, now)
                    record.function_ref = ""
                    record.next_run_at = None
                    record.updated_at = now
            for key, (path, schedule, policy) in registrations.items():
                record = persisted.get(key)
                if record is None:
                    record = RecurringJobRecord(
                        recurring_key=key,
                        function_ref=path,
                        schedule=schedule,
                        policy_json=policy.to_json(),
                    )
                    session.add(record)
                elif not schedules_equivalent(record.schedule, schedule):
                    _cancel_pending_recurring(session, key, now)
                    record.next_run_at = None
                elif record.function_ref != path:
                    _retarget_pending_recurring(session, key, path)
                record.function_ref = path
                record.schedule = schedule
                record.policy_json = policy.to_json()
                record.updated_at = now
                if record.paused:
                    _cancel_pending_recurring(session, key, now)
                elif record.next_run_at is None:
                    record.next_run_at = next_run(record.schedule, now)
            self._materialize_deferred(session, now)
            session.commit()

    def _deferred_recurring(self):
        active = (
            select(JobRecord.id)
            .where(
                JobRecord.recurring_key == RecurringJobRecord.recurring_key,
                JobRecord.status.in_(("pending", "running")),
            )
            .exists()
        )
        return (
            select(RecurringJobRecord)
            .where(
                RecurringJobRecord.paused.is_(False),
                RecurringJobRecord.function_ref != "",
                RecurringJobRecord.next_run_at.is_not(None),
                ~active,
            )
            .order_by(RecurringJobRecord.recurring_key)
        )

    def _refill_recurring(self) -> None:
        if not self._has_recurring_table or not self._max_pending:
            return
        query = self._deferred_recurring()
        with Session(self.engine) as session:
            if session.exec(query.limit(1)).first() is None:
                return
        with Session(self.engine) as session:
            session.connection().exec_driver_sql(
                "UPDATE _parbaked_jobs_recurring SET paused = paused WHERE 0"
            )
            self._materialize_deferred(session, self.clock.now())
            session.commit()

    def _materialize_deferred(self, session: Session, now: datetime) -> None:
        records = session.exec(self._deferred_recurring()).all()
        for record in sorted(records, key=lambda item: _as_utc(item.next_run_at)):
            try:
                _schedule_recurring(
                    session, record, now, max_pending=self._max_pending, keep_next=True
                )
            except QueueFullError:
                break

    def _recover_orphan_running(self) -> None:
        """Account for attempts left running by a previous worker.

        Safe because parbaked is single-instance: at startup, any
        ``running`` row belongs to a previous worker that stopped
        without recording the attempt's outcome. Recovery consumes
        that attempt and applies the row's snapshotted retry budget.
        An unreadable budget or unusable attempt counter ends the run.
        """
        with Session(self.engine) as session:
            session.connection().exec_driver_sql("UPDATE _parbaked_jobs SET id = id WHERE 0")
            try:
                stuck = session.exec(select(JobRecord).where(JobRecord.status == "running")).all()
            except _CORRUPT_ROW_EXC as exc:
                # #937 sibling — boot-time corrupt-row gap. Pre-fix, a
                # raw-sqlite-tampered ``running`` row leaked the same
                # row-deserialisation traceback at worker startup
                # (``JobWorker.start`` → ``_recover_orphan_running``)
                # and crashed the worker thread before the poll loop
                # even started. Emit the same one-shot recovery hint
                # the poll loop uses and continue boot — the operator
                # still gets a working worker (just one that skips the
                # corrupt row).
                self._warn_corrupt_row(exc)
                return
            if not stuck:
                return
            recovered = 0
            for row in stuck:
                try:
                    if not isinstance(row.attempts, int):
                        raise ValueError("orphaned job attempts must be an integer")
                    if row.attempts >= 2**63 - 1:
                        raise ValueError("orphaned job attempts cannot be incremented")
                    policy = JobPolicy.from_json(row.policy_json)
                except (ValueError, RecursionError) as exc:
                    self._warn_corrupt_row(exc)
                    policy = None
                    row.last_error = "Corrupt orphaned job: invalid attempts or retry policy"
                else:
                    row.attempts += 1
                    row.last_error = "Worker stopped before recording the attempt outcome"
                record = (
                    session.get(RecurringJobRecord, row.recurring_key)
                    if row.recurring_key is not None
                    else None
                )
                if policy is None or row.attempts >= policy.max_attempts:
                    row.status = "failed"
                    row.completed_at = self.clock.now()
                    if record is not None:
                        record.last_run_at = record.updated_at = row.completed_at
                        record.next_run_at = None
                        if record.function_ref and not record.paused:
                            with contextlib.suppress(ValueError, OverflowError):
                                record.next_run_at = next_run(record.schedule, row.completed_at)
                elif record is not None and record.paused:
                    row.status = "cancelled"
                    row.completed_at = self.clock.now()
                else:
                    row.status = "pending"
                session.add(row)
                recovered += 1
            session.commit()
            if recovered:
                logger.warning(
                    "Recovered %d orphaned 'running' job(s) from a previous worker death.",
                    recovered,
                )

    def stop(self, timeout: float = 5.0) -> None:
        """Signal the worker to exit, interrupt its child process, and join.

        ``timeout`` bounds the join so a worker stuck inside a
        consumer's function body can't hang FastAPI's shutdown
        forever. Shutdown releases a claim if it can tell that the job
        function has not started. An interrupted child that may have run
        leaves its row for startup recovery. An inline or fallback thread
        cannot be killed.

        Safe to call repeatedly: if the thread already exited the
        second call is a no-op.
        """
        with self._process_lock:
            self._stop_event.set()
            proc = self._active_process
            if proc is not None and proc.exitcode is None:
                proc.terminate()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        if self._thread is not None and not self._thread.is_alive():
            self._thread = None
        logger.info("Job worker stopped")

    # -- poll loop ----------------------------------------------------

    def _run(self) -> None:
        """The polling loop. Runs until :meth:`stop` sets the event.

        Exception discipline: a bug INSIDE this loop (not inside the
        consumer's function body — that's caught and recorded as a
        retry) is logged but doesn't kill the thread. The worker is
        the single point of recovery for the durable queue; letting
        it die on a transient ``OperationalError`` (DB locked, etc.)
        would silently strand every pending job until the next reboot.

        Inter-poll sleep uses :meth:`threading.Event.wait` rather than
        :meth:`Clock.sleep` so :meth:`stop` interrupts a mid-sleep
        loop immediately — otherwise FastAPI's shutdown event would
        block for up to ``poll_interval_seconds`` per worker before
        the process could exit. The FakeClock-driven tests don't run
        :meth:`_run` itself (they call ``_tick`` directly), so this
        doesn't lose any test coverage of the backoff filter.

        #937 — sibling-fix gap from #913: pre-fix, an off-band corrupt
        ``_parbaked_jobs`` row leaked a full SQLAlchemy traceback from
        :meth:`_pick_eligible_job`'s row materialisation every
        ``poll_interval_seconds`` (default 2s) via ``logger.exception``
        — until the operator hand-fixed the row, the log was unreadable.
        Now: detect the :data:`_CORRUPT_ROW_EXC` family, emit a single
        rate-limited ``logger.warning`` per corruption signature with
        the same recovery hint the ``jobs list`` envelope uses, and
        back off to the normal poll interval. Other exception shapes
        still go through ``logger.exception`` — a transient DB locked
        / programming error is still worth a stack trace.
        """
        while not self._stop_event.is_set():
            try:
                processed = self._tick()
            except _CORRUPT_ROW_EXC as exc:
                # #937 / #996 — defence-in-depth. Since #996,
                # :meth:`_pick_eligible_job` skips corrupt pending rows
                # in-band (so a corrupt row no longer wedges the queue),
                # which means this catch should rarely fire — but a
                # corruption surfacing elsewhere in the tick (e.g. the
                # ``_claim`` round-trip) still gets the one-shot
                # rate-limited recovery hint here rather than a
                # ``logger.exception`` traceback flood every poll.
                self._warn_corrupt_row(exc)
                processed = False
            except Exception:  # noqa: BLE001 — see docstring
                logger.exception("Job worker poll tick crashed; will retry")
                processed = False
            if not processed:
                # No eligible row — wait up to ``poll_interval_seconds``
                # but exit immediately if ``stop()`` fires. The
                # ``Event.wait`` return value (True iff the event was
                # set during the wait) is unused — we re-check the
                # event at the top of the loop anyway.
                self._stop_event.wait(self.poll_interval_seconds)

    def _warn_corrupt_row(self, exc: Exception) -> None:
        """Rate-limited warning for a corrupt ``_parbaked_jobs`` row.

        Tracks the last logged ``(type, message)`` signature on the
        worker so repeat occurrences (which fire every
        ``poll_interval_seconds`` until the operator hand-fixes the
        row) don't flood the log with identical lines. Same recovery
        hint wording as :func:`parbaked.cli.jobs._corrupt_row_error`
        so an operator who grepped the log and the CLI sees one
        coherent message.

        Heuristic-only by design: we don't try to identify the
        specific corrupt row id (the exception fires during row
        materialisation, before any per-row id is available), and we
        don't try to mark it ``failed`` (would require successfully
        loading the very row that's failing to load). Visibility is
        what the operator needs; remediation is via the documented
        ``sqlite3`` inspection path.
        """
        signature = (type(exc).__name__, str(exc))
        if getattr(self, "_last_corrupt_signature", None) == signature:
            return
        self._last_corrupt_signature = signature
        logger.warning(
            "Job worker skipping corrupt _parbaked_jobs row(s) — likely "
            "off-band row corruption (hand-edited DB or raw SQL write). "
            'Inspect via `sqlite3 parbaked.db "SELECT * FROM '
            '_parbaked_jobs"`. Underlying error: %s: %s',
            type(exc).__name__,
            exc,
        )

    def _record_heartbeat(self) -> None:
        """Persist the worker's last-polled timestamp to ``_parbaked_worker_heartbeat``."""
        now_iso = _as_utc(self.clock.now()).isoformat()
        try:
            with Session(self.engine) as session:
                session.execute(
                    text(
                        "INSERT INTO _parbaked_worker_heartbeat "
                        "(id, worker_last_polled_at, poll_interval_seconds, worker_pid) "
                        "VALUES (1, :now, :poll_interval, :pid) "
                        "ON CONFLICT(id) DO UPDATE SET "
                        "worker_last_polled_at = excluded.worker_last_polled_at, "
                        "poll_interval_seconds = excluded.poll_interval_seconds, "
                        "worker_pid = excluded.worker_pid"
                    ),
                    {
                        "now": now_iso,
                        "poll_interval": float(self.poll_interval_seconds),
                        "pid": os.getpid(),
                    },
                )
                session.commit()
        except Exception:  # noqa: BLE001 — never let heartbeat failure stall polling
            logger.debug("Could not write worker heartbeat", exc_info=True)

    def _tick(self) -> bool:
        """Do one poll cycle. Returns True if a job was processed."""
        self._record_heartbeat()
        self._refill_recurring()
        candidate = self._pick_eligible_job()
        if candidate is None:
            return False
        # Atomic claim: only one worker can flip a given row from
        # ``pending`` → ``running``.
        if not self._claim(candidate.id):
            # Peer worker beat us. Skip; the next tick will pick a
            # different row (or the same row again if the peer's
            # work eventually fails).
            return True
        self._execute(candidate.id, previous_started_at=candidate.started_at)
        return True

    def _pick_eligible_job(self) -> JobRecord | None:
        """Return the next eligible row, or ``None``.

        Skips future scheduled rows before selecting a small batch (10)
        ordered by ``enqueued_at`` and applying Python-side filters:

        1. **Attempt-budget filter** — a row whose ``attempts`` is at
           or past its per-row :class:`JobPolicy.max_attempts` should
           never have been ``pending`` (the failure path flips to
           ``failed`` once the budget hits). Defence-in-depth in case
           a hand-edited DB resurrected a row; the worker also uses
           ``self.max_attempts`` as a coarse SQL-side ceiling that
           covers the historic a3/a4 hardcoded 3-attempt rows that
           predate the per-row policy.
        2. **Backoff filter** — a row whose ``started_at +
           policy.backoff_seconds(attempts) > now()`` is still cooling
           down from a prior failure. Per-row policy means a row
           enqueued with ``backoff="linear"`` is held differently from
           a row enqueued with the default exponential schedule.
        3. **Schedule filter** (#446) — a row with a non-null
           ``run_after`` greater than ``now()`` hasn't reached its
           scheduled run time yet.

        SQL-side filtering is doable but every dialect spells timestamp
        arithmetic differently — Python-side is portable and the batch
        size keeps the cost bounded. The per-row policy makes the
        SQL-side ``attempts < ceiling`` filter intentionally generous:
        we use a large ceiling (1000) so rows with high
        ``max_attempts`` policies are still pulled into the batch; the
        per-row policy check below is what enforces the actual budget.

        Rows are expunged from the session before it closes so the
        caller can read attributes (``id``, ``started_at``, …) without
        triggering a refresh on a detached instance — SQLAlchemy 2.x
        on Python 3.14 raises ``DetachedInstanceError`` rather than
        lazy-loading.
        """
        now = self.clock.now()
        # Use ``max(self.max_attempts, _SQL_ATTEMPTS_CEILING)`` so the
        # SQL filter never excludes a row whose per-row policy budget
        # is still alive. The ceiling is large enough to cover any
        # realistic ``max_attempts`` while still preventing a
        # pathological hand-edited row with ``attempts=10_000_000``
        # from looping forever.
        sql_ceiling = max(self.max_attempts, _SQL_ATTEMPTS_CEILING)
        # #996: a single off-band-corrupt pending row (raw-sqlite tamper /
        # hand-edit leaving e.g. ``enqueued_at='NOT-A-TIMESTAMP'``) must
        # not stall the whole queue. The ORM
        # ``select(JobRecord)...order_by(enqueued_at).all()`` path decodes
        # the corrupt timestamp INSIDE ``.all()`` and raises before we can
        # iterate — so the corrupt row, being oldest/pending, sat at the
        # head of every batch forever and blocked all rows behind it
        # (head-of-line stall), while the poll loop logged a misleading
        # "skipping" WARN it never actually acted on. Fix mirrors the #968
        # raw-walk: pull the ID and scheduling timestamps via raw SQL
        # (no datetime decode), validate them in Python, SKIP corrupt rows
        # (with the rate-limited recovery WARN — now accurate), then
        # materialise only the good candidates by id so one bad row can't
        # abort the batch.
        with self._timed_out_threads_lock:
            self._timed_out_threads = {
                key: thread for key, thread in self._timed_out_threads.items() if thread.is_alive()
            }
            blocked_keys = set(self._timed_out_threads)
        with Session(self.engine) as session:
            id_rows = session.execute(
                text(
                    "SELECT id, enqueued_at, run_after, recurring_key FROM _parbaked_jobs "
                    "WHERE status = 'pending' AND attempts < :ceiling"
                ),
                {"ceiling": sql_ceiling},
            ).all()
        candidates: list[tuple[str, Any]] = []
        for row_id, enqueued_raw, run_after_raw, recurring_key in id_rows:
            if recurring_key in blocked_keys:
                continue
            try:
                # Validate the sort key parses. A corrupt ``enqueued_at``
                # is the row that used to wedge the queue; skip it.
                if not isinstance(enqueued_raw, datetime):
                    datetime.fromisoformat(enqueued_raw)
                if run_after_raw is not None:
                    run_after = (
                        run_after_raw
                        if isinstance(run_after_raw, datetime)
                        else datetime.fromisoformat(run_after_raw)
                    )
                    if _as_utc(run_after) > _as_utc(now):
                        continue
            except _CORRUPT_ROW_EXC as exc:
                self._warn_corrupt_row(exc)
                continue
            # Sort by the raw ISO string — matches the SQL
            # ``ORDER BY enqueued_at`` the ORM path used (SQLite TEXT
            # affinity sorts ISO-8601 chronologically).
            candidates.append((str(enqueued_raw), row_id))
        candidates.sort(key=lambda c: c[0])
        for _enqueued_raw, row_id in candidates[:10]:
            try:
                with Session(self.engine) as session:
                    row = session.exec(select(JobRecord).where(JobRecord.id == row_id)).first()
                    if row is None:
                        # Claimed/deleted by a peer between the id scan
                        # and now — just move on.
                        continue
                    # Force every column to load while the session is
                    # still open — otherwise the eligibility check below
                    # would lazy-load and crash on the detached row.
                    _ = (
                        row.id,
                        row.started_at,
                        row.attempts,
                        row.run_after,
                        row.policy_json,
                    )
                    session.expunge(row)
            except _CORRUPT_ROW_EXC as exc:
                # A different column on this row (``started_at`` /
                # ``run_after``) is corrupt — skip it too rather than
                # let it wedge the batch.
                self._warn_corrupt_row(exc)
                continue
            try:
                policy = JobPolicy.from_json(row.policy_json)
            except (ValueError, RecursionError) as exc:
                self._warn_corrupt_row(exc)
                with Session(self.engine) as session:
                    result = session.execute(
                        update(JobRecord)
                        .where(
                            JobRecord.id == row_id,
                            JobRecord.status == "pending",
                            JobRecord.policy_json == row.policy_json,
                        )
                        .values(
                            status="failed",
                            completed_at=now,
                            last_error="Job retry policy could not be decoded",
                        )
                    )
                    if result.rowcount and row.recurring_key is not None:
                        row.completed_at = now
                        self._advance_recurring(session, row)
                    session.commit()
                continue
            if row.attempts >= policy.max_attempts:
                # Defence-in-depth — shouldn't normally happen because
                # the failure path flips ``status`` to ``failed`` once
                # the budget is exhausted, but a hand-edited DB row
                # could land us here.
                continue
            if not self._is_run_after_satisfied(row, now):
                continue
            if not self._is_eligible(row, now, policy):
                continue
            return row
        return None

    def _is_eligible(
        self,
        row: JobRecord,
        now: datetime,
        policy: JobPolicy | None = None,
    ) -> bool:
        """True if ``row``'s backoff window has elapsed.

        On the very first attempt (``attempts == 0``, ``started_at is
        None``) the row is immediately eligible — the backoff is only
        a retry concept. On retries, the cooldown is
        ``policy.backoff_seconds(attempts)`` seconds measured from the
        row's last ``started_at`` — per-row policy (#447) so a row
        enqueued with ``backoff="linear"`` is held differently from a
        row enqueued with the default exponential schedule.

        ``policy`` is optional for back-compat with any existing caller
        that didn't pass it (none ship in-tree but the eligibility
        check is named in the public-ish surface of the worker for
        testing). ``None`` reads the policy from the row's
        ``policy_json`` — same result, one extra deserialise.

        Note: this checks the backoff filter only. The ``run_after``
        scheduling filter lives in :meth:`_is_run_after_satisfied` —
        kept separate so each eligibility rule has one obvious test
        target and so a future filter (idempotency-key collision, per-
        function rate limit, etc.) can join the chain without growing
        this method.
        """
        if row.started_at is None:
            return True
        if policy is None:
            policy = JobPolicy.from_json(row.policy_json)
        backoff_seconds = policy.backoff_seconds(row.attempts)
        # #1010: coerce both sides through ``_as_utc`` — the sibling
        # ``_is_run_after_satisfied`` filter has done so since #446,
        # but this one compared raw. A naive-but-parseable
        # ``started_at`` (off-band edit / raw-SQL write) against the
        # aware ``Clock.now()`` raised ``TypeError`` INSIDE the pickup
        # loop — a head-of-line stall, the exact failure class #996
        # closed for corrupt timestamps. Same invariant, last site.
        ready_at = _as_utc(row.started_at) + _timedelta(seconds=backoff_seconds)
        return ready_at <= _as_utc(now)

    def _is_run_after_satisfied(self, row: JobRecord, now: datetime) -> bool:
        """True if ``row.run_after`` is either unset or already past.

        The scheduling filter (#446). Split out from :meth:`_is_eligible`
        because the two rules are independent: the backoff filter
        gates retries against transient upstream failures; the
        ``run_after`` filter gates deferred-run jobs against wall-
        clock. A row can satisfy one and fail the other.

        ``None`` is the a3 default — "run as soon as possible" — and
        every existing test relies on it. A row with ``run_after`` set
        and ``now() >= run_after`` is immediately eligible (subject to
        the backoff filter still being satisfied for retries).

        Edge case: SQLite's TIMESTAMP adapter drops tzinfo on round-
        trip through the ORM, so ``row.run_after`` after a SELECT is
        naive even though ``enqueue()`` wrote an aware datetime in.
        :attr:`Clock.now` returns an aware UTC datetime, and comparing
        the two raw would crash with "can't compare offset-naive and
        offset-aware datetimes". We normalise the row value to UTC
        (the only timezone the writer side ever stores — the queue
        is documented UTC-only) so the comparison works in either
        direction.
        """
        if row.run_after is None:
            return True
        return _as_utc(row.run_after) <= _as_utc(now)

    def _claim(self, job_id: int | None) -> bool:
        """Atomically flip ``job_id`` from ``pending`` → ``running``.

        Returns True iff this worker won the race. SQLAlchemy's
        ``rowcount`` after ``UPDATE`` is the contention probe — if
        a peer worker (or a SQLite WAL reader on the same DB) flipped
        the row first, ``rowcount`` is 0 and we know to back off.
        """
        if job_id is None:
            return False
        now = self.clock.now()
        with self.engine.begin() as conn:
            result = conn.execute(
                text(
                    "UPDATE _parbaked_jobs "
                    "SET status='running', started_at=:now "
                    "WHERE id=:id AND status='pending'"
                ),
                {"id": job_id, "now": now},
            )
        return result.rowcount == 1

    def _release_claim(
        self, job_id: int, previous_started_at: datetime | None, recurring_key: str | None
    ) -> None:
        with Session(self.engine) as session:
            result = session.execute(
                update(JobRecord)
                .where(JobRecord.id == job_id, JobRecord.status == "running")
                .values(status="pending", started_at=previous_started_at)
            )
            if result.rowcount and recurring_key is not None:
                record = session.get(RecurringJobRecord, recurring_key)
                if record is not None and record.paused:
                    _cancel_pending_recurring(session, recurring_key, self.clock.now())
            session.commit()

    def _execute(self, job_id: int, *, previous_started_at: datetime | None) -> None:
        """Run the registered function for ``job_id`` and record the outcome.

        Two failure modes are handled differently:

        - **Unknown ``function_ref``** — the consumer renamed or
          deleted the function between enqueue and pickup. There's
          no retry that will fix this; flip to ``failed`` immediately
          with a clear ``last_error`` so the operator's
          ``parbaked jobs list`` shows the situation.

        - **Function raised** — increment ``attempts``, record the
          exception's repr (truncated), flip back to ``pending`` so
          the backoff filter holds it out of contention until the
          cooldown elapses. After the per-row policy's ``max_attempts``
          failures, flip to ``failed`` and stop.

        The successful path flips to ``done`` and stamps
        ``completed_at``.

        Per-row policy (#447 / a5) — the worker reads the snapshotted
        :class:`JobPolicy` from ``row.policy_json``. When
        ``policy.timeout`` is non-None, the job has a wall-clock ceiling
        and a timeout is recorded as a non-retryable failure.
        """
        with Session(self.engine) as session:
            row = session.get(JobRecord, job_id)
            if row is None:
                # Vanished between claim and execute — only possible
                # if another path deleted the row mid-flight.
                # parbaked itself doesn't, so this is operator
                # tooling; log and move on.
                logger.warning("Job %s disappeared between claim and execute", job_id)
                return
            fn = _resolve_registered_function(row.function_ref)
            if fn is None:
                row.status = "failed"
                row.last_error = (
                    f"function_ref {row.function_ref!r} not registered — "
                    "did the consumer rename or delete the function?"
                )
                row.completed_at = self.clock.now()
                session.add(row)
                self._advance_recurring(session, row)
                session.commit()
                logger.error(
                    "Job %s: function_ref %s not registered; marking failed",
                    job_id,
                    row.function_ref,
                )
                return

            try:
                kwargs = json.loads(row.args_json)
            except json.JSONDecodeError as exc:
                # Shouldn't happen — ``enqueue`` validates with
                # ``json.dumps``. But a hand-edited DB row could
                # land us here, and the operator deserves a clear
                # ``failed`` row over a worker crash.
                row.status = "failed"
                row.last_error = f"args_json not decodable: {exc!r}"[:500]
                row.completed_at = self.clock.now()
                session.add(row)
                self._advance_recurring(session, row)
                session.commit()
                return

            # Snapshot the policy off the row while the session is open
            # so the value is available after we close the session for
            # the run-without-DB-transaction-held phase below. Same
            # discipline for ``function_ref`` — captured here so the
            # ``_run_with_timeout`` call below has the dotted path for
            # its ``_JobTimeoutError`` message without re-querying.
            policy = JobPolicy.from_json(row.policy_json)
            function_ref = row.function_ref
            recurring_key = row.recurring_key

        # Run OUTSIDE the session so a long-running function doesn't
        # hold a transaction open. The result is recorded in a fresh
        # session below.
        #
        # Timeouts (#474) raise :class:`_JobTimeoutError`, which
        # :meth:`_record_failure` recognises as non-retryable. Other
        # exceptions consume the normal retry budget.
        exec_key = (str(self.engine.url), threading.current_thread())
        with _ACTIVE_EXECUTING_WORKERS_LOCK:
            _ACTIVE_EXECUTING_WORKERS.add(exec_key)
        try:
            if policy.timeout is not None:
                self._run_with_timeout(fn, kwargs, policy.timeout, function_ref, recurring_key)
            else:
                if self._stop_event.is_set():
                    raise _JobInterruptedError(before_launch=True)
                fn(**kwargs)
        except _JobInterruptedError as exc:
            if exc.before_launch or (
                exc.function_started is not None and not exc.function_started.value
            ):
                self._release_claim(job_id, previous_started_at, recurring_key)
            return
        except Exception as exc:  # noqa: BLE001 — consumer code, must not crash worker
            self._record_failure(job_id, exc, policy)
            return
        finally:
            with _ACTIVE_EXECUTING_WORKERS_LOCK:
                _ACTIVE_EXECUTING_WORKERS.discard(exec_key)
            self._record_heartbeat()
        self._record_success(job_id)

    def _run_with_timeout(
        self,
        fn: Callable[..., Any],
        kwargs: dict[str, Any],
        timeout: float,
        function_ref: str,
        recurring_key: str | None,
    ) -> None:
        """Stop timed-out children before returning to the poll loop."""
        url = self.engine.url
        if self.engine.dialect.name == "sqlite" and (
            url.database in (None, "", ":memory:", "file::memory:")
            or url.query.get("mode") == "memory"
        ):
            self._run_with_thread_timeout(fn, kwargs, timeout, function_ref, recurring_key)
            return

        method = "spawn"
        module = getattr(fn, "__module__", "")
        try:
            pickle.dumps(fn)
        except (pickle.PicklingError, AttributeError, TypeError):
            method = "fork"
        if module == _AUTOLOADED_HOOKS_MODULE or module.startswith("parbaked_routes_"):
            # These modules are loaded by the kernel, not importable by spawn.
            method = "fork"
        job_services = None
        if method == "spawn":
            from parbaked import runtime

            active = runtime._active
            if active is not None and active.engine is self.engine:
                try:
                    job_services = pickle.dumps(
                        (getattr(active, "config", None), getattr(active, "email", None))
                    )
                except Exception:  # noqa: BLE001 — custom transports can reject serialization
                    method = "fork"
        if method not in multiprocessing.get_all_start_methods():
            logger.warning("Cannot isolate job %r in a process; using a thread", function_ref)
            self._run_with_thread_timeout(fn, kwargs, timeout, function_ref, recurring_key)
            return

        ctx = multiprocessing.get_context(method)
        try:
            function_started = ctx.RawValue(c_ubyte)
        except OSError:
            function_started = None
        receiver, sender = ctx.Pipe(duplex=False)
        database_url = url.render_as_string(hide_password=False)
        with receiver, sender:
            deadline = time.monotonic() + timeout
            proc = ctx.Process(
                target=_run_job_process,
                args=(fn, kwargs, sender, database_url, deadline, job_services, function_started),
                daemon=True,
            )
            try:
                with self._process_lock:
                    if self._stop_event.is_set():
                        raise _JobInterruptedError(before_launch=True)
                    proc.start()
                    self._active_process = proc
                sender.close()
                while True:
                    remaining = max(0.0, deadline - time.monotonic())
                    if wait([proc.sentinel], timeout=min(0.05, remaining)):
                        break
                    if self._stop_event.is_set():
                        raise _JobInterruptedError(function_started)
                    if not remaining:
                        raise _JobTimeoutError(function_ref, timeout)
                proc.join()
                if proc.exitcode != 0:
                    if self._stop_event.is_set():
                        raise _JobInterruptedError(function_started)
                    if time.monotonic() >= deadline:
                        raise _JobTimeoutError(function_ref, timeout)
                    raise _JobProcessError(f"Job process exited with status {proc.exitcode}")
                try:
                    result = receiver.recv_bytes() if receiver.poll() else None
                except EOFError:
                    result = None
                if result is None:
                    raise _JobProcessError("Job process exited without reporting a result")
                if result:
                    raise _JobProcessError(result[1:].decode("utf-8"))
            finally:
                with self._process_lock:
                    self._active_process = None
                    if proc.pid is not None and proc.is_alive():
                        proc.terminate()
                        proc.join(0.1)
                        if proc.is_alive():
                            proc.kill()
                            proc.join()
                    proc.close()

    def _run_with_thread_timeout(
        self,
        fn: Callable[..., Any],
        kwargs: dict[str, Any],
        timeout: float,
        function_ref: str,
        recurring_key: str | None,
    ) -> None:
        result: list[Exception] = []

        def run() -> None:
            try:
                fn(**kwargs)
            except Exception as exc:  # noqa: BLE001 — report consumer failures to the worker
                result.append(exc)

        thread = threading.Thread(
            target=run, name=f"parbaked-job-runner-{function_ref}", daemon=True
        )
        with self._process_lock:
            if self._stop_event.is_set():
                raise _JobInterruptedError(before_launch=True)
            thread.start()
        thread.join(timeout)
        if thread.is_alive():
            if recurring_key is not None:
                with self._timed_out_threads_lock:
                    self._timed_out_threads[recurring_key] = thread
            raise _JobTimeoutError(function_ref, timeout)
        if result:
            raise result[0]

    def _record_success(self, job_id: int) -> None:
        with Session(self.engine) as session:
            row = session.get(JobRecord, job_id)
            if row is None:
                return
            row.status = "done"
            row.completed_at = self.clock.now()
            session.add(row)
            self._advance_recurring(session, row)
            session.commit()
        logger.debug("Job %s done", job_id)

    def _advance_recurring(self, session: Session, row: JobRecord) -> None:
        if row.recurring_key is None or row.completed_at is None:
            return
        session.flush()
        record = session.get(RecurringJobRecord, row.recurring_key)
        if record is None:
            return
        record.last_run_at = record.updated_at = row.completed_at
        record.next_run_at = None
        if not record.function_ref or record.paused:
            return
        if self._max_pending and session.exec(self._deferred_recurring().limit(1)).first():
            record.next_run_at = next_run(record.schedule, row.completed_at)
            return
        with contextlib.suppress(QueueFullError):
            _schedule_recurring(session, record, row.completed_at, max_pending=self._max_pending)

    def _record_failure(
        self,
        job_id: int,
        exc: BaseException,
        policy: JobPolicy | None = None,
    ) -> None:
        """Record an attempt failure for ``job_id``.

        Per-row policy (#447 / a5) — the per-job ``max_attempts``
        budget comes from the row's snapshotted :class:`JobPolicy`. The
        ``policy`` arg is passed by :meth:`_execute` to avoid the
        deserialise round-trip, but the method also tolerates ``None``
        (re-reads from the row) so direct test callers don't have to
        thread the policy through.

        **Timeout-vs-exception asymmetry** (#474). A
        :class:`_JobTimeoutError` is non-retryable: the row flips
        straight to ``status='failed'`` regardless of any remaining
        ``max_attempts`` budget. We still increment ``attempts`` to 1
        (rather than leaving it at 0) so the operator's
        ``parbaked jobs list`` shows "attempt 1 of N timed out" rather
        than the misleading "attempt 0 of N" — the row WAS attempted,
        the queue just refuses to retry it. The ``last_error`` carries
        the formatted timeout message including the wall-clock seconds
        and the function's dotted path; that's the operator's primary
        signal that this is a timeout, not a raised exception.

        All other exception types follow the original retry path —
        increment ``attempts``, flip back to ``pending`` until the
        ``max_attempts`` budget is exhausted, then flip to ``failed``.
        """
        is_timeout = isinstance(exc, _JobTimeoutError)
        with Session(self.engine) as session:
            row = session.get(JobRecord, job_id)
            if row is None:
                return
            if policy is None:
                policy = JobPolicy.from_json(row.policy_json)
            row.attempts = row.attempts + 1
            row.last_error = repr(exc)[:500]
            if is_timeout or row.attempts >= policy.max_attempts:
                # Timeout (#474) and exhausted retries both end the job;
                # last_error distinguishes the reasons.
                row.status = "failed"
                row.completed_at = self.clock.now()
            else:
                # Back to pending — but ``started_at`` stays set so
                # the backoff filter computes correctly. The row will
                # be picked up again once ``policy.backoff_seconds(
                # attempts)`` have elapsed since the last try.
                row.status = "pending"
            # Capture ``attempts`` BEFORE commit so the log line below
            # doesn't trigger a refresh after the session has closed —
            # a detached-instance read on Python 3.14 + SQLAlchemy 2.x
            # raises DetachedInstanceError rather than silently lazy-
            # loading.
            attempts_now = row.attempts
            session.add(row)
            if row.status == "failed":
                self._advance_recurring(session, row)
            elif row.recurring_key is not None:
                session.flush()
                record = session.get(RecurringJobRecord, row.recurring_key)
                if record is not None and (record.paused or not record.function_ref):
                    row.status = "cancelled"
                    row.completed_at = self.clock.now()
            session.commit()
        if is_timeout:
            logger.warning(
                "Job %s timed out on attempt %s (non-retryable, marked failed): %r",
                job_id,
                attempts_now,
                exc,
            )
        else:
            logger.warning("Job %s failed on attempt %s: %r", job_id, attempts_now, exc)


# datetime.timedelta is imported lazily inside ``_is_eligible`` so the
# module top-level imports stay focused on the public surface. The
# private alias below keeps the call site readable without polluting
# the module namespace.
def _timedelta(*, seconds: float):
    from datetime import timedelta

    return timedelta(seconds=seconds)


# ---------------------------------------------------------------- operations
#
# CLI + MCP both call into these functions; they're the single source of
# truth for "retry this row" / "cancel this row" / "purge old rows" so
# the two surfaces can't drift on semantics or output shape. Pattern
# mirrors ``parbaked.operations.users.list_users`` (#228) — operations
# never print, never format, never open their own session; the caller
# (CLI typer wrapper, MCP tool, future HTTP route) picks the session
# source and translates errors.


#: Statuses that ``retry_job`` will reset to ``pending``. ``running`` is
#: deliberately absent — that's the worker's territory and resetting it
#: under the worker would race the in-flight execution. A ``pending``
#: row is idempotent (no-op) and reported as such by the caller.
_RETRYABLE_TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled"})

#: Statuses the worker considers terminal — these are the rows
#: ``purge_jobs`` is allowed to delete. ``pending`` / ``running`` are
#: deliberately excluded; deleting an in-flight row under the worker
#: would race the execution and lose work.
TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled"})

#: ``purge_jobs`` default when ``--status`` is unset. ``cancelled`` is
#: deliberately excluded so a forgetful operator can't accidentally
#: wipe their audit trail of "things I asked to stop" — they have to
#: opt in by naming it explicitly.
_PURGE_DEFAULT_STATUSES = frozenset({"done", "failed"})


def retry_job(job_id: int, engine: Engine) -> dict[str, Any]:
    """Reset ``job_id`` to ``pending`` with a fresh attempt budget.

    Returns the CLI/MCP-shared envelope so the typer wrapper and the
    MCP tool can both ``return retry_job(...)``::

        {"ok": True, "id": 7, "status": "pending",
         "changed": True, "previous_status": "failed"}

    Semantics (per the #446 spec):

    - ``failed`` / ``done`` / ``cancelled`` → flip to ``pending``,
      zero ``attempts``, clear ``last_error``, clear ``started_at``
      and ``completed_at``. The next worker tick picks the row up
      under the same eligibility rules as a freshly-enqueued job.
    - ``pending`` → no-op (idempotent). The envelope reports
      ``changed: false`` so the caller can distinguish "I retried it"
      from "it was already pending".
    - ``running`` → rejected with a clear error envelope. The worker
      is holding the row; resetting under it would race the in-flight
      execution. It can't be cancelled either, so the operator waits
      for the current attempt to finish.
    - Missing id → ``{"ok": False, "error": "no job with id N"}``.
    """
    with Session(engine) as session:
        row = _get_operator_job(session, job_id)
        if row is None:
            return {"ok": False, "error": f"no job with id {job_id}"}
        if row.recurring_key is not None:
            return {"ok": False, "error": "recurring runs cannot be retried manually"}
        previous = row.status
        function_ref, idempotency_key = row.function_ref, row.idempotency_key
        if previous == "running":
            return {
                "ok": False,
                "error": (
                    f"job {job_id} is currently running and cannot be "
                    "retried or cancelled — wait for this attempt to "
                    "finish. If it ends done or failed, retry it then; if "
                    "it returns to pending, it will run again automatically."
                ),
                "id": job_id,
                "status": previous,
            }
        if previous == "pending":
            # Idempotent no-op — the row is already where ``retry`` would
            # leave it. Surface ``changed=False`` so the caller can tell
            # this case apart from a real flip.
            return {
                "ok": True,
                "id": job_id,
                "status": "pending",
                "changed": False,
                "previous_status": previous,
            }
        if previous not in _RETRYABLE_TERMINAL_STATUSES:
            # Defence-in-depth: an unknown status (hand-edited DB row,
            # forward-compat with a future status this code doesn't know
            # about) shouldn't crash the operation. Mirror the missing-id
            # envelope shape.
            return {
                "ok": False,
                "error": (
                    f"job {job_id} has unknown status {previous!r}; "
                    "expected one of pending/running/done/failed/cancelled."
                ),
                "id": job_id,
                "status": previous,
            }
        row.status = "pending"
        row.attempts = 0
        row.last_error = None
        row.started_at = None
        row.completed_at = None
        session.add(row)
        # Flipping a ``failed`` / ``cancelled`` row back to ``pending``
        # crosses the boundary of the ``_009`` partial UNIQUE index on
        # ``(function_ref, idempotency_key) WHERE status IN ('pending',
        # 'running', 'done')``. If another row with the same
        # ``(function_ref, idempotency_key)`` is currently in an
        # active status, the commit hits a constraint violation.
        # Catch it and surface a clear, actionable envelope instead of
        # letting the IntegrityError propagate out as a 500 / raw
        # traceback. Devin caught the gap on #481 review.
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            # Look up the active duplicate so the error message can
            # name it — operators want to know which row is in the way.
            active = (
                _lookup_idempotent_row(
                    session, function_ref, idempotency_key, legacy_compatible=True
                )
                if idempotency_key
                else None
            )
            blocker_msg = (
                f" Active row blocking the retry: id={active.id} (status={active.status!r})."
                if active is not None
                else ""
            )
            return {
                "ok": False,
                "error": (
                    f"cannot retry job {job_id}: another job with the same "
                    f"function_ref + idempotency_key is currently active."
                    f"{blocker_msg} Cancel or wait for it to finish before "
                    "retrying."
                ),
                "id": job_id,
                "status": previous,  # unchanged — rollback restored the prior state
            }
    logger.info("retried job %s (was %s)", job_id, previous)
    return {
        "ok": True,
        "id": job_id,
        "status": "pending",
        "changed": True,
        "previous_status": previous,
    }


def cancel_job(job_id: int, engine: Engine) -> dict[str, Any]:
    """Mark a ``pending`` row as ``cancelled`` so the worker skips it.

    Returns the same envelope shape :func:`retry_job` does.

    Semantics:

    - ``pending`` → flip to ``cancelled``, stamp ``completed_at``.
      The worker's pickup query filters ``status='pending'`` so the
      row becomes invisible to every future tick (and ``parbaked jobs
      purge`` can later sweep it after the cutoff).
    - Anything else (``running`` / ``done`` / ``failed`` / already
      ``cancelled``) → rejected with a clear error. Cancelling a
      terminal row is meaningless; cancelling a running row would
      race the worker (same hazard ``retry_job`` rejects).
    - Missing id → ``{"ok": False, "error": "no job with id N"}``.
    """
    with Session(engine) as session:
        row = _get_operator_job(session, job_id)
        if row is None:
            return {"ok": False, "error": f"no job with id {job_id}"}
        if row.recurring_key is not None:
            return {"ok": False, "error": "pause the recurring job to cancel its pending run"}
        previous = row.status
        if previous != "pending":
            return {
                "ok": False,
                "error": (
                    f"job {job_id} is in status {previous!r}; only "
                    "pending jobs can be cancelled (running rows must "
                    "finish; done/failed/cancelled are already terminal)."
                ),
                "id": job_id,
                "status": previous,
            }
        row.status = "cancelled"
        row.completed_at = _utcnow()
        session.add(row)
        session.commit()
    logger.info("cancelled job %s", job_id)
    return {
        "ok": True,
        "id": job_id,
        "status": "cancelled",
        "changed": True,
        "previous_status": previous,
    }


def purge_job(job_id: int, engine: Engine) -> dict[str, Any]:
    """Delete one non-running job, keeping pending recurring runs managed by their schedule."""
    with Session(engine) as session:
        statement = delete(JobRecord).where(
            JobRecord.id == job_id, JobRecord.status.in_(TERMINAL_STATUSES | {"pending"})
        )
        if not _job_record_options(session):
            statement = statement.where(
                (JobRecord.status != "pending") | JobRecord.recurring_key.is_(None)
            )
        if session.execute(statement).rowcount:
            session.commit()
            return {"ok": True, "id": job_id, "deleted": 1}

        row = session.exec(select(JobRecord.status).where(JobRecord.id == job_id)).first()
        if row is None:
            return {"ok": False, "error": f"no job with id {job_id}"}
        if row == "pending":
            error = "pause the recurring job to cancel its pending run before purging it"
        else:
            error = f"job {job_id} is in status {row!r} and cannot be purged"
        return {"ok": False, "error": error, "id": job_id, "status": row}


def purge_jobs(
    engine: Engine,
    *,
    statuses: frozenset[str] | None = None,
    older_than_seconds: int = 7 * 24 * 3600,
    include_corrupt: bool = False,
) -> dict[str, Any]:
    """Delete terminal-status rows whose ``completed_at`` is past the cutoff.

    Returns ``{"ok": True, "deleted": N, "statuses": [...], "cutoff": "...",
    "corrupt_skipped": K, "corrupt_deleted": M}`` so the caller can
    report "purged N row(s)" without re-querying. ``corrupt_skipped``
    is the count of terminal rows whose ``completed_at`` failed to
    parse as ISO 8601 (off-band row corruption — hand-edit / raw SQL)
    and were therefore not touched by this sweep. ``corrupt_deleted``
    is the count of such rows the operator opted to delete by passing
    ``include_corrupt=True``.

    ``statuses`` defaults to ``{"done", "failed"}`` per the spec —
    ``cancelled`` rows are kept unless explicitly named so a forgetful
    purge doesn't silently wipe the operator's audit trail of "things
    I asked to stop". Any non-terminal status passed in is rejected
    rather than silently ignored: deleting ``pending`` / ``running``
    rows under the worker would race the in-flight execution.

    ``older_than_seconds`` is anchored on ``completed_at``, not
    ``enqueued_at`` — a job that ran to ``done`` last minute is fresh
    even if it was enqueued months ago. Spec default is 7 days
    (604800 seconds). A row whose ``completed_at`` is ``NULL`` is
    excluded from the sweep (terminal-without-timestamp is itself a
    corruption marker, but the cutoff-anchor semantic still applies).

    Pre-#968 the candidate-selection went through the ORM with
    ``WHERE completed_at < cutoff``, which SQLite evaluated as a
    string-vs-datetime comparison: a non-ISO ``completed_at`` value
    (``'also-bad'``, a hand-edit / raw-sqlite write) never matched
    and the row was silently skipped, leaving an unpurgeable terminal
    row that could only be removed by manual SQL (#968 — sibling-family
    of #913 / #952 on the PURGE path). Now: pull
    ``(id, completed_at)`` tuples via raw SQL (so the ORM's row-decoder
    doesn't trip on the corrupt timestamp before we get a turn), parse
    each ``completed_at`` in Python with :func:`datetime.fromisoformat`,
    classify into eligible / inside-cutoff / corrupt, and delete by
    id. Corrupt rows are surfaced in the envelope as ``corrupt_skipped``
    by default; ``include_corrupt=True`` opts the operator in to
    deleting them too (the escape hatch the issue named). The CLI
    surfaces this via ``parbaked jobs purge --include-corrupt``; the
    MCP via ``tool_jobs_purge(include_corrupt=True)``.
    """
    chosen = statuses if statuses is not None else _PURGE_DEFAULT_STATUSES
    invalid = chosen - TERMINAL_STATUSES
    if invalid:
        return {
            "ok": False,
            "error": (
                f"refusing to purge non-terminal status(es) {sorted(invalid)!r}; "
                "purge_jobs only deletes done/failed/cancelled rows."
            ),
        }
    cutoff = datetime.now(UTC) - _timedelta(seconds=older_than_seconds)
    # Raw-SQL candidate scan: pull ``(id, completed_at)`` as strings so
    # SQLAlchemy's row-decoder never sees the corrupt timestamp. The
    # ORM ``select(JobRecord)`` path would trip ``_CORRUPT_ROW_EXC``
    # on any row whose ``completed_at`` is unparseable (sibling of
    # #913 / #952); we want a finer-grained surface here so the
    # operator can see "you have K corrupt terminal rows" and decide
    # whether to sweep them.
    #
    # Status filter stays in SQL — the corrupt-timestamp shape is
    # specifically a ``completed_at`` problem, not a ``status``
    # problem; SQLite type-affinity stores ``status`` as TEXT and
    # an in-list match is safe regardless of timestamp shape.
    #
    # IN-binding uses the chosen set ordered so the SQL parameter
    # list is deterministic for the logger / test snapshot below.
    status_list = sorted(chosen)
    placeholders = ", ".join(f":s{i}" for i in range(len(status_list)))
    params = {f"s{i}": s for i, s in enumerate(status_list)}
    eligible_ids: list[int] = []
    corrupt_ids: list[int] = []
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, completed_at FROM _parbaked_jobs "
                f"WHERE status IN ({placeholders}) "
                "AND completed_at IS NOT NULL"
            ),
            params,
        ).all()
        for row_id, completed_at_raw in rows:
            # Be tolerant of the column type the DB happens to hand
            # back. SQLite stores ``completed_at`` as TEXT (SQLAlchemy
            # serialises ``datetime`` to ISO 8601 on the in-band write
            # path); a raw-sqlite write could put anything in here.
            if isinstance(completed_at_raw, datetime):
                # Some drivers / sqlite type-detect paths hand back a
                # native datetime when the column was an ISO string.
                parsed = (
                    completed_at_raw
                    if completed_at_raw.tzinfo is not None
                    else completed_at_raw.replace(tzinfo=UTC)
                )
                if parsed < cutoff:
                    eligible_ids.append(row_id)
                continue
            if not isinstance(completed_at_raw, str):
                # Anything else (int / bytes) is corruption — the
                # in-band write path never produces this shape.
                corrupt_ids.append(row_id)
                continue
            try:
                parsed = datetime.fromisoformat(completed_at_raw)
            except ValueError:
                # Off-band corruption — the headline #968 shape
                # (``UPDATE ... SET completed_at='also-bad'``). Pre-#968
                # the SQL cutoff comparison silently skipped this row;
                # now we surface it.
                corrupt_ids.append(row_id)
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            if parsed < cutoff:
                eligible_ids.append(row_id)
        # Delete by id via raw SQL so we don't materialise the rows
        # (sidestepping the ORM row-decoder one more time — same
        # discipline as the candidate scan above).
        to_delete = list(eligible_ids)
        if include_corrupt:
            to_delete.extend(corrupt_ids)
        if to_delete:
            id_placeholders = ", ".join(f":d{i}" for i in range(len(to_delete)))
            del_params = {f"d{i}": rid for i, rid in enumerate(to_delete)}
            conn.execute(
                text(f"DELETE FROM _parbaked_jobs WHERE id IN ({id_placeholders})"),
                del_params,
            )
            conn.commit()
    deleted = len(eligible_ids) + (len(corrupt_ids) if include_corrupt else 0)
    corrupt_skipped = 0 if include_corrupt else len(corrupt_ids)
    corrupt_deleted = len(corrupt_ids) if include_corrupt else 0
    logger.info(
        "purged %d job row(s) older than %s (statuses=%s, corrupt_skipped=%d, corrupt_deleted=%d)",
        deleted,
        cutoff.isoformat(),
        status_list,
        corrupt_skipped,
        corrupt_deleted,
    )
    return {
        "ok": True,
        "deleted": deleted,
        "statuses": status_list,
        "cutoff": cutoff.isoformat(),
        "corrupt_skipped": corrupt_skipped,
        "corrupt_deleted": corrupt_deleted,
    }


_OLDER_THAN_SUFFIXES = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_older_than(value: str) -> int:
    """Parse a ``--older-than`` argument into seconds.

    Accepts ``Ns`` (seconds), ``Nm`` (minutes), ``Nh`` (hours) or
    ``Nd`` (days) where N is a positive integer (#506). Pre-fix only
    ``h`` / ``d`` worked, which made smoke-test and CI cleanup
    awkward — ``--older-than 60s`` for between-case sweeps and
    ``--older-than 30m`` for "purge the last test run" are both common
    operator shapes. Anything else raises ``ValueError`` with a clear
    message — the CLI wrapper catches it and surfaces the error to the
    operator before the DB sees anything.

    Lives in this module rather than the CLI so the MCP tool can
    accept the same string shape without re-implementing the parser.
    Mirrors the "one entry point per behaviour" discipline the rest
    of the operations follow.
    """
    if not value:
        raise ValueError("--older-than must be a non-empty value like '7d', '24h', '30m' or '60s'")
    suffix = value[-1].lower()
    if suffix not in _OLDER_THAN_SUFFIXES:
        raise ValueError(
            f"--older-than {value!r}: only 's' (seconds), 'm' (minutes), "
            "'h' (hours), and 'd' (days) suffixes are supported. "
            "Examples: '7d', '24h', '30m', '60s'."
        )
    try:
        amount = int(value[:-1])
    except ValueError as exc:
        # #1000: vary the example units. Echoing the caller's suffix in
        # BOTH examples read as "only '<suffix>' is valid" — misleading
        # for inputs like ``bogus``, whose trailing 's' lands here by
        # accident of being a real suffix.
        raise ValueError(
            f"--older-than {value!r}: the part before {suffix!r} must be an "
            "integer. Examples: '7d', '24h', '30m', '60s'."
        ) from exc
    if amount <= 0:
        raise ValueError(f"--older-than {value!r}: amount must be positive.")
    return amount * _OLDER_THAN_SUFFIXES[suffix]
