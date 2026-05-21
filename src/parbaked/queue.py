"""Durable + retrying background job queue (#308 part 1 / #445).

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

Recipe::

    # somewhere your consumer can register at import time
    from parbaked.queue import register, enqueue

    @register
    def send_followup(email: str, subject: str) -> None:
        ...  # the actual work — may raise; the worker retries

    # from a route / hook / wherever
    @router.post("/contact")
    def submit(body: ContactRequest):
        enqueue(send_followup, email=body.email, subject="Hi")
        return {"ok": True}

The worker is a single daemon thread started by ``create_app()`` when
any function has been registered. It polls ``_parbaked_jobs`` (the
SQLite-backed table the migration in :mod:`parbaked.migrations._006_jobs`
creates) every two seconds, claims one pending row at a time via an
atomic ``UPDATE ... WHERE status='pending'`` (so a hypothetical second
worker against the same DB can't double-execute), and runs the
registered function with ``json.loads(args_json)`` as kwargs.

Retries are bounded — three attempts with exponential backoff
(``2 ** attempts`` seconds before the next pickup). After three
failures the row flips to ``failed`` and the worker stops touching
it; an operator inspects the queue via ``parbaked jobs list``.

What's deliberately NOT here (yet):

- ``run_after`` scheduling — a4 (#446).
- Per-function retry config / custom backoff — a5 (#447).
- Admin-dashboard visibility / retry / delete / purge — a4.
- Multi-instance fan-out — out of scope forever; parbaked stays
  single-instance and the worker runs in-process. Eject is the
  upgrade path for horizontal scale.

The :class:`Clock` seam is load-bearing for a4's scheduling work — tests
substitute a ``FakeClock`` that advances synthetically so the suite
stays sub-second even though the backoff logic is time-based.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlmodel import Field, Session, SQLModel, select

logger = logging.getLogger("parbaked.queue")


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
                                     │
                                     └── raises ──►  pending (attempts<3)
                                                       │
                                                       └── attempts==3 ──►  failed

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
            "(exhausted retries)."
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
        description="Wall-clock when the row terminally landed on ``done``.",
    )


# ---------------------------------------------------------------- registry


#: Dotted-path → callable. Populated by :func:`register` at import time;
#: read by the worker at pickup time. Module-level singleton because
#: parbaked is single-instance — see ``AGENTS.md`` → "Single-instance
#: contract."
_REGISTRY: dict[str, Callable[..., Any]] = {}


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


def register(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Register ``fn`` so the worker can resolve it from a JobRecord row.

    Used as a decorator::

        @register
        def send_followup(email: str, subject: str) -> None:
            ...

    The function is recorded under ``<module>.<qualname>``. The
    :func:`enqueue` call writes that dotted path into the row, and the
    worker reads it back and calls into ``_REGISTRY[path]`` at pickup
    time.

    Idempotent: re-registering the same path is a no-op. This matters
    because :mod:`parbaked.runtime` may re-import a consumer module in
    test scenarios that boot multiple parbaked apps in one process —
    raising on duplicate registration would make the second boot fail
    for no good reason.

    Returns ``fn`` unchanged so the decorated function is still
    callable directly (useful for unit tests that exercise the
    function body without going through the queue).
    """
    path = _dotted_path(fn)
    if not callable(fn):
        raise TypeError(
            f"register() requires a callable; got {type(fn).__name__}."
        )
    existing = _REGISTRY.get(path)
    if existing is None:
        _REGISTRY[path] = fn
    # Idempotent: re-registering the exact same path is a no-op even
    # when the function object differs (e.g. module re-import handed
    # us a fresh callable for the same source). The first registration
    # wins; later ones don't clobber the row resolution.
    return fn


def enqueue(fn: Callable[..., Any], /, **kwargs: Any) -> JobRecord:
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

    Requires :func:`parbaked.runtime._get_active` — i.e. there must be
    a live parbaked instance whose engine we can write through.
    Outside ``create_app()`` (e.g. ad-hoc scripts), pass the engine
    explicitly via :func:`enqueue_with_engine` (not yet implemented;
    file an issue if you need it).
    """
    path = _dotted_path(fn)
    if path not in _REGISTRY:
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

    # Late import to avoid the queue module importing runtime at module
    # load time (runtime imports queue from create_app — circular).
    from parbaked.runtime import _get_active

    pb = _get_active()
    job = JobRecord(function_ref=path, args_json=args_json)
    with Session(pb.engine) as session:
        session.add(job)
        session.commit()
        session.refresh(job)
    logger.debug("enqueued job %s (%s)", job.id, path)
    return job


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
    """
    return {
        "id": job.id,
        "function_ref": job.function_ref,
        "args_json": job.args_json,
        "status": job.status,
        "attempts": job.attempts,
        "last_error": job.last_error,
        "enqueued_at": job.enqueued_at.isoformat() if job.enqueued_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


# ---------------------------------------------------------------- worker


class JobWorker:
    """Single in-process polling worker for the durable job queue.

    One worker per parbaked instance. Spawns a daemon thread on
    :meth:`start`, polls ``_parbaked_jobs`` every ``poll_interval_seconds``,
    runs one eligible job per tick. Stop with :meth:`stop` (the FastAPI
    shutdown event already wires this).

    Hardcoded knobs (per the #445 spec — knobs land in a5 #447):

    - 1 worker concurrency.
    - 3 max attempts.
    - Exponential backoff base 2 (``2 ** attempts`` seconds).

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
    ) -> None:
        self.engine = engine
        self.clock: Clock = clock if clock is not None else RealClock()
        self.poll_interval_seconds = poll_interval_seconds
        self.max_attempts = max_attempts
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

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
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="parbaked-job-worker",
            daemon=True,
        )
        self._thread.start()
        logger.info("Job worker started (poll=%ss)", self.poll_interval_seconds)

    def _recover_orphan_running(self) -> None:
        """Reset stuck ``status='running'`` rows to ``pending`` at boot.

        The module docstring promises *"I crashed mid-task should
        resume on the next boot"* — but the poll loop filters on
        ``status='pending'``, so a row left at ``running`` by a
        crashed prior worker (SIGKILL, OOM, fly machine cycle, a
        ``parbaked dev --reload`` SIGTERM that beats the FastAPI
        shutdown event) is invisible to every future pickup AND
        never increments ``attempts``. Without this recovery, the
        durability claim isn't kept — caught in #465 tester review.

        Safe because parbaked is single-instance: at startup, any
        ``running`` row by definition belongs to a dead worker.
        ``attempts`` was already incremented (or not, if the prior
        process died before reaching ``_record_failure``); resetting
        ``status`` alone is the right semantic — the row gets one
        more eligibility check and either retries or hits
        ``max_attempts`` and goes to ``failed``.

        Logs the count so an operator who restarts after a crash can
        see the recovery happening rather than wondering why jobs
        "magically" came back to life.
        """
        with Session(self.engine) as session:
            stuck = session.exec(
                select(JobRecord).where(JobRecord.status == "running")
            ).all()
            if not stuck:
                return
            for row in stuck:
                row.status = "pending"
                session.add(row)
            session.commit()
            logger.warning(
                "Recovered %d orphaned 'running' job(s) from a previous "
                "worker death; rows reset to 'pending'.",
                len(stuck),
            )

    def stop(self, timeout: float = 5.0) -> None:
        """Signal the worker to exit at the next loop iteration and join.

        ``timeout`` bounds the join so a worker stuck inside a
        consumer's function body can't hang FastAPI's shutdown
        forever — five seconds is the spec's default. After timeout
        the thread is left to die with the daemon-flagged process.

        Safe to call repeatedly: if the thread already exited the
        second call is a no-op.
        """
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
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
        """
        while not self._stop_event.is_set():
            try:
                processed = self._tick()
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

    def _tick(self) -> bool:
        """Do one poll cycle. Returns True if a job was processed."""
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
        self._execute(candidate.id)
        return True

    def _pick_eligible_job(self) -> JobRecord | None:
        """Return the next eligible row, or ``None``.

        Pulls a small batch (10) of pending rows ordered by
        ``enqueued_at`` and applies the backoff filter in Python:
        a row whose ``started_at + 2**attempts > now()`` is still
        cooling down. SQL-side backoff is doable but every dialect
        spells timestamp arithmetic differently — Python-side is
        portable and the batch size keeps the cost bounded.

        Rows are expunged from the session before it closes so the
        caller can read attributes (``id``, ``started_at``, …) without
        triggering a refresh on a detached instance — SQLAlchemy 2.x
        on Python 3.14 raises ``DetachedInstanceError`` rather than
        lazy-loading.
        """
        now = self.clock.now()
        with Session(self.engine) as session:
            rows = session.exec(
                select(JobRecord)
                .where(JobRecord.status == "pending")
                .where(JobRecord.attempts < self.max_attempts)
                .order_by(JobRecord.enqueued_at)
                .limit(10)
            ).all()
            for row in rows:
                # Force every column to load while the session is
                # still open — otherwise the eligibility check below
                # would lazy-load and crash on the detached row.
                _ = (row.id, row.started_at, row.attempts)
            for row in rows:
                session.expunge(row)
        for row in rows:
            if not self._is_eligible(row, now):
                continue
            return row
        return None

    def _is_eligible(self, row: JobRecord, now: datetime) -> bool:
        """True if ``row``'s backoff window has elapsed.

        On the very first attempt (``attempts == 0``, ``started_at is
        None``) the row is immediately eligible — the backoff is only
        a retry concept. On retries, the cooldown is
        ``2 ** attempts`` seconds measured from the row's last
        ``started_at``.
        """
        if row.started_at is None:
            return True
        backoff_seconds = self.BACKOFF_BASE ** row.attempts
        ready_at = row.started_at + _timedelta(seconds=backoff_seconds)
        return ready_at <= now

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

    def _execute(self, job_id: int) -> None:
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
          cooldown elapses. After ``max_attempts`` failures, flip to
          ``failed`` and stop.

        The successful path flips to ``done`` and stamps
        ``completed_at``.
        """
        with Session(self.engine) as session:
            row = session.get(JobRecord, job_id)
            if row is None:
                # Vanished between claim and execute — only possible
                # if another path deleted the row mid-flight.
                # parbaked itself doesn't, so this is operator
                # tooling; log and move on.
                logger.warning(
                    "Job %s disappeared between claim and execute", job_id
                )
                return
            fn = _REGISTRY.get(row.function_ref)
            if fn is None:
                row.status = "failed"
                row.last_error = (
                    f"function_ref {row.function_ref!r} not registered — "
                    "did the consumer rename or delete the function?"
                )
                row.completed_at = self.clock.now()
                session.add(row)
                session.commit()
                logger.error(
                    "Job %s: function_ref %s not registered; marking failed",
                    job_id, row.function_ref,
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
                session.commit()
                return

        # Run OUTSIDE the session so a long-running function doesn't
        # hold a transaction open. The result is recorded in a fresh
        # session below.
        try:
            fn(**kwargs)
        except Exception as exc:  # noqa: BLE001 — consumer code, must not crash worker
            self._record_failure(job_id, exc)
            return
        self._record_success(job_id)

    def _record_success(self, job_id: int) -> None:
        with Session(self.engine) as session:
            row = session.get(JobRecord, job_id)
            if row is None:
                return
            row.status = "done"
            row.completed_at = self.clock.now()
            session.add(row)
            session.commit()
        logger.debug("Job %s done", job_id)

    def _record_failure(self, job_id: int, exc: BaseException) -> None:
        with Session(self.engine) as session:
            row = session.get(JobRecord, job_id)
            if row is None:
                return
            row.attempts = row.attempts + 1
            row.last_error = repr(exc)[:500]
            if row.attempts >= self.max_attempts:
                row.status = "failed"
                row.completed_at = self.clock.now()
            else:
                # Back to pending — but ``started_at`` stays set so
                # the backoff filter computes correctly. The row will
                # be picked up again once ``2 ** attempts`` seconds
                # have elapsed since the last try.
                row.status = "pending"
            # Capture ``attempts`` BEFORE commit so the log line below
            # doesn't trigger a refresh after the session has closed —
            # a detached-instance read on Python 3.14 + SQLAlchemy 2.x
            # raises DetachedInstanceError rather than silently lazy-
            # loading.
            attempts_now = row.attempts
            session.add(row)
            session.commit()
        logger.warning(
            "Job %s failed on attempt %s: %r", job_id, attempts_now, exc
        )


# datetime.timedelta is imported lazily inside ``_is_eligible`` so the
# module top-level imports stay focused on the public surface. The
# private alias below keeps the call site readable without polluting
# the module namespace.
def _timedelta(*, seconds: float):
    from datetime import timedelta

    return timedelta(seconds=seconds)
