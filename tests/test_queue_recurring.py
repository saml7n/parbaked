import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from json import loads
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, create_engine, select
from typer.testing import CliRunner

from parbaked import ParbakedConfig, queue, runtime
from parbaked._time import as_utc
from parbaked.app import Parbaked
from parbaked.cli.main import app
from parbaked.eject import eject
from parbaked.mcp import server as mcp
from parbaked.migrations import apply_migrations
from parbaked.migrations._014_jobs_recurring import up
from parbaked.queue import JobRecord, RecurringJobRecord
from tests._admin_helpers import admin_login

MONDAY = datetime(2026, 6, 15, 8, tzinfo=UTC)


class Clock:
    time = MONDAY

    def now(self):
        return self.time

    def advance(self, seconds):
        self.time += timedelta(seconds=seconds)

    sleep = advance


@pytest.fixture(autouse=True)
def registry():
    queue.clear_registry()
    yield
    queue.clear_registry()


@pytest.fixture
def database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}")
    apply_migrations(engine)
    yield engine
    engine.dispose()


def jobs(engine):
    with Session(engine) as session:
        return list(session.exec(select(JobRecord).order_by(JobRecord.id)))


def recurring(engine):
    with Session(engine) as session:
        return queue.list_recurring_jobs(session)[0]


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"cron": "0 0 * * *"}, datetime(2026, 6, 16, tzinfo=UTC)),
        ({"every": "5s"}, MONDAY + timedelta(seconds=5)),
        ({"every": "30m"}, MONDAY + timedelta(minutes=30)),
        ({"every": "1h"}, MONDAY + timedelta(hours=1)),
        ({"every": "1d"}, MONDAY + timedelta(days=1)),
        ({"every": "1d", "at": "09:00"}, MONDAY + timedelta(hours=1)),
        ({"every": "weekly", "at": "Mon 09:00"}, MONDAY + timedelta(hours=1)),
        ({"every": "weekly"}, datetime(2026, 6, 22, tzinfo=UTC)),
        ({"every": "monthly"}, datetime(2026, 7, 1, tzinfo=UTC)),
        ({"every": "monthly", "at": "09:00"}, datetime(2026, 7, 1, 9, tzinfo=UTC)),
        ({"every": "monthly", "at": "31 09:00"}, datetime(2026, 7, 31, 9, tzinfo=UTC)),
    ],
)
def test_schedules(database, options, expected):
    @queue.register(**options)
    def job():
        pytest.fail("job ran before its scheduled time")

    worker = queue.JobWorker(database, clock=Clock())
    worker.sync_recurring_jobs()
    assert len(jobs(database)) == 1
    assert as_utc(jobs(database)[0].run_after) == expected
    assert recurring(database)["next_run_at"] == expected.isoformat()
    assert worker._tick() is False
    with pytest.raises(ValueError, match="cannot be manually enqueued"):
        queue.enqueue(job)


@pytest.mark.parametrize(
    "options",
    [
        {"cron": "0 0 * * *", "every": "1h"},
        {"cron": "0 0 * * *", "at": "09:00"},
        {"cron": "@daily"},
        {"cron": "0 0 0 * * *"},
        {"cron": "0 99 * * *"},
        {"cron": "0 0 30 2 *"},
        {"every": "0s"},
        {"every": "5x"},
        {"every": ""},
        {"every": "1d", "at": "24:00"},
        {"every": "weekly", "at": "Moon 09:00"},
        {"every": "monthly", "at": "32 09:00"},
        {"every": "1h", "at": "09:00"},
        {"at": "09:00"},
    ],
)
def test_invalid_schedule(options):
    with pytest.raises(ValueError):
        queue.register(**options)
    assert not queue._REGISTRY
    assert not queue._RECURRING_REGISTRY


def test_recurring_signature_must_accept_no_arguments():
    def required(positional, /, *, keyword):
        pass

    with pytest.raises(ValueError, match="without arguments"):
        queue.register(every="5s")(required)
    assert not queue._REGISTRY
    assert queue.register(required) is required

    @queue.register(every="5s")
    def optional(value=None, /, *args, option=None, **kwargs):
        pass

    assert optional() is None


@pytest.mark.parametrize("schedule", [{"every": "1s"}, {"cron": "* * * * *"}])
def test_async_recurring_jobs_are_rejected(schedule: dict[str, str]) -> None:
    async def coroutine_job() -> None:
        pass

    async def generator_job():
        yield

    for job in (coroutine_job, generator_job):
        with pytest.raises(ValueError, match="recurring jobs must be synchronous functions"):
            queue.register(**schedule)(job)
    assert not queue._REGISTRY
    assert not queue._RECURRING_REGISTRY


def test_future_recurring_runs_do_not_hide_ready_jobs(database):
    for i in range(12):

        def future():
            pytest.fail("a future job was run")

        future.__qualname__ = f"future_{i}"
        queue.register(every="1h")(future)

    calls = []

    @queue.register
    def ready():
        calls.append("ready")

    clock = Clock()
    worker = queue.JobWorker(database, clock=clock)
    worker.sync_recurring_jobs()
    clock.advance(1)
    with Session(database) as session:
        session.add(
            JobRecord(
                function_ref=queue._dotted_path(ready), args_json="{}", enqueued_at=clock.now()
            )
        )
        session.commit()
    assert worker._tick()
    assert calls == ["ready"]


def test_schedule_edit_replaces_pending_run(database):
    @queue.register(every="1h")
    def job():
        pass

    clock = Clock()
    worker = queue.JobWorker(database, clock=clock)
    worker.sync_recurring_jobs()
    queue.register(cron="0 0 * * *")(job)
    worker.sync_recurring_jobs()
    assert [row.status for row in jobs(database)] == ["cancelled", "pending"]
    assert recurring(database)["next_run_at"] == datetime(2026, 6, 16, tzinfo=UTC).isoformat()


@pytest.mark.parametrize(("first", "second"), [("60s", "1m"), ("60m", "1h"), ("24h", "1d")])
def test_equivalent_intervals_keep_overdue_run(database, first, second):
    calls = []

    @queue.register(every=first)
    def job():
        calls.append(True)

    clock = Clock()
    queue.JobWorker(database, clock=clock).sync_recurring_jobs()
    pending = jobs(database)[0]
    clock.time = as_utc(pending.run_after) + timedelta(seconds=1)
    queue.register(every=second)(job)
    worker = queue.JobWorker(database, clock=clock)
    worker.sync_recurring_jobs()
    assert recurring(database)["schedule"] == f"every {second}"
    assert [row.id for row in jobs(database)] == [pending.id]
    assert worker._tick()
    assert calls == [True]


def test_timed_out_recurring_thread_blocks_only_its_own_next_run():
    engine = create_engine("sqlite://")
    apply_migrations(engine)
    release = Event()
    calls = []
    concurrent = max_concurrent = 0

    @queue.register(every="1s", timeout=1)
    def job():
        nonlocal concurrent, max_concurrent
        concurrent += 1
        max_concurrent = max(max_concurrent, concurrent)
        calls.append("recurring")
        try:
            if calls == ["recurring"]:
                release.wait(10)
        finally:
            concurrent -= 1

    @queue.register
    def ready():
        calls.append("ready")

    clock = Clock()
    worker = queue.JobWorker(engine, clock=clock)
    try:
        worker.sync_recurring_jobs()
        clock.advance(1)
        assert worker._tick()
        assert [row.status for row in jobs(engine)] == ["failed", "pending"]
        clock.advance(1)
        assert not worker._tick()
        with Session(engine) as session:
            session.add(JobRecord(function_ref=queue._dotted_path(ready), args_json="{}"))
            session.commit()
        assert worker._tick()
        assert calls == ["recurring", "ready"]
        thread = next(iter(worker._timed_out_threads.values()))
        release.set()
        thread.join(3)
        assert worker._tick()
        assert calls == ["recurring", "ready", "recurring"]
        assert max_concurrent == 1
        assert not worker._timed_out_threads
    finally:
        release.set()
        engine.dispose()


def test_recurring_capacity_at_boot_resume_and_completion(database, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text("queue_max_pending = 1\n")
    monkeypatch.setenv("PARBAKED_DATABASE_URL", str(database.url))
    clock = Clock()
    calls = []

    @queue.register
    def one_off():
        calls.append("once")

    def add_one_off():
        with Session(database) as session:
            session.add(JobRecord(function_ref=queue._dotted_path(one_off), args_json="{}"))
            session.commit()

    @queue.register(every="5s")
    def first():
        calls.append("first")
        add_one_off()

    @queue.register(every="5s")
    def second():
        calls.append("second")

    def pending():
        return [row for row in jobs(database) if row.status == "pending"]

    worker = queue.JobWorker(database, clock=clock)
    add_one_off()
    worker.sync_recurring_jobs()
    assert len(pending()) == 1 and pending()[0].recurring_key is None
    key = queue._dotted_path(second)
    with Session(database) as session:
        assert queue.pause_recurring_job(session, key)["ok"]
        with pytest.raises(queue.QueueFullError, match="limit: 1"):
            queue.resume_recurring_job(session, key, clock=clock)
    error = mcp.tool_jobs_resume(key)
    cli = CliRunner().invoke(app, ["jobs", "resume", key, "--json"])
    assert cli.exit_code == 1 and loads(cli.stderr) == error
    assert error == {"ok": False, "error": "Queue has 1 pending jobs (limit: 1)"}
    with Session(database) as session:
        assert session.get(RecurringJobRecord, key).paused

    assert worker._tick()  # clear the one-off, making capacity available
    clock.advance(5)
    assert worker._tick()  # refill and run first; first fills the queue itself
    assert calls == ["once", "first"]
    assert len(pending()) == 1 and pending()[0].recurring_key is None
    assert worker._tick()
    with Session(database) as session:
        assert queue.resume_recurring_job(session, key, clock=clock)["ok"]
    assert len(pending()) == 1 and pending()[0].recurring_key == key
    clock.advance(5)
    assert worker._tick()
    assert worker._tick()  # the deferred first job gets its turn
    assert calls == ["once", "first", "once", "second", "first"]
    assert len(pending()) == 1


@pytest.mark.parametrize("monthly_already_pending", [False, True])
def test_future_reservations_yield_to_due_runs_and_enqueue(
    database, monkeypatch, monthly_already_pending: bool
) -> None:
    clock = Clock()
    calls: list[str] = []
    monkeypatch.setattr(queue, "_utcnow", clock.now)
    config = ParbakedConfig(queue_max_pending=1)
    monkeypatch.setattr(runtime, "_active", SimpleNamespace(engine=database, config=config))

    @queue.register(every="monthly")
    def monthly() -> None:
        calls.append("monthly")

    worker = queue.JobWorker(database, clock=clock, max_pending=config.queue_max_pending)
    if monthly_already_pending:
        worker.sync_recurring_jobs()

    @queue.register(every="1s")
    def fast() -> None:
        calls.append("fast")

    @queue.register
    def one_off() -> None:
        calls.append("one-off")

    worker.sync_recurring_jobs()
    monthly_key = queue._dotted_path(monthly)
    fast_key = queue._dotted_path(fast)

    def pending_keys() -> list[str | None]:
        return [row.recurring_key for row in jobs(database) if row.status == "pending"]

    assert pending_keys() == [monthly_key if monthly_already_pending else fast_key]
    with Session(database) as session:
        monthly_due = session.get(RecurringJobRecord, monthly_key).next_run_at
    clock.advance(1)
    assert worker._tick()
    assert calls == ["fast"]
    assert not worker._tick()
    assert len(pending_keys()) == 1
    queue.enqueue(one_off)
    assert pending_keys() == [None]
    with pytest.raises(queue.QueueFullError, match="limit: 1"):
        queue.enqueue(one_off)
    assert worker._tick()
    assert calls == ["fast", "one-off"]
    with Session(database) as session:
        assert session.get(RecurringJobRecord, monthly_key).next_run_at == monthly_due
        assert queue.pause_recurring_job(session, fast_key)["ok"]
    clock.time = as_utc(monthly_due)
    assert worker._tick()
    assert calls == ["fast", "one-off", "monthly"]
    assert len(pending_keys()) <= 1


@pytest.mark.parametrize("migrated", [False, True])
def test_csv_restore_preserves_active_one_off_jobs(database, migrated):
    from sqlmodel import SQLModel

    engine = database if migrated else create_engine("sqlite://")
    if not migrated:
        SQLModel.metadata.create_all(engine, tables=[JobRecord.__table__])
    try:
        with engine.begin() as conn:
            statement = (
                "INSERT INTO _parbaked_jobs "
                "(function_ref, args_json, enqueued_at, attempts, status, recurring_key) "
                "VALUES (?, '{}', '2026-06-15 08:00:00', 0, ?, ?)"
            )
            conn.exec_driver_sql(statement, [("one", "pending", r"\N"), ("two", "running", r"\N")])
            conn.exec_driver_sql(
                "UPDATE _parbaked_jobs SET recurring_key = NULL WHERE recurring_key = ?", (r"\N",)
            )
            conn.exec_driver_sql(statement, ("three", "pending", "real.key"))
            with pytest.raises(IntegrityError):
                conn.exec_driver_sql(statement, ("three", "running", "real.key"))
        assert [(row.function_ref, row.recurring_key) for row in jobs(engine)] == [
            ("one", None),
            ("two", None),
            ("three", "real.key"),
        ]
    finally:
        if not migrated:
            engine.dispose()


@pytest.mark.parametrize("keep_as_plain_job", [False, True])
def test_removing_schedule_cancels_pending_run(database, keep_as_plain_job):
    @queue.register(every="5s")
    def job():
        pytest.fail("removed scheduled run was executed")

    clock = Clock()
    queue.JobWorker(database, clock=clock).sync_recurring_jobs()
    key = recurring(database)["recurring_key"]
    queue.clear_registry()
    if keep_as_plain_job:
        queue.register(job)
    clock.advance(100)
    worker = queue.JobWorker(database, clock=clock)
    worker.sync_recurring_jobs()
    assert worker._tick() is False
    assert [row.status for row in jobs(database)] == ["cancelled"]
    with Session(database) as session:
        assert session.get(RecurringJobRecord, key).next_run_at is None
        assert queue.list_recurring_jobs(session) == []
        assert not queue.resume_recurring_job(session, key)["ok"]


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_stopping_before_launch_cancels_claimed_run_if_paused(database, monkeypatch):
    calls = []

    @queue.register(every="5s", max_attempts=1)
    def job():
        calls.append(clock.now())

    clock = Clock()
    worker = queue.JobWorker(database, clock=clock)
    worker.sync_recurring_jobs()
    key = recurring(database)["recurring_key"]
    clock.advance(5)
    claimed = Event()
    original_claim = worker._claim

    def claim(job_id):
        won = original_claim(job_id)
        claimed.set()
        worker._stop_event.wait(10)
        return won

    monkeypatch.setattr(worker, "_claim", claim)
    worker.start()
    try:
        assert claimed.wait(10)
        assert jobs(database)[0].status == "running"
        with Session(database) as session:
            assert queue.pause_recurring_job(session, key)["ok"]
    finally:
        worker.stop(timeout=10)

    assert worker._thread is None
    assert not calls
    (cancelled,) = jobs(database)
    assert (cancelled.status, cancelled.attempts, cancelled.started_at) == ("cancelled", 0, None)
    assert as_utc(cancelled.completed_at) == clock.now()

    with Session(database) as session:
        assert queue.resume_recurring_job(session, key, clock=clock)["ok"]
    cancelled, successor = jobs(database)
    assert cancelled.status == "cancelled"
    assert successor.status == "pending"
    assert as_utc(successor.run_after) == clock.now() + timedelta(seconds=5)
    restarted = queue.JobWorker(database, clock=clock)
    restarted.sync_recurring_jobs()
    assert not restarted._tick()
    clock.advance(5)
    assert restarted._tick()
    assert calls == [clock.now()]


def test_catch_up_and_advance_after_restart(database):
    calls = []

    @queue.register(cron="* * * * *")
    def job():
        calls.append(clock.now())

    clock = Clock()
    queue.JobWorker(database, clock=clock).sync_recurring_jobs()
    first = jobs(database)[0]
    clock.advance(745)
    database.dispose()
    queue.clear_registry()
    queue.register(cron="* * * * *")(job)
    restarted = queue.JobWorker(database, clock=clock)
    restarted.sync_recurring_jobs()
    restarted.sync_recurring_jobs()
    assert [row.id for row in jobs(database)] == [first.id]
    assert restarted._tick() is True
    assert restarted._tick() is False
    assert calls == [clock.now()]
    assert [row.status for row in jobs(database)] == ["done", "pending"]
    record = recurring(database)
    assert record["last_run_at"] == clock.now().isoformat()
    assert record["next_run_at"] == (MONDAY + timedelta(minutes=13)).isoformat()
    second = jobs(database)[1]
    assert len(jobs(database)) == 2
    restarted.sync_recurring_jobs()
    assert jobs(database)[1].id == second.id


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.parametrize("interrupted_before_sync", [False, True])
def test_exhausted_recurring_orphan_advances_schedule_on_restart(database, interrupted_before_sync):
    @queue.register(every="5s", max_attempts=1)
    def job():
        pass

    clock = Clock()
    worker = queue.JobWorker(database, clock=clock)
    worker.sync_recurring_jobs()
    first = jobs(database)[0]
    clock.advance(5)
    assert worker._claim(first.id)

    clock.advance(30)
    restarted = queue.JobWorker(database, clock=clock)
    restarted._recover_orphan_running()
    recovered_at = clock.now()
    if interrupted_before_sync:
        clock.advance(30)
        restarted = queue.JobWorker(database, clock=clock)
        restarted._recover_orphan_running()
    restarted.sync_recurring_jobs()

    failed, successor = jobs(database)
    assert (failed.id, failed.status, failed.attempts) == (first.id, "failed", 1)
    assert as_utc(failed.completed_at) == recovered_at
    assert recurring(database)["last_run_at"] == recovered_at.isoformat()
    assert (successor.status, successor.attempts) == ("pending", 0)
    assert as_utc(successor.run_after) == recovered_at + timedelta(seconds=5)


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize(
    ("attempts", "policy"),
    [("NOT-A-NUMBER", None), (0, b"\xff")],
    ids=["attempts", "policy"],
)
def test_corrupt_recurring_orphan_does_not_block_successor(database, paused, attempts, policy):
    calls = []

    @queue.register(every="5s", max_attempts=1)
    def job():
        calls.append(clock.now())

    clock = Clock()
    worker = queue.JobWorker(database, clock=clock)
    worker.sync_recurring_jobs()
    (first,) = jobs(database)
    clock.advance(5)
    assert worker._claim(first.id)
    with database.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE _parbaked_jobs SET attempts = ?, policy_json = ? WHERE id = ?",
            (attempts, policy if policy is not None else first.policy_json, first.id),
        )
    if paused:
        with Session(database) as session:
            assert queue.pause_recurring_job(session, first.recurring_key)["ok"]

    restarted = queue.JobWorker(database, clock=clock)
    restarted.start()
    restarted.stop()
    assert not calls
    rows = jobs(database)
    failed = rows[0]
    assert (failed.id, failed.status, failed.attempts) == (first.id, "failed", attempts)
    assert as_utc(failed.completed_at) == clock.now()
    assert failed.last_error == "Corrupt orphaned job: invalid attempts or retry policy"
    if paused:
        assert [row.status for row in rows] == ["failed"]
        with Session(database) as session:
            assert queue.resume_recurring_job(session, first.recurring_key, clock=clock)["ok"]
        rows = jobs(database)

    failed, successor = rows
    assert (successor.status, successor.attempts) == ("pending", 0)
    assert successor.policy_json == first.policy_json
    assert as_utc(successor.run_after) == clock.now() + timedelta(seconds=5)
    clock.advance(5)
    assert queue.JobWorker(database, clock=clock)._tick()
    assert calls == [clock.now()]


@pytest.mark.usefixtures("hermetic_parbaked_env")
def test_pending_recurring_run_with_unreadable_policy_gets_successor(database):
    @queue.register(every="5s")
    def job():
        pytest.fail("job ran with an unreadable policy")

    clock = Clock()
    worker = queue.JobWorker(database, clock=clock)
    worker.sync_recurring_jobs()
    (first,) = jobs(database)
    with database.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE _parbaked_jobs SET policy_json = X'FF' WHERE id = ?", (first.id,)
        )

    clock.advance(5)
    assert not worker._tick()
    failed, successor = jobs(database)
    assert (failed.id, failed.status, failed.attempts) == (first.id, "failed", 0)
    assert (successor.status, successor.policy_json) == ("pending", first.policy_json)
    assert as_utc(successor.run_after) == clock.now() + timedelta(seconds=5)


def test_kernel_worker_syncs_recurring_decorators_at_boot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    routes = tmp_path / "routes"
    routes.mkdir()
    (routes / "digest.py").write_text(
        "from parbaked.queue import register\n\n"
        '@register(every="1d")\ndef send_digest():\n    pass\n'
    )
    kernel = runtime.create_app(
        routes_dir=routes,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'kernel.db'}",
        admin_password="testadmin",
        banner=False,
    )
    worker = kernel.state.parbaked_worker
    try:
        with TestClient(kernel):
            assert recurring(worker.engine)["function_ref"].endswith(".send_digest")
            assert [job.status for job in jobs(worker.engine)] == ["pending"]
    finally:
        worker.stop()
        runtime._reset_for_tests()


@pytest.mark.parametrize("paused", [False, True])
def test_project_move_preserves_route_schedule(database, tmp_path, paused):
    original = tmp_path / "original"
    moved = tmp_path / "moved"
    original.mkdir()
    (original / "digest.py").write_text(
        'from parbaked.queue import register\n@register(every="5s")\ndef send_digest():\n    pass\n'
    )
    clock = Clock()
    runtime._discover_routes(FastAPI(), original)
    queue.JobWorker(
        database, clock=clock, route_namespace=runtime._route_namespace(original)
    ).sync_recurring_jobs()
    first = recurring(database)
    first_id = jobs(database)[0].id
    if paused:
        with Session(database) as session:
            queue.pause_recurring_job(session, first["recurring_key"])

    original.rename(moved)
    runtime._discover_routes(FastAPI(), moved)
    worker = queue.JobWorker(database, clock=clock, route_namespace=runtime._route_namespace(moved))
    worker.sync_recurring_jobs()
    after = recurring(database)
    assert after["recurring_key"] == first["recurring_key"] == "parbaked_routes.digest.send_digest"
    assert after["function_ref"] != first["function_ref"]
    assert after["paused"] is paused
    assert [job.id for job in jobs(database)] == [first_id]
    if not paused:
        assert after["next_run_at"] == first["next_run_at"]
        assert jobs(database)[0].function_ref == after["function_ref"]
        clock.advance(5)
        assert worker._tick()
        assert [row.status for row in jobs(database)] == ["done", "pending"]


def test_schedule_advances_after_final_failure_not_after_retry(database):
    @queue.register(every="5s", max_attempts=2)
    def fail():
        raise RuntimeError("failed")

    clock = Clock()
    worker = queue.JobWorker(database, clock=clock)
    worker.sync_recurring_jobs()
    clock.advance(5)
    assert worker._tick() is True
    worker.sync_recurring_jobs()
    assert [(row.status, row.attempts) for row in jobs(database)] == [("pending", 1)]
    assert recurring(database)["last_run_at"] is None
    assert worker._tick() is False
    clock.advance(2)
    assert worker._tick() is True
    assert [(row.status, row.attempts) for row in jobs(database)] == [
        ("failed", 2),
        ("pending", 0),
    ]
    assert recurring(database)["last_run_at"] == clock.now().isoformat()
    assert recurring(database)["next_run_at"] == (clock.now() + timedelta(seconds=5)).isoformat()


def test_pause_while_running_and_resume_after_restart(database):
    clock = Clock()
    worker = queue.JobWorker(database, clock=clock)

    @queue.register(every="5s")
    def job():
        with Session(database) as session:
            assert queue.pause_recurring_job(session, key)["paused"]
        worker.sync_recurring_jobs()
        assert [row.status for row in jobs(database)] == ["running"]

    worker.sync_recurring_jobs()
    key = recurring(database)["recurring_key"]
    clock.advance(5)
    assert worker._tick() is True
    assert [row.status for row in jobs(database)] == ["done"]
    assert recurring(database)["next_run_at"] is None
    assert recurring(database)["last_run_at"] == clock.now().isoformat()

    clock.advance(300)
    database.dispose()
    worker = queue.JobWorker(database, clock=clock)
    worker.sync_recurring_jobs()
    assert recurring(database)["paused"]
    with Session(database) as session:
        assert queue.resume_recurring_job(session, key, clock=clock)["changed"]
        assert not queue.resume_recurring_job(session, key, clock=clock)["changed"]
    assert [row.status for row in jobs(database)] == ["done", "pending"]
    assert recurring(database)["next_run_at"] == (clock.now() + timedelta(seconds=5)).isoformat()


def test_pausing_running_attempt_prevents_retry(database):
    @queue.register(every="5s")
    def fail():
        with Session(database) as session:
            queue.pause_recurring_job(session, key)
        raise RuntimeError("failed")

    clock = Clock()
    worker = queue.JobWorker(database, clock=clock)
    worker.sync_recurring_jobs()
    key = recurring(database)["recurring_key"]
    clock.advance(5)
    assert worker._tick() is True
    assert [row.status for row in jobs(database)] == ["cancelled"]
    assert recurring(database)["paused"]


def test_contending_resumes_and_sqlite_unique_index(database):
    @queue.register(every="5s")
    def job():
        pass

    worker = queue.JobWorker(database, clock=Clock())
    worker.sync_recurring_jobs()
    key = recurring(database)["recurring_key"]
    with Session(database) as session:
        assert queue.pause_recurring_job(session, key)["paused"]

    def resume():
        with Session(database) as session:
            return queue.resume_recurring_job(session, key, clock=worker.clock)["changed"]

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: resume(), range(2))) == [False, True]
    assert [row.status for row in jobs(database)] == ["cancelled", "pending"]
    with Session(database) as session, pytest.raises(IntegrityError):
        session.add(JobRecord(function_ref=key, recurring_key=key, args_json="{}"))
        session.commit()


@pytest.fixture
def version_13(database):
    with database.begin() as conn:
        conn.exec_driver_sql("DROP INDEX idx_jobs_recurring_active")
        conn.exec_driver_sql("ALTER TABLE _parbaked_jobs DROP COLUMN recurring_key")
        conn.exec_driver_sql("DROP TABLE _parbaked_jobs_recurring")
        conn.exec_driver_sql("UPDATE _parbaked_schema_version SET version = 13")
        conn.exec_driver_sql(
            "INSERT INTO _parbaked_jobs (function_ref, args_json, enqueued_at, attempts, status) "
            "VALUES ('old.job', '{}', '2026-06-15 08:00:00', 0, 'pending')"
        )
    return database


def test_forward_migration_is_idempotent_and_preserves_jobs(version_13):
    with version_13.begin() as conn:
        up(conn)
        up(conn)
    database = version_13
    assert jobs(database)[0].function_ref == "old.job"
    assert jobs(database)[0].recurring_key is None
    with Session(database) as session:
        assert session.exec(select(RecurringJobRecord)).all() == []


def test_retry_conflict_on_version_13_returns_blocking_job(version_13):
    with version_13.begin() as conn:
        conn.exec_driver_sql("UPDATE _parbaked_jobs SET idempotency_key = 'shared' WHERE id = 1")
        conn.exec_driver_sql(
            "INSERT INTO _parbaked_jobs "
            "(function_ref, args_json, enqueued_at, attempts, status, idempotency_key) "
            "VALUES ('old.job', '{}', '2026-06-15 08:00:00', 3, 'failed', 'shared')"
        )

    result = queue.retry_job(2, version_13)
    assert not result["ok"]
    assert result["status"] == "failed"
    assert "Active row blocking the retry: id=1 (status='pending')." in result["error"]
    assert queue.cancel_job(1, version_13)["ok"]
    assert queue.retry_job(2, version_13)["ok"]


@pytest.mark.skipif(
    not hasattr(sqlite3, "LEGACY_TRANSACTION_CONTROL"), reason="requires Python 3.12 sqlite3"
)
def test_recurring_worker_supports_sqlite_autocommit_false(database):
    engine = create_engine(database.url, connect_args={"autocommit": False})

    @queue.register(every="5s")
    def job():
        pass

    worker = queue.JobWorker(engine, clock=Clock())
    try:
        worker._recover_orphan_running()
        worker.sync_recurring_jobs()
        worker.sync_recurring_jobs()
        assert [row.status for row in jobs(engine)] == ["pending"]
        key = recurring(engine)["recurring_key"]
        with Session(engine) as session:
            assert queue.pause_recurring_job(session, key)["ok"]
            assert queue.resume_recurring_job(session, key, clock=Clock())["ok"]
        assert [row.status for row in jobs(engine)] == ["cancelled", "pending"]
    finally:
        engine.dispose()


def test_version_13_queue_tools_and_eject_preserve_jobs(version_13, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").touch()
    monkeypatch.setenv("PARBAKED_DATABASE_URL", str(version_13.url))
    runner = CliRunner()

    def cli(verb, *args):
        result = runner.invoke(app, ["jobs", verb, *args, "--json"])
        assert result.exit_code == 0, result.output
        return loads(result.stdout)

    listed = cli("list")
    assert listed == mcp.tool_jobs_list()
    assert listed["jobs"][0]["recurring_key"] is None
    assert cli("retry", "1") == mcp.tool_jobs_retry(1)
    assert mcp.tool_jobs_cancel(1)["status"] == "cancelled"
    assert cli("retry", "1")["status"] == "pending"
    out = eject(tmp_path / "export", config=ParbakedConfig(database_url=str(version_13.url)))
    assert "old.job" in (out / "data/_parbaked_jobs.csv").read_text()
    assert len((out / "data/_parbaked_jobs_recurring.csv").read_text().splitlines()) == 1
    assert cli("cancel", "1")["status"] == "cancelled"
    with version_13.connect() as conn:
        assert conn.exec_driver_sql("SELECT version FROM _parbaked_schema_version").scalar() == 13


def test_cli_and_mcp_share_empty_success_and_error_envelopes(database, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").touch()
    monkeypatch.setenv("PARBAKED_DATABASE_URL", str(database.url))
    runner = CliRunner()

    def cli(verb, *args, code=0):
        result = runner.invoke(app, ["jobs", verb, *args, "--json"])
        assert result.exit_code == code, result.output
        return loads(result.stdout if code == 0 else result.stderr)

    assert cli("recurring") == mcp.tool_jobs_recurring() == {"ok": True, "jobs": []}
    assert cli("pause", "absent", code=1) == mcp.tool_jobs_pause("absent")
    assert cli("resume", "absent", code=1) == mcp.tool_jobs_resume("absent")

    @queue.register(every="1d")
    def job():
        pass

    queue.JobWorker(database).sync_recurring_jobs()
    key = recurring(database)["recurring_key"]
    assert (
        cli("recurring")
        == mcp.tool_jobs_recurring()
        == {
            "ok": True,
            "jobs": [recurring(database)],
        }
    )
    assert cli("pause", key)["paused"] is True
    assert mcp.tool_jobs_resume(key)["paused"] is False
    assert mcp.tool_jobs_pause(key)["paused"] is True
    assert cli("resume", key)["paused"] is False
    monkeypatch.chdir(tmp_path.parent)
    assert cli("recurring", code=1) == mcp.tool_jobs_recurring()


def test_admin_recurring_tab_and_controls(tmp_path):
    web_app = FastAPI()
    pb = Parbaked(
        web_app,
        config=ParbakedConfig(queue_max_pending=1),
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'admin.db'}",
        admin_password="testadmin",
        banner=False,
    )
    client = TestClient(web_app)
    url = "/auth/admin/jobs?type=recurring"
    action = "/auth/admin/jobs/recurring"
    assert client.get(url, follow_redirects=False).status_code in (302, 303)
    assert admin_login(client).status_code == 303
    assert "No recurring jobs registered." in client.get(url).text

    @queue.register(every="1d")
    def job():
        pass

    queue.JobWorker(pb.engine).sync_recurring_jobs()
    key = recurring(pb.engine)["recurring_key"]
    assert url in client.get("/auth/admin/jobs").text
    page = client.get(url)
    assert page.status_code == 200
    assert key.replace("<", "&lt;").replace(">", "&gt;") in page.text
    assert recurring(pb.engine)["next_run_at"] in page.text
    assert ">Pause<" in page.text
    csrf = client.cookies["parbaked_admin_csrf"]
    data = {"key": key, "_csrf": csrf}
    assert client.post(f"{action}/pause", data={**data, "_csrf": "wrong"}).status_code == 403
    assert client.post(f"{action}/pause", data={**data, "key": "missing"}).status_code == 404
    paused = client.post(f"{action}/pause", data=data, follow_redirects=False)
    assert paused.status_code == 303
    assert paused.headers["location"] == url
    assert [row.status for row in jobs(pb.engine)] == ["cancelled"]
    assert ">Resume<" in client.get(url).text
    data["_csrf"] = client.cookies["parbaked_admin_csrf"]
    with Session(pb.engine) as session:
        session.add(JobRecord(function_ref="one.off", args_json="{}"))
        session.commit()
    full = client.post(f"{action}/resume", data=data, follow_redirects=False)
    assert full.status_code == 409
    assert full.json()["detail"] == "Queue has 1 pending jobs (limit: 1)"
    assert recurring(pb.engine)["paused"]
    assert queue.cancel_job(jobs(pb.engine)[-1].id, pb.engine)["ok"]
    assert client.post(f"{action}/resume", data=data, follow_redirects=False).status_code == 303
    assert [row.status for row in jobs(pb.engine)] == ["cancelled", "cancelled", "pending"]

    users = client.get("/auth/admin")
    token = re.search(r'name="_csrf" value="([^"]+)"', users.text)[1]
    recurring_page = client.get(url)
    assert recurring_page.status_code == 200
    assert "set-cookie" not in recurring_page.headers
    assert client.cookies["parbaked_admin_csrf"] == token
    assert (
        client.post(
            "/auth/admin/maintenance",
            data={"_csrf": token, "mode": "off"},
            follow_redirects=False,
        ).status_code
        == 303
    )
