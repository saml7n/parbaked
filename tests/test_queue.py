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

import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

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
def patched_active(monkeypatch, engine):
    """Monkeypatch ``parbaked.runtime._get_active`` so :func:`enqueue`
    works in tests without going through the full ``create_app`` boot.

    Mints a tiny stub object exposing the one attribute ``enqueue``
    reads (``engine``) — much lighter than building a Parbaked
    instance, and the only thing the queue surface depends on.
    """

    class _Stub:
        pass

    stub = _Stub()
    stub.engine = engine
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
                session.exec(
                    select(JobRecord).where(JobRecord.status == "done")
                ).all()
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
