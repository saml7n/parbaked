"""Regression tests for Admin jobs UI heartbeat (#701), health strip (#702), and filter (#703)."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from parbaked.app import Parbaked
from parbaked.auth.tokens import create_admin_session_token
from parbaked.config import ParbakedConfig
from parbaked.queue import JobRecord, JobWorker, WorkerHeartbeat, get_worker_heartbeat


def _make_admin_client(tmp_path, monkeypatch, hermetic_parbaked_env):
    monkeypatch.chdir(tmp_path)
    db_path = tmp_path / "jobs_obs.db"
    cfg = ParbakedConfig(
        app_name="ObsTest",
        app_url="http://testserver",
        admin_email="admin@example.com",
        admin_password="secret-admin-password",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        database_url=f"sqlite:///{db_path}",
        ratelimit_admin_login="100/minute",
    )
    app = FastAPI()
    pb = Parbaked(config=cfg)
    pb.install(app)
    client = TestClient(app)
    client.cookies.set("parbaked_admin_session", create_admin_session_token(cfg, ttl_hours=1))
    return client, pb.engine


def test_worker_tick_records_and_updates_heartbeat(
    tmp_path, monkeypatch, hermetic_parbaked_env
) -> None:
    _, engine = _make_admin_client(tmp_path, monkeypatch, hermetic_parbaked_env)

    class _FakeClock:
        def __init__(self, t: datetime) -> None:
            self.t = t

        def now(self) -> datetime:
            return self.t

    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    clock = _FakeClock(t0)
    worker = JobWorker(engine, poll_interval_seconds=2.5, clock=clock)
    worker._tick()

    with Session(engine) as session:
        hb1 = get_worker_heartbeat(session)
    assert hb1 is not None
    assert hb1["poll_interval_seconds"] == 2.5
    assert hb1["worker_pid"] == os.getpid()
    assert hb1["worker_last_polled_at"] == t0

    t1 = t0 + timedelta(seconds=15)
    clock.t = t1
    worker._tick()

    with Session(engine) as session:
        hb2 = get_worker_heartbeat(session)
    assert hb2 is not None
    assert hb2["worker_last_polled_at"] == t1
    assert hb2["worker_last_polled_at"] > hb1["worker_last_polled_at"]


def test_long_running_job_live_vs_orphaned_worker_heartbeat(
    tmp_path, monkeypatch, hermetic_parbaked_env
) -> None:
    import threading

    from parbaked.queue import _ACTIVE_EXECUTING_WORKERS, _ACTIVE_EXECUTING_WORKERS_LOCK

    client, engine = _make_admin_client(tmp_path, monkeypatch, hermetic_parbaked_env)
    now = datetime.now(UTC)
    with Session(engine) as session:
        session.add(
            WorkerHeartbeat(
                id=1,
                worker_last_polled_at=now - timedelta(minutes=8),
                poll_interval_seconds=2.0,
                worker_pid=os.getpid(),
            )
        )
        session.add(
            JobRecord(
                function_ref="app.long_export",
                args_json="{}",
                status="running",
                enqueued_at=now - timedelta(minutes=9),
                started_at=now - timedelta(minutes=8),
            )
        )
        session.commit()

    # Without an actually alive executing worker thread (e.g. after SystemExit/crash),
    # an orphaned running row must NOT mask a stale heartbeat.
    orphan_resp = client.get("/auth/admin/jobs")
    assert orphan_resp.status_code == 200
    assert 'class="heartbeat heartbeat-stale"' in orphan_resp.text
    assert "Worker: stale (last polled 8m ago)" in orphan_resp.text

    # When an in-process worker thread IS actively executing, the badge stays green.
    exec_key = (str(engine.url), threading.current_thread())
    with _ACTIVE_EXECUTING_WORKERS_LOCK:
        _ACTIVE_EXECUTING_WORKERS.add(exec_key)
    try:
        live_resp = client.get("/auth/admin/jobs")
    finally:
        with _ACTIVE_EXECUTING_WORKERS_LOCK:
            _ACTIVE_EXECUTING_WORKERS.discard(exec_key)
    assert live_resp.status_code == 200
    assert 'class="heartbeat heartbeat-ok"' in live_resp.text
    assert "Worker: running job (last polled 8m ago)" in live_resp.text
    assert 'class="heartbeat heartbeat-stale"' not in live_resp.text


def test_offset_timestamps_and_infinite_poll_interval(
    tmp_path, monkeypatch, hermetic_parbaked_env
) -> None:
    from sqlalchemy import text as sa_text

    client, engine = _make_admin_client(tmp_path, monkeypatch, hermetic_parbaked_env)
    now = datetime.now(UTC)
    # 23h ago expressed in +04:00 (inside 24h window) vs 25h ago expressed in -04:00 (outside)
    inside_offset = (now - timedelta(hours=23) + timedelta(hours=4)).strftime(
        "%Y-%m-%dT%H:%M:%S+04:00"
    )
    outside_offset = (now - timedelta(hours=25) - timedelta(hours=4)).strftime(
        "%Y-%m-%dT%H:%M:%S-04:00"
    )
    with engine.begin() as conn:
        conn.execute(
            sa_text(
                "INSERT INTO _parbaked_worker_heartbeat "
                "(id, worker_last_polled_at, poll_interval_seconds, worker_pid) "
                "VALUES (1, :now, 1e999, :pid)"
            ),
            {"now": now.isoformat(), "pid": os.getpid()},
        )
        conn.execute(
            sa_text(
                "INSERT INTO _parbaked_jobs "
                "(function_ref, args_json, status, enqueued_at, completed_at, attempts) "
                "VALUES ('app.in_window', '{}', 'done', :ts, :ts, 1)"
            ),
            {"ts": inside_offset},
        )
        conn.execute(
            sa_text(
                "INSERT INTO _parbaked_jobs "
                "(function_ref, args_json, status, enqueued_at, completed_at, attempts) "
                "VALUES ('app.out_window', '{}', 'done', :ts, :ts, 1)"
            ),
            {"ts": outside_offset},
        )

    resp = client.get("/auth/admin/jobs?status=done&since=24h")
    assert resp.status_code == 200
    assert "1 done today" in resp.text
    tbody = resp.text.split("<tbody>")[1].split("</tbody>")[0]
    assert "app.in_window" in tbody
    assert "app.out_window" not in tbody


@pytest.mark.parametrize(
    ("age_seconds", "expected_class", "expected_fragment"),
    [
        (None, "heartbeat-none", "Worker: no heartbeat yet"),
        (5, "heartbeat-ok", "Worker: last polled"),
        (90, "heartbeat-warn", "Worker: last polled 1m ago"),
        (720, "heartbeat-stale", "Worker: stale (last polled 12m ago)"),
    ],
)
def test_jobs_dashboard_heartbeat_states(
    tmp_path,
    monkeypatch,
    hermetic_parbaked_env,
    age_seconds: int | None,
    expected_class: str,
    expected_fragment: str,
) -> None:
    client, engine = _make_admin_client(tmp_path, monkeypatch, hermetic_parbaked_env)
    if age_seconds is not None:
        with Session(engine) as session:
            session.add(
                WorkerHeartbeat(
                    id=1,
                    worker_last_polled_at=datetime.now(UTC) - timedelta(seconds=age_seconds),
                    poll_interval_seconds=2.0,
                    worker_pid=4242,
                )
            )
            session.commit()

    resp = client.get("/auth/admin/jobs")
    assert resp.status_code == 200
    assert f'class="heartbeat {expected_class}"' in resp.text
    assert expected_fragment in resp.text
    if age_seconds is not None:
        assert "poll: 2s" in resp.text
        assert "pid: 4242" in resp.text


def test_jobs_dashboard_health_strip_counts_and_since_24h(
    tmp_path, monkeypatch, hermetic_parbaked_env
) -> None:
    client, engine = _make_admin_client(tmp_path, monkeypatch, hermetic_parbaked_env)
    now = datetime.now(UTC)
    with Session(engine) as session:
        session.add_all(
            [
                JobRecord(
                    args_json="{}",
                    function_ref="app.send_email",
                    status="pending",
                    enqueued_at=now - timedelta(minutes=10),
                ),
                JobRecord(
                    args_json="{}",
                    function_ref="app.send_email",
                    status="pending",
                    enqueued_at=now - timedelta(minutes=2),
                ),
                JobRecord(
                    args_json="{}",
                    function_ref="app.resize",
                    status="running",
                    enqueued_at=now - timedelta(minutes=1),
                    started_at=now - timedelta(seconds=30),
                ),
                JobRecord(
                    args_json="{}",
                    function_ref="app.send_email",
                    status="done",
                    enqueued_at=now - timedelta(hours=2),
                    completed_at=now - timedelta(hours=1),
                ),
                # Older than 24h — must NOT be counted in "done today"
                JobRecord(
                    args_json="{}",
                    function_ref="app.old_done",
                    status="done",
                    enqueued_at=now - timedelta(hours=30),
                    completed_at=now - timedelta(hours=26),
                ),
                JobRecord(
                    args_json="{}",
                    function_ref="app.webhook",
                    status="failed",
                    enqueued_at=now - timedelta(hours=3),
                    completed_at=now - timedelta(hours=2),
                    last_error="TimeoutError",
                ),
                # Older than 24h — must NOT be counted in "failed today"
                JobRecord(
                    args_json="{}",
                    function_ref="app.old_failed",
                    status="failed",
                    enqueued_at=now - timedelta(hours=40),
                    completed_at=now - timedelta(hours=36),
                    last_error="OldError",
                ),
            ]
        )
        session.commit()

    resp = client.get("/auth/admin/jobs")
    assert resp.status_code == 200
    assert "2 pending" in resp.text
    assert "1 running" in resp.text
    assert "1 done today" in resp.text
    assert "1 failed today" in resp.text
    assert "oldest pending: 10m ago" in resp.text
    assert "/auth/admin/jobs?status=failed&amp;since=24h" in resp.text
    assert "/auth/admin/jobs?status=done&amp;since=24h" in resp.text

    # Clicking "failed today" filters to rolling 24h failed jobs only
    failed_24h = client.get("/auth/admin/jobs?status=failed&since=24h")
    assert failed_24h.status_code == 200
    assert "app.webhook" in failed_24h.text
    assert "app.old_failed" not in failed_24h.text.split("<tbody>")[1]


def test_jobs_dashboard_hides_oldest_pending_when_none(
    tmp_path, monkeypatch, hermetic_parbaked_env
) -> None:
    client, engine = _make_admin_client(tmp_path, monkeypatch, hermetic_parbaked_env)
    now = datetime.now(UTC)
    with Session(engine) as session:
        session.add(
            JobRecord(
                args_json="{}",
                function_ref="app.done_only",
                status="done",
                enqueued_at=now - timedelta(minutes=5),
                completed_at=now - timedelta(minutes=4),
            )
        )
        session.commit()

    resp = client.get("/auth/admin/jobs")
    assert resp.status_code == 200
    assert "0 pending" in resp.text
    assert "oldest pending:" not in resp.text


def test_jobs_dashboard_function_filter_combines_with_status(
    tmp_path, monkeypatch, hermetic_parbaked_env
) -> None:
    client, engine = _make_admin_client(tmp_path, monkeypatch, hermetic_parbaked_env)
    now = datetime.now(UTC)
    with Session(engine) as session:
        session.add_all(
            [
                JobRecord(
                    args_json="{}",
                    function_ref="welcome_email",
                    status="failed",
                    enqueued_at=now - timedelta(minutes=5),
                    completed_at=now - timedelta(minutes=4),
                    last_error="Resend 503",
                ),
                JobRecord(
                    args_json="{}",
                    function_ref="welcome_email",
                    status="done",
                    enqueued_at=now - timedelta(minutes=3),
                    completed_at=now - timedelta(minutes=2),
                ),
                JobRecord(
                    args_json="{}",
                    function_ref="digest_email",
                    status="failed",
                    enqueued_at=now - timedelta(minutes=1),
                    completed_at=now,
                    last_error="SMTP error",
                ),
            ]
        )
        session.commit()

    resp = client.get("/auth/admin/jobs")
    assert resp.status_code == 200
    assert '<option value="">All functions</option>' in resp.text
    assert '<option value="digest_email">digest_email</option>' in resp.text
    assert '<option value="welcome_email">welcome_email</option>' in resp.text

    combined = client.get("/auth/admin/jobs?status=failed&function=welcome_email")
    assert combined.status_code == 200
    assert "1 job(s)" in combined.text
    assert '<option value="welcome_email" selected>welcome_email</option>' in combined.text
    tbody = combined.text.split("<tbody>")[1].split("</tbody>")[0]
    assert "welcome_email" in tbody
    assert "digest_email" not in tbody
    # Status chips preserve active function filter
    assert "/auth/admin/jobs?status=done&amp;function=welcome_email" in combined.text

    # Status chips preserve since=24h and offer a clear chip
    since_resp = client.get("/auth/admin/jobs?status=failed&function=welcome_email&since=24h")
    assert since_resp.status_code == 200
    expected_since_chip = "/auth/admin/jobs?status=done&amp;function=welcome_email&amp;since=24h"
    assert expected_since_chip in since_resp.text
    assert (
        '<a class="chip active" href="/auth/admin/jobs?status=failed&amp;function=welcome_email">'
        "last 24h &times;</a>" in since_resp.text
    )

    # Out-of-range page clamps to the last valid page instead of showing an empty page
    clamped = client.get("/auth/admin/jobs?status=failed&function=welcome_email&since=24h&page=2")
    assert clamped.status_code == 200
    assert "No jobs match this filter." not in clamped.text
    assert "welcome_email" in clamped.text.split("<tbody>")[1].split("</tbody>")[0]
