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
  killed (well, the row is marked failed; the orphan thread is
  documented in :meth:`JobWorker._run_with_timeout`).
- Idempotency keys — dedupe against pending/running/done, fresh row
  for failed/cancelled, no false dedupe across function refs.
- The **snapshot semantic** — the load-bearing test the spec calls
  out. Enqueue with ``max_attempts=5``, re-decorate with
  ``max_attempts=2``, run worker → the original row gets 5 attempts.

Test-suite contract — every time-based behaviour is exercised through
the ``FakeClock`` so the suite stays sub-second. One narrowly-scoped
timeout test uses a real ``time.sleep(0.5)`` against a 0.1s ceiling;
that's the one place real wall-clock can't be avoided (we're testing
the thread-join-with-timeout behaviour, which the FakeClock can't
substitute for).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine, select
from sqlmodel.pool import StaticPool

from parbaked import queue as pq
from parbaked.queue import JobPolicy, JobRecord, JobWorker, _record_to_dict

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
def patched_active(monkeypatch, engine):
    """Stub ``runtime._get_active`` so :func:`enqueue` works in tests."""

    class _Stub:
        pass

    stub = _Stub()
    stub.engine = engine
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
        max_attempts=5, backoff="linear", backoff_base=10, timeout=30,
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
    patched_active, engine,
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
    patched_active, engine,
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
    patched_active, engine,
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
    patched_active, engine,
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
    patched_active, engine,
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
    patched_active, engine,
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


def test_timeout_marks_row_failed_with_timeout_error(
    patched_active, engine,
) -> None:
    """``@register(timeout=0.1)`` + a function that sleeps 0.5s → the
    worker's thread-join-with-timeout fires, ``last_error`` mentions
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
            max_attempts=1, timeout=1,  # 1s ceiling, but we'll use 0.1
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
    patched_active, engine,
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
    assert called and "parbaked-job-runner" not in called[0], (
        f"timeout=None should run inline, got {called!r}"
    )


def threading_current_name() -> str:
    """Helper — return the current thread's name for the timeout test."""
    import threading

    return threading.current_thread().name


# --------------------------------------------------------------- idempotency keys


def test_idempotency_key_dedupes_against_pending_row(
    patched_active, engine,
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
    patched_active, engine,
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
    patched_active, engine,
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
    patched_active, engine,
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
    assert second.id != first.id, (
        "failed row must not dedupe — keys don't immortalise failures"
    )
    with Session(engine) as session:
        rows = session.exec(select(JobRecord)).all()
        assert len(rows) == 2


def test_idempotency_key_misses_on_cancelled_row_writes_fresh(
    patched_active, engine,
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
    patched_active, engine,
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
        policy_json='{"max_attempts": 5, "backoff": "linear", '
        '"backoff_base": 10, "timeout": null}',
        idempotency_key="abc-123",
    )
    out = _record_to_dict(row)
    assert out["policy_json"] == (
        '{"max_attempts": 5, "backoff": "linear", '
        '"backoff_base": 10, "timeout": null}'
    )
    assert out["idempotency_key"] == "abc-123"


def test_record_to_dict_handles_none_policy_and_key(engine) -> None:
    """An a3/a4 row (or a fresh row with neither knob set) projects
    both fields as ``None`` — JSON ``null`` for consumers."""
    row = JobRecord(function_ref="m.fn", args_json="{}")
    out = _record_to_dict(row)
    assert out["policy_json"] is None
    assert out["idempotency_key"] is None
