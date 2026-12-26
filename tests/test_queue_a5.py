"""Per-function retry config + idempotency keys (#308 part 3 / #447).

Builds on the a3 (#445) durable foundation and a4 (#446) visibility
work. The a5 chunk is meaningful enough to warrant a separate test
module — keeps ``test_queue.py`` focused on the a3/a4 contract and
makes the a5 surface easy to find for the next reviewer.

What's covered here:

- Parameterised ``@register(...)`` — the polymorphic decorator
  (bare + parens both work).
- :class:`JobPolicy` round-trip through JSON.
- Per-row ``max_attempts`` budget — the worker honours the row's
  snapshotted policy, not the live decoration.
- Per-row backoff modes — exponential / linear / fixed all flip the
  pickup eligibility window correctly via ``FakeClock.advance``.
- Per-row ``timeout`` — a function that exceeds the policy ceiling is
  terminated and the row is marked failed.
- Idempotency keys — dedupe against pending/running/done, fresh row
  for failed/cancelled, no false dedupe across function refs.
- The **snapshot semantic** — the load-bearing test the spec calls
  out. Enqueue with ``max_attempts=5``, re-decorate with
  ``max_attempts=2``, run worker → the original row gets 5 attempts.

Test-suite contract — every time-based behaviour is exercised through
the ``FakeClock`` so the suite stays sub-second. One narrowly-scoped
timeout test uses a real ``time.sleep(0.5)`` against a 0.1s ceiling;
that's the one place real wall-clock can't be avoided (we're testing
the process-join-with-timeout behaviour, which the FakeClock can't
substitute for).
"""

from __future__ import annotations

import multiprocessing
import os
import signal
import sqlite3
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlmodel import Session, SQLModel, create_engine, select
from sqlmodel.pool import StaticPool

from parbaked import queue as pq
from parbaked.config import ParbakedConfig
from parbaked.email.console import ConsoleEmail
from parbaked.queue import JobPolicy, JobRecord, JobWorker, _record_to_dict
from parbaked.runtime import _cli_active_scope, _get_active, send_email, session_scope

# --------------------------------------------------------------- fixtures
#
# Mirrors the shape in ``test_queue.py`` — a FakeClock that auto-advances
# on ``sleep``, an in-memory engine with shared connection, a patched
# ``runtime._get_active`` so ``enqueue`` works without booting create_app.


class FakeClock:
    """Same shape as ``test_queue.py``'s clock — see that module's docstring."""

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
    """In-memory SQLite with shared connection — same shape as test_queue.py."""
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(eng)
    yield eng


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    """Wipe the module-level registry between tests."""
    pq._REGISTRY.clear()
    yield
    pq._REGISTRY.clear()


@pytest.fixture
def patched_active(monkeypatch, engine, config):
    """Stub ``runtime._get_active`` so :func:`enqueue` works in tests."""

    class _Stub:
        pass

    stub = _Stub()
    stub.engine = engine
    stub.config = config
    from parbaked import runtime as _rt

    monkeypatch.setattr(_rt, "_active", stub)
    return stub


# --------------------------------------------------------------- JobPolicy


def test_job_policy_defaults_match_a3_behaviour() -> None:
    """The bare ``@register`` decorator must behave exactly like a3 —
    the default :class:`JobPolicy` is what enforces that, so its
    values must match the historic hardcoded knobs:

    - ``max_attempts=3`` (a3's ``JobWorker.DEFAULT_MAX_ATTEMPTS``)
    - ``backoff="exponential"``, ``backoff_base=2`` (a3's ``2 ** attempts``)
    - ``timeout=None`` (a3 didn't have a timeout)

    Without this discipline, dropping the a3 hardcoded constants would
    silently change the behaviour of existing bare-``@register`` users.
    """
    policy = JobPolicy()
    assert policy.max_attempts == 3
    assert policy.backoff == "exponential"
    assert policy.backoff_base == 2
    assert policy.timeout is None


def test_job_policy_backoff_seconds_exponential() -> None:
    """Exponential mode reproduces the a3 ``2 ** attempts`` shape."""
    policy = JobPolicy(backoff="exponential", backoff_base=2)
    assert policy.backoff_seconds(0) == 1  # 2 ** 0
    assert policy.backoff_seconds(1) == 2  # 2 ** 1
    assert policy.backoff_seconds(2) == 4  # 2 ** 2
    assert policy.backoff_seconds(3) == 8  # 2 ** 3


def test_job_policy_backoff_seconds_linear() -> None:
    """Linear mode: ``attempts * base``. The spec's recipe."""
    policy = JobPolicy(backoff="linear", backoff_base=5)
    assert policy.backoff_seconds(0) == 0
    assert policy.backoff_seconds(1) == 5
    assert policy.backoff_seconds(2) == 10
    assert policy.backoff_seconds(3) == 15


def test_job_policy_backoff_seconds_fixed() -> None:
    """Fixed mode: every retry waits the same constant interval."""
    policy = JobPolicy(backoff="fixed", backoff_base=30)
    assert policy.backoff_seconds(0) == 30
    assert policy.backoff_seconds(1) == 30
    assert policy.backoff_seconds(5) == 30


def test_job_policy_json_round_trip_is_identity() -> None:
    """``to_json`` + ``from_json`` must round-trip exactly — the JSON
    column is the on-disk shape and any drift between the writer and
    reader would silently corrupt the policy snapshot."""
    original = JobPolicy(
        max_attempts=7,
        backoff="linear",
        backoff_base=11,
        timeout=42,
    )
    encoded = original.to_json()
    decoded = JobPolicy.from_json(encoded)
    assert decoded == original


def test_job_policy_from_json_none_returns_defaults() -> None:
    """A row with ``policy_json IS NULL`` (a3/a4 row that predates
    the column) must round-trip as the default policy — and the
    default must match the a3 hardcoded behaviour exactly."""
    assert JobPolicy.from_json(None) == JobPolicy()
    assert JobPolicy.from_json("") == JobPolicy()


def test_job_policy_from_json_tolerates_unknown_keys() -> None:
    """A forward-compat row written by a hypothetical a6 with extra
    keys must NOT crash this code — the worker silently skips unknown
    keys and uses the known ones. Keeps a partial rollback safe."""
    payload = (
        '{"max_attempts": 9, "backoff": "linear", "backoff_base": 3, '
        '"timeout": null, "future_field": "ignore me"}'
    )
    policy = JobPolicy.from_json(payload)
    assert policy.max_attempts == 9
    assert policy.backoff == "linear"
    assert policy.backoff_base == 3
    assert policy.timeout is None


def test_job_policy_from_json_invalid_payload_returns_defaults() -> None:
    """A row whose ``policy_json`` is malformed (hand-edited DB, partial
    write, encoding bug) falls back to defaults rather than crashing
    the worker — the operator gets a working queue with a logged
    warning, not a stuck row."""
    assert JobPolicy.from_json("not json") == JobPolicy()
    assert JobPolicy.from_json('"a string, not a dict"') == JobPolicy()


# --------------------------------------------------------------- @register polymorphism


def test_register_bare_still_works(patched_active, engine) -> None:
    """Back-compat: ``@register`` without parens must still register
    the function and write the default policy snapshot at enqueue."""

    @pq.register
    def send_email(to: str) -> None:
        return None

    expected_path = f"{send_email.__module__}.{send_email.__qualname__}"
    assert expected_path in pq._REGISTRY
    # The decorator stashed the default policy on the function object.
    policy = send_email.__parbaked_policy__
    assert policy == JobPolicy()


def test_register_parameterised_stashes_policy(patched_active, engine) -> None:
    """``@register(max_attempts=5, backoff="linear", backoff_base=10,
    timeout=30)`` must record the policy on the function object so
    :func:`enqueue` can snapshot it."""

    @pq.register(max_attempts=5, backoff="linear", backoff_base=10, timeout=30)
    def send_followup(email: str) -> None:
        return None

    policy = send_followup.__parbaked_policy__
    assert policy == JobPolicy(
        max_attempts=5,
        backoff="linear",
        backoff_base=10,
        timeout=30,
    )


def test_register_returns_function_unchanged() -> None:
    """Both bare and parameterised forms must return the function
    unchanged so unit tests can still call it directly."""

    @pq.register
    def add(a: int, b: int) -> int:
        return a + b

    @pq.register(max_attempts=5)
    def mul(a: int, b: int) -> int:
        return a * b

    assert add(2, 3) == 5
    assert mul(2, 3) == 6


# --------------------------------------------------------------- policy snapshot at enqueue


def test_enqueue_snapshots_policy_into_row(patched_active, engine) -> None:
    """The fundamental snapshot contract — enqueue writes the function's
    current policy into ``row.policy_json`` so the worker reads it
    back regardless of any later re-decoration."""

    @pq.register(max_attempts=7, backoff="linear", backoff_base=15, timeout=120)
    def send_followup(email: str) -> None:
        return None

    job = pq.enqueue(send_followup, email="alice@example.com")
    assert job.policy_json is not None
    decoded = JobPolicy.from_json(job.policy_json)
    assert decoded.max_attempts == 7
    assert decoded.backoff == "linear"
    assert decoded.backoff_base == 15
    assert decoded.timeout == 120


def test_enqueue_default_policy_when_bare_register(patched_active, engine) -> None:
    """A bare ``@register`` results in the default policy being
    snapshotted — same on-disk shape as a parameterised default would
    produce, so the row format is consistent regardless of how the
    consumer wrote the decorator."""

    @pq.register
    def fn() -> None:
        return None

    job = pq.enqueue(fn)
    assert job.policy_json is not None
    assert JobPolicy.from_json(job.policy_json) == JobPolicy()


def test_snapshot_semantic_redecoration_doesnt_retune_in_flight(
    patched_active,
    engine,
) -> None:
    """**The load-bearing snapshot test.** The spec is explicit:
    changing ``@register(max_attempts=...)`` between enqueue and
    worker pickup must NOT retroactively re-tune in-flight rows.

    Scenario:
    1. ``@register(max_attempts=5)`` + enqueue a failing job.
    2. Re-``@register(max_attempts=2)`` the same function name.
    3. Run the worker repeatedly with the FakeClock advancing past
       the backoff window.
    4. Assert the worker honoured the SNAPSHOT (max_attempts=5), not
       the live decoration (max_attempts=2). The row should land in
       ``failed`` only after 5 attempts.
    """

    @pq.register(max_attempts=5)
    def flaky() -> None:
        raise RuntimeError("boom")

    job = pq.enqueue(flaky)
    job_id = job.id

    # Re-decorate with a tighter budget. The module-level _REGISTRY
    # entry stays (re-registration is idempotent for the registry) but
    # the policy attribute on the function is overwritten.
    pq.register(max_attempts=2)(flaky)
    assert flaky.__parbaked_policy__.max_attempts == 2

    # Walk the worker through enough attempts that the post-snapshot
    # budget (2) would have given up but the pre-snapshot one (5)
    # hasn't yet.
    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)
    for _ in range(4):
        worker._tick()
        # Exponential default backoff: advance comfortably past the
        # cooldown window (2 ** 4 = 16s on attempt 4).
        clock.advance(100)

    # After 4 ticks the row should still be pending (snapshot budget is
    # 5; live decoration's 2 would have flipped it to failed long ago).
    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row is not None
        assert row.status == "pending", (
            "snapshot semantic violated: row used live max_attempts=2 "
            "instead of snapshotted max_attempts=5"
        )
        assert row.attempts == 4

    # The fifth attempt should land it in failed.
    worker._tick()
    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "failed"
        assert row.attempts == 5


# --------------------------------------------------------------- per-row max_attempts


def test_register_max_attempts_five_retries_five_times(
    patched_active,
    engine,
) -> None:
    """``@register(max_attempts=5)`` → row retried up to 5 times before
    flipping to ``failed``. The spec's first acceptance criterion."""

    @pq.register(max_attempts=5)
    def always_fails() -> None:
        raise ValueError("nope")

    job = pq.enqueue(always_fails)
    job_id = job.id

    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)
    for _ in range(5):
        worker._tick()
        clock.advance(100)  # past any reasonable backoff

    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "failed"
        assert row.attempts == 5


def test_register_max_attempts_two_retries_two_times(
    patched_active,
    engine,
) -> None:
    """Inverse — tightening the budget below the default 3 must shorten
    the retry chain. ``max_attempts=2`` flips to ``failed`` after the
    second failure."""

    @pq.register(max_attempts=2)
    def always_fails() -> None:
        raise ValueError("nope")

    job = pq.enqueue(always_fails)
    job_id = job.id

    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)
    worker._tick()
    clock.advance(100)
    worker._tick()

    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "failed"
        assert row.attempts == 2

    # A third tick must be a no-op — row is already terminal.
    clock.advance(100)
    assert worker._tick() is False


# --------------------------------------------------------------- per-row backoff


def test_linear_backoff_holds_row_between_pickups(
    patched_active,
    engine,
) -> None:
    """``backoff="linear", backoff_base=5`` → after attempt 1, the row
    is held for ``1 * 5 = 5s``; after attempt 2, ``2 * 5 = 10s``.
    Use FakeClock.advance to walk the timeline."""

    @pq.register(backoff="linear", backoff_base=5, max_attempts=5)
    def flaky() -> None:
        raise RuntimeError("boom")

    job = pq.enqueue(flaky)
    job_id = job.id

    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)

    # First tick — first attempt fails. attempts goes from 0 to 1.
    worker._tick()
    with Session(engine) as session:
        assert session.get(JobRecord, job_id).attempts == 1

    # Backoff is now 1 * 5 = 5s. Advance 4s — still inside the window.
    clock.advance(4)
    assert worker._pick_eligible_job() is None
    # Advance 2s more — now past the 5s window, row should be eligible.
    clock.advance(2)
    candidate = worker._pick_eligible_job()
    assert candidate is not None
    assert candidate.id == job_id

    # Second attempt — attempts goes 1 → 2.
    worker._tick()
    with Session(engine) as session:
        assert session.get(JobRecord, job_id).attempts == 2

    # Backoff is now 2 * 5 = 10s. Advance 8s — inside window.
    clock.advance(8)
    assert worker._pick_eligible_job() is None
    # 3s more — past the 10s window.
    clock.advance(3)
    assert worker._pick_eligible_job() is not None


def test_fixed_backoff_constant_interval_between_retries(
    patched_active,
    engine,
) -> None:
    """``backoff="fixed", backoff_base=30`` → every retry waits 30s,
    regardless of attempt count. The "periodic re-check" recipe."""

    @pq.register(backoff="fixed", backoff_base=30, max_attempts=4)
    def flaky() -> None:
        raise RuntimeError("transient")

    job = pq.enqueue(flaky)
    job_id = job.id

    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)

    # Burn through three attempts, asserting the 30s gate holds at
    # every retry boundary.
    for expected_attempts in (1, 2, 3):
        worker._tick()
        with Session(engine) as session:
            assert session.get(JobRecord, job_id).attempts == expected_attempts
        # 29s — still inside window.
        clock.advance(29)
        assert worker._pick_eligible_job() is None
        # 2s more — past the 30s window.
        clock.advance(2)


def test_exponential_backoff_still_works_by_default(
    patched_active,
    engine,
) -> None:
    """A bare ``@register`` (default policy: exponential, base 2) must
    behave exactly like a3 — backoff ``2 ** attempts`` seconds between
    pickups."""

    @pq.register
    def flaky() -> None:
        raise RuntimeError("boom")

    job = pq.enqueue(flaky)
    job_id = job.id

    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)

    worker._tick()
    # attempts == 1 → backoff 2 ** 1 = 2s.
    clock.advance(1)
    assert worker._pick_eligible_job() is None
    clock.advance(1.5)
    assert worker._pick_eligible_job() is not None

    worker._tick()
    # attempts == 2 → backoff 2 ** 2 = 4s.
    clock.advance(3)
    assert worker._pick_eligible_job() is None
    clock.advance(2)
    assert worker._pick_eligible_job() is not None
    # Cleanup: confirm the row exists at attempt count 2.
    with Session(engine) as session:
        assert session.get(JobRecord, job_id).attempts == 2


# --------------------------------------------------------------- timeout


def _sleep_before_side_effect(started: str, completed: str) -> None:
    Path(started).touch()
    time.sleep(3)
    Path(completed).touch()


def _fail_once(attempt_marker: str) -> None:
    marker = Path(attempt_marker)
    if not marker.exists():
        marker.touch()
        raise ValueError("retry me")


def _write_through_session_scope() -> None:
    with session_scope() as session:
        session.exec(text("INSERT INTO job_effects VALUES (42)"))


def _send_timed_email(start_method: str, queue_max_pending: int = 1000) -> None:
    assert multiprocessing.get_start_method() == start_method
    assert _get_active().config.queue_max_pending == queue_max_pending
    send_email("test@example.com", "queue test", "message")


def _sleep_until_worker_stops(started: str) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path(started).touch()
    time.sleep(30)


def _touch_job_marker(path: str) -> None:
    Path(path).touch()


def _hold_job_lock(lock_path: str, started: str) -> None:
    import fcntl

    with Path(lock_path).open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        Path(started).touch()
        time.sleep(20)


def _launch_job_and_wait(lock_path: str, started: str) -> None:
    ctx = multiprocessing.get_context("spawn")
    reader, sender = ctx.Pipe(duplex=False)
    with reader, sender:
        child = ctx.Process(
            target=pq._run_job_process,
            args=(
                _hold_job_lock,
                {"lock_path": lock_path, "started": started},
                sender,
                None,
                time.monotonic() + 16,
            ),
            daemon=True,
        )
        child.start()
        child.join()


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.skipif(os.name != "posix", reason="uses a POSIX file lock to observe child exit")
def test_job_child_exits_when_parent_is_killed(tmp_path) -> None:
    import fcntl

    lock_path, started = tmp_path / "job.lock", tmp_path / "started"
    lock_path.touch()
    proc = multiprocessing.get_context("spawn").Process(
        target=_launch_job_and_wait, args=(str(lock_path), str(started))
    )
    proc.start()
    try:
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started.exists()
    finally:
        proc.kill()
        proc.join()
        proc.close()
    with lock_path.open("rb") as lock:
        deadline = time.monotonic() + 3
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                assert time.monotonic() < deadline, "orphan job still holds its file lock"
                time.sleep(0.02)
            else:
                break


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_spawned_job_can_use_session_scope(patched_active_file, file_engine) -> None:
    with file_engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE job_effects (value INTEGER)")
    fn = pq.register(timeout=10)(_write_through_session_scope)
    job = pq.enqueue(fn)
    assert JobWorker(file_engine, clock=FakeClock())._tick()
    with Session(file_engine) as session:
        assert session.get(JobRecord, job.id).status == "done"
        assert session.exec(text("SELECT value FROM job_effects")).scalar_one() == 42


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.parametrize("configured", [True, False], ids=["console", "no-transport"])
def test_spawned_job_uses_configured_email_transport(
    patched_active_file, file_engine, capfd, configured: bool
) -> None:
    config = ParbakedConfig(mail_from="queue@example.com", queue_max_pending=17)
    patched_active_file.config = config
    if configured:
        patched_active_file.email = ConsoleEmail(config=config)
    fn = pq.register(timeout=10)(_send_timed_email)
    job = pq.enqueue(fn, start_method="spawn", queue_max_pending=17)
    assert JobWorker(file_engine, clock=FakeClock())._tick()
    with Session(file_engine) as session:
        row = session.get(JobRecord, job.id)
        if configured:
            assert (row.status, row.attempts, row.last_error) == ("done", 0, None)
        else:
            assert (row.status, row.attempts) == ("pending", 1)
            assert "no email transport configured" in row.last_error
    output = capfd.readouterr().out
    if configured:
        assert "queue@example.com" in output
        assert "Subject: queue test" in output
    else:
        assert "Subject: queue test" not in output


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_in_memory_job_can_write_through_session_scope(patched_active, engine) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE job_effects (value INTEGER)")
    fn = pq.register(timeout=10)(_write_through_session_scope)
    job = pq.enqueue(fn)
    assert JobWorker(engine, clock=FakeClock())._tick()
    with Session(engine) as session:
        assert session.get(JobRecord, job.id).status == "done"
        assert session.exec(text("SELECT value FROM job_effects")).scalar_one() == 42


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="requires fork")
@pytest.mark.parametrize("importable", [True, False], ids=["importable", "local"])
def test_forked_job_keeps_active_email_transport(
    patched_active_file, file_engine, importable: bool
) -> None:
    with file_engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE job_effects (value INTEGER)")

    class Transport:
        def send(self, message):
            assert message.subject == "queue test"
            assert patched_active_file.engine is not file_engine
            _write_through_session_scope()

    patched_active_file.email = Transport()

    @pq.register(timeout=10)
    def fn() -> None:
        send_email("test@example.com", "queue test", "message")

    if importable:
        job = pq.enqueue(pq.register(timeout=10)(_send_timed_email), start_method="fork")
    else:
        job = pq.enqueue(fn)
    assert JobWorker(file_engine, clock=FakeClock())._tick()
    assert patched_active_file.engine is file_engine
    with Session(file_engine) as session:
        assert session.get(JobRecord, job.id).status == "done"
        assert session.exec(text("SELECT value FROM job_effects")).scalar_one() == 42


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.parametrize(
    ("runner", "attempts"), [("process", 0), ("thread", 0), ("inline", 0), ("inline", 1)]
)
def test_worker_stop_before_launch_preserves_retry_budget(
    runner, attempts, request, monkeypatch, tmp_path
) -> None:
    fixture = "patched_active" if runner == "thread" else "patched_active_file"
    engine = request.getfixturevalue(fixture).engine
    fn = pq.register(timeout=None if runner == "inline" else 10, max_attempts=attempts + 1)(
        _touch_job_marker
    )
    marker = tmp_path / "ran"
    job = pq.enqueue(fn, path=str(marker))
    clock = FakeClock()
    previous_started_at = None
    if attempts:
        with Session(engine) as session:
            row = session.get(JobRecord, job.id)
            row.attempts = attempts
            row.started_at = clock.now() - timedelta(seconds=2)
            row.last_error = "prior failure"
            session.commit()
            previous_started_at = row.started_at

    worker = JobWorker(engine, clock=clock)
    reached_dispatch = Event()

    if runner == "inline":
        original_claim = worker._claim

        def claim(job_id):
            claimed = original_claim(job_id)
            reached_dispatch.set()
            worker._stop_event.wait(10)
            return claimed

        monkeypatch.setattr(worker, "_claim", claim)
    else:
        original_run = worker._run_with_timeout

        def run_with_timeout(*args):
            reached_dispatch.set()
            worker._stop_event.wait(10)
            original_run(*args)

        monkeypatch.setattr(worker, "_run_with_timeout", run_with_timeout)

    worker.start()
    try:
        assert reached_dispatch.wait(10)
    finally:
        worker.stop(timeout=10)

    assert worker._thread is None
    assert not marker.exists()
    with Session(engine) as session:
        row = session.get(JobRecord, job.id)
        assert (row.status, row.attempts, row.started_at) == (
            "pending",
            attempts,
            previous_started_at,
        )
        assert row.last_error == ("prior failure" if attempts else None)

    restarted = JobWorker(engine, clock=clock)
    restarted._recover_orphan_running()
    assert restarted._tick()
    assert marker.exists()
    with Session(engine) as session:
        row = session.get(JobRecord, job.id)
        assert (row.status, row.attempts) == ("done", attempts)


def _unavailable_shared_memory(*args, **kwargs) -> None:
    raise OSError("Shared memory is unavailable")


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_timed_job_runs_without_shared_memory(
    patched_active_file, file_engine, monkeypatch, tmp_path
) -> None:
    ctx = multiprocessing.get_context("spawn")
    monkeypatch.setattr(ctx, "RawValue", _unavailable_shared_memory)
    ran = tmp_path / "ran"
    fn = pq.register(timeout=10, max_attempts=1)(_touch_job_marker)
    job = pq.enqueue(fn, path=str(ran))

    assert JobWorker(file_engine)._tick()
    assert ran.exists()
    with Session(file_engine) as session:
        row = session.get(JobRecord, job.id)
        assert (row.status, row.attempts) == ("done", 0)


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="requires fork")
@pytest.mark.parametrize("shared_memory_available", [True, False])
def test_worker_stop_during_child_setup_preserves_retry_budget(
    patched_active_file, file_engine, monkeypatch, tmp_path, shared_memory_available
) -> None:
    from parbaked import app as app_module

    setup_started = tmp_path / "setup_started"
    job_ran = tmp_path / "job_ran"

    @pq.register(timeout=30, max_attempts=1)
    def run() -> None:
        job_ran.touch()

    install_fk_pragma = app_module._install_sqlite_fk_pragma

    def block_child_setup(engine) -> None:
        install_fk_pragma(engine)
        setup_started.touch()
        time.sleep(30)

    job = pq.enqueue(run)
    worker = JobWorker(file_engine, poll_interval_seconds=0.01)
    with monkeypatch.context() as patch:
        if not shared_memory_available:
            patch.setattr(
                multiprocessing.get_context("fork"), "RawValue", _unavailable_shared_memory
            )
        patch.setattr(app_module, "_install_sqlite_fk_pragma", block_child_setup)
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while not setup_started.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert setup_started.exists()
        finally:
            worker.stop(timeout=5)

    assert worker._thread is None
    assert not job_ran.exists()
    with Session(file_engine) as session:
        row = session.get(JobRecord, job.id)
        if shared_memory_available:
            assert (row.status, row.attempts, row.started_at) == ("pending", 0, None)
        else:
            assert (row.status, row.attempts) == ("running", 0)

    restarted = JobWorker(file_engine)
    restarted._recover_orphan_running()
    if not shared_memory_available:
        assert not restarted._tick()
        assert not job_ran.exists()
        with Session(file_engine) as session:
            row = session.get(JobRecord, job.id)
            assert (row.status, row.attempts) == ("failed", 1)
        return

    assert restarted._tick()
    assert job_ran.exists()
    with Session(file_engine) as session:
        row = session.get(JobRecord, job.id)
        assert (row.status, row.attempts) == ("done", 0)


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_worker_stop_kills_active_child_and_leaves_job_recoverable(
    patched_active_file, file_engine, tmp_path
) -> None:
    fn = pq.register(timeout=30)(_sleep_until_worker_stops)
    started = tmp_path / "started"
    job = pq.enqueue(fn, started=str(started))
    worker = JobWorker(file_engine, poll_interval_seconds=0.01)
    worker.start()
    try:
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started.exists()
    finally:
        worker.stop(timeout=2)
    assert worker._thread is None
    assert worker._active_process is None
    with Session(file_engine) as session:
        row = session.get(JobRecord, job.id)
        assert (row.status, row.attempts) == ("running", 0)
    worker._recover_orphan_running()
    with Session(file_engine) as session:
        assert session.get(JobRecord, job.id).status == "pending"


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_timeout_kills_spawned_job_before_late_side_effect(
    patched_active_file, file_engine, tmp_path
) -> None:
    fn = pq.register(timeout=2, max_attempts=3)(_sleep_before_side_effect)
    started, completed = tmp_path / "started", tmp_path / "completed"
    job = pq.enqueue(fn, started=str(started), completed=str(completed))
    worker = JobWorker(file_engine, clock=FakeClock())
    assert worker._tick()
    assert started.exists()
    with Session(file_engine) as session:
        row = session.get(JobRecord, job.id)
        assert (row.status, row.attempts) == ("failed", 1)
        assert "timed out" in row.last_error
    assert not worker._tick()
    time.sleep(3)
    assert not completed.exists()


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_timeout_bearing_job_retries_child_exception(
    patched_active_file, file_engine, tmp_path
) -> None:
    fn = pq.register(timeout=10, max_attempts=2)(_fail_once)
    job = pq.enqueue(fn, attempt_marker=str(tmp_path / "attempt"))
    clock = FakeClock()
    worker = JobWorker(file_engine, clock=clock)
    assert worker._tick()
    with Session(file_engine) as session:
        row = session.get(JobRecord, job.id)
        assert (row.status, row.attempts) == ("pending", 1)
        assert row.last_error == "ValueError('retry me')"
    assert not worker._tick()
    clock.advance(2)
    assert worker._tick()
    with Session(file_engine) as session:
        assert session.get(JobRecord, job.id).status == "done"


def test_timeout_marks_row_failed_with_timeout_error(
    patched_active,
    engine,
) -> None:
    """``@register(timeout=0.1)`` + a function that sleeps 0.5s → the
    worker's in-memory thread fallback times out, ``last_error`` mentions
    "timed out", row goes to ``failed`` after the budget is exhausted.

    Uses a real ``time.sleep`` rather than the FakeClock because the
    behaviour under test IS the thread-join — substituting fake time
    would skip the very mechanism we want to verify. Keep the
    sleep short (0.5s) and the timeout shorter (0.1s) so the test
    stays sub-second.
    """

    # ``timeout`` is documented as ``int | None`` but the worker
    # passes the value directly to ``Thread.join(timeout=...)`` which
    # accepts floats. We construct via JobPolicy.from_json so the
    # round-trip lets a sub-second float through; the public
    # @register API would reject the float at type-check time but the
    # JSON layer is what the worker actually reads.
    @pq.register(max_attempts=1)
    def slow_fn() -> None:
        time.sleep(0.5)

    # Override the snapshot with a sub-second timeout for the test.
    job = pq.enqueue(slow_fn)
    with Session(engine) as session:
        row = session.get(JobRecord, job.id)
        row.policy_json = JobPolicy(
            max_attempts=1,
            timeout=1,  # 1s ceiling, but we'll use 0.1
        ).to_json()
        # Patch the policy to a sub-second timeout by direct JSON edit
        # — the surface restricts to int but the worker reads JSON.
        import json as _json

        policy_data = _json.loads(row.policy_json)
        policy_data["timeout"] = 0.1
        row.policy_json = _json.dumps(policy_data)
        session.add(row)
        session.commit()
        job_id = row.id

    worker = JobWorker(engine, clock=FakeClock())
    worker._tick()

    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "failed", (
            f"expected failed after timeout, got {row.status} "
            f"(attempts={row.attempts}, last_error={row.last_error!r})"
        )
        assert row.last_error is not None
        assert "timed out" in row.last_error.lower()


def test_timeout_none_runs_function_inline_no_thread(
    patched_active,
    engine,
) -> None:
    """``timeout=None`` (the default) must NOT spawn a side thread for
    the function — it runs inline on the worker thread. Confirms the
    a3 behaviour is preserved when the new knob isn't used."""
    called: list[str] = []

    @pq.register  # timeout defaults to None
    def fast_fn() -> None:
        called.append(threading_current_name())

    worker = JobWorker(engine, clock=FakeClock())
    pq.enqueue(fast_fn)
    worker._tick()

    # The worker calls ``_tick`` directly from the test (no daemon
    # thread), so the inline run records the test's thread name.
    assert called == [threading_current_name()], f"timeout=None should run inline, got {called!r}"


def threading_current_name() -> str:
    """Helper — return the current thread's name for the timeout test."""
    import threading

    return threading.current_thread().name


# --------------------------------------------------------------- idempotency keys


def test_idempotency_key_dedupes_against_pending_row(
    patched_active,
    engine,
) -> None:
    """Two ``enqueue`` calls with the same ``function_ref`` +
    ``idempotency_key`` while the first is still pending → the second
    returns the first's :class:`JobRecord` and no new row is written."""

    @pq.register
    def fn(x: int) -> None:
        return None

    first = pq.enqueue(fn, x=1, idempotency_key="welcome-42")
    second = pq.enqueue(fn, x=2, idempotency_key="welcome-42")

    assert first.id == second.id, "second enqueue should return the first row"

    with Session(engine) as session:
        rows = session.exec(select(JobRecord)).all()
        assert len(rows) == 1
        # The dedupe path preserved the FIRST row's kwargs — the
        # second call's args_json=2 was dropped on the floor along
        # with the duplicate row.
        assert rows[0].args_json == '{"x": 1}'


def test_idempotency_key_dedupes_against_running_row(
    patched_active,
    engine,
) -> None:
    """A row currently in ``status='running'`` is still a valid dedupe
    target — the worker is holding it, but the operator's intent
    (don't enqueue twice) is unchanged."""

    @pq.register
    def fn() -> None:
        return None

    first = pq.enqueue(fn, idempotency_key="cron-2026-05-21")
    # Simulate the worker claiming the row.
    with Session(engine) as session:
        row = session.get(JobRecord, first.id)
        row.status = "running"
        row.started_at = datetime.now(UTC)
        session.add(row)
        session.commit()

    second = pq.enqueue(fn, idempotency_key="cron-2026-05-21")
    assert second.id == first.id
    with Session(engine) as session:
        rows = session.exec(select(JobRecord)).all()
        assert len(rows) == 1


def test_idempotency_key_dedupes_against_done_row(
    patched_active,
    engine,
) -> None:
    """A row that succeeded (``status='done'``) is the canonical case
    for "we already did this exact thing" — the dedupe must hit."""

    @pq.register
    def fn() -> None:
        return None

    first = pq.enqueue(fn, idempotency_key="order-7")
    with Session(engine) as session:
        row = session.get(JobRecord, first.id)
        row.status = "done"
        row.completed_at = datetime.now(UTC)
        session.add(row)
        session.commit()

    second = pq.enqueue(fn, idempotency_key="order-7")
    assert second.id == first.id


def test_idempotency_key_misses_on_failed_row_writes_fresh(
    patched_active,
    engine,
) -> None:
    """**Failures don't immortalise the key.** A row whose status is
    ``failed`` does NOT dedupe — the operator fixed the underlying
    issue and re-enqueuing under the same key writes a brand-new row.
    Spec is explicit on this."""

    @pq.register
    def fn() -> None:
        return None

    first = pq.enqueue(fn, idempotency_key="welcome-99")
    with Session(engine) as session:
        row = session.get(JobRecord, first.id)
        row.status = "failed"
        row.completed_at = datetime.now(UTC)
        row.attempts = 3
        session.add(row)
        session.commit()

    second = pq.enqueue(fn, idempotency_key="welcome-99")
    assert second.id != first.id, "failed row must not dedupe — keys don't immortalise failures"
    with Session(engine) as session:
        rows = session.exec(select(JobRecord)).all()
        assert len(rows) == 2


def test_idempotency_key_misses_on_cancelled_row_writes_fresh(
    patched_active,
    engine,
) -> None:
    """Symmetric with the failed-row case — ``cancelled`` rows don't
    dedupe either. The operator who cancelled the row may want to
    re-enqueue after fixing whatever made them cancel in the first
    place."""

    @pq.register
    def fn() -> None:
        return None

    first = pq.enqueue(fn, idempotency_key="housekeeping-today")
    with Session(engine) as session:
        row = session.get(JobRecord, first.id)
        row.status = "cancelled"
        row.completed_at = datetime.now(UTC)
        session.add(row)
        session.commit()

    second = pq.enqueue(fn, idempotency_key="housekeeping-today")
    assert second.id != first.id


def test_idempotency_key_scoped_per_function_ref(
    patched_active,
    engine,
) -> None:
    """Same key, different functions → no false dedupe. The composite
    index is ``(function_ref, idempotency_key)`` precisely so a key
    used by function A doesn't collide with a key used by function B."""

    @pq.register
    def fn_a() -> None:
        return None

    @pq.register
    def fn_b() -> None:
        return None

    job_a = pq.enqueue(fn_a, idempotency_key="shared-key")
    job_b = pq.enqueue(fn_b, idempotency_key="shared-key")

    assert job_a.id != job_b.id
    with Session(engine) as session:
        rows = session.exec(select(JobRecord)).all()
        assert len(rows) == 2


def test_idempotency_key_none_never_dedupes(patched_active, engine) -> None:
    """Calling ``enqueue`` without an ``idempotency_key`` — or with
    ``idempotency_key=None`` — must never dedupe. The whole point of
    the key is opt-in; back-compat callers from a3 / a4 stay
    untouched."""

    @pq.register
    def fn() -> None:
        return None

    first = pq.enqueue(fn)
    second = pq.enqueue(fn)
    third = pq.enqueue(fn, idempotency_key=None)

    assert first.id != second.id != third.id
    with Session(engine) as session:
        rows = session.exec(select(JobRecord)).all()
        assert len(rows) == 3


def test_idempotency_key_recorded_on_row(patched_active, engine) -> None:
    """The supplied key must round-trip through the DB column so an
    operator inspecting ``parbaked jobs list`` can see WHY a row is in
    the queue."""

    @pq.register
    def fn() -> None:
        return None

    job = pq.enqueue(fn, idempotency_key="order-12345")
    with Session(engine) as session:
        row = session.get(JobRecord, job.id)
        assert row.idempotency_key == "order-12345"


# --------------------------------------------------------------- _record_to_dict


def test_record_to_dict_includes_policy_and_idempotency_key(engine) -> None:
    """The CLI/MCP shared projection must surface both new fields so
    operators using ``--json`` mode can see the per-row policy and the
    dedupe key."""
    row = JobRecord(
        function_ref="m.fn",
        args_json="{}",
        policy_json='{"max_attempts": 5, "backoff": "linear", "backoff_base": 10, "timeout": null}',
        idempotency_key="abc-123",
    )
    out = _record_to_dict(row)
    assert out["policy_json"] == (
        '{"max_attempts": 5, "backoff": "linear", "backoff_base": 10, "timeout": null}'
    )
    assert out["idempotency_key"] == "abc-123"


def test_record_to_dict_handles_none_policy_and_key(engine) -> None:
    """An a3/a4 row (or a fresh row with neither knob set) projects
    both fields as ``None`` — JSON ``null`` for consumers."""
    row = JobRecord(function_ref="m.fn", args_json="{}")
    out = _record_to_dict(row)
    assert out["policy_json"] is None
    assert out["idempotency_key"] is None


# --------------------------------------------------------------- #474: timeout = non-retryable
#
# Tester review on #473 caught a race: a timed-out job has its
# ``attempts`` incremented and goes back to ``pending``, but the
# original runner thread is still alive (Python can't kill it). The
# next pickup starts a SECOND runner of the same function while the
# original zombie is still mutating shared state. The fix is the
# asymmetry now encoded in ``_record_failure``: a
# :class:`_JobTimeoutError` flips the row straight to ``failed``
# regardless of the retry budget; the budget is reserved for *raised*
# exceptions, which the worker actually does have control over.


def test_timeout_is_non_retryable_flips_to_failed_after_first_attempt(
    patched_active,
    engine,
) -> None:
    """**The load-bearing #474 fix.** A timed-out job must NOT retry —
    even when ``max_attempts > 1`` would normally license another
    attempt. The retry would race the still-alive zombie thread.

    Scenario:
    1. ``@register(timeout=0.1, max_attempts=3)`` against a function
       that ``time.sleep(0.5)``.
    2. One tick. The thread join times out at 0.1s; the row should
       land in ``failed`` (attempts=1), NOT in ``pending`` for retry.
    3. A second tick is a no-op — no pickup, no second runner thread.

    Uses real ``time.sleep`` because the behaviour under test IS the
    thread-join timeout. The total wall-clock is < 1s.
    """

    @pq.register(timeout=1, max_attempts=3)  # 1s ceiling at the surface
    def slow_fn() -> None:
        time.sleep(0.5)

    job = pq.enqueue(slow_fn)
    # Force a sub-second timeout into the row (the @register surface
    # restricts to int but the worker reads from JSON, which accepts
    # floats — same pattern the existing timeout test uses).
    with Session(engine) as session:
        row = session.get(JobRecord, job.id)
        import json as _json

        policy_data = _json.loads(row.policy_json)
        policy_data["timeout"] = 0.1
        row.policy_json = _json.dumps(policy_data)
        session.add(row)
        session.commit()
        job_id = row.id

    worker = JobWorker(engine, clock=FakeClock())
    worker._tick()

    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "failed", (
            f"timeout must flip straight to failed regardless of "
            f"max_attempts=3 (got status={row.status}, "
            f"attempts={row.attempts}, last_error={row.last_error!r})"
        )
        assert row.attempts == 1, (
            "the dashboard should show 'attempt 1 of N timed out', not "
            "'attempt 0' — the row WAS attempted, the queue just "
            f"refuses to retry it. Got attempts={row.attempts}"
        )
        assert row.last_error is not None
        assert "timed out" in row.last_error.lower(), (
            f"last_error must mention 'timed out' so the operator can "
            f"tell timeout from raised exception: {row.last_error!r}"
        )

    # Confirm the worker won't pick the row up again. The next tick
    # should be a no-op because the row is now terminal.
    second_tick = worker._tick()
    assert second_tick is False, (
        "a failed row must not be picked up — the whole point of #474 "
        "is to prevent the second runner thread"
    )


def test_timeout_last_error_includes_function_path_and_seconds(
    patched_active,
    engine,
) -> None:
    """The ``last_error`` message on a timeout must include the
    function's dotted path AND the wall-clock seconds — the operator
    debugging a stuck queue needs to know WHICH function timed out and
    AT WHAT ceiling."""

    @pq.register(timeout=1, max_attempts=1)
    def slow_fn() -> None:
        time.sleep(0.3)

    job = pq.enqueue(slow_fn)
    with Session(engine) as session:
        row = session.get(JobRecord, job.id)
        import json as _json

        policy_data = _json.loads(row.policy_json)
        policy_data["timeout"] = 0.05
        row.policy_json = _json.dumps(policy_data)
        session.add(row)
        session.commit()
        job_id = row.id

    worker = JobWorker(engine, clock=FakeClock())
    worker._tick()

    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        # Function path: the dotted path makes it possible to grep the
        # codebase from the dashboard.
        assert "slow_fn" in row.last_error, (
            f"last_error must include the function name: {row.last_error!r}"
        )
        # Wall-clock seconds: the operator needs to know what ceiling
        # the row was running under.
        assert "0.05" in row.last_error, (
            f"last_error must include the timeout seconds: {row.last_error!r}"
        )


def test_raised_exception_still_retries_after_474_fix(
    patched_active,
    engine,
) -> None:
    """**Symmetric guarantee** — #474 made TIMEOUTS non-retryable but
    must NOT break the retry-on-raised-exception path. A regular
    ``ValueError`` from the function body must still go back to
    ``pending`` until the budget is exhausted, then flip to
    ``failed`` — the original a3/a4/a5 behaviour."""

    @pq.register(max_attempts=3)
    def flaky() -> None:
        raise ValueError("transient upstream blip")

    job = pq.enqueue(flaky)
    job_id = job.id

    clock = FakeClock()
    worker = JobWorker(engine, clock=clock)

    # First two attempts must retry — the budget covers 3.
    for expected in (1, 2):
        worker._tick()
        clock.advance(100)
        with Session(engine) as session:
            row = session.get(JobRecord, job_id)
            assert row.attempts == expected
            assert row.status == "pending", (
                f"raised exception must retry (got status={row.status} at "
                f"attempt {expected}); the #474 timeout asymmetry must "
                f"not break the normal retry path"
            )

    # Third attempt exhausts the budget — only NOW does it flip to failed.
    worker._tick()
    with Session(engine) as session:
        row = session.get(JobRecord, job_id)
        assert row.status == "failed"
        assert row.attempts == 3


# --------------------------------------------------------------- #475 (2): max_attempts validation


def test_job_policy_max_attempts_zero_raises_value_error() -> None:
    """``JobPolicy(max_attempts=0)`` must be rejected at construction
    time — pre-fix it would silently strand any row built from it,
    because the worker's ``attempts >= max_attempts`` filter is true
    at attempts=0 and the row never gets picked up."""
    with pytest.raises(ValueError) as exc_info:
        JobPolicy(max_attempts=0)
    assert "max_attempts must be >= 1" in str(exc_info.value), (
        f"the error message should name the field and the constraint: {exc_info.value!r}"
    )


def test_job_policy_max_attempts_negative_raises_value_error() -> None:
    """A negative ``max_attempts`` is the same hazard as zero — reject
    at construction time."""
    with pytest.raises(ValueError):
        JobPolicy(max_attempts=-1)
    with pytest.raises(ValueError):
        JobPolicy(max_attempts=-100)


def test_job_policy_max_attempts_one_is_valid_edge_case() -> None:
    """``max_attempts=1`` IS valid (the 'try once, then give up'
    recipe). The validator must not over-correct and reject the
    legitimate edge case along with the bogus 0 / -N values."""
    policy = JobPolicy(max_attempts=1)
    assert policy.max_attempts == 1


def test_job_policy_backoff_base_zero_raises_value_error() -> None:
    """Non-positive ``backoff_base`` produces a zero (or negative)
    backoff window — the eligibility filter would be trivially-true
    and the worker would burn CPU on a constantly-failing row.
    Reject at construction time alongside the ``max_attempts``
    validation."""
    with pytest.raises(ValueError):
        JobPolicy(backoff_base=0)
    with pytest.raises(ValueError):
        JobPolicy(backoff_base=-5)


def test_register_with_max_attempts_zero_raises_at_decoration_time(
    patched_active,
    engine,
) -> None:
    """``@register(max_attempts=0) def f(): ...`` must raise at module
    import time — the dataclass constructor inside ``register`` is
    what triggers the validation, so the stack frame points at the
    consumer's decoration site rather than at a runtime worker pickup.
    Much more debuggable than discovering at runtime that a row sat
    in ``pending`` forever."""

    with pytest.raises(ValueError):

        @pq.register(max_attempts=0)
        def stranded() -> None:
            return None


def test_job_policy_from_json_max_attempts_zero_falls_back_to_default(
    caplog,
) -> None:
    """The JSON boundary tolerates a bad value differently from the
    public constructor: it logs a WARNING and falls back to the
    default. Crashing the worker on a hand-edited DB row would be
    worse than running with the default budget."""
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="parbaked.queue"):
        policy = JobPolicy.from_json('{"max_attempts": 0}')
    assert policy.max_attempts == 3, (
        f"from_json must fall back to default 3 (not crash); got {policy.max_attempts}"
    )
    # Warning was logged so the anomaly is still observable.
    assert any("max_attempts" in rec.getMessage() for rec in caplog.records), (
        f"expected a WARNING naming max_attempts; got {caplog.records!r}"
    )


def test_job_policy_from_json_backoff_base_zero_falls_back_to_default(
    caplog,
) -> None:
    """Same shape as the ``max_attempts`` JSON fallback — invalid
    ``backoff_base`` values log a warning and the default (2) is used."""
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="parbaked.queue"):
        policy = JobPolicy.from_json('{"backoff_base": 0}')
    assert policy.backoff_base == 2
    assert any("backoff_base" in rec.getMessage() for rec in caplog.records)


# --------------------------------------------------------------- #475 (4): bool rejected


def test_job_policy_from_json_rejects_bool_for_max_attempts(caplog) -> None:
    """``{"max_attempts": true}`` must NOT decode to
    ``JobPolicy(max_attempts=True)``. ``isinstance(True, int)`` is
    True in Python so the naive check would accept it — innocuous in
    practice (True == 1) but unprincipled, and asymmetric with the
    public ``__post_init__`` validator which also rejects bools."""
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="parbaked.queue"):
        policy = JobPolicy.from_json('{"max_attempts": true}')
    # Falls back to default, not True.
    assert policy.max_attempts == 3
    assert policy.max_attempts is not True


def test_job_policy_from_json_rejects_bool_for_backoff_base(caplog) -> None:
    """Same shape for ``backoff_base`` — booleans don't round-trip
    cleanly through the JSON boundary."""
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="parbaked.queue"):
        policy = JobPolicy.from_json('{"backoff_base": true}')
    assert policy.backoff_base == 2
    assert policy.backoff_base is not True


def test_job_policy_constructor_rejects_bool_for_max_attempts() -> None:
    """The public constructor must also reject bools — same discipline
    as the JSON boundary. Catches ``@register(max_attempts=True)``
    typos at decoration time."""
    with pytest.raises(ValueError):
        JobPolicy(max_attempts=True)
    with pytest.raises(ValueError):
        JobPolicy(max_attempts=False)


# --------------------------------------------------------------- #475 (3): empty-string key


def test_enqueue_empty_string_idempotency_key_does_not_dedupe(
    patched_active,
    engine,
) -> None:
    """``enqueue(fn, idempotency_key="")`` must NOT dedupe against
    another empty-string call — both produce fresh rows. Pre-fix the
    guard was ``if idempotency_key is not None`` which let the empty
    string through; a consumer pulling the key from
    ``request.json.get("key", "")`` would foot-gun themselves into
    deduping every empty-key call into a single row."""

    @pq.register
    def fn(x: int) -> None:
        return None

    first = pq.enqueue(fn, x=1, idempotency_key="")
    second = pq.enqueue(fn, x=2, idempotency_key="")

    assert first.id != second.id, (
        "empty-string idempotency_key must not dedupe — got the same id "
        f"({first.id}) for both calls"
    )
    with Session(engine) as session:
        rows = session.exec(select(JobRecord)).all()
        assert len(rows) == 2
        # Both rows must persist NULL in the column (empty string is
        # normalised to None at the top of enqueue so the partial
        # UNIQUE index's ``WHERE idempotency_key IS NOT NULL`` predicate
        # excludes them).
        assert all(r.idempotency_key is None for r in rows), (
            f"empty string should be normalised to NULL on persist; "
            f"got {[r.idempotency_key for r in rows]!r}"
        )


def test_enqueue_empty_string_and_real_key_are_independent(
    patched_active,
    engine,
) -> None:
    """``enqueue(fn, idempotency_key="x")`` and
    ``enqueue(fn, idempotency_key="")`` must produce independent rows
    — the empty-string-as-None semantic must NOT accidentally collide
    with explicit-key rows."""

    @pq.register
    def fn() -> None:
        return None

    real = pq.enqueue(fn, idempotency_key="x")
    empty = pq.enqueue(fn, idempotency_key="")
    assert real.id != empty.id
    # Re-enqueue with the same real key — that one DOES dedupe.
    real_again = pq.enqueue(fn, idempotency_key="x")
    assert real_again.id == real.id, "the empty-string fix must not break the real-key dedupe path"


# --------------------------------------------------------------- #475 (1): partial UNIQUE index


@pytest.fixture
def file_engine(tmp_path, request) -> Iterator:
    """File-backed SQLite engine with migration ``_009`` applied — for
    concurrency tests that need real cross-thread connections.

    The in-memory ``StaticPool`` fixture used elsewhere in this module
    multiplexes one connection across threads (and triggers SQLite
    cross-thread cursor reuse errors that look like contention bugs).
    The contention test in ``tests/test_queue.py`` uses the same
    file-backed shape — we follow its lead.

    The partial UNIQUE index from ``_009`` is what enforces the dedupe
    atomicity contract this set of tests is exercising. We apply it
    here directly (rather than running the full migration chain)
    because the test fixture's bare ``create_all`` doesn't know about
    SQLite-specific partial-index DDL.
    """
    db_path = tmp_path / "queue_dedupe_race.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 1, **getattr(request, "param", {})},
    )
    SQLModel.metadata.create_all(eng)
    # Apply migration _009 — partial UNIQUE index on
    # (function_ref, idempotency_key) WHERE status IN active set.
    from parbaked.migrations._009_jobs_idem_unique import up as _009

    with eng.begin() as conn:
        _009(conn)
    yield eng


@pytest.fixture
def patched_active_file(monkeypatch, file_engine, config):
    """Same as ``patched_active`` but pointed at the file-backed engine
    so concurrent threads share one DB across real connections."""

    class _Stub:
        pass

    stub = _Stub()
    stub.engine = file_engine
    stub.config = config
    from parbaked import runtime as _rt

    monkeypatch.setattr(_rt, "_active", stub)
    return stub


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_enqueue_from_cli_active_scope_respects_cap(monkeypatch, file_engine) -> None:
    monkeypatch.setenv("PARBAKED_QUEUE_MAX_PENDING", "1")
    monkeypatch.setattr("parbaked.runtime._active", None)

    @pq.register
    def fn() -> None:
        pass

    with _cli_active_scope(file_engine):
        assert pq.enqueue(fn).status == "pending"
        with pytest.raises(pq.QueueFullError):
            pq.enqueue(fn)


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_deduplicated_enqueue_does_not_take_sqlite_write_lock(
    patched_active_file, file_engine
) -> None:
    @pq.register
    def fn() -> None:
        pass

    job = pq.enqueue(fn, idempotency_key="first")
    with file_engine.connect() as writer:
        writer.exec_driver_sql("BEGIN IMMEDIATE")
        assert pq.enqueue(fn, idempotency_key="first").id == job.id


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_enqueue_cap_counts_only_pending_and_preserves_deduplication(
    monkeypatch, patched_active_file, file_engine
) -> None:
    monkeypatch.setenv("PARBAKED_QUEUE_MAX_PENDING", "1")
    patched_active_file.config = ParbakedConfig()

    @pq.register
    def fn() -> None:
        pass

    first = pq.enqueue(fn, idempotency_key="first")
    assert pq.enqueue(fn, idempotency_key="first").id == first.id
    with pytest.raises(pq.QueueFullError, match=r"1 pending jobs \(limit: 1\)"):
        pq.enqueue(fn)
    assert JobWorker(file_engine, clock=FakeClock())._tick()
    second = pq.enqueue(fn)
    assert second.id != first.id
    assert pq.enqueue(fn, idempotency_key="first").id == first.id


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.parametrize(
    "file_engine",
    [
        pytest.param({}, id="legacy-sqlite"),
        pytest.param(
            {"autocommit": False},
            id="pep249-sqlite",
            marks=pytest.mark.skipif(
                not hasattr(sqlite3, "LEGACY_TRANSACTION_CONTROL"),
                reason="sqlite3 autocommit requires Python 3.12",
            ),
        ),
    ],
    indirect=True,
)
def test_enqueue_cap_is_atomic_with_concurrent_producers(monkeypatch, patched_active_file) -> None:
    monkeypatch.setenv("PARBAKED_QUEUE_MAX_PENDING", "1")
    patched_active_file.config = ParbakedConfig()
    barrier = Barrier(2)

    @pq.register
    def fn() -> None:
        pass

    def enqueue(key: str) -> bool:
        barrier.wait(timeout=5)
        try:
            pq.enqueue(fn, idempotency_key=key)
        except pq.QueueFullError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(enqueue, ("first", "second"))) == [False, True]


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_queue_max_pending_zero_disables_cap(monkeypatch, patched_active) -> None:
    monkeypatch.setenv("PARBAKED_QUEUE_MAX_PENDING", "0")
    patched_active.config = ParbakedConfig()

    @pq.register
    def fn() -> None:
        pass

    assert pq.enqueue(fn).id != pq.enqueue(fn).id


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_queue_max_pending_defaults_and_validation(monkeypatch) -> None:
    assert ParbakedConfig().queue_max_pending == 1000
    monkeypatch.setenv("PARBAKED_QUEUE_MAX_PENDING", "-1")
    with pytest.raises(ValidationError, match="queue_max_pending"):
        ParbakedConfig()


def test_concurrent_enqueue_with_same_idempotency_key_writes_one_row(
    patched_active_file,
    file_engine,
) -> None:
    """**The load-bearing #475 (1) test.** Two threads call
    ``enqueue(fn, idempotency_key="X")`` simultaneously. Pre-fix the
    SELECT-then-INSERT race admitted two rows; with the partial UNIQUE
    index the second INSERT trips ``IntegrityError`` and the loser
    re-runs the dedupe lookup to return the winner's row.

    Expectations:
    - Exactly ONE row in the DB after both threads complete.
    - Both threads return a ``JobRecord`` with the SAME ``id``.
    - No spurious exception escaped either thread.

    Uses the file-backed engine fixture so the two threads have real
    independent connections (the in-memory ``StaticPool`` would
    multiplex one connection and mask the race the test is meant to
    cover).
    """
    import threading as _threading

    patched_active_file.config.queue_max_pending = 0

    @pq.register
    def fn(x: int) -> None:
        return None

    results: dict[int, pq.JobRecord] = {}
    errors: dict[int, BaseException] = {}
    barrier = _threading.Barrier(2)

    def worker(tid: int) -> None:
        try:
            barrier.wait()
            results[tid] = pq.enqueue(fn, x=tid, idempotency_key="X")
        except BaseException as exc:  # noqa: BLE001 — record for the test
            errors[tid] = exc

    t1 = _threading.Thread(target=worker, args=(1,))
    t2 = _threading.Thread(target=worker, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert not errors, f"no thread should have raised; got {errors!r}"
    assert len(results) == 2
    assert results[1].id == results[2].id, (
        "both threads must return the SAME id — the dedupe race's "
        "loser observes the winner. Got "
        f"id1={results[1].id}, id2={results[2].id}"
    )
    with Session(file_engine) as session:
        rows = session.exec(select(JobRecord)).all()
        assert len(rows) == 1, (
            f"exactly one row should exist; got {len(rows)} rows: "
            f"{[(r.id, r.idempotency_key, r.args_json) for r in rows]!r}"
        )


def test_failed_row_does_not_block_re_enqueue_under_unique_index(
    patched_active_file,
    file_engine,
) -> None:
    """The partial UNIQUE index has ``WHERE status IN
    ('pending','running','done')`` precisely so failed rows don't
    immortalise the key — confirm the constraint and the Python-level
    dedupe agree on this contract."""

    @pq.register
    def fn() -> None:
        return None

    first = pq.enqueue(fn, idempotency_key="K")
    with Session(file_engine) as session:
        row = session.get(JobRecord, first.id)
        row.status = "failed"
        row.completed_at = datetime.now(UTC)
        row.attempts = 3
        session.add(row)
        session.commit()

    # The failed row is OUTSIDE the partial unique index's WHERE
    # predicate, so the new INSERT must succeed.
    second = pq.enqueue(fn, idempotency_key="K")
    assert second.id != first.id, (
        "the partial UNIQUE index must EXCLUDE failed rows from the "
        "uniqueness constraint — the spec's 'failures don't "
        "immortalise the key' guarantee"
    )
    with Session(file_engine) as session:
        rows = session.exec(select(JobRecord)).all()
        assert len(rows) == 2


def test_cancelled_row_does_not_block_re_enqueue_under_unique_index(
    patched_active_file,
    file_engine,
) -> None:
    """Symmetric with the failed-row case — ``cancelled`` is also
    outside the partial UNIQUE index's predicate."""

    @pq.register
    def fn() -> None:
        return None

    first = pq.enqueue(fn, idempotency_key="K2")
    with Session(file_engine) as session:
        row = session.get(JobRecord, first.id)
        row.status = "cancelled"
        row.completed_at = datetime.now(UTC)
        session.add(row)
        session.commit()

    second = pq.enqueue(fn, idempotency_key="K2")
    assert second.id != first.id


def test_partial_unique_index_blocks_duplicate_at_db_layer(
    patched_active_file,
    file_engine,
) -> None:
    """Defence-in-depth: bypass ``enqueue``'s Python-level dedupe by
    inserting a row directly, then attempt a second INSERT with the
    same ``(function_ref, idempotency_key)`` in an active status. The
    DB-layer UNIQUE constraint must refuse.

    Without the partial UNIQUE index this test would silently insert
    two rows; with it, the second INSERT raises ``IntegrityError``."""
    from sqlalchemy.exc import IntegrityError as _IE

    path = "tests.test_queue_a5.dummy"
    with Session(file_engine) as session:
        session.add(
            JobRecord(
                function_ref=path,
                args_json="{}",
                idempotency_key="DBKEY",
                status="pending",
            )
        )
        session.commit()

    with Session(file_engine) as session:
        session.add(
            JobRecord(
                function_ref=path,
                args_json="{}",
                idempotency_key="DBKEY",
                status="pending",
            )
        )
        with pytest.raises(_IE):
            session.commit()


def test_retry_job_refuses_when_active_dup_blocks_idempotency_key(
    patched_active_file,
    file_engine,
) -> None:
    """Crossing a ``failed`` / ``cancelled`` row back into the active
    set must respect the ``_009`` partial UNIQUE index. If another
    row with the same ``(function_ref, idempotency_key)`` is currently
    in an active status, ``retry_job`` must return a clear envelope
    rather than letting the ``IntegrityError`` propagate. Devin caught
    the gap on the #481 review."""

    @pq.register
    def fn() -> None:
        return None

    path = f"{fn.__module__}.{fn.__qualname__}"

    # First row: failed, holds idempotency key X.
    with Session(file_engine) as session:
        failed = JobRecord(
            function_ref=path,
            args_json="{}",
            idempotency_key="X",
            status="failed",
            attempts=3,
            last_error="boom",
        )
        session.add(failed)
        # Second row: pending, same key. The partial-unique index
        # allows this because the failed row is OUTSIDE the index's
        # WHERE clause (only active statuses count).
        active = JobRecord(
            function_ref=path,
            args_json="{}",
            idempotency_key="X",
            status="pending",
        )
        session.add(active)
        session.commit()
        session.refresh(failed)
        session.refresh(active)
        failed_id = failed.id
        active_id = active.id

    # Retry the failed row — should be blocked by the active duplicate.
    out = pq.retry_job(failed_id, file_engine)

    assert out["ok"] is False
    assert (
        "another job with the same function_ref" in out["error"].lower()
        or "currently active" in out["error"].lower()
    )
    assert f"id={active_id}" in out["error"]
    assert out["status"] == "failed"  # rollback preserved prior state

    # Verify the DB state — failed row is still failed (not pending),
    # active row untouched.
    with Session(file_engine) as session:
        f = session.get(JobRecord, failed_id)
        a = session.get(JobRecord, active_id)
        assert f.status == "failed"
        assert f.attempts == 3
        assert a.status == "pending"


def test_retry_job_succeeds_when_no_active_dup_for_same_key(
    patched_active_file,
    file_engine,
) -> None:
    """Counterpoint to the integrity-error test: when NO active
    duplicate exists for the same idempotency_key, retry must succeed
    cleanly. Ensures the new IntegrityError catch doesn't pessimise
    the common case."""

    @pq.register
    def fn() -> None:
        return None

    path = f"{fn.__module__}.{fn.__qualname__}"

    with Session(file_engine) as session:
        row = JobRecord(
            function_ref=path,
            args_json="{}",
            idempotency_key="Y",
            status="failed",
            attempts=3,
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        job_id = row.id

    out = pq.retry_job(job_id, file_engine)

    assert out["ok"] is True
    assert out["changed"] is True
    assert out["status"] == "pending"
    assert out["previous_status"] == "failed"
