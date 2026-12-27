"""Durable + retrying background job queue (#308 part 1 / #445).

Covers the foundational contract: enqueue → worker pickup → retry on
failure → persistence across restart → atomic claim under contention.

All time-based behaviour is exercised through a ``FakeClock`` that
auto-advances on every ``sleep()`` call, so the suite stays sub-second
even though the backoff filter is wall-clock-driven. The :class:`Clock`
seam this exploits is also what a4's ``run_after`` scheduling work
will plug into (#446).

Tests deliberately do NOT exercise the :func:`create_app` boot wiring
(that's covered by the public-API-surface test). They construct
:class:`JobWorker` directly against a SQLModel-created engine so the
queue logic is testable in isolation from the rest of the kernel.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import textwrap
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine, select
from sqlmodel.pool import StaticPool

from parbaked import queue as pq
from parbaked.queue import JobRecord, JobWorker, _record_to_dict

# --------------------------------------------------------------- fixtures


class FakeClock:
    """Synthetic clock for fast tests.

    ``now()`` returns whatever the test has set; ``sleep(seconds)``
    advances the synthetic clock by ``seconds`` and returns
    immediately. No real time passes — the suite-wide budget is the
    spec's <100ms-per-test target.
    """

    def __init__(self, start: datetime | None = None) -> None:
        self._t = start or datetime(2026, 5, 1, tzinfo=UTC)

    def now(self) -> datetime:
        return self._t

    def sleep(self, seconds: float) -> None:
        self._t = self._t + timedelta(seconds=seconds)

    def advance(self, seconds: float) -> None:
        self._t = self._t + timedelta(seconds=seconds)


@pytest.fixture
def engine() -> Iterator:
    """In-memory SQLite with a shared connection.

    ``StaticPool`` is the SQLite-in-memory idiom that lets two
    sessions see the same database — otherwise each ``Session`` gets
    its own fresh ``:memory:`` instance and worker contention tests
    silently never share state.
    """
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(eng)
    yield eng


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    """Wipe the module-level registry between tests.

    The registry is a singleton (parbaked is single-instance). A test
    that registers ``send_email`` would leak into the next test's
    namespace; clear before AND after for belt-and-braces isolation.
    """
    pq._REGISTRY.clear()
    yield
    pq._REGISTRY.clear()


@pytest.fixture
def patched_active(monkeypatch, engine, config):
    """Monkeypatch ``parbaked.runtime._get_active`` so :func:`enqueue`
    works in tests without going through the full ``create_app`` boot.

    Exposes the engine and configuration without building a Parbaked instance.
    """

    class _Stub:
        pass

    stub = _Stub()
    stub.engine = engine
    stub.config = config
    from parbaked import runtime as _rt

    monkeypatch.setattr(_rt, "_active", stub)
    return stub


# --------------------------------------------------------------- registry


def test_register_records_function_under_dotted_path() -> None:
    """``register`` records under ``<module>.<qualname>`` exactly."""

    @pq.register
    def send_email(to: str) -> None:
        return None

    expected_path = f"{send_email.__module__}.{send_email.__qualname__}"
    assert expected_path in pq._REGISTRY
    assert pq._REGISTRY[expected_path] is send_email


def test_register_is_idempotent_for_same_path() -> None:
    """Re-registering the same function (e.g. on a module reimport)
    is a silent no-op rather than raising — boots that hot-reload
    consumer code must not crash on the second registration."""

    @pq.register
    def send_email(to: str) -> None:
        return None

    expected_path = f"{send_email.__module__}.{send_email.__qualname__}"
    first = pq._REGISTRY[expected_path]
    pq.register(send_email)  # re-register
    assert pq._REGISTRY[expected_path] is first


def test_register_returns_the_function_unchanged() -> None:
    """``@register`` must not wrap or replace ``fn`` — the decorated
    function must still be directly callable so unit tests can
    exercise the body without going through the queue."""

    @pq.register
    def add(a: int, b: int) -> int:
        return a + b

    assert add(2, 3) == 5


# --------------------------------------------------------------- enqueue


def test_enqueue_writes_a_pending_row(patched_active, engine) -> None:
    """The fundamental producer contract: ``enqueue`` writes a row
    with ``status='pending'``, ``attempts=0``, and the JSON-encoded
    kwargs intact."""

    @pq.register
    def send_email(to: str, subject: str) -> None:
        return None

    job = pq.enqueue(send_email, to="alice@example.com", subject="Hi")
    assert job.id is not None
    assert job.status == "pending"
    assert job.attempts == 0
    assert job.last_error is None

    with Session(engine) as session:
        row = session.get(JobRecord, job.id)
        assert row is not None
        assert row.function_ref == f"{send_email.__module__}.{send_email.__qualname__}"
        assert row.args_json == '{"to": "alice@example.com", "subject": "Hi"}'


def test_enqueue_raises_lookup_error_for_unregistered_function(patched_active) -> None:
    """``enqueue(fn)`` for an un-registered function must fail at the
    call site (the route handler), not later inside the worker."""

    def never_registered() -> None:
        return None

    with pytest.raises(LookupError, match="not registered"):
        pq.enqueue(never_registered)


def test_enqueue_raises_typeerror_on_non_json_kwargs(patched_active) -> None:
    """Non-JSON-encodable kwargs must surface at enqueue time so the
    route handler that called ``enqueue`` is what raises — much
    easier to debug than a worker-thread crash several seconds later.
    """

    @pq.register
    def use_obj(payload) -> None:
        return None

    with pytest.raises(TypeError, match="non-JSON-encodable"):
        pq.enqueue(use_obj, payload=object())


# --------------------------------------------------------------- success path


def test_worker_runs_pending_job_and_marks_done(engine) -> None:
    """End-to-end happy path: a pending row → worker picks up → runs
    fn → row flips to ``done`` with ``completed_at`` stamped."""
    calls: list[dict] = []

    @pq.register
    def record(payload: dict) -> None:
        calls.append(payload)

    with Session(engine) as session:
        row = JobRecord(
            function_ref=f"{record.__module__}.{record.__qualname__}",
            args_json='{"payload": {"hello": "world"}}',
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)
    assert worker._tick() is True  # one row processed

    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "done"
        assert row.completed_at is not None
    assert calls == [{"hello": "world"}]


# --------------------------------------------------------------- retries


def test_worker_retries_failing_job_with_backoff(engine) -> None:
    """A function that raises must bump ``attempts``, record the
    error, AND flip the row back to ``pending`` for the next pickup."""
    attempts_so_far: list[int] = []

    @pq.register
    def flaky() -> None:
        attempts_so_far.append(1)
        raise RuntimeError("boom")

    with Session(engine) as session:
        row = JobRecord(
            function_ref=f"{flaky.__module__}.{flaky.__qualname__}",
            args_json="{}",
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)
    worker._tick()  # first attempt — fails

    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "pending"
        assert row.attempts == 1
        assert row.last_error is not None
        assert "boom" in row.last_error


def test_worker_marks_failed_after_max_attempts(engine) -> None:
    """Three failures (the spec's hardcoded max) flip the row to
    ``failed`` and the worker stops touching it."""

    @pq.register
    def always_fails() -> None:
        raise ValueError("nope")

    with Session(engine) as session:
        row = JobRecord(
            function_ref=f"{always_fails.__module__}.{always_fails.__qualname__}",
            args_json="{}",
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)
    # First attempt
    worker._tick()
    # Advance past the backoff so the next pickup is eligible
    clock.advance(10)
    worker._tick()
    clock.advance(10)
    worker._tick()
    # After the 3rd failure the worker should have nothing eligible.
    clock.advance(10)
    assert worker._tick() is False

    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "failed"
        assert row.attempts == 3
        assert "nope" in (row.last_error or "")


def test_backoff_filter_holds_row_out_of_contention(engine) -> None:
    """A row whose ``started_at + 2**attempts > now()`` is skipped by
    the worker even though ``status='pending'``. The backoff is what
    keeps a flaky job from being retried in a tight loop."""

    @pq.register
    def flaky() -> None:
        raise RuntimeError("transient")

    with Session(engine) as session:
        row = JobRecord(
            function_ref=f"{flaky.__module__}.{flaky.__qualname__}",
            args_json="{}",
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)
    worker._tick()  # first failure — attempts=1
    # Immediately after a failure with attempts=1, backoff is 2**1=2s.
    # We've only advanced FakeClock by zero, so the row must be ineligible.
    assert worker._pick_eligible_job() is None
    # Advance by 1s — still inside the backoff window (need 2s).
    clock.advance(1)
    assert worker._pick_eligible_job() is None
    # Advance by another 1.5s — backoff window has elapsed.
    clock.advance(1.5)
    candidate = worker._pick_eligible_job()
    assert candidate is not None
    assert candidate.id == job_id


# --------------------------------------------------------------- missing fn


def test_missing_function_ref_marks_failed_no_retry(engine) -> None:
    """A row whose ``function_ref`` is not in the registry — possible
    when the consumer renamed/deleted the function between enqueue
    and pickup — is marked ``failed`` immediately. Retrying a missing
    function is pointless, so we don't waste the attempt budget."""
    with Session(engine) as session:
        row = JobRecord(
            function_ref="my_consumer.deleted_function",
            args_json="{}",
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)
    worker._tick()

    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "failed"
        assert row.attempts == 0  # no retry incrementing happened
        assert "not registered" in (row.last_error or "")


# --------------------------------------------------------------- persistence


def test_orphan_running_row_recovered_on_worker_start(engine) -> None:
    """A row left at ``status='running'`` by a dead prior worker
    (SIGKILL, OOM, ``parbaked dev`` reload SIGTERM that beat the
    FastAPI shutdown event) must be reset to ``pending`` when the
    next worker boots — otherwise the row is invisible to every
    future poll and the durability claim breaks. Tester caught the
    gap in #465 review.
    """
    ran: list[str] = []

    @pq.register
    def record(tag: str) -> None:
        ran.append(tag)

    # Simulate a crashed prior worker. Two-step setup so ``started_at``
    # is written by the same code path the real worker uses (raw SQL
    # binding via the worker's ``_claim``) — this guarantees the
    # round-trip type matches what the recovery-then-poll cycle sees
    # in production, not a synthetic ORM-written value that might
    # differ on tz handling.
    @pq.register
    def _noop_for_setup() -> None:
        return None  # never actually called — we'll override the row below

    with Session(engine) as session:
        row = JobRecord(
            function_ref=f"{_noop_for_setup.__module__}.{_noop_for_setup.__qualname__}",
            args_json="{}",
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id
    # Use a throwaway worker to claim (writes started_at), then mutate
    # the row to point at our real recorder function and leave it in
    # ``running`` — exactly the on-disk shape a SIGKILL would leave.
    setup_worker = JobWorker(engine, clock=FakeClock())
    assert setup_worker._claim(job_id) is True
    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row is not None
        row.function_ref = f"{record.__module__}.{record.__qualname__}"
        row.args_json = '{"tag": "recovered"}'
        session.add(row)
        session.commit()

    # Fresh worker boots — should see the orphan and reset it, then
    # the next eligibility check picks it up. Use a FakeClock that's
    # comfortably past the prior ``started_at`` so the row's backoff
    # window (``started_at + 2**attempts`` seconds; attempts=1 → 2s
    # backoff) is satisfied. Without this the recovered row would
    # bounce on backoff for the test's deadline.
    new_clock = FakeClock(start=datetime(2026, 5, 1, 0, 0, 10, tzinfo=UTC))
    new_worker = JobWorker(engine, clock=new_clock)
    new_worker._recover_orphan_running()
    # Synchronous tick — no thread needed; matches the surrounding
    # tests' pattern.
    new_worker._tick()

    assert ran == ["recovered"], (
        "Orphan 'running' row should have been recovered to 'pending' "
        "at worker.start() and then run on the next tick."
    )

    # Verify the row landed in the right terminal state.
    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row is not None
        assert row.status == "done"


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.parametrize("max_attempts", [1, 2])
def test_worker_crash_consumes_snapshotted_attempt_budget(tmp_path, max_attempts) -> None:
    db_url = f"sqlite:///{tmp_path / 'jobs.db'}"
    script = textwrap.dedent(
        """
        import os
        import sys
        from datetime import UTC, datetime, timedelta
        from types import SimpleNamespace
        from unittest.mock import patch

        from sqlmodel import SQLModel, create_engine

        from parbaked import queue

        db_url, budget, boot = sys.argv[1:]
        boot = int(boot)
        engine = create_engine(db_url)

        @queue.register(max_attempts=int(budget) if boot == 0 else 3)
        def crash():
            os._exit(137)

        if boot == 0:
            SQLModel.metadata.create_all(engine)
            with patch("parbaked.runtime._get_active", return_value=SimpleNamespace(engine=engine)):
                queue.enqueue(crash)

        now = datetime(2026, 5, 1, tzinfo=UTC) + timedelta(seconds=10 * boot)
        worker = queue.JobWorker(engine, clock=SimpleNamespace(now=lambda: now))
        with patch.object(worker, "_run", worker._tick):
            worker.start()
            worker._thread.join()
        """
    )
    engine = create_engine(db_url)
    try:
        for boot in range(max_attempts + 2):
            result = subprocess.run(
                [sys.executable, "-c", script, db_url, str(max_attempts), str(boot)],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            assert result.returncode == (137 if boot < max_attempts else 0), result.stderr
            with Session(engine) as session:
                row = session.exec(select(JobRecord)).one()
                if boot < max_attempts:
                    assert (row.status, row.attempts) == ("running", boot)
                    assert row.completed_at is None
                else:
                    assert (row.status, row.attempts) == ("failed", max_attempts)
                    assert row.completed_at is not None
                    assert "Worker stopped" in row.last_error
    finally:
        engine.dispose()


def test_orphan_recovery_is_no_op_when_no_running_rows(engine) -> None:
    """The recovery query runs unconditionally on ``start()``; assert
    it's harmless when there's nothing to recover (the common case)."""

    @pq.register
    def noop() -> None:
        return None

    with Session(engine) as session:
        # One pending row, no running rows. Recovery must leave it alone.
        row = JobRecord(
            function_ref=f"{noop.__module__}.{noop.__qualname__}",
            args_json="{}",
            status="pending",
        )
        session.add(row)
        session.commit()

    worker = JobWorker(engine, clock=FakeClock())
    worker._recover_orphan_running()

    with Session(engine) as session:
        row = session.exec(select(JobRecord)).first()
        assert row is not None
        assert row.status == "pending"  # untouched


def test_pending_job_survives_worker_restart(engine) -> None:
    """The "durable" part of the durable queue: a pending row written
    by one worker instance must be picked up by a NEW worker instance
    against the same DB. The whole point of writing rows to disk
    instead of in-memory ``BackgroundTasks``."""
    ran: list[str] = []

    @pq.register
    def record(tag: str) -> None:
        ran.append(tag)

    # "Old" worker (simulating the process before restart) writes the row.
    with Session(engine) as session:
        row = JobRecord(
            function_ref=f"{record.__module__}.{record.__qualname__}",
            args_json='{"tag": "persisted"}',
        )
        session.add(row)
        session.commit()

    # Build a brand-new worker — same engine, fresh JobWorker. Simulates
    # the process restart.
    new_worker = JobWorker(engine, clock=FakeClock())
    new_worker._tick()

    assert ran == ["persisted"]


# --------------------------------------------------------------- contention


def test_atomic_claim_prevents_double_execution(engine) -> None:
    """Two workers, one row, one execution. The atomic
    ``UPDATE ... WHERE status='pending'`` claim is what makes this
    safe — without it, both workers would read 'pending' and both
    would run the function."""

    @pq.register
    def slow_job() -> None:
        return None  # unused — we exercise the claim, not the body

    with Session(engine) as session:
        row = JobRecord(
            function_ref=f"{slow_job.__module__}.{slow_job.__qualname__}",
            args_json="{}",
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    clock = FakeClock()
    worker_a = JobWorker(engine, clock=clock)
    worker_b = JobWorker(engine, clock=clock)

    # Both workers see the pending row, both attempt to claim — only one wins.
    a_won = worker_a._claim(job_id)
    b_won = worker_b._claim(job_id)
    assert a_won != b_won, "exactly one claim must win"
    assert a_won is True
    assert b_won is False


# --------------------------------------------------------------- shutdown


def test_worker_thread_starts_and_stops_cleanly(engine) -> None:
    """``start()`` spawns a daemon thread; ``stop()`` signals + joins
    within the timeout. No leaked threads, no hung shutdowns."""
    worker = JobWorker(engine, clock=FakeClock(), poll_interval_seconds=0.01)
    worker.start()
    assert worker._thread is not None
    assert worker._thread.is_alive()
    worker.stop(timeout=2.0)
    # After stop, the thread reference is cleared and (if it was still
    # alive) it's been joined. Either way it's no longer in the runnable
    # set — the only thing that matters for orderly shutdown.
    assert worker._thread is None


def test_worker_start_is_idempotent(engine) -> None:
    """Calling ``start()`` twice doesn't spawn two threads — the
    second call is a no-op. Without this guard a noisy uvicorn
    reload cycle could double-start the worker."""
    worker = JobWorker(engine, clock=FakeClock(), poll_interval_seconds=0.01)
    worker.start()
    first_thread = worker._thread
    worker.start()
    assert worker._thread is first_thread
    worker.stop(timeout=2.0)


# --------------------------------------------------------------- projection


def test_record_to_dict_emits_iso_timestamps(engine) -> None:
    """The CLI/MCP shared projection must emit ISO 8601 strings (or
    None) for every timestamp column — keeps ``--json`` output
    interchangeable with the MCP envelope without per-surface
    rendering logic."""
    now = datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC)
    row = JobRecord(
        function_ref="mymodule.fn",
        args_json='{"k": "v"}',
        enqueued_at=now,
        attempts=2,
        status="failed",
        last_error="something",
        started_at=now,
        completed_at=now,
    )
    out = _record_to_dict(row)
    assert out["function_ref"] == "mymodule.fn"
    assert out["args_json"] == '{"k": "v"}'
    assert out["status"] == "failed"
    assert out["attempts"] == 2
    assert out["last_error"] == "something"
    assert out["enqueued_at"] == now.isoformat()
    assert out["started_at"] == now.isoformat()
    assert out["completed_at"] == now.isoformat()


def test_record_to_dict_handles_none_timestamps(engine) -> None:
    """A freshly-enqueued row has ``started_at = completed_at = None``;
    the projection must round-trip them as JSON ``null``."""
    row = JobRecord(
        function_ref="mymodule.fn",
        args_json="{}",
    )
    out = _record_to_dict(row)
    assert out["started_at"] is None
    assert out["completed_at"] is None
    assert out["last_error"] is None


# --------------------------------------------------------------- create_app


def test_create_app_starts_worker_when_registry_populated(tmp_path) -> None:
    """``create_app`` spawns the worker thread iff at least one
    function has been registered. The presence of ``register``'d
    functions is parbaked's "the consumer wants the durable queue"
    signal — no overhead when the registry is empty (most apps).
    """
    from io import StringIO

    from fastapi import FastAPI

    from parbaked import runtime
    from parbaked.email import ConsoleEmail

    @pq.register
    def _noop() -> None:
        return None

    runtime._reset_for_tests()
    try:
        app = runtime.create_app(
            secrets_file=tmp_path / ".parbaked.json",
            database_url=f"sqlite:///{tmp_path / 'pb.db'}",
            admin_password="testadmin",
            email=ConsoleEmail(buffer=StringIO()),
            banner=False,
        )
        assert isinstance(app, FastAPI)
        worker = getattr(app.state, "parbaked_worker", None)
        assert worker is not None
        assert worker._thread is not None
        assert worker._thread.is_alive()
    finally:
        # Stop the worker so the test exits cleanly. The shutdown
        # handler is wired but FastAPI's shutdown only fires under an
        # ASGI lifecycle — direct attribute access works here.
        if "worker" in locals() and worker is not None:
            worker.stop(timeout=2.0)
        runtime._reset_for_tests()


def test_create_app_skips_worker_when_registry_empty(tmp_path) -> None:
    """When no function has been registered, ``create_app`` must NOT
    spawn the worker thread — burning a thread slot + ``ps`` line for
    an unused poller is the wrong default for the vast majority of
    parbaked apps that don't use the durable queue."""
    from io import StringIO

    from parbaked import runtime
    from parbaked.email import ConsoleEmail

    runtime._reset_for_tests()
    try:
        app = runtime.create_app(
            secrets_file=tmp_path / ".parbaked.json",
            database_url=f"sqlite:///{tmp_path / 'pb.db'}",
            admin_password="testadmin",
            email=ConsoleEmail(buffer=StringIO()),
            banner=False,
        )
        assert getattr(app.state, "parbaked_worker", None) is None
    finally:
        runtime._reset_for_tests()


def test_worker_stops_on_fastapi_shutdown_event(tmp_path) -> None:
    """The worker's ``stop`` runs on FastAPI's shutdown event so
    uvicorn / gunicorn can cycle the process cleanly. Test via
    :class:`TestClient`'s context-manager form, which fires startup
    + shutdown around the ``with`` block."""
    from io import StringIO

    from fastapi.testclient import TestClient

    from parbaked import runtime
    from parbaked.email import ConsoleEmail

    @pq.register
    def _noop() -> None:
        return None

    runtime._reset_for_tests()
    try:
        app = runtime.create_app(
            secrets_file=tmp_path / ".parbaked.json",
            database_url=f"sqlite:///{tmp_path / 'pb.db'}",
            admin_password="testadmin",
            email=ConsoleEmail(buffer=StringIO()),
            banner=False,
        )
        worker = app.state.parbaked_worker
        # ``TestClient`` as a context manager fires startup + shutdown.
        with TestClient(app):
            assert worker._thread is not None
            assert worker._thread.is_alive()
        # After the with-block, the shutdown handler should have
        # joined the worker thread.
        assert worker._thread is None
    finally:
        runtime._reset_for_tests()


# --------------------------------------------------------------- worker loop


def test_run_loop_exits_on_stop_event(engine) -> None:
    """Belt-and-braces: the polling loop must exit when the stop
    event is set, even when the queue is empty and the loop is
    sitting in its sleep call."""
    worker = JobWorker(engine, clock=FakeClock(), poll_interval_seconds=0.001)
    worker.start()
    # Give the thread a moment to actually enter the loop. We don't
    # want a fake-clock here because the loop is on a real OS thread
    # using the FakeClock; the thread will rapidly burn through ticks.
    worker.stop(timeout=2.0)
    # Confirmed quiet exit — no exception, no leaked thread.
    assert worker._thread is None


def test_worker_processes_multiple_pending_jobs_in_order(engine) -> None:
    """Two pending jobs in the same tick window are processed in
    enqueue-order (``ORDER BY enqueued_at``). This is the FIFO
    guarantee the CLI's ordered listing relies on."""
    order: list[str] = []

    @pq.register
    def record(tag: str) -> None:
        order.append(tag)

    base_path = f"{record.__module__}.{record.__qualname__}"
    with Session(engine) as session:
        first = JobRecord(
            function_ref=base_path,
            args_json='{"tag": "first"}',
            enqueued_at=datetime(2026, 5, 1, 10, 0, 0, tzinfo=UTC),
        )
        second = JobRecord(
            function_ref=base_path,
            args_json='{"tag": "second"}',
            enqueued_at=datetime(2026, 5, 1, 10, 0, 1, tzinfo=UTC),
        )
        session.add(first)
        session.add(second)
        session.commit()

    clock = FakeClock(start=datetime(2026, 5, 1, 11, 0, 0, tzinfo=UTC))
    worker = JobWorker(engine, clock=clock)
    worker._tick()
    worker._tick()

    assert order == ["first", "second"]


def test_concurrent_threaded_workers_dont_double_execute(tmp_path) -> None:
    """The contention contract under real threads: two ``JobWorker``
    threads pointed at the same engine, ten jobs, every job runs
    exactly once.

    Without the atomic ``UPDATE ... WHERE status='pending'`` claim,
    both workers would read each pending row, both would call the
    function, and ``runs`` would have duplicates. The assertion is
    "exactly N invocations for N rows."

    Uses a file-backed SQLite DB rather than the shared in-memory
    fixture: SQLite's connection objects aren't safe to share across
    threads (the connection-per-thread default exists for a reason),
    and the in-memory ``StaticPool`` would multiplex one connection
    across both worker threads → spurious "bad parameter" cursor
    errors that look like contention bugs but are really cross-thread
    cursor reuse.
    """
    db_path = tmp_path / "queue_contention.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(eng)

    runs: list[int] = []
    lock = threading.Lock()

    @pq.register
    def record_run(i: int) -> None:
        with lock:
            runs.append(i)

    path = f"{record_run.__module__}.{record_run.__qualname__}"
    with Session(eng) as session:
        for i in range(10):
            session.add(
                JobRecord(
                    function_ref=path,
                    args_json=f'{{"i": {i}}}',
                )
            )
        session.commit()

    worker_a = JobWorker(eng, clock=FakeClock(), poll_interval_seconds=0.001)
    worker_b = JobWorker(eng, clock=FakeClock(), poll_interval_seconds=0.001)
    worker_a.start()
    worker_b.start()

    # Wait for all 10 rows to land in ``done`` state. The loop is the
    # right primitive (rather than ``threading.Event.wait``) because
    # we're polling DB state, not signalling on completion of a single
    # operation.
    import time as _time

    deadline = _time.time() + 5.0
    while _time.time() < deadline:
        with Session(eng) as session:
            done_count = len(
                session.exec(select(JobRecord).where(JobRecord.status == "done")).all()
            )
        if done_count == 10:
            break
        _time.sleep(0.02)

    worker_a.stop(timeout=2.0)
    worker_b.stop(timeout=2.0)

    # Exactly 10 invocations: no double-execute. ``set`` collapses any
    # accidental duplicates so we can tell from the assertion text
    # whether it was a missed row or a duplicated run.
    assert len(runs) == 10, f"expected 10 invocations, got {len(runs)}"
    assert set(runs) == set(range(10))


# --------------------------------------------------------------- run_after (#446)
#
# Tests for the scheduling work in a4. The ``Clock`` seam (introduced
# in a3 for the backoff filter) does the heavy lifting — we use the
# same ``FakeClock`` that auto-advances so the suite stays sub-second
# even though scheduling is wall-clock-driven.


def test_run_after_in_future_holds_row_out_of_pickup(engine) -> None:
    """A pending row with ``run_after`` set to the future must not be
    picked up by the worker, even though it satisfies the backoff
    filter (``started_at IS NULL`` → backoff is trivially satisfied
    for a never-tried row)."""

    @pq.register
    def deferred() -> None:
        return None

    base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    with Session(engine) as session:
        row = JobRecord(
            function_ref=f"{deferred.__module__}.{deferred.__qualname__}",
            args_json="{}",
            run_after=base + timedelta(hours=1),
        )
        session.add(row)
        session.commit()

    clock = FakeClock(start=base)
    worker = JobWorker(engine, clock=clock)
    # The pickup must skip the row because ``run_after > now``.
    assert worker._pick_eligible_job() is None
    assert worker._tick() is False


def test_run_after_in_past_picks_up_immediately(engine) -> None:
    """A pending row whose ``run_after`` is already in the past behaves
    like an a3 row with no schedule — the worker picks it up on the
    next tick."""
    ran: list[str] = []

    @pq.register
    def deferred(tag: str) -> None:
        ran.append(tag)

    base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    with Session(engine) as session:
        row = JobRecord(
            function_ref=f"{deferred.__module__}.{deferred.__qualname__}",
            args_json='{"tag": "past"}',
            run_after=base - timedelta(hours=1),
        )
        session.add(row)
        session.commit()

    worker = JobWorker(engine, clock=FakeClock(start=base))
    assert worker._tick() is True
    assert ran == ["past"]


def test_clock_advance_makes_future_run_after_eligible(engine) -> None:
    """The whole point of the ``Clock`` seam: ``advance()`` past the
    scheduled instant flips an ineligible row to eligible without any
    real time passing. Suite stays sub-second."""
    ran: list[str] = []

    @pq.register
    def deferred(tag: str) -> None:
        ran.append(tag)

    base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    with Session(engine) as session:
        row = JobRecord(
            function_ref=f"{deferred.__module__}.{deferred.__qualname__}",
            args_json='{"tag": "scheduled"}',
            run_after=base + timedelta(minutes=30),
        )
        session.add(row)
        session.commit()

    clock = FakeClock(start=base)
    worker = JobWorker(engine, clock=clock)
    # Before the deadline — ineligible.
    assert worker._pick_eligible_job() is None
    # Advance past the deadline — now eligible.
    clock.advance(31 * 60)
    assert worker._tick() is True
    assert ran == ["scheduled"]


def test_enqueue_accepts_run_after(patched_active, engine) -> None:
    """``enqueue(fn, run_after=...)`` writes the ISO timestamp into the
    row so the worker's filter has something to compare against on the
    next poll.

    Note: SQLite's TIMESTAMP adapter drops ``tzinfo`` on round-trip
    through the ORM (documented in :func:`parbaked.queue._as_utc`), so
    the read-back is naive even though the writer side passes an aware
    datetime. The queue is documented UTC-only on both ends, and the
    worker's eligibility filter re-attaches UTC on read — same
    discipline ``_claim`` follows for ``started_at``.
    """

    @pq.register
    def deferred(tag: str) -> None:
        return None

    when = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    job = pq.enqueue(deferred, run_after=when, tag="later")
    with Session(engine) as session:
        row = session.get(JobRecord, job.id)
        assert row is not None
        # Compare on the naive-equivalent — SQLite-on-SQLAlchemy round
        # trip strips the tz. The worker's filter re-attaches UTC at
        # read time so the comparison is correct in practice.
        assert row.run_after is not None
        assert row.run_after.replace(tzinfo=UTC) == when


def test_enqueue_default_run_after_is_none(patched_active, engine) -> None:
    """Back-compat: not passing ``run_after`` leaves the column as
    ``None``, matching the a3 "run as soon as possible" semantic.
    Every existing a3 test relies on this."""

    @pq.register
    def immediate(tag: str) -> None:
        return None

    job = pq.enqueue(immediate, tag="now")
    with Session(engine) as session:
        row = session.get(JobRecord, job.id)
        assert row is not None
        assert row.run_after is None


def test_record_to_dict_includes_run_after(engine) -> None:
    """The CLI/MCP-shared projection must surface the scheduled time so
    operators using ``parbaked jobs list --json`` can see what's been
    deferred. ``None`` rounds-trips as JSON ``null``."""
    when = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    row_scheduled = JobRecord(
        function_ref="m.fn",
        args_json="{}",
        run_after=when,
    )
    row_default = JobRecord(function_ref="m.fn", args_json="{}")
    assert _record_to_dict(row_scheduled)["run_after"] == when.isoformat()
    assert _record_to_dict(row_default)["run_after"] is None


# --------------------------------------------------------------- operations (#446)
#
# ``retry_job`` / ``cancel_job`` / ``purge_jobs`` are the single source
# of truth for the CLI + MCP surfaces. Tests exercise them against a
# real engine so the SQLAlchemy semantics (delete cascade, terminal-
# status filter, etc.) are covered.


def test_retry_job_resets_failed_row_to_pending(engine) -> None:
    """A ``failed`` row gets a fresh attempt budget on retry — status
    flips to ``pending``, ``attempts`` zeroed, ``last_error`` cleared,
    ``started_at`` / ``completed_at`` wiped so the next pickup behaves
    like a freshly-enqueued job."""

    @pq.register
    def fn() -> None:
        return None

    base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    with Session(engine) as session:
        row = JobRecord(
            function_ref=f"{fn.__module__}.{fn.__qualname__}",
            args_json="{}",
            status="failed",
            attempts=3,
            last_error="boom",
            started_at=base,
            completed_at=base,
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    out = pq.retry_job(job_id, engine)
    assert out["ok"] is True
    assert out["changed"] is True
    assert out["previous_status"] == "failed"
    assert out["status"] == "pending"

    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "pending"
        assert row.attempts == 0
        assert row.last_error is None
        assert row.started_at is None
        assert row.completed_at is None


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_retried_job_with_unreadable_policy_does_not_block_queue(engine) -> None:
    calls = []

    @pq.register
    def run(name: str) -> None:
        calls.append(name)

    path = f"{run.__module__}.{run.__qualname__}"
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO _parbaked_jobs "
            "(function_ref, args_json, enqueued_at, attempts, status, policy_json) "
            "VALUES (?, ?, '2020-01-01', 0, 'running', X'FF'), "
            "(?, ?, '2020-01-02', 0, 'pending', NULL)",
            (path, '{"name":"corrupt"}', path, '{"name":"healthy"}'),
        )
    worker = JobWorker(engine, clock=FakeClock())
    worker._recover_orphan_running()
    with Session(engine) as session:
        corrupt, healthy = session.exec(select(JobRecord).order_by(JobRecord.id)).all()
        assert corrupt.status == "failed"

    out = pq.retry_job(corrupt.id, engine)
    assert out["ok"] and out["changed"] and out["status"] == "pending"

    assert worker._tick()
    assert calls == ["healthy"]
    with Session(engine) as session:
        row = session.get(JobRecord, corrupt.id)
        assert (row.status, row.attempts, row.policy_json) == ("failed", 0, b"\xff")
        assert row.last_error == "Job retry policy could not be decoded"
        assert row.completed_at is not None
        assert session.get(JobRecord, healthy.id).status == "done"


def test_retry_job_rejects_running_row(engine) -> None:
    """Retrying a ``running`` row would race the worker — reject with
    a clear error rather than corrupting in-flight state."""
    with Session(engine) as session:
        row = JobRecord(
            function_ref="m.fn",
            args_json="{}",
            status="running",
            started_at=datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC),
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    out = pq.retry_job(job_id, engine)
    assert out["ok"] is False
    assert "running" in out["error"]


def test_retry_running_hint_does_not_suggest_cancelling(
    engine, hermetic_parbaked_env: None
) -> None:
    with Session(engine) as session:
        row = JobRecord(function_ref="m.fn", args_json="{}", status="running")
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    error = pq.retry_job(job_id, engine)["error"]
    assert "cannot be retried or cancelled" in error
    assert "cancel it" not in error
    assert "done or failed" in error
    assert "pending" in error


def test_retry_job_idempotent_on_pending(engine) -> None:
    """A ``pending`` row is already where retry would leave it —
    return ``changed=False`` rather than touching it."""
    with Session(engine) as session:
        row = JobRecord(
            function_ref="m.fn",
            args_json="{}",
            status="pending",
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    out = pq.retry_job(job_id, engine)
    assert out["ok"] is True
    assert out["changed"] is False
    assert out["previous_status"] == "pending"


def test_retry_job_missing_id_returns_error(engine) -> None:
    """A clean error envelope for an id that doesn't exist — the CLI
    surfaces this to the operator as "no job with id N"."""
    out = pq.retry_job(99999, engine)
    assert out["ok"] is False
    assert "no job with id 99999" in out["error"]


def test_retry_job_handles_done_and_cancelled(engine) -> None:
    """Both ``done`` and ``cancelled`` are retryable — they're
    terminal but not in-flight, so resetting them is safe."""
    with Session(engine) as session:
        done_row = JobRecord(
            function_ref="m.fn",
            args_json="{}",
            status="done",
            completed_at=datetime(2026, 6, 1, tzinfo=UTC),
        )
        cancelled_row = JobRecord(
            function_ref="m.fn",
            args_json="{}",
            status="cancelled",
            completed_at=datetime(2026, 6, 1, tzinfo=UTC),
        )
        session.add(done_row)
        session.add(cancelled_row)
        session.commit()
        session.refresh(done_row)
        session.refresh(cancelled_row)
        done_id, cancelled_id = done_row.id, cancelled_row.id

    assert pq.retry_job(done_id, engine)["previous_status"] == "done"
    assert pq.retry_job(cancelled_id, engine)["previous_status"] == "cancelled"

    with Session(engine) as session:
        for jid in (done_id, cancelled_id):
            row = session.get(JobRecord, jid)
            assert row.status == "pending"


def test_cancel_job_flips_pending_to_cancelled(engine) -> None:
    """The happy path for cancel — a pending row becomes cancelled with
    ``completed_at`` stamped so a future purge sweep can find it."""
    with Session(engine) as session:
        row = JobRecord(
            function_ref="m.fn",
            args_json="{}",
            status="pending",
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    out = pq.cancel_job(job_id, engine)
    assert out["ok"] is True
    assert out["status"] == "cancelled"
    assert out["previous_status"] == "pending"

    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "cancelled"
        assert row.completed_at is not None


def test_cancel_job_rejects_non_pending(engine) -> None:
    """Cancel is only valid for pending rows — running/done/failed/
    already-cancelled all reject with a clear error envelope."""
    with Session(engine) as session:
        rows = []
        for state in ("running", "done", "failed", "cancelled"):
            row = JobRecord(
                function_ref="m.fn",
                args_json="{}",
                status=state,
            )
            session.add(row)
            rows.append(row)
        session.commit()
        for row in rows:
            session.refresh(row)
        ids_by_state = {row.status: row.id for row in rows}

    for state, jid in ids_by_state.items():
        out = pq.cancel_job(jid, engine)
        assert out["ok"] is False, f"cancel should reject {state}"
        assert state in out["error"]


def test_cancel_job_missing_id_returns_error(engine) -> None:
    """Symmetric with retry_job's missing-id envelope."""
    out = pq.cancel_job(99999, engine)
    assert out["ok"] is False


def test_worker_skips_cancelled_rows(engine) -> None:
    """The worker's pickup query already filters ``status='pending'``
    so cancelled rows are naturally invisible — assert it explicitly
    so any future query refactor that drops the filter trips this
    test."""
    ran: list[int] = []

    @pq.register
    def fn(i: int) -> None:
        ran.append(i)

    with Session(engine) as session:
        session.add(
            JobRecord(
                function_ref=f"{fn.__module__}.{fn.__qualname__}",
                args_json='{"i": 1}',
                status="cancelled",
            )
        )
        session.add(
            JobRecord(
                function_ref=f"{fn.__module__}.{fn.__qualname__}",
                args_json='{"i": 2}',
                status="pending",
            )
        )
        session.commit()

    worker = JobWorker(engine, clock=FakeClock())
    worker._tick()
    worker._tick()
    assert ran == [2], "only the pending row should have run"


def test_purge_jobs_deletes_terminal_rows_older_than_cutoff(engine) -> None:
    """The default ``purge_jobs(...)`` call deletes ``done`` + ``failed``
    rows whose ``completed_at`` is more than 7 days old."""
    now = datetime.now(UTC)
    old_done = JobRecord(
        function_ref="m.fn",
        args_json="{}",
        status="done",
        completed_at=now - timedelta(days=14),
    )
    fresh_done = JobRecord(
        function_ref="m.fn",
        args_json="{}",
        status="done",
        completed_at=now - timedelta(hours=1),
    )
    old_failed = JobRecord(
        function_ref="m.fn",
        args_json="{}",
        status="failed",
        completed_at=now - timedelta(days=30),
    )
    old_cancelled = JobRecord(
        function_ref="m.fn",
        args_json="{}",
        status="cancelled",
        completed_at=now - timedelta(days=30),
    )
    old_pending = JobRecord(
        function_ref="m.fn",
        args_json="{}",
        status="pending",
    )
    with Session(engine) as session:
        for row in (old_done, fresh_done, old_failed, old_cancelled, old_pending):
            session.add(row)
        session.commit()

    out = pq.purge_jobs(engine)  # defaults: done+failed, 7 days
    assert out["ok"] is True
    # ``old_done`` + ``old_failed`` match; ``old_cancelled`` is
    # excluded from the default status set; ``fresh_done`` is inside
    # the cutoff window; ``old_pending`` is non-terminal so it doesn't
    # qualify for purge regardless of age.
    assert out["deleted"] == 2

    with Session(engine) as session:
        survivors = session.exec(select(JobRecord)).all()
        survivor_statuses = sorted(row.status for row in survivors)
    assert survivor_statuses == ["cancelled", "done", "pending"]


def test_purge_jobs_explicit_cancelled_status_deletes_cancelled(engine) -> None:
    """``cancelled`` is excluded from the default for audit purposes,
    but explicitly naming it in ``statuses=`` lets the operator opt
    in to sweeping cancelled rows too."""
    now = datetime.now(UTC)
    with Session(engine) as session:
        session.add(
            JobRecord(
                function_ref="m.fn",
                args_json="{}",
                status="cancelled",
                completed_at=now - timedelta(days=30),
            )
        )
        session.commit()

    out = pq.purge_jobs(engine, statuses=frozenset({"cancelled"}))
    assert out["ok"] is True
    assert out["deleted"] == 1


def test_purge_jobs_rejects_non_terminal_statuses(engine) -> None:
    """Passing ``pending`` or ``running`` in ``statuses=`` would race
    the worker — refuse rather than silently ignore."""
    out = pq.purge_jobs(engine, statuses=frozenset({"pending"}))
    assert out["ok"] is False
    assert "non-terminal" in out["error"]


def test_purge_jobs_skips_rows_inside_cutoff(engine) -> None:
    """A row in a terminal status but younger than the cutoff stays."""
    now = datetime.now(UTC)
    with Session(engine) as session:
        session.add(
            JobRecord(
                function_ref="m.fn",
                args_json="{}",
                status="done",
                completed_at=now - timedelta(hours=1),
            )
        )
        session.commit()

    out = pq.purge_jobs(engine, older_than_seconds=86400)
    assert out["deleted"] == 0


# -------------- #968: purge handles corrupt-timestamp terminal rows -----
#
# Pre-#968, the cutoff comparison was a SQL string-vs-datetime: a non-ISO
# ``completed_at`` value (``'also-bad'`` from a raw-sqlite hand-edit) never
# matched the ``WHERE completed_at < cutoff`` predicate, so the row was
# silently skipped and only removable via manual SQL. Sibling-fix of
# #913 / #952 on the purge path.


def _seed_corrupt_completed_at(engine, status: str = "done") -> int:
    """Inject a terminal row with a non-ISO ``completed_at`` via raw SQL,
    bypassing SQLModel's validation. Mirrors the TESTER #968 reproducer
    shape — the same trick a hand-edited DB would represent. Returns
    the inserted row's id."""
    with engine.connect() as conn:
        conn.execute(
            pq.text(
                "INSERT INTO _parbaked_jobs "
                "(function_ref, args_json, enqueued_at, attempts, status, "
                "completed_at) VALUES "
                "(:fn, '{}', :enq, 0, :st, 'also-bad')"
            ),
            {
                "fn": "m.fn",
                "enq": (datetime.now(UTC) - timedelta(days=30)).isoformat(),
                "st": status,
            },
        )
        row_id = conn.execute(
            pq.text("SELECT id FROM _parbaked_jobs ORDER BY id DESC LIMIT 1")
        ).scalar_one()
        conn.commit()
    return row_id


def test_purge_jobs_surfaces_corrupt_timestamp_rows(engine) -> None:
    """#968: a terminal row with a non-ISO ``completed_at`` (raw-sqlite
    hand-edit) is surfaced in the envelope as ``corrupt_skipped`` rather
    than silently skipped by the SQL string-vs-datetime cutoff."""
    now = datetime.now(UTC)
    # Healthy old row (should be deleted) + corrupt-timestamp row (should
    # be skipped and surfaced).
    with Session(engine) as session:
        session.add(
            JobRecord(
                function_ref="m.fn",
                args_json="{}",
                status="done",
                completed_at=now - timedelta(days=30),
            )
        )
        session.commit()
    corrupt_id = _seed_corrupt_completed_at(engine)

    out = pq.purge_jobs(engine, older_than_seconds=86400)
    assert out["ok"] is True
    assert out["deleted"] == 1  # healthy row only
    assert out["corrupt_skipped"] == 1
    assert out["corrupt_deleted"] == 0
    # The corrupt row survives in the table — operator must opt in.
    with engine.connect() as conn:
        survivors = conn.execute(pq.text("SELECT id FROM _parbaked_jobs")).all()
    assert [r[0] for r in survivors] == [corrupt_id]


def test_purge_jobs_include_corrupt_deletes_corrupt_rows(engine) -> None:
    """#968 escape hatch: ``include_corrupt=True`` opts the operator
    in to deleting corrupt-timestamp terminal rows. Count lands in
    ``corrupt_deleted``."""
    _seed_corrupt_completed_at(engine, status="done")
    _seed_corrupt_completed_at(engine, status="failed")

    out = pq.purge_jobs(engine, older_than_seconds=1, include_corrupt=True)
    assert out["ok"] is True
    assert out["corrupt_skipped"] == 0
    assert out["corrupt_deleted"] == 2
    # ``deleted`` is the total — eligible + corrupt — so the operator's
    # "purged N row(s)" line stays correct.
    assert out["deleted"] == 2
    with engine.connect() as conn:
        survivors = conn.execute(pq.text("SELECT id FROM _parbaked_jobs")).all()
    assert survivors == []


def test_purge_jobs_corrupt_row_inside_status_filter_only(engine) -> None:
    """``--status cancelled`` should only consider cancelled rows for
    the corrupt-skipped count — a corrupt ``done`` row outside the
    chosen status set isn't this sweep's business."""
    _seed_corrupt_completed_at(engine, status="done")  # OUT of scope

    out = pq.purge_jobs(
        engine,
        older_than_seconds=1,
        statuses=frozenset({"cancelled"}),
    )
    assert out["ok"] is True
    assert out["corrupt_skipped"] == 0
    assert out["corrupt_deleted"] == 0
    assert out["deleted"] == 0


def test_purge_jobs_corrupt_completed_at_does_not_block_eligible_sweep(
    engine,
) -> None:
    """The presence of a corrupt-timestamp row must NOT block deletion
    of eligible rows in the same sweep. Pre-#968 the SQL filter
    silently dropped the corrupt row (no crash but also no surface);
    the new raw-SQL candidate scan must still delete every eligible
    row regardless of corruption neighbours."""
    now = datetime.now(UTC)
    with Session(engine) as session:
        for _ in range(3):
            session.add(
                JobRecord(
                    function_ref="m.fn",
                    args_json="{}",
                    status="done",
                    completed_at=now - timedelta(days=30),
                )
            )
        session.commit()
    _seed_corrupt_completed_at(engine)

    out = pq.purge_jobs(engine, older_than_seconds=86400)
    assert out["ok"] is True
    assert out["deleted"] == 3
    assert out["corrupt_skipped"] == 1


def test_parse_older_than_accepts_days_and_hours() -> None:
    """Spec: ``Nd`` and ``Nh`` only."""
    assert pq.parse_older_than("7d") == 7 * 86400
    assert pq.parse_older_than("1d") == 86400
    assert pq.parse_older_than("24h") == 24 * 3600
    assert pq.parse_older_than("1h") == 3600


def test_parse_older_than_rejects_invalid_shapes() -> None:
    """Anything other than ``Ns`` / ``Nm`` / ``Nh`` / ``Nd`` raises a
    clear error. ``s`` (seconds) and ``m`` (minutes) joined the
    accepted suffix set in #506 — see ``test_parse_older_than_accepts_minutes_and_seconds``."""
    # Note: ``7m`` IS valid post-#506.
    for bad in ("", "7", "abc", "0d", "-1h", "7.5d", "7y", "7w"):
        try:
            pq.parse_older_than(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad!r}")


def test_parse_older_than_bogus_value_error_shows_varied_unit_examples() -> None:
    """#1000: ``--older-than bogus`` lands in the integer-parse branch
    (the trailing 's' of "bogus" IS a valid suffix), and the error's
    examples used to echo that accidental suffix twice (``'7s', '24s'``)
    — reading as "only seconds are valid". The examples must show the
    full unit spread so the operator learns d/h/m/s are all accepted.
    """
    with pytest.raises(ValueError) as excinfo:
        pq.parse_older_than("bogus")
    msg = str(excinfo.value)
    for example in ("'7d'", "'24h'", "'30m'", "'60s'"):
        assert example in msg, msg


def test_parse_older_than_accepts_minutes_and_seconds() -> None:
    """#506: ``m`` (minutes) and ``s`` (seconds) joined the existing
    ``h`` / ``d`` suffix set so operators and smoke tests can express
    short cutoff ages without the ``24h``-or-bigger rounding awkwardness.
    """
    assert pq.parse_older_than("60s") == 60
    assert pq.parse_older_than("1s") == 1
    assert pq.parse_older_than("30m") == 30 * 60
    assert pq.parse_older_than("1m") == 60
    assert pq.parse_older_than("24h") == 24 * 3600
    assert pq.parse_older_than("1d") == 86400


# -------------------- timestamp tz uniformity (#1005) --------------------


def test_record_to_dict_emits_uniform_tz_aware_timestamps(engine) -> None:
    """#1005: a single record must emit ALL timestamps tz-aware
    (``+00:00``), regardless of which write path stored each column.

    The stored text genuinely varies: ORM writes (``enqueued_at``
    default, ``completed_at`` assignment) go through SQLAlchemy's
    sqlite DATETIME bind processor which STRIPS the offset, while the
    worker's raw ``conn.execute`` claim (``started_at``) hits the
    sqlite3 driver adapter which KEEPS it. Pre-fix
    ``jobs list --json`` / MCP therefore mixed
    ``2026-...T..:..:..`` and ``2026-...T..:..:..+00:00`` inside one
    record. This test reproduces the REAL mixed-path record (ORM
    enqueue + raw-SQL claim + ORM complete) and pins the shared
    projection — ``parbaked.cli.jobs.list_jobs`` and the MCP
    ``tool_jobs_list`` both build their envelopes from
    ``_record_to_dict``, so one pin covers both surfaces.
    """
    from sqlmodel import Session, select
    from sqlmodel import text as _text

    with Session(engine) as s:
        row = pq.JobRecord(
            function_ref="m.f",
            args_json="{}",
            run_after=datetime.now(UTC) + timedelta(hours=1),
        )
        s.add(row)
        s.commit()
        rid = row.id

    # The worker's claim path verbatim: raw conn.execute, aware param.
    with engine.begin() as conn:
        conn.execute(
            _text("UPDATE _parbaked_jobs SET status='running', started_at=:now WHERE id=:id"),
            {"id": rid, "now": datetime.now(UTC)},
        )

    with Session(engine) as s:
        row = s.exec(select(pq.JobRecord).where(pq.JobRecord.id == rid)).one()
        row.status = "done"
        row.completed_at = datetime.now(UTC)
        s.add(row)
        s.commit()

    with Session(engine) as s:
        row = s.exec(select(pq.JobRecord).where(pq.JobRecord.id == rid)).one()
        d = pq._record_to_dict(row)

    for field in ("enqueued_at", "started_at", "completed_at", "run_after"):
        assert d[field] is not None, field
        assert d[field].endswith("+00:00"), (
            f"{field} emitted without tz offset: {d[field]!r} — "
            "intra-record tz inconsistency (#1005)"
        )


def test_jobs_list_surfaces_share_the_projection() -> None:
    """Source-level pin that BOTH jobs-list surfaces build their
    envelopes from ``_record_to_dict`` — the precondition that makes
    the #1005 projection fix (and any future field change) reach CLI
    ``--json`` and MCP simultaneously instead of drifting.
    """
    import inspect

    from parbaked.cli import jobs as cli_jobs
    from parbaked.mcp.tools import jobs as mcp_jobs

    assert "_record_to_dict(row)" in inspect.getsource(cli_jobs.list_jobs)
    assert "_record_to_dict(row)" in inspect.getsource(mcp_jobs.tool_jobs_list)


# -------------------- JobRecord.__repr__ (#505) --------------------


def test_jobrecord_repr_is_compact_and_truncates_args_json() -> None:
    """#505: ``str()`` / ``repr()`` of a JobRecord used to dump every
    column INCLUDING the full ``args_json`` payload — so the natural
    pattern ``return {"job_id": str(enqueue(...))}`` (or any consumer
    that logged the enqueue return value) emitted unreadable
    multi-field output with arbitrarily large JSON inline. The custom
    repr truncates ``args_json`` to ~40 chars + ellipsis, keeps the
    repr well under 200 chars, and surfaces only id + function_ref +
    status + a preview of args_json (the four fields an operator
    actually wants when grepping logs).
    """
    record = JobRecord(
        id=7,
        function_ref="m.fn",
        args_json="a" * 1000,
        status="pending",
    )
    r = repr(record)
    # Compact — full repr must be much shorter than the raw args.
    assert len(r) < 200, f"repr too long: {len(r)} chars"
    # Surfaces the fields anyone actually looks at.
    assert "id=7" in r
    assert "m.fn" in r
    assert "pending" in r
    # And critically the 1000-char args_json payload is truncated, not
    # spliced verbatim.
    assert "a" * 1000 not in r
    assert "..." in r


def test_jobrecord_repr_does_not_truncate_short_args_json() -> None:
    """Short args_json values pass through unchanged — the truncation
    threshold only fires when the raw payload would dominate the repr.
    """
    record = JobRecord(
        id=1,
        function_ref="m.fn",
        args_json='{"k": "v"}',
        status="done",
    )
    r = repr(record)
    assert '{"k": "v"}' in r
    assert "..." not in r


# --------------------------------------------------------------- #10: script-bootstrap


@pytest.fixture
def _hooks_aliased_modules(tmp_path, monkeypatch) -> Iterator[tuple[Any, Any]]:
    """Materialise a ``hooks.py`` on disk and import it under BOTH names —
    ``hooks`` (the script's natural import) and ``parbaked_consumer_hooks``
    (the runtime's autoload name) — so tests can exercise the
    canonicalisation path without booting :func:`create_app`.

    The two modules share a single source file so the loaded function
    objects have matching ``__code__.co_filename`` — which is the
    aliasing test :func:`_canonicalise_dotted_path` performs.
    """
    src = tmp_path / "hooks.py"
    src.write_text(
        textwrap.dedent(
            """
            from parbaked.queue import register

            @register
            def send_followup(email: str) -> None:
                return None
            """
        )
    )

    def _load(module_name: str) -> Any:
        spec = importlib.util.spec_from_file_location(module_name, src)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module

    # Drop any prior cached copies so the test starts clean.
    sys.modules.pop("hooks", None)
    sys.modules.pop("parbaked_consumer_hooks", None)
    hooks_mod = _load("hooks")
    autoload_mod = _load("parbaked_consumer_hooks")
    try:
        yield hooks_mod, autoload_mod
    finally:
        sys.modules.pop("hooks", None)
        sys.modules.pop("parbaked_consumer_hooks", None)


def test_enqueue_canonicalises_hooks_to_autoloaded_module_name(
    patched_active, engine, _hooks_aliased_modules
) -> None:
    """#10: when the script does ``import hooks; enqueue(hooks.fn, ...)``
    and parbaked has autoloaded the same file as
    ``parbaked_consumer_hooks``, the recorded ``function_ref`` must be
    canonicalised to the autoload name so the worker can resolve it.

    Pre-fix, the row was written with ``function_ref="hooks.fn"`` and the
    worker process (which only autoloads ``parbaked_consumer_hooks``)
    flipped the row to ``failed`` silently.
    """
    hooks_mod, _autoload_mod = _hooks_aliased_modules

    # Sanity check: ``__module__`` reflects the script-style import.
    assert hooks_mod.send_followup.__module__ == "hooks"

    job = pq.enqueue(hooks_mod.send_followup, email="alice@example.com")
    assert job.function_ref == "parbaked_consumer_hooks.send_followup"


def test_enqueue_refuses_hooks_path_when_no_autoload_alias(patched_active, monkeypatch) -> None:
    """#10: a script that imports ``hooks`` BEFORE ``create_app`` autoloads
    ``parbaked_consumer_hooks`` will register ``hooks.fn`` only. The
    naive enqueue would write that path and the worker would never find
    it. The new refusal raises :class:`LookupError` at the enqueue call
    site with a message naming the autoload convention.

    No ``parbaked_consumer_hooks`` in ``sys.modules`` → canonicalisation
    is impossible → the registry check fires and we refuse.
    """
    monkeypatch.delitem(sys.modules, "parbaked_consumer_hooks", raising=False)

    # Build a function whose ``__module__`` is literally ``"hooks"`` —
    # mirrors what ``import hooks`` produces in an ad-hoc script.
    def send_followup(email: str) -> None:
        return None

    send_followup.__module__ = "hooks"
    send_followup.__qualname__ = "send_followup"

    with pytest.raises(LookupError, match=r"parbaked_consumer_hooks"):
        pq.enqueue(send_followup, email="alice@example.com")


def test_enqueue_does_not_canonicalise_unrelated_hooks_module(
    patched_active, tmp_path, monkeypatch
) -> None:
    """A user-facing module that happens to be named ``hooks`` but is NOT
    the autoloaded ``hooks.py`` (different source file, distinct
    ``__code__.co_filename``) must NOT be silently rewritten. Aliasing
    is gated on shared source filename — a name collision alone isn't
    enough to trigger the rewrite.
    """
    # Build ``parbaked_consumer_hooks`` from one source file...
    autoload_src = tmp_path / "autoload_hooks.py"
    autoload_src.write_text(
        textwrap.dedent(
            """
            def send_followup(email):
                return None
            """
        )
    )
    spec = importlib.util.spec_from_file_location("parbaked_consumer_hooks", autoload_src)
    assert spec is not None and spec.loader is not None
    autoload_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "parbaked_consumer_hooks", autoload_mod)
    spec.loader.exec_module(autoload_mod)
    pq._REGISTRY["parbaked_consumer_hooks.send_followup"] = autoload_mod.send_followup

    # ...and an unrelated ``hooks`` module from a DIFFERENT source file.
    unrelated_src = tmp_path / "unrelated_hooks.py"
    unrelated_src.write_text(
        textwrap.dedent(
            """
            def send_followup(email):
                return None
            """
        )
    )
    hooks_spec = importlib.util.spec_from_file_location("hooks", unrelated_src)
    assert hooks_spec is not None and hooks_spec.loader is not None
    hooks_mod = importlib.util.module_from_spec(hooks_spec)
    monkeypatch.setitem(sys.modules, "hooks", hooks_mod)
    hooks_spec.loader.exec_module(hooks_mod)
    pq._REGISTRY["hooks.send_followup"] = hooks_mod.send_followup

    # Sanity: the two functions are from genuinely-different files.
    assert (
        hooks_mod.send_followup.__code__.co_filename
        != autoload_mod.send_followup.__code__.co_filename
    )

    job = pq.enqueue(hooks_mod.send_followup, email="alice@example.com")
    # Filenames differ → no rewrite → the original ``hooks.`` path persists.
    assert job.function_ref == "hooks.send_followup"


def test_in_process_register_then_enqueue_still_works(patched_active, engine) -> None:
    """Regression guard: the existing in-process pattern (define + register
    + enqueue in the same module) must keep working unchanged after the
    canonicalisation + refusal lands. The fix targets the script-
    bootstrap surface only.
    """

    @pq.register
    def send_welcome(user_id: int) -> None:
        return None

    job = pq.enqueue(send_welcome, user_id=42)
    assert job.status == "pending"
    assert job.function_ref.endswith(".send_welcome")


def test_worker_resolves_canonicalised_function_ref_end_to_end(
    engine, _hooks_aliased_modules
) -> None:
    """End-to-end: after canonicalisation writes
    ``parbaked_consumer_hooks.fn`` into the row, the worker (whose
    registry only carries the autoload-side function) must resolve it
    and run the function. This is the load-bearing claim of the fix —
    proving the two halves agree across the on-disk hand-off.
    """
    _hooks_mod, autoload_mod = _hooks_aliased_modules
    ran: list[str] = []

    # Wire the autoload-side function so we can observe it being called.
    def autoload_target(email: str) -> None:
        ran.append(email)

    autoload_target.__module__ = "parbaked_consumer_hooks"
    autoload_target.__qualname__ = "send_followup"
    autoload_mod.send_followup = autoload_target
    pq._REGISTRY["parbaked_consumer_hooks.send_followup"] = autoload_target

    with Session(engine) as session:
        # Simulate what canonicalised enqueue writes.
        row = JobRecord(
            function_ref="parbaked_consumer_hooks.send_followup",
            args_json='{"email": "alice@example.com"}',
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)
    assert worker._tick() is True

    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "done"
    assert ran == ["alice@example.com"]


# ----------------------- a32 #2F: case-insensitive FS canonicalisation


def test_canonicalise_under_mixed_case_co_filename_apfs_ntfs(
    patched_active, tmp_path, monkeypatch
) -> None:
    """a32 #2F: on case-insensitive filesystems (macOS APFS, Windows NTFS)
    two import statements for the same on-disk file can record
    ``co_filename`` with differing casing — the path ``sys.path`` saw
    versus the path ``os.getcwd()`` produced. Pre-a32 the canonicalise
    helper compared the strings byte-for-byte, MISSED the alias on
    those filesystems, and silently flipped the row to ``failed`` —
    re-opening the trap PR #859 was meant to close. After a32 the
    helper uses :func:`os.path.samefile` (device+inode equality) so
    case-folding doesn't break the alias detection.

    Mocking strategy: rather than depend on whether the host
    filesystem is case-insensitive (CI runs on Linux ext4, the user
    runs on macOS APFS — we need ONE deterministic test), we:

    1. Build two real function objects in two real modules
       (``hooks`` and ``parbaked_consumer_hooks``) backed by the same
       physical source file.
    2. Force their ``__code__.co_filename`` to differ ONLY in case
       (e.g. ``/Path/With/Caps/hooks.py`` vs the all-lowercase
       variant).
    3. Patch :func:`os.path.samefile` to return ``True`` for that
       cased pair — simulating APFS / NTFS case-folding.

    On the a31 code path (string equality on ``co_filename``) the
    canonicalisation FAILS, ``function_ref`` stays as ``hooks.fn``,
    and the assertion below fires. On the a32 code path
    (:func:`os.path.samefile`) the alias is detected and the
    canonical autoload name is recorded.
    """
    src = tmp_path / "hooks.py"
    src.write_text(
        textwrap.dedent(
            """
            from parbaked.queue import register

            @register
            def send_followup(email: str) -> None:
                return None
            """
        )
    )

    def _load(module_name: str) -> Any:
        spec = importlib.util.spec_from_file_location(module_name, src)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module

    sys.modules.pop("hooks", None)
    sys.modules.pop("parbaked_consumer_hooks", None)
    try:
        hooks_mod = _load("hooks")
        autoload_mod = _load("parbaked_consumer_hooks")

        # Force the two co_filenames to differ ONLY in case. This is
        # the situation an APFS / NTFS user lands in when one import
        # statement reaches the file via a mixed-case sys.path entry
        # and the other via a lowercased os.getcwd().
        caps_path = str(src).replace("hooks.py", "Hooks.py")
        lower_path = str(src)
        assert caps_path.lower() == lower_path.lower()
        assert caps_path != lower_path

        # Replace __code__ on each side with a copy whose co_filename
        # reflects the differing cases. ``code.replace`` is the
        # documented way to mutate co_filename without rebuilding the
        # code object byte-by-byte.
        hooks_mod.send_followup.__code__ = hooks_mod.send_followup.__code__.replace(
            co_filename=caps_path
        )
        autoload_mod.send_followup.__code__ = autoload_mod.send_followup.__code__.replace(
            co_filename=lower_path
        )
        assert (
            hooks_mod.send_followup.__code__.co_filename
            != autoload_mod.send_followup.__code__.co_filename
        )

        # Simulate APFS / NTFS case-folding: samefile sees both paths
        # as the same on-disk file. Without this patch the test would
        # depend on host-FS sensitivity (non-deterministic across CI
        # and dev).
        real_samefile = os.path.samefile

        def _case_folding_samefile(a: str, b: str) -> bool:
            if {a, b} == {caps_path, lower_path}:
                return True
            return real_samefile(a, b)

        monkeypatch.setattr(os.path, "samefile", _case_folding_samefile)

        job = pq.enqueue(hooks_mod.send_followup, email="alice@example.com")
        assert job.function_ref == "parbaked_consumer_hooks.send_followup"
    finally:
        sys.modules.pop("hooks", None)
        sys.modules.pop("parbaked_consumer_hooks", None)


def test_canonicalise_falls_back_to_string_equality_when_samefile_raises(
    patched_active, tmp_path, monkeypatch
) -> None:
    """a32 #2F: when :func:`os.path.samefile` can't ``stat`` either side
    (file deleted between import and enqueue, permission denied, etc.)
    we fall back to the pre-a32 string equality. This preserves the
    cross-platform correctness PR #859 already shipped — on
    case-sensitive filesystems byte-for-byte string equality is
    correct, so the fallback path is still a sound canonicalisation
    test.
    """
    src = tmp_path / "hooks.py"
    src.write_text(
        textwrap.dedent(
            """
            from parbaked.queue import register

            @register
            def send_followup(email: str) -> None:
                return None
            """
        )
    )

    def _load(module_name: str) -> Any:
        spec = importlib.util.spec_from_file_location(module_name, src)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module

    sys.modules.pop("hooks", None)
    sys.modules.pop("parbaked_consumer_hooks", None)
    try:
        hooks_mod = _load("hooks")
        _load("parbaked_consumer_hooks")

        # Force samefile to raise — simulates the source file being
        # deleted from disk between import time and enqueue time.
        def _raise_fnf(_a: str, _b: str) -> bool:
            raise FileNotFoundError("simulated: source deleted")

        monkeypatch.setattr(os.path, "samefile", _raise_fnf)

        # Both functions share the same byte-for-byte co_filename
        # (real load from a single source file), so the fallback
        # string-equality path detects the alias.
        job = pq.enqueue(hooks_mod.send_followup, email="alice@example.com")
        assert job.function_ref == "parbaked_consumer_hooks.send_followup"
    finally:
        sys.modules.pop("hooks", None)
        sys.modules.pop("parbaked_consumer_hooks", None)


def test_canonicalise_negative_control_genuinely_different_files(
    patched_active, tmp_path, monkeypatch
) -> None:
    """a32 #2F negative control: when ``hooks`` and ``parbaked_consumer_hooks``
    are loaded from GENUINELY different source files (i.e. a user
    happens to have an unrelated module named ``hooks`` on their
    sys.path), the canonicalisation MUST NOT fire — even under the
    new :func:`os.path.samefile` test. ``samefile`` returns False for
    distinct inodes, so the device+inode check correctly preserves
    the original ``hooks.fn`` dotted path.

    This mirrors the pre-existing
    :func:`test_enqueue_does_not_canonicalise_unrelated_hooks_module`
    but is rewritten under the a32 helper to lock in the
    inode-comparison branch's negative case.
    """
    # parbaked_consumer_hooks from one file...
    autoload_src = tmp_path / "autoload_hooks.py"
    autoload_src.write_text(
        textwrap.dedent(
            """
            def send_followup(email):
                return None
            """
        )
    )
    spec = importlib.util.spec_from_file_location("parbaked_consumer_hooks", autoload_src)
    assert spec is not None and spec.loader is not None
    autoload_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "parbaked_consumer_hooks", autoload_mod)
    spec.loader.exec_module(autoload_mod)
    pq._REGISTRY["parbaked_consumer_hooks.send_followup"] = autoload_mod.send_followup

    # ...and an unrelated ``hooks`` module from a DIFFERENT file.
    unrelated_src = tmp_path / "unrelated_hooks.py"
    unrelated_src.write_text(
        textwrap.dedent(
            """
            def send_followup(email):
                return None
            """
        )
    )
    hooks_spec = importlib.util.spec_from_file_location("hooks", unrelated_src)
    assert hooks_spec is not None and hooks_spec.loader is not None
    hooks_mod = importlib.util.module_from_spec(hooks_spec)
    monkeypatch.setitem(sys.modules, "hooks", hooks_mod)
    hooks_spec.loader.exec_module(hooks_mod)
    pq._REGISTRY["hooks.send_followup"] = hooks_mod.send_followup

    # Distinct on-disk files → distinct inodes → samefile returns False.
    assert os.path.samefile(str(autoload_src), str(autoload_src)) is True
    assert os.path.samefile(str(autoload_src), str(unrelated_src)) is False

    job = pq.enqueue(hooks_mod.send_followup, email="alice@example.com")
    assert job.function_ref == "hooks.send_followup"


# -------------- #937: worker poll loop friendly-warn on corrupt row --------
#
# Pre-fix, an off-band corrupt ``_parbaked_jobs`` row (raw-sqlite tampering
# of a timestamp column) made :meth:`JobWorker._pick_eligible_job` raise
# raw ``ValueError`` from SQLAlchemy's row decoder; the outer except in
# :meth:`_run` ran ``logger.exception(...)`` which dumped a full
# traceback every ``poll_interval_seconds`` (default 2s) until the
# operator hand-fixed the row. Now: single rate-limited
# ``logger.warning`` per corruption signature with the same recovery
# hint the CLI envelope uses. Other exception shapes still go through
# ``logger.exception`` (a transient DB-locked / programming error is
# still worth a stack trace).


def _seed_corrupt_worker_row(engine, sql: str) -> None:
    """Helper: INSERT a corrupt ``_parbaked_jobs`` row via raw SQL,
    bypassing SQLModel validation. Mirrors the TESTER reproducer shape."""
    from sqlalchemy import text as _text

    with engine.begin() as conn:
        conn.execute(_text(sql))


def test_worker_run_corrupt_row_emits_single_warning_not_traceback(
    engine,
    caplog,
) -> None:
    """#937 + #996: a corrupt row emits one ``logger.warning(...)`` line
    and does NOT call ``logger.exception`` (no traceback in the log).

    #996 changed the mechanism: the corrupt row is now SKIPPED inside
    :meth:`_pick_eligible_job` (head-of-line skip-past) rather than
    raising out of ``_tick`` — so ``_tick`` returns ``False`` (nothing
    eligible) and the skip itself emits the single rate-limited recovery
    WARN. The #937 invariant (one warning, no traceback render) still
    holds.
    """
    import logging as _logging

    _seed_corrupt_worker_row(
        engine,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'NOT-A-TIMESTAMP', 0, 'pending')",
    )

    worker = JobWorker(engine, clock=FakeClock())
    with caplog.at_level(_logging.WARNING, logger="parbaked.queue"):
        # The corrupt row is skipped internally; _tick no longer raises.
        processed = worker._tick()
    assert processed is False, (
        "a DB holding only a corrupt pending row has nothing eligible — "
        "_tick should skip it and return False, not raise"
    )

    warnings = [
        rec
        for rec in caplog.records
        if rec.levelno == _logging.WARNING and "corrupt" in rec.getMessage().lower()
    ]
    assert len(warnings) == 1, f"expected exactly one corruption WARNING; got {warnings!r}"
    # Recovery hint mirrors the CLI envelope shape.
    msg = warnings[0].getMessage()
    assert "_parbaked_jobs" in msg
    assert "sqlite3" in msg
    # No exception payload attached (would produce a traceback render).
    assert warnings[0].exc_info is None, (
        f"corrupt-row WARNING must not carry exc_info (no traceback); got {warnings[0].exc_info!r}"
    )


def test_worker_corrupt_row_warning_is_rate_limited(engine, caplog) -> None:
    """#937: repeat hits with the same ``(type, message)`` signature
    log only once. Otherwise the loop would re-flood the log every
    ``poll_interval_seconds``.
    """
    import logging as _logging

    _seed_corrupt_worker_row(
        engine,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'NOT-A-TIMESTAMP', 0, 'pending')",
    )

    worker = JobWorker(engine, clock=FakeClock())
    with caplog.at_level(_logging.WARNING, logger="parbaked.queue"):
        for _ in range(5):
            try:
                worker._tick()
            except pq._CORRUPT_ROW_EXC as exc:
                worker._warn_corrupt_row(exc)

    warnings = [
        rec
        for rec in caplog.records
        if rec.levelno == _logging.WARNING and "corrupt" in rec.getMessage().lower()
    ]
    assert len(warnings) == 1, (
        f"expected rate-limited to exactly ONE WARNING across 5 hits "
        f"with the same signature; got {len(warnings)}: {warnings!r}"
    )


def test_worker_corrupt_head_row_does_not_block_subsequent_jobs(
    engine,
    caplog,
) -> None:
    """#996: a corrupt pending row at the HEAD of the queue (oldest
    ``enqueued_at``) must not stall the worker.

    Pre-fix, ``_pick_eligible_job``'s ORM
    ``order_by(enqueued_at).limit(10).all()`` decoded the corrupt
    timestamp inside ``.all()`` and raised before any row could be
    claimed — so the corrupt row sat at the head of every batch forever
    and every row behind it starved (head-of-line stall), while the poll
    loop logged a misleading "skipping" WARN it never acted on. Now the
    method pulls ids via raw SQL, skips the corrupt row (with the
    now-accurate recovery WARN), and returns the next good row.
    """
    import logging as _logging

    # Corrupt row is OLDEST → it's the head-of-line the queue used to
    # wedge on.
    _seed_corrupt_worker_row(
        engine,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.corrupt', '{}', 'NOT-A-TIMESTAMP', 0, 'pending')",
    )
    # Good row enqueued behind it — must still be reachable.
    _seed_corrupt_worker_row(
        engine,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.good', '{}', '2020-01-02T00:00:00+00:00', 0, 'pending')",
    )

    worker = JobWorker(engine, clock=FakeClock())
    with caplog.at_level(_logging.WARNING, logger="parbaked.queue"):
        picked = worker._pick_eligible_job()

    assert picked is not None, (
        "corrupt head row must not block the queue — a good row is behind it and should be returned"
    )
    assert picked.function_ref == "m.good", (
        f"expected the good row to be picked past the corrupt head; got {picked.function_ref!r}"
    )
    # The skip-past still surfaces exactly one recovery WARN.
    warnings = [
        rec
        for rec in caplog.records
        if rec.levelno == _logging.WARNING and "corrupt" in rec.getMessage().lower()
    ]
    assert len(warnings) == 1, (
        f"expected one recovery WARN for the skipped corrupt row; got {len(warnings)}: {warnings!r}"
    )


def test_worker_recover_orphan_running_friendly_warn_on_corrupt_row(
    engine,
    caplog,
) -> None:
    """#937 sibling: boot-time corrupt ``running`` row used to crash
    worker startup (``JobWorker.start`` → ``_recover_orphan_running``
    leaked ``ValueError``). Now: friendly-warn + return, so the
    worker still boots and processes other rows.
    """
    import logging as _logging

    _seed_corrupt_worker_row(
        engine,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'NOT-A-TIMESTAMP', 0, 'running')",
    )

    worker = JobWorker(engine, clock=FakeClock())
    with caplog.at_level(_logging.WARNING, logger="parbaked.queue"):
        # Must not raise — boot-time recovery has to be robust.
        worker._recover_orphan_running()

    warnings = [
        rec
        for rec in caplog.records
        if rec.levelno == _logging.WARNING and "corrupt" in rec.getMessage().lower()
    ]
    assert len(warnings) == 1, f"expected one corruption WARNING at boot; got {warnings!r}"


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_worker_recovers_valid_orphan_past_nonnumeric_attempts(engine, caplog) -> None:
    _seed_corrupt_worker_row(
        engine,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.bad', '{}', '2026-05-01 00:00:00', 'NOT-A-NUMBER', 'running'), "
        "('m.good', '{}', '2026-05-01 00:00:00', 0, 'running')",
    )

    JobWorker(engine, clock=FakeClock())._recover_orphan_running()

    with Session(engine) as session:
        rows = {
            row.function_ref: (row.status, row.attempts) for row in session.exec(select(JobRecord))
        }
    assert rows == {"m.bad": ("failed", "NOT-A-NUMBER"), "m.good": ("pending", 1)}
    assert "skipping corrupt _parbaked_jobs row(s)" in caplog.text


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_worker_recovers_valid_orphan_past_attempt_counter_overflow(engine, caplog) -> None:
    _seed_corrupt_worker_row(
        engine,
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.overflow', '{}', '2026-05-01 00:00:00', 9223372036854775807, 'running'), "
        "('m.good', '{}', '2026-05-01 00:00:00', 0, 'running')",
    )

    JobWorker(engine, clock=FakeClock())._recover_orphan_running()

    with Session(engine) as session:
        rows = {
            row.function_ref: (row.status, row.attempts) for row in session.exec(select(JobRecord))
        }
    assert rows == {"m.overflow": ("failed", 2**63 - 1), "m.good": ("pending", 1)}
    assert "skipping corrupt _parbaked_jobs row(s)" in caplog.text


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_create_app_fails_orphan_with_undecodable_policy(tmp_path, caplog) -> None:
    from io import StringIO

    from parbaked import runtime
    from parbaked.email import ConsoleEmail
    from parbaked.migrations import apply_migrations

    @pq.register(max_attempts=1)
    def noop() -> None:
        return None

    db_url = f"sqlite:///{tmp_path / 'pb.db'}"
    engine = create_engine(db_url)
    original_digits_limit = sys.get_int_max_str_digits()
    digits_limit = sys.int_info.str_digits_check_threshold
    payloads = [
        b"\xff",
        '{"max_attempts":' + "9" * (digits_limit + 1) + "}",
        "[" * 10_000 + "0" + "]" * 10_000,
    ]
    runtime._reset_for_tests()
    worker = None
    try:
        sys.set_int_max_str_digits(digits_limit)
        apply_migrations(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO _parbaked_jobs "
                "(function_ref, args_json, enqueued_at, attempts, status, policy_json) "
                "VALUES (?, '{}', '2026-05-01 00:00:00', 0, 'running', ?)",
                [(f"{noop.__module__}.{noop.__qualname__}", payload) for payload in payloads],
            )

        app = runtime.create_app(
            config_path=tmp_path,
            secrets_file=tmp_path / ".parbaked.json",
            database_url=db_url,
            admin_password="testadmin",
            email=ConsoleEmail(buffer=StringIO()),
            banner=False,
        )
        worker = app.state.parbaked_worker
        assert worker._thread.is_alive()
        with Session(engine) as session:
            rows = session.exec(select(JobRecord).order_by(JobRecord.id)).all()
            assert [(row.status, row.attempts, row.policy_json) for row in rows] == [
                ("failed", 0, payload) for payload in payloads
            ]
        assert caplog.text.count("skipping corrupt _parbaked_jobs row(s)") == len(payloads)
        for error in ("UnicodeDecodeError", "ValueError", "RecursionError"):
            assert f"Underlying error: {error}:" in caplog.text
    finally:
        sys.set_int_max_str_digits(original_digits_limit)
        if worker is not None:
            worker.stop()
        runtime._reset_for_tests()
        engine.dispose()


def test_is_eligible_handles_naive_started_at_without_typeerror() -> None:
    """#1010: a naive-but-VALID ``started_at`` (off-band edit / raw-SQL
    write) must not crash the eligibility check. The sibling
    ``_is_run_after_satisfied`` filter has coerced through ``_as_utc``
    since #446; ``_is_eligible`` compared raw, so naive-vs-aware raised
    ``TypeError`` INSIDE the pickup loop — a head-of-line stall, the
    same failure class #996 closed for corrupt timestamps. Same
    invariant, last site.
    """
    from datetime import UTC as _UTC

    worker = pq.JobWorker.__new__(pq.JobWorker)  # no engine needed
    row = pq.JobRecord(
        function_ref="m.f",
        args_json="{}",
        attempts=1,
        started_at=datetime(2020, 1, 1, 0, 0, 0),  # NAIVE on purpose
    )
    now = datetime.now(_UTC)
    # Pre-#1010 this raised TypeError("can't compare offset-naive and
    # offset-aware datetimes"); the backoff window from 2020 has long
    # elapsed, so the row must simply be eligible.
    assert worker._is_eligible(row, now) is True
