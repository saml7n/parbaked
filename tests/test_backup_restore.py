"""Backup, retention, restore and admin backups page (#704)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import create_engine

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.backup import (
    BackupError,
    BackupScheduler,
    ServerLock,
    apply_retention,
    backup_dir,
    backup_schema_version,
    create_backup,
    list_backups,
    restore_backup,
    run_scheduled_backup,
    scheduled_backup_name,
    server_running,
    sqlite_db_path,
)
from parbaked.email.console import ConsoleEmail
from parbaked.migrations import LATEST_VERSION as _LATEST
from parbaked.migrations import apply_migrations
from tests._admin_helpers import admin_login

LATEST_VERSION = _LATEST()

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")


def _symlink(link: Path, target: Path | str) -> None:
    """Create a symlink, skipping where the OS doesn't allow it (unprivileged Windows)."""
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def _make_db(path: Path, marker: str = "original") -> Path:
    engine = create_engine(f"sqlite:///{path}")
    apply_migrations(engine)
    engine.dispose()
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS marker (v TEXT)")
        conn.execute("DELETE FROM marker")
        conn.execute("INSERT INTO marker VALUES (?)", (marker,))
    return path


def _marker(path: Path) -> str:
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT v FROM marker").fetchone()[0]


def _set_version(path: Path, version: int) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE _parbaked_schema_version SET version = ?", (version,))


# ---- core -----------------------------------------------------------


def test_create_backup_is_consistent_sqlite_copy(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db")
    info = create_backup(db, tmp_path / "out" / "b.db")
    assert info.path.read_bytes()[:16] == b"SQLite format 3\x00"
    assert _marker(info.path) == "original"
    assert backup_schema_version(info.path) == LATEST_VERSION
    assert not [p for p in info.path.parent.iterdir() if p.name.startswith(".")]


def test_create_backup_while_writer_holds_open_transaction(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db")
    writer = sqlite3.connect(db)
    writer.execute("BEGIN")
    writer.execute("INSERT INTO marker VALUES ('uncommitted')")
    try:
        info = create_backup(db, tmp_path / "b.db")
    finally:
        writer.rollback()
        writer.close()
    with sqlite3.connect(info.path) as conn:
        assert [r[0] for r in conn.execute("SELECT v FROM marker")] == ["original"]


def test_create_backup_rejects_missing_db_and_same_path(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="not found"):
        create_backup(tmp_path / "missing.db", tmp_path / "b.db")
    db = _make_db(tmp_path / "app.db")
    with pytest.raises(BackupError, match="differ"):
        create_backup(db, db)


@pytest.mark.parametrize(
    "url", ["sqlite://", "sqlite:///:memory:", "postgresql://u@h/db", "not a url"]
)
def test_sqlite_db_path_rejects_unsupported_urls(url: str) -> None:
    with pytest.raises(BackupError):
        sqlite_db_path(url)


def test_backups_enabled_by_default() -> None:
    cfg = ParbakedConfig()
    assert cfg.backups.enabled is True
    assert (cfg.backups.daily, cfg.backups.weekly, cfg.backups.hours) == (7, 4, 24)


def test_backup_dir_relative_and_absolute(tmp_path: Path) -> None:
    assert backup_dir(ParbakedConfig(), tmp_path) == tmp_path / ".parbaked" / "backups"
    cfg = ParbakedConfig(backups={"dir": str(tmp_path / "abs")})
    assert backup_dir(cfg, Path("/elsewhere")) == tmp_path / "abs"


def test_backups_config_env_and_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "parbaked.toml").write_text("[backups]\ndaily = 3\nweekly = 2\nhours = 6\n")
    monkeypatch.setenv("PARBAKED_BACKUPS_DIR", "/data/backups")
    cfg = ParbakedConfig.from_project_root(tmp_path)
    assert (cfg.backups.daily, cfg.backups.weekly, cfg.backups.hours) == (3, 2, 6)
    assert cfg.backups.dir == "/data/backups"
    assert cfg.backups.enabled is True


def test_backups_config_rejects_unknown_key(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text("[backups]\nkeep = 3\n")
    with pytest.raises(ValueError):
        ParbakedConfig.from_project_root(tmp_path)


def test_retention_keeps_daily_and_weekly(tmp_path: Path) -> None:
    start = date(2026, 1, 1)
    for i in range(60):
        (tmp_path / scheduled_backup_name(start + timedelta(days=i))).write_bytes(b"x")
    manual = tmp_path / "manual.db"
    manual.write_bytes(b"x")
    pre = tmp_path / "pre-restore-20260101T000000000000Z.db"
    pre.write_bytes(b"x")

    apply_retention(tmp_path, daily=7, weekly=4)

    kept = sorted(p.name for p in tmp_path.glob("parbaked-*.db"))
    newest = [scheduled_backup_name(start + timedelta(days=59 - i)) for i in range(7)]
    assert set(newest) <= set(kept)
    weeks = {date.fromisoformat(n[9:19]).isocalendar()[:2] for n in kept}
    assert len(weeks) == 4
    assert len(kept) <= 7 + 4
    assert manual.exists() and pre.exists()


def test_retention_weekly_zero_keeps_only_daily(tmp_path: Path) -> None:
    for i in range(10):
        (tmp_path / scheduled_backup_name(date(2026, 3, 1) + timedelta(days=i))).write_bytes(b"x")
    apply_retention(tmp_path, daily=2, weekly=0)
    assert sorted(p.name for p in tmp_path.glob("*.db")) == [
        "parbaked-2026-03-09.db",
        "parbaked-2026-03-10.db",
    ]


def test_run_scheduled_backup_idempotent_per_day(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db")
    out = tmp_path / "bk"
    day = date(2026, 5, 4)
    first = run_scheduled_backup(db, out, daily=7, weekly=4, today=day)
    assert first is not None and first.name == "parbaked-2026-05-04.db"
    assert run_scheduled_backup(db, out, daily=7, weekly=4, today=day) is None
    assert [i.name for i in list_backups(out)] == ["parbaked-2026-05-04.db"]


@pytest.mark.backup_scheduler
def test_scheduler_runs_on_start_and_stops(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db")
    sched = BackupScheduler(db, tmp_path / "bk", daily=7, weekly=4, hours=24)
    done = threading.Event()
    orig = sched.tick

    def tick():
        result = orig()
        done.set()
        return result

    sched.tick = tick  # type: ignore[method-assign]
    sched.start()
    try:
        assert done.wait(10)
    finally:
        sched.stop()
    assert len(list_backups(tmp_path / "bk")) == 1


def test_scheduler_tick_logs_and_survives_failure(tmp_path: Path) -> None:
    sched = BackupScheduler(tmp_path / "missing.db", tmp_path / "bk", daily=7, weekly=4, hours=1)
    assert sched.tick() is None


def test_schema_version_validation(tmp_path: Path) -> None:
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not sqlite at all, just text")
    with pytest.raises(BackupError, match="not a SQLite database"):
        backup_schema_version(junk)
    plain = tmp_path / "plain.db"
    sqlite3.connect(plain).execute("CREATE TABLE t (x)").connection.close()
    with pytest.raises(BackupError, match="not a parbaked database"):
        backup_schema_version(plain)


def test_server_lock_detects_running_server(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db")
    assert not server_running(db)
    lock = ServerLock(db)
    assert lock.acquire()
    try:
        assert server_running(db)
        assert not ServerLock(db).acquire()
    finally:
        lock.release()
    assert not server_running(db)


def test_restore_round_trip_saves_pre_restore_copy(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db", "before")
    backup = _make_db(tmp_path / "backup.db", "from-backup")
    result = restore_backup(
        backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk"
    )
    assert _marker(db) == "from-backup"
    assert result["schema_version"] == LATEST_VERSION
    assert _marker(Path(result["pre_restore_backup"])) == "before"


def test_restore_refuses_newer_schema(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db", "before")
    backup = _make_db(tmp_path / "backup.db", "newer")
    _set_version(backup, LATEST_VERSION + 1)
    with pytest.raises(BackupError, match="Upgrade parbaked"):
        restore_backup(backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path)
    assert _marker(db) == "before"


def test_restore_refuses_while_server_running(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db", "before")
    backup = _make_db(tmp_path / "backup.db", "b")
    lock = ServerLock(db)
    assert lock.acquire()
    try:
        with pytest.raises(BackupError, match="server is running"):
            restore_backup(backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path)
    finally:
        lock.release()
    assert _marker(db) == "before"


# ---- runtime ---------------------------------------------------------


@pytest.mark.backup_scheduler
def test_create_app_holds_lock_and_takes_scheduled_backup(tmp_path: Path) -> None:
    from parbaked.runtime import create_app

    db = tmp_path / "app.db"
    (tmp_path / "parbaked.toml").write_text(f'database_url = "sqlite:///{db.as_posix()}"\n')
    (tmp_path / "routes").mkdir()
    app = create_app(config_path=tmp_path / "parbaked.toml")
    try:
        assert server_running(db)
        assert app.state.parbaked_backup_scheduler is not None
        # The scheduler's own boot tick writes the snapshot; nothing here calls tick().
        deadline = time.monotonic() + 10
        while not list_backups(tmp_path / ".parbaked" / "backups"):
            assert time.monotonic() < deadline, "boot-time backup never ran"
            time.sleep(0.05)
        assert len(list_backups(tmp_path / ".parbaked" / "backups")) == 1
    finally:
        with TestClient(app):
            pass  # lifespan shutdown releases the lock
    assert not server_running(db)


def test_create_app_skips_scheduler_when_disabled(tmp_path: Path) -> None:
    from parbaked.runtime import create_app

    db = tmp_path / "app.db"
    (tmp_path / "parbaked.toml").write_text(
        f'database_url = "sqlite:///{db.as_posix()}"\n[backups]\nenabled = false\n'
    )
    (tmp_path / "routes").mkdir()
    app = create_app(config_path=tmp_path / "parbaked.toml")
    with TestClient(app):
        assert not hasattr(app.state, "parbaked_backup_scheduler")


# ---- CLI (real subprocess: JSON errors go to stderr) ----------------


def _cli(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PARBAKED_")}
    env["PYTHONUTF8"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "parbaked.cli.main", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "parbaked.toml").write_text('database_url = "sqlite:///./app.db"\n')
    _make_db(tmp_path / "app.db", "live")
    return tmp_path


def test_cli_backup_default_path_json(project: Path) -> None:
    r = _cli(project, "backup", "--json")
    assert r.returncode == 0, r.stderr
    payload = json.loads(r.stdout)
    assert payload["ok"] is True
    out = Path(payload["backup"]["path"])
    assert out.parent == project / ".parbaked" / "backups"
    assert out.name.startswith("parbaked-") and out.suffix == ".db"
    assert _marker(out) == "live"


def test_cli_backup_out_human(project: Path) -> None:
    r = _cli(project, "backup", "--out", "snap.db")
    assert r.returncode == 0, r.stderr
    assert _marker(project / "snap.db") == "live"


def test_cli_backup_outside_project_json(tmp_path: Path) -> None:
    r = _cli(tmp_path, "backup", "--json")
    assert r.returncode == 1
    assert r.stdout == ""
    assert json.loads(r.stderr)["ok"] is False


def test_cli_backup_missing_db_json(tmp_path: Path) -> None:
    (tmp_path / "parbaked.toml").write_text('database_url = "sqlite:///./none.db"\n')
    r = _cli(tmp_path, "backup", "--json")
    assert r.returncode == 1
    assert "not found" in json.loads(r.stderr)["error"]


def test_cli_restore_requires_yes(project: Path) -> None:
    _make_db(project / "b.db", "backup")
    r = _cli(project, "restore", "b.db", "--json")
    assert r.returncode == 2
    assert "--yes" in json.loads(r.stderr)["error"]
    assert _marker(project / "app.db") == "live"


def test_cli_restore_with_yes(project: Path) -> None:
    _make_db(project / "b.db", "backup")
    r = _cli(project, "restore", "b.db", "--yes", "--json")
    assert r.returncode == 0, r.stderr
    payload = json.loads(r.stdout)
    assert _marker(project / "app.db") == "backup"
    assert _marker(Path(payload["pre_restore_backup"])) == "live"


def test_cli_restore_refuses_newer_schema(project: Path) -> None:
    _make_db(project / "b.db", "backup")
    _set_version(project / "b.db", LATEST_VERSION + 5)
    r = _cli(project, "restore", "b.db", "--yes", "--json")
    assert r.returncode == 1
    assert "schema version" in json.loads(r.stderr)["error"]
    assert _marker(project / "app.db") == "live"


def test_cli_restore_refuses_while_locked(project: Path) -> None:
    _make_db(project / "b.db", "backup")
    lock = ServerLock(project / "app.db")
    assert lock.acquire()
    try:
        r = _cli(project, "restore", "b.db", "--yes")
    finally:
        lock.release()
    assert r.returncode == 1
    assert "running" in (r.stdout + r.stderr)
    assert _marker(project / "app.db") == "live"


def test_cli_restore_rejects_non_sqlite(project: Path) -> None:
    (project / "bad.db").write_text("nope")
    r = _cli(project, "restore", "bad.db", "--yes", "--json")
    assert r.returncode == 1
    assert "not a SQLite database" in json.loads(r.stderr)["error"]


# ---- admin page -------------------------------------------------------


@pytest.fixture
def admin_client(tmp_path: Path):
    bk = tmp_path / "bk"
    config = ParbakedConfig(backups={"dir": str(bk)})
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    (tmp_path / "secret.db").write_bytes(b"outside")
    return TestClient(app), bk


def test_admin_backups_requires_login(admin_client) -> None:
    client, bk = admin_client
    bk.mkdir()
    (bk / "parbaked-2026-01-01.db").write_bytes(b"data")
    r = client.get("/auth/admin/backups", follow_redirects=False)
    assert r.status_code == 303
    r = client.get("/auth/admin/backups/parbaked-2026-01-01.db", follow_redirects=False)
    assert r.status_code in (303, 401)
    assert r.content != b"data"


def test_admin_backups_lists_and_downloads(admin_client) -> None:
    client, bk = admin_client
    bk.mkdir()
    (bk / "parbaked-2026-01-01.db").write_bytes(b"backup-bytes")
    (bk / "notes.txt").write_text("ignored")
    assert admin_login(client, "testadminpass").status_code == 303
    r = client.get("/auth/admin/backups")
    assert r.status_code == 200
    assert "parbaked-2026-01-01.db" in r.text
    assert "12 bytes" in r.text
    assert "notes.txt" not in r.text
    assert "/auth/admin/backups/parbaked-2026-01-01.db" in r.text
    d = client.get("/auth/admin/backups/parbaked-2026-01-01.db")
    assert d.status_code == 200
    assert d.content == b"backup-bytes"
    assert "attachment" in d.headers["content-disposition"]


def test_admin_backups_empty_state(admin_client) -> None:
    client, _ = admin_client
    admin_login(client, "testadminpass")
    r = client.get("/auth/admin/backups")
    assert r.status_code == 200
    assert "No backups yet" in r.text


@pytest.mark.parametrize(
    "name", ["..%2Fsecret.db", "%2E%2E%2Fsecret.db", "notes.txt", "missing.db", ".hidden.db"]
)
def test_admin_backups_download_rejects_unlisted(admin_client, name: str) -> None:
    client, bk = admin_client
    bk.mkdir()
    (bk / "notes.txt").write_text("x")
    (bk / ".hidden.db").write_bytes(b"x")
    admin_login(client, "testadminpass")
    r = client.get(f"/auth/admin/backups/{name}")
    assert r.status_code == 404
    assert b"outside" not in r.content


# ---- fly ----------------------------------------------------------------


def test_fly_template_points_backups_at_data_volume() -> None:
    from importlib.resources import files

    tpl = (files("parbaked.cli") / "deploy_templates" / "fly.toml.tpl").read_text()
    assert 'PARBAKED_BACKUPS_DIR = "/data/backups"' in tpl
    assert tpl.count("[[mounts]]") == 1
    assert 'destination = "/data"' in tpl


# ---- review follow-ups ------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_create_backup_temp_file_is_private_before_data_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.backup as backup_mod

    db = _make_db(tmp_path / "app.db")
    out = tmp_path / "bk" / "copy.db"
    modes: list[int] = []
    real_connect = sqlite3.connect

    def spy(target, *args, **kwargs):
        if isinstance(target, Path) and target.parent == out.parent:
            modes.append(target.stat().st_mode & 0o777)
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(backup_mod.sqlite3, "connect", spy)
    old = os.umask(0o022)
    try:
        create_backup(db, out)
    finally:
        os.umask(old)
    assert modes == [0o600]
    assert out.stat().st_mode & 0o777 == 0o600


def test_restore_replaces_corrupt_live_db(tmp_path: Path) -> None:
    db = tmp_path / "app.db"
    db.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4000)
    (tmp_path / "app.db-wal").write_bytes(b"stale wal")
    backup = _make_db(tmp_path / "backup.db", "from-backup")
    result = restore_backup(
        backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk"
    )
    assert _marker(db) == "from-backup"
    assert not (tmp_path / "app.db-wal").exists()
    pre = Path(result["pre_restore_backup"])
    assert pre.read_bytes().endswith(b"\xff" * 100)


@pytest.mark.parametrize(
    "url", ["sqlite:///file:app.db?mode=rwc&uri=true", "sqlite:///file:/tmp/app.db?uri=true"]
)
def test_sqlite_db_path_rejects_file_uris(url: str) -> None:
    with pytest.raises(BackupError, match="file: URI"):
        sqlite_db_path(url)


def test_retention_never_unlinks_live_db(tmp_path: Path) -> None:
    bk = tmp_path / "bk"
    bk.mkdir()
    live = _make_db(bk / scheduled_backup_name(date(2026, 1, 1)), "live")
    run_scheduled_backup(live, bk, daily=1, weekly=0, today=date(2026, 1, 2))
    assert live.exists() and _marker(live) == "live"
    assert (bk / scheduled_backup_name(date(2026, 1, 2))).exists()


def test_schema_version_matches_migration_runner(tmp_path: Path) -> None:
    empty = _make_db(tmp_path / "empty.db")
    with sqlite3.connect(empty) as conn:
        conn.execute("DELETE FROM _parbaked_schema_version")
    assert backup_schema_version(empty) == 0
    negative = _make_db(tmp_path / "neg.db")
    _set_version(negative, -1)
    with pytest.raises(BackupError, match="unrecognised"):
        backup_schema_version(negative)


def test_admin_backups_use_project_dir_when_cwd_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from parbaked.runtime import create_app

    project = tmp_path / "proj"
    (project / "routes").mkdir(parents=True)
    db = project / "app.db"
    (project / "parbaked.toml").write_text(f'database_url = "sqlite:///{db.as_posix()}"\n')
    monkeypatch.setenv("PARBAKED_ADMIN_PASSWORD", "testadminpass")
    bk = project / ".parbaked" / "backups"
    bk.mkdir(parents=True)
    (bk / "parbaked-2026-01-01.db").write_bytes(b"project-backup")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    app = create_app(config_path=project / "parbaked.toml")
    with TestClient(app) as client:
        assert admin_login(client, "testadminpass").status_code == 303
        assert "parbaked-2026-01-01.db" in client.get("/auth/admin/backups").text
        d = client.get("/auth/admin/backups/parbaked-2026-01-01.db")
        assert d.status_code == 200
        assert d.content == b"project-backup"


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_raw_pre_restore_copy_is_private_and_keeps_journal(tmp_path: Path) -> None:
    db = tmp_path / "app.db"
    db.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4000)
    (tmp_path / "app.db-journal").write_bytes(b"hot journal")
    backup = _make_db(tmp_path / "backup.db", "from-backup")
    old = os.umask(0o022)
    try:
        result = restore_backup(
            backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk"
        )
    finally:
        os.umask(old)
    pre = Path(result["pre_restore_backup"])
    journal = pre.with_name(pre.name + "-journal")
    assert journal.read_bytes() == b"hot journal"
    assert pre.stat().st_mode & 0o777 == 0o600
    assert journal.stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / "app.db-journal").exists()


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_restore_corrupt_db_through_symlink_keeps_link(tmp_path: Path) -> None:
    volume = tmp_path / "volume"
    volume.mkdir()
    real = volume / "app.db"
    real.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4000)
    link = tmp_path / "app.db"
    _symlink(link, real)
    backup = _make_db(tmp_path / "backup.db", "from-backup")
    restore_backup(backup, link, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk")
    assert link.is_symlink()
    assert _marker(real) == "from-backup"


def test_failed_swap_keeps_live_wal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import parbaked.backup as backup_mod

    db = tmp_path / "app.db"
    db.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4000)
    wal = tmp_path / "app.db-wal"
    wal.write_bytes(b"committed frames")
    backup = _make_db(tmp_path / "backup.db", "from-backup")
    real_replace = os.replace

    def failing_replace(src, dst):
        if Path(dst) == db.resolve():
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(backup_mod.os, "replace", failing_replace)
    with pytest.raises(OSError, match="disk full"):
        restore_backup(backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk")
    assert wal.read_bytes() == b"committed frames"
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".")) == []


def test_restore_uses_validated_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import parbaked.backup as backup_mod

    db = _make_db(tmp_path / "app.db", "before")
    backup = _make_db(tmp_path / "backup.db", "good")
    newer = _make_db(tmp_path / "newer.db", "newer")
    _set_version(newer, LATEST_VERSION + 1)
    real_create = backup_mod.create_backup

    def swap_after_snapshot(src: Path, dst: Path, **kw):
        info = real_create(src, dst, **kw)
        if src == backup:
            os.replace(newer, backup)  # attacker swaps the file after the copy
        return info

    monkeypatch.setattr(backup_mod, "create_backup", swap_after_snapshot)
    result = restore_backup(
        backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk"
    )
    assert _marker(db) == "good"
    assert result["schema_version"] == LATEST_VERSION


def test_restore_rejects_newer_snapshot_swapped_before_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.backup as backup_mod

    db = _make_db(tmp_path / "app.db", "before")
    backup = _make_db(tmp_path / "backup.db", "good")
    newer = _make_db(tmp_path / "newer.db", "newer")
    _set_version(newer, LATEST_VERSION + 1)
    real_version = backup_mod.backup_schema_version
    calls = []

    def swap_after_first_check(path: Path) -> int:
        v = real_version(path)
        calls.append(path)
        if len(calls) == 1:
            os.replace(newer, backup)
        return v

    monkeypatch.setattr(backup_mod, "backup_schema_version", swap_after_first_check)
    with pytest.raises(BackupError, match="Upgrade parbaked"):
        restore_backup(backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path)
    assert _marker(db) == "before"


def test_subdaily_scheduler_refreshes_todays_snapshot(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db", "first")
    bk = tmp_path / "bk"
    sched = BackupScheduler(db, bk, daily=7, weekly=4, hours=1)
    sched.tick()
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE marker SET v = 'second'")
    sched.tick()
    (only,) = list_backups(bk)
    assert _marker(only.path) == "second"
    daily = BackupScheduler(db, tmp_path / "bk2", daily=7, weekly=4, hours=24)
    daily.tick()
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE marker SET v = 'third'")
    assert daily.tick() is None
    assert _marker(list_backups(tmp_path / "bk2")[0].path) == "second"


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_create_backup_refuses_live_sidecar_out(tmp_path: Path, suffix: str) -> None:
    db = _make_db(tmp_path / "app.db")
    with pytest.raises(BackupError, match="must differ"):
        create_backup(db, tmp_path / f"app.db{suffix}")


def test_restore_into_missing_db_moves_snapshot(tmp_path: Path) -> None:
    db = tmp_path / "new" / "app.db"
    backup = _make_db(tmp_path / "backup.db", "from-backup")
    result = restore_backup(
        backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk"
    )
    assert _marker(db) == "from-backup"
    assert result["pre_restore_backup"] is None
    assert [p.name for p in db.parent.iterdir() if not p.name.endswith(".server.lock")] == [
        "app.db"
    ]


def test_restore_holds_server_lock_throughout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.backup as backup_mod

    db = _make_db(tmp_path / "app.db", "before")
    backup = _make_db(tmp_path / "backup.db", "b")
    seen: list[bool] = []
    real = backup_mod._restore_snapshot

    def spy(*args, **kwargs):
        seen.append(server_running(db))
        return real(*args, **kwargs)

    monkeypatch.setattr(backup_mod, "_restore_snapshot", spy)
    restore_backup(backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk")
    assert seen == [True]
    assert not server_running(db)


def test_partial_sidecar_move_failure_restores_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.backup as backup_mod

    db = tmp_path / "app.db"
    db.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4000)
    (tmp_path / "app.db-wal").write_bytes(b"wal")
    (tmp_path / "app.db-shm").write_bytes(b"shm")
    backup = _make_db(tmp_path / "backup.db", "from-backup")
    real_replace = os.replace

    def failing_replace(src, dst):
        if Path(src).name == "app.db-shm":
            raise OSError("rename failed")
        return real_replace(src, dst)

    monkeypatch.setattr(backup_mod.os, "replace", failing_replace)
    with pytest.raises(OSError, match="rename failed"):
        restore_backup(backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk")
    assert (tmp_path / "app.db-wal").read_bytes() == b"wal"
    assert (tmp_path / "app.db-shm").exists()
    assert not [p for p in tmp_path.iterdir() if ".restore-" in p.name]


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_symlinked_corrupt_db_pre_restore_keeps_target_wal(tmp_path: Path) -> None:
    volume = tmp_path / "volume"
    volume.mkdir()
    real = volume / "app.db"
    real.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4000)
    (volume / "app.db-wal").write_bytes(b"target wal")
    link_dir = tmp_path / "links"
    link_dir.mkdir()
    link = link_dir / "app.db"
    _symlink(link, real)
    backup = _make_db(tmp_path / "backup.db", "from-backup")
    link_dir.chmod(0o555)  # staging must happen beside the target, not the link
    try:
        result = restore_backup(
            backup, link, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk"
        )
    finally:
        link_dir.chmod(0o755)
    pre = Path(result["pre_restore_backup"])
    assert pre.with_name(pre.name + "-wal").read_bytes() == b"target wal"
    assert _marker(real) == "from-backup"
    assert result["database"] == str(link)


def test_restore_into_missing_db_moves_orphaned_journal_aside(tmp_path: Path) -> None:
    db = tmp_path / "app.db"
    (tmp_path / "app.db-journal").write_bytes(b"stale journal")
    backup = _make_db(tmp_path / "backup.db", "from-backup")
    restore_backup(backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk")
    assert not (tmp_path / "app.db-journal").exists()
    (kept,) = (tmp_path / "bk").glob("orphaned-*.db-journal")
    assert kept.read_bytes() == b"stale journal"
    assert _marker(db) == "from-backup"


def test_restore_refuses_whenever_lock_is_held_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.backup as backup_mod

    db = _make_db(tmp_path / "app.db", "before")
    backup = _make_db(tmp_path / "backup.db", "b")
    # The holder releases between our failed acquire and any later probe.
    monkeypatch.setattr(backup_mod.ServerLock, "acquire", lambda self: False)
    monkeypatch.setattr(backup_mod, "server_running", lambda p: False)
    with pytest.raises(BackupError, match="server is running"):
        restore_backup(backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path)
    assert _marker(db) == "before"


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_symlink_and_target_share_server_lock(tmp_path: Path) -> None:
    real = _make_db(tmp_path / "real.db")
    link = tmp_path / "link.db"
    _symlink(link, "real.db")  # relative symlink
    lock = ServerLock(real)
    assert lock.acquire()
    try:
        assert server_running(link)
        backup = _make_db(tmp_path / "backup.db", "b")
        with pytest.raises(BackupError, match="server is running"):
            restore_backup(backup, link, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path)
    finally:
        lock.release()


def test_list_backups_skips_live_databases(tmp_path: Path) -> None:
    (tmp_path / "parbaked-2026-01-01.db").write_bytes(b"old")
    (tmp_path / "app.db").write_bytes(b"live")
    (tmp_path / "app.db-wal").write_bytes(b"wal")
    (tmp_path / "other.db").write_bytes(b"served")
    (tmp_path / "other.db.server.lock").write_text("1\n")
    assert [b.name for b in list_backups(tmp_path)] == ["parbaked-2026-01-01.db"]


def test_list_backups_tolerates_file_pruned_mid_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.backup as backup_mod

    (tmp_path / "parbaked-2026-01-01.db").write_bytes(b"a")
    (tmp_path / "parbaked-2026-01-02.db").write_bytes(b"b")
    real = backup_mod._info

    def vanishing(path: Path):
        if path.name == "parbaked-2026-01-01.db":
            path.unlink()
        return real(path)

    monkeypatch.setattr(backup_mod, "_info", vanishing)
    assert [b.name for b in list_backups(tmp_path)] == ["parbaked-2026-01-02.db"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX perms, non-root")
def test_restore_refuses_when_held_lock_is_unreadable(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db", "before")
    backup = _make_db(tmp_path / "backup.db", "b")
    lock = ServerLock(db)
    assert lock.acquire()
    lock.path.chmod(0o000)
    try:
        with pytest.raises(BackupError, match="server is running"):
            restore_backup(backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path)
    finally:
        lock.path.chmod(0o600)
        lock.release()
    assert _marker(db) == "before"


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_orphan_move_across_filesystems_is_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.backup as backup_mod

    db = tmp_path / "app.db"
    (tmp_path / "app.db-wal").write_bytes(b"orphan wal")
    backup = _make_db(tmp_path / "backup.db", "from-backup")
    real_replace = os.replace

    def cross_device(src, dst):
        if Path(src).name == "app.db-wal":
            raise OSError(18, "Invalid cross-device link")
        return real_replace(src, dst)

    monkeypatch.setattr(backup_mod.os, "replace", cross_device)
    old = os.umask(0o022)
    try:
        restore_backup(backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk")
    finally:
        os.umask(old)
    (kept,) = (tmp_path / "bk").glob("orphaned-*.db-wal")
    assert kept.read_bytes() == b"orphan wal"
    assert kept.stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / "app.db-wal").exists()


@pytest.mark.parametrize("sidecar", ["-wal", "-journal"])
def test_list_backups_hides_pre_restore_copy_with_sidecar(tmp_path: Path, sidecar: str) -> None:
    (tmp_path / "pre-restore-20260101T000000Z.db").write_bytes(b"raw")
    (tmp_path / "pre-restore-20260102T000000Z.db").write_bytes(b"raw")
    (tmp_path / f"pre-restore-20260101T000000Z.db{sidecar}").write_bytes(b"side")
    assert [b.name for b in list_backups(tmp_path)] == ["pre-restore-20260102T000000Z.db"]


def test_server_lock_with_too_long_name_does_not_raise(tmp_path: Path) -> None:
    limit = os.pathconf(tmp_path, "PC_NAME_MAX") if hasattr(os, "pathconf") else 255
    db = tmp_path / ("d" * (limit - 3) + ".db")  # fits; "<name>.server.lock" doesn't
    assert not server_running(db)
    lock = ServerLock(db)
    assert not lock.acquire()
    assert lock.unavailable
    lock.release()


# ---- TESTER regressions -------------------------------------------------


def test_restore_into_missing_db_puts_orphans_back_when_swap_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.backup as backup_mod

    db = tmp_path / "app.db"
    (tmp_path / "app.db-wal").write_bytes(b"orphan wal")
    (tmp_path / "app.db-journal").write_bytes(b"orphan journal")
    backup = _make_db(tmp_path / "backup.db", "from-backup")
    real_replace = os.replace

    def failing_swap(src, dst):
        if Path(dst) == db.resolve():
            raise OSError(5, "I/O error")
        return real_replace(src, dst)

    monkeypatch.setattr(backup_mod.os, "replace", failing_swap)
    with pytest.raises(OSError):
        restore_backup(backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "bk")
    assert (tmp_path / "app.db-wal").read_bytes() == b"orphan wal"
    assert (tmp_path / "app.db-journal").read_bytes() == b"orphan journal"
    assert not list((tmp_path / "bk").glob("orphaned-*"))
    assert not db.exists()


def test_retention_keeps_manual_out_backup_with_scheduled_name(project: Path) -> None:
    bk = project / ".parbaked" / "backups"
    r = _cli(project, "backup", "--out", ".parbaked/backups/parbaked-2020-01-01.db")
    assert r.returncode == 0, r.stderr
    manual = bk / "parbaked-2020-01-01.db"
    for i in range(10):
        (bk / scheduled_backup_name(date(2026, 1, 1) + timedelta(days=i))).write_bytes(b"x")
    removed = apply_retention(bk, daily=1, weekly=0)
    assert manual not in removed and manual.exists()
    assert _marker(manual) == "live"
    assert len(removed) == 9


def test_scheduled_refresh_does_not_overwrite_manual_backup(tmp_path: Path) -> None:
    from parbaked.backup import protect_manual_backup

    bk = tmp_path / "bk"
    db = _make_db(tmp_path / "app.db", "later")
    manual = bk / scheduled_backup_name(date(2026, 3, 1))
    create_backup(_make_db(tmp_path / "old.db", "manual"), manual)
    protect_manual_backup(manual, bk)
    run_scheduled_backup(db, bk, daily=1, weekly=0, today=date(2026, 3, 1), refresh=True)
    assert _marker(manual) == "manual"


def test_protect_manual_backup_ignores_other_names_and_dirs(tmp_path: Path) -> None:
    from parbaked.backup import MANUAL_MANIFEST, protect_manual_backup

    bk = tmp_path / "bk"
    bk.mkdir()
    protect_manual_backup(bk / "snap.db", bk)
    protect_manual_backup(tmp_path / "parbaked-2026-01-01.db", bk)
    assert not (bk / MANUAL_MANIFEST).exists()


def test_list_backups_hides_live_db_named_pre_restore(tmp_path: Path) -> None:
    live = _make_db(tmp_path / "pre-restore-live.db", "live")
    lock = ServerLock(live)
    assert lock.acquire()
    try:
        assert list_backups(tmp_path) == []
    finally:
        lock.release()
    assert list_backups(tmp_path, live=live) == []
    assert [b.name for b in list_backups(tmp_path)] == ["pre-restore-live.db"]


def test_list_backups_hides_symlink_to_locked_live_db(tmp_path: Path) -> None:
    live = _make_db(tmp_path / "app.db", "live")
    bk = tmp_path / "bk"
    bk.mkdir()
    _symlink(bk / "pre-restore-link.db", live)
    lock = ServerLock(live)
    assert lock.acquire()
    try:
        assert list_backups(bk) == []
    finally:
        lock.release()


def test_admin_backups_hides_locked_pre_restore_named_db(admin_client) -> None:
    client, bk = admin_client
    bk.mkdir()
    (bk / "pre-restore-live.db").write_bytes(b"live-bytes")
    (bk / "pre-restore-live.db.server.lock").write_text("1\n")
    assert admin_login(client, "testadminpass").status_code == 303
    assert "pre-restore-live.db" not in client.get("/auth/admin/backups").text
    assert client.get("/auth/admin/backups/pre-restore-live.db").status_code == 404


def test_list_backups_tolerates_symlink_loop(tmp_path: Path) -> None:
    (tmp_path / "parbaked-2026-01-01.db").write_bytes(b"ok")
    _symlink(tmp_path / "loop-a.db", "loop-b.db")
    _symlink(tmp_path / "loop-b.db", "loop-a.db")
    names = [b.name for b in list_backups(tmp_path, live=tmp_path / "loop-a.db")]
    assert names == ["parbaked-2026-01-01.db"]


def test_retention_and_refresh_skip_locked_dated_db(tmp_path: Path) -> None:
    bk = tmp_path / "bk"
    bk.mkdir()
    other = _make_db(bk / "parbaked-2020-01-01.db", "other-app")
    today = _make_db(bk / scheduled_backup_name(date(2026, 3, 1)), "today-app")
    locks = [ServerLock(other), ServerLock(today)]
    assert all(lock.acquire() for lock in locks)
    try:
        db = _make_db(tmp_path / "app.db", "mine")
        run_scheduled_backup(db, bk, daily=1, weekly=0, today=date(2026, 3, 1), refresh=True)
        assert _marker(other) == "other-app"
        assert _marker(today) == "today-app"
    finally:
        for lock in locks:
            lock.release()


def test_cli_backup_out_protected_before_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.backup as backup_mod
    from parbaked.backup import MANUAL_MANIFEST
    from parbaked.cli.cmd_backup import backup as backup_cmd

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('database_url = "sqlite:///./app.db"\n')
    _make_db(tmp_path / "app.db", "live")
    bk = tmp_path / ".parbaked" / "backups"
    out = bk / "parbaked-2020-01-01.db"
    seen: list[str] = []
    real = backup_mod.create_backup

    def spy(db_path: Path, target: Path):
        seen.append((bk / MANUAL_MANIFEST).read_text())
        return real(db_path, target)

    monkeypatch.setattr(backup_mod, "create_backup", spy)
    backup_cmd(out=out, as_json=True)
    assert seen == ["parbaked-2020-01-01.db\n"]

    def boom(db_path: Path, target: Path):
        raise backup_mod.BackupError("disk full")

    monkeypatch.setattr(backup_mod, "create_backup", boom)
    with pytest.raises(BaseException):  # noqa: B017 — typer.Exit
        backup_cmd(out=bk / "parbaked-2020-01-02.db", as_json=True)
    assert (bk / MANUAL_MANIFEST).read_text() == "parbaked-2020-01-01.db\n"


def test_retention_prunes_dated_db_with_stale_lock_file(tmp_path: Path) -> None:
    bk = tmp_path / "bk"
    bk.mkdir()
    old = bk / "parbaked-2020-01-01.db"
    old.write_bytes(b"old")
    (bk / "parbaked-2020-01-01.db.server.lock").write_text("12345\n")  # crashed holder
    (bk / "parbaked-2026-01-01.db").write_bytes(b"new")
    assert old in apply_retention(bk, daily=1, weekly=0)
    assert not old.exists()


def test_cli_default_backup_refuses_to_overwrite_manual_snapshot(project: Path) -> None:
    name = scheduled_backup_name(datetime.now(UTC).date())
    r = _cli(project, "backup", "--out", f".parbaked/backups/{name}")
    assert r.returncode == 0, r.stderr
    with sqlite3.connect(project / "app.db") as conn:
        conn.execute("UPDATE marker SET v = 'changed'")
    r = _cli(project, "backup", "--json")
    assert r.returncode == 1
    assert "manual --out backup" in json.loads(r.stderr)["error"]
    assert _marker(project / ".parbaked" / "backups" / name) == "live"


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX perms, non-root")
def test_retention_treats_unopenable_lock_as_held(tmp_path: Path) -> None:
    bk = tmp_path / "bk"
    bk.mkdir()
    other = bk / "parbaked-2020-01-01.db"
    other.write_bytes(b"other app")
    lock = bk / "parbaked-2020-01-01.db.server.lock"
    lock.write_text("1\n")
    lock.chmod(0o000)
    (bk / "parbaked-2026-01-01.db").write_bytes(b"new")
    try:
        assert apply_retention(bk, daily=1, weekly=0) == []
    finally:
        lock.chmod(0o600)
    assert other.read_bytes() == b"other app"


def test_concurrent_manual_protection_keeps_every_name(tmp_path: Path) -> None:
    from parbaked.backup import manual_backup_names, protect_manual_backup

    bk = tmp_path / "bk"
    names = [scheduled_backup_name(date(2020, 1, 1) + timedelta(days=i)) for i in range(20)]
    threads = [threading.Thread(target=protect_manual_backup, args=(bk / n, bk)) for n in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert manual_backup_names(bk) == set(names)


def test_backup_schema_version_requires_id_column(tmp_path: Path) -> None:
    path = tmp_path / "noid.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE _parbaked_schema_version (version INTEGER)")
        conn.execute("INSERT INTO _parbaked_schema_version VALUES (1)")
    with pytest.raises(BackupError, match="not a parbaked database"):
        backup_schema_version(path)


@pytest.mark.skipif(os.name == "nt", reason="POSIX unlink-while-open semantics")
def test_server_lock_rejects_unlinked_inode(tmp_path: Path) -> None:
    db = tmp_path / "app.db"
    _make_db(db, "live")
    first = ServerLock(db)
    assert first.acquire()
    stale = first.path.open("a+")  # opened before release unlinks the file
    first.release()
    second = ServerLock(db)
    second._fh = None
    orig_open = Path.open
    calls = {"n": 0}

    def fake_open(self: Path, *a: object, **k: object):  # type: ignore[no-untyped-def]
        if self == second.path and calls["n"] == 0:
            calls["n"] += 1
            return stale
        return orig_open(self, *a, **k)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "open", fake_open)
        assert second.acquire()
    assert os.fstat(second._fh.fileno()).st_ino == os.stat(second.path).st_ino
    assert not ServerLock(db).acquire()
    second.release()


@pytest.mark.skipif(os.name == "nt", reason="symlink loops")
def test_cli_symlink_loop_returns_json_error(project: Path) -> None:
    loop = project / "loop.db"
    _symlink(loop, loop)
    r = _cli(project, "backup", "--out", "loop.db", "--json")
    assert r.returncode == 1
    assert json.loads(r.stderr)["ok"] is False
    r = _cli(project, "restore", "loop.db", "--yes", "--json")
    assert r.returncode == 1
    assert json.loads(r.stderr)["ok"] is False


def test_live_db_does_not_take_a_retention_slot(tmp_path: Path) -> None:
    bk = tmp_path / "bk"
    bk.mkdir()
    snap = bk / "parbaked-2020-01-01.db"
    snap.write_bytes(b"snap")
    live = bk / "parbaked-2026-01-01.db"
    live.write_bytes(b"live")
    assert apply_retention(bk, daily=1, weekly=0, protect=live) == []
    assert snap.exists() and live.exists()


def test_retention_waits_for_manual_reservation(tmp_path: Path) -> None:
    from parbaked.backup import manual_backup_lock, protect_manual_backup

    bk = tmp_path / "bk"
    bk.mkdir()
    old = bk / "parbaked-2020-01-01.db"
    (bk / "parbaked-2026-01-01.db").write_bytes(b"new")
    result: list[list[Path]] = []
    with manual_backup_lock(bk):
        t = threading.Thread(target=lambda: result.append(apply_retention(bk, daily=1, weekly=0)))
        t.start()
        t.join(0.3)
        assert t.is_alive()  # retention blocks while the manifest is locked
    t.join()
    protect_manual_backup(old, bk)
    old.write_bytes(b"manual")
    assert apply_retention(bk, daily=1, weekly=0) == []
    assert old.exists()


def test_create_app_refuses_to_boot_while_lock_held(tmp_path: Path) -> None:
    from parbaked.runtime import create_app

    db = _make_db(tmp_path / "app.db", "live")
    (tmp_path / "parbaked.toml").write_text(f'database_url = "sqlite:///{db.as_posix()}"\n')
    (tmp_path / "routes").mkdir()
    holder = ServerLock(db)  # e.g. a running `parbaked restore`
    assert holder.acquire()
    try:
        with pytest.raises(RuntimeError, match="database is locked"):
            create_app(config_path=tmp_path / "parbaked.toml")
    finally:
        holder.release()
    assert _marker(db) == "live"


def test_restore_of_wal_backup_leaves_no_sidecars(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db", "live")
    bk = tmp_path / "bk"
    bk.mkdir()
    wal = _make_db(bk / "wal-backup.db", "from-wal")
    with sqlite3.connect(wal) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    for s in ("-wal", "-shm"):
        wal.with_name(wal.name + s).unlink(missing_ok=True)
    before = sorted(p.name for p in bk.iterdir())
    restore_backup(wal, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "pre")
    assert _marker(db) == "from-wal"
    assert sorted(p.name for p in bk.iterdir()) == before
    assert not [p for p in tmp_path.iterdir() if ".incoming-" in p.name]
    assert [b.name for b in list_backups(bk)] == ["wal-backup.db"]


def test_created_backups_are_rollback_mode(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db")
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    out = create_backup(db, tmp_path / "out.db").path
    with open(out, "rb") as fh:
        header = fh.read(20)
    assert header[18:20] == b"\x01\x01"  # legacy (rollback) read/write versions


def test_restore_keeps_admin_session_revocations(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db", "live")
    old = create_backup(db, tmp_path / "old.db").path
    future = time.time() + 3600
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO _parbaked_admin_revocations (jti, exp) VALUES (?, ?), (?, ?)",
            ("logged-out", future, "expired", time.time() - 10),
        )
    restore_backup(old, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "pre")
    assert _marker(db) == "live"  # old snapshot was taken from the same marker
    with sqlite3.connect(db) as conn:
        rows = dict(conn.execute("SELECT jti, exp FROM _parbaked_admin_revocations"))
    assert rows == {"logged-out": future}


def test_cli_backup_out_failure_keeps_concurrent_writers_exemption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.backup as backup_mod
    from parbaked.backup import MANUAL_MANIFEST
    from parbaked.cli.cmd_backup import backup as backup_cmd

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('database_url = "sqlite:///./app.db"\n')
    _make_db(tmp_path / "app.db", "live")
    bk = tmp_path / ".parbaked" / "backups"
    out = bk / "parbaked-2020-01-01.db"
    real = backup_mod.create_backup

    def other_writer_wins_then_fail(db_path: Path, target: Path, **kw):
        real(db_path, target, **kw)  # an overlapping `backup --out` publishes first
        raise backup_mod.BackupError("disk full")

    monkeypatch.setattr(backup_mod, "create_backup", other_writer_wins_then_fail)
    with pytest.raises(BaseException):  # noqa: B017 — typer.Exit
        backup_cmd(out=out, as_json=True)
    assert (bk / MANUAL_MANIFEST).read_text() == "parbaked-2020-01-01.db\n"
    apply_retention(bk, daily=0, weekly=0)
    assert out.exists()


def test_restore_reads_wal_beside_symlink_target(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "app.db", "live")
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    writer = sqlite3.connect(_make_db(src_dir / "w.db", "checkpointed"))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE marker SET v = 'in-wal'")
        writer.commit()
        copy_dir = tmp_path / "copy"
        copy_dir.mkdir()
        for suffix in ("", "-wal"):
            (copy_dir / f"w.db{suffix}").write_bytes((src_dir / f"w.db{suffix}").read_bytes())
    finally:
        writer.close()
    link = tmp_path / "link.db"
    try:
        link.symlink_to(copy_dir / "w.db")
    except OSError:
        pytest.skip("symlinks unavailable")
    before = {p.name: p.read_bytes() for p in copy_dir.iterdir()}
    restore_backup(link, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "pre")
    assert _marker(db) == "in-wal"
    assert {p.name: p.read_bytes() for p in copy_dir.iterdir()} == before  # no -shm residue


def test_boot_lock_check_uses_project_relative_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from parbaked.runtime import create_app

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "routes").mkdir()
    (proj / "parbaked.toml").write_text('database_url = "sqlite:///./app.db"\n')
    db = proj / "app.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE marker (v TEXT)")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    holder = ServerLock(db)
    assert holder.acquire()
    try:
        with pytest.raises(RuntimeError, match="database is locked"):
            create_app(config_path=proj / "parbaked.toml")
    finally:
        holder.release()
    with sqlite3.connect(db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert tables == {"marker"}  # no migrations ran against the locked database
    assert not (elsewhere / "app.db").exists()


def test_boot_lock_check_uses_explicit_project_root(tmp_path: Path) -> None:
    from parbaked.runtime import create_app

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "routes").mkdir()
    (proj / "parbaked.toml").write_text('database_url = "sqlite:///./app.db"\n')
    other = tmp_path / "other"
    other.mkdir()
    db = other / "app.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE marker (v TEXT)")
    holder = ServerLock(db)
    assert holder.acquire()
    try:
        with pytest.raises(RuntimeError, match="database is locked"):
            create_app(config_path=proj / "parbaked.toml", project_root=other)
    finally:
        holder.release()
    with sqlite3.connect(db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert tables == {"marker"}  # no migrations ran against the locked database
    assert not (proj / "app.db").exists()


def test_backup_dir_uses_explicit_project_root(tmp_path: Path) -> None:
    from parbaked.runtime import create_app

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "routes").mkdir()
    (proj / "parbaked.toml").write_text(
        'database_url = "sqlite:///./app.db"\n[backups]\ndir = "bk"\n'
    )
    other = tmp_path / "other"
    other.mkdir()
    app = create_app(config_path=proj / "parbaked.toml", project_root=other)
    with TestClient(app):
        assert app.state.parbaked_backup_dir == (other / "bk").resolve()
        assert app.state.parbaked_db_path == (other / "app.db").resolve()


def test_create_app_accepts_none_project_root(tmp_path: Path) -> None:
    from parbaked.runtime import create_app

    (tmp_path / "routes").mkdir()
    (tmp_path / "parbaked.toml").write_text(
        f'database_url = "sqlite:///{(tmp_path / "app.db").as_posix()}"\n'
    )
    app = create_app(config_path=tmp_path / "parbaked.toml", project_root=None)
    with TestClient(app):
        assert app.state.parbaked_db_path == (tmp_path / "app.db").resolve()


def test_none_project_root_locks_the_database_it_migrates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from parbaked.runtime import create_app

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "routes").mkdir()
    (proj / "parbaked.toml").write_text('database_url = "sqlite:///./app.db"\n')
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    db = cwd / "app.db"  # Parbaked resolves against cwd when project_root=None
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE marker (v TEXT)")
    holder = ServerLock(db)
    assert holder.acquire()
    try:
        with pytest.raises(RuntimeError, match="database is locked"):
            create_app(config_path=proj / "parbaked.toml", project_root=None)
    finally:
        holder.release()
    with sqlite3.connect(db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert tables == {"marker"}  # no migrations ran against the locked database
    assert not (proj / "app.db").exists()


def test_cli_backup_refuses_locked_default_destination(project: Path) -> None:
    bk = project / ".parbaked" / "backups"
    bk.mkdir(parents=True)
    other = _make_db(bk / scheduled_backup_name(datetime.now(UTC).date()), "other-app")
    holder = ServerLock(other)
    assert holder.acquire()
    try:
        r = _cli(project, "backup", "--json")
    finally:
        holder.release()
    assert r.returncode == 1
    assert "running parbaked server" in (r.stdout + r.stderr)
    assert _marker(other) == "other-app"


def test_create_app_holds_db_lock_while_migrating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.app as app_mod
    from parbaked.runtime import create_app

    db = tmp_path / "app.db"
    (tmp_path / "parbaked.toml").write_text(
        f'database_url = "sqlite:///{db.as_posix()}"\n[backups]\nenabled = false\n'
    )
    (tmp_path / "routes").mkdir()
    seen: list[bool] = []
    real = app_mod.apply_migrations

    def spy(engine):
        seen.append(server_running(db))  # a restore starting now must be refused
        return real(engine)

    monkeypatch.setattr(app_mod, "apply_migrations", spy)
    app = create_app(config_path=tmp_path / "parbaked.toml")
    with TestClient(app):
        pass
    assert seen and all(seen)
    assert not server_running(db)


def test_create_app_with_engine_refuses_while_lock_held(tmp_path: Path) -> None:
    from parbaked.runtime import create_app

    db = tmp_path / "app.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE marker (v TEXT)")
    (tmp_path / "parbaked.toml").write_text("")
    (tmp_path / "routes").mkdir()
    engine = create_engine(f"sqlite:///{db}")
    holder = ServerLock(db)
    assert holder.acquire()
    try:
        with pytest.raises(RuntimeError, match="database is locked"):
            create_app(config_path=tmp_path / "parbaked.toml", engine=engine)
    finally:
        holder.release()
        engine.dispose()
    with sqlite3.connect(db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert tables == {"marker"}


def test_failed_create_app_releases_boot_lock(tmp_path: Path) -> None:
    from parbaked.runtime import create_app

    db = tmp_path / "app.db"
    (tmp_path / "parbaked.toml").write_text(f'database_url = "sqlite:///{db.as_posix()}"\n')
    (tmp_path / "routes").mkdir()
    (tmp_path / "routes" / "broken.py").write_text("raise ImportError('boom')\n")
    with pytest.raises(Exception):  # noqa: B017
        create_app(config_path=tmp_path / "parbaked.toml")
    assert not server_running(db)


def _hot_journal_backup(directory: Path) -> Path:
    """A backup whose file holds uncommitted pages plus the hot journal to undo them."""
    src = _make_db(directory / "src.db", "committed")
    writer = sqlite3.connect(src, isolation_level=None)
    try:
        writer.execute("PRAGMA cache_size=1")
        writer.execute("CREATE TABLE IF NOT EXISTS filler (v BLOB)")
        writer.execute("BEGIN")
        writer.execute("UPDATE marker SET v = 'uncommitted'")
        for _ in range(200):  # spill dirty pages into the db file mid-transaction
            writer.execute("INSERT INTO filler VALUES (randomblob(4000))")
        journal = src.with_name(src.name + "-journal")
        assert journal.exists()
        out = directory / "hot.db"
        out.write_bytes(src.read_bytes())
        out.with_name(out.name + "-journal").write_bytes(journal.read_bytes())
    finally:
        writer.close()  # rolls back the source; the copy keeps its hot journal
    return out


@pytest.mark.parametrize("via_symlink", [False, True])
def test_restore_rolls_back_hot_journal_without_touching_source(
    tmp_path: Path, via_symlink: bool
) -> None:
    db = _make_db(tmp_path / "app.db", "live")
    bk = tmp_path / "bk"
    bk.mkdir()
    hot = _hot_journal_backup(bk)
    (bk / "src.db").unlink()
    source = hot
    if via_symlink:
        source = tmp_path / "link.db"
        try:
            source.symlink_to(hot)
        except OSError:
            pytest.skip("symlinks unavailable")
    before = {p.name: p.read_bytes() for p in bk.iterdir()}
    restore_backup(source, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "pre")
    assert _marker(db) == "committed"
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert {p.name: p.read_bytes() for p in bk.iterdir()} == before
    assert not [p for p in tmp_path.iterdir() if ".incoming-" in p.name]


def test_create_backup_refuses_server_lock_file_output(tmp_path: Path) -> None:
    live = _make_db(tmp_path / "app.db")
    lock = ServerLock(live)
    assert lock.acquire()
    try:
        lock_file = tmp_path / "app.db.server.lock"
        before = os.stat(lock_file).st_ino
        with pytest.raises(BackupError, match="server lock file"):
            create_backup(live, lock_file)
        assert os.stat(lock_file).st_ino == before
    finally:
        lock.release()


def test_backups_dir_rejects_nul_byte() -> None:
    from pydantic import ValidationError

    from parbaked.config import BackupsConfig

    with pytest.raises(ValidationError, match="NUL"):
        BackupsConfig(dir="bad\x00dir")


@pytest.mark.parametrize("sidecar", ["-wal", "-journal"])
def test_list_backups_hides_symlink_whose_target_has_sidecar(tmp_path: Path, sidecar: str) -> None:
    store = tmp_path / "store"
    store.mkdir()
    listed = tmp_path / "backups"
    listed.mkdir()
    target = _make_db(store / "snap.db")
    (store / f"snap.db{sidecar}").write_bytes(b"side")
    try:
        (listed / "snap.db").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported")
    assert list_backups(listed) == []


@pytest.mark.parametrize("sidecar", ["-wal", "-shm", "-journal"])
def test_create_backup_removes_stale_destination_sidecars(tmp_path: Path, sidecar: str) -> None:
    live = _make_db(tmp_path / "app.db", "fresh")
    out = tmp_path / "out" / "snap.db"
    out.parent.mkdir()
    _make_db(out, "old")
    (out.parent / f"snap.db{sidecar}").write_bytes(b"stale")
    create_backup(live, out)
    assert not (out.parent / f"snap.db{sidecar}").exists()
    assert [b.name for b in list_backups(out.parent)] == ["snap.db"]


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_create_backup_refuses_sidecar_named_output(tmp_path: Path, suffix: str) -> None:
    live = _make_db(tmp_path / "app.db")
    with pytest.raises(BackupError, match="-wal/-shm/-journal"):
        create_backup(live, tmp_path / f"snap.db{suffix}")
    assert not (tmp_path / f"snap.db{suffix}").exists()


def test_failed_backup_keeps_destination_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.backup as backup_mod

    live = _make_db(tmp_path / "app.db")
    out = tmp_path / "snap.db"
    _make_db(out, "old")
    (tmp_path / "snap.db-wal").write_bytes(b"committed")

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("publish failed")

    monkeypatch.setattr(backup_mod.os, "replace", boom)
    with pytest.raises(OSError, match="publish failed"):
        create_backup(live, out)
    assert (tmp_path / "snap.db-wal").read_bytes() == b"committed"


def _offline_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import parbaked.backup as backup_mod

    db = tmp_path / "parbaked.db"
    url = f"sqlite:///{db}"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", url)
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setattr(backup_mod, "OFFLINE_WRITE_WAIT", 0.2)
    (tmp_path / "parbaked.toml").write_text('app_name = "lock-app"\n', encoding="utf-8")
    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=url,
        admin_password="testadminpassword",
        banner=False,
    )
    r = TestClient(app).post(
        "/auth/signup",
        json={"email": "pending@example.com", "name": "P", "password": "longenoughpassword"},
    )
    assert r.status_code in (200, 201), r.text
    return db


def _status(db: Path) -> str:
    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT status FROM users WHERE email = ?", ("pending@example.com",)
        ).fetchone()[0]


def _run_cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    from parbaked.cli.main import cli_entry

    monkeypatch.setattr(sys, "argv", ["parbaked", *args])
    with pytest.raises(SystemExit) as exc:
        cli_entry()
    return exc.value.code or 0


@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_cli_user_write_refused_while_restore_holds_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], verb: str
) -> None:
    from parbaked.backup import RestoreLock

    db = _offline_project(tmp_path, monkeypatch)
    lock = RestoreLock(db)
    assert lock.acquire()
    try:
        code = _run_cli(monkeypatch, "users", verb, "pending@example.com", "--no-email", "--json")
    finally:
        lock.release()
    out = capsys.readouterr()
    assert code == 1
    assert "restore" in (out.out + out.err)
    assert _status(db) == "pending"
    assert _run_cli(monkeypatch, "users", verb, "pending@example.com", "--no-email") == 0
    assert _status(db) != "pending"


@pytest.mark.parametrize("tool", ["tool_users_approve", "tool_users_reject"])
def test_mcp_user_write_refused_while_restore_holds_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    from parbaked.backup import RestoreLock
    from parbaked.mcp import server as mcp

    db = _offline_project(tmp_path, monkeypatch)
    lock = RestoreLock(db)
    assert lock.acquire()
    try:
        result = getattr(mcp, tool)("pending@example.com")
    finally:
        lock.release()
    assert result["ok"] is False
    assert "restore" in result["error"]
    assert _status(db) == "pending"
    assert getattr(mcp, tool)("pending@example.com")["ok"] is True


def test_offline_write_mid_restore_is_refused_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parbaked.backup as backup_mod
    from parbaked.backup import RestoreInProgressError
    from parbaked.mcp import server as mcp

    db = _offline_project(tmp_path, monkeypatch)
    backup = tmp_path / "snap.db"
    create_backup(db, backup)
    original = backup_mod._restore_snapshot
    seen: dict[str, object] = {}

    def paused(*args: object, **kwargs: object) -> object:
        seen["mcp"] = mcp.tool_users_approve("pending@example.com")
        from parbaked.cli._db import open_engine

        with pytest.raises(RestoreInProgressError), open_engine().begin() as conn:
            conn.exec_driver_sql("UPDATE users SET name = 'lost'")
        return original(*args, **kwargs)

    monkeypatch.setattr(backup_mod, "_restore_snapshot", paused)
    restore_backup(backup, db, latest_version=LATEST_VERSION, pre_restore_dir=tmp_path / "pre")
    assert seen["mcp"]["ok"] is False  # type: ignore[index]
    assert _status(db) == "pending"
    probe = backup_mod.RestoreLock(db)
    assert probe.acquire()
    probe.release()
    assert mcp.tool_users_approve("pending@example.com")["ok"] is True


def test_offline_write_keeps_restore_lock_until_commit_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from parbaked.backup import RestoreLock
    from parbaked.cli._db import open_engine

    _offline_project(tmp_path, monkeypatch)
    engine = open_engine()
    probe = RestoreLock(tmp_path / "parbaked.db")
    conn = engine.connect()
    conn.exec_driver_sql("UPDATE users SET name = 'n'")
    conn.commit()
    # The commit event fires before SQLite commits: still held here.
    assert not probe.acquire()
    conn.close()
    assert probe.acquire()
    probe.release()
    engine.dispose()


def test_migrate_holds_restore_lock_across_transactions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import parbaked.migrations as migrations_mod
    from parbaked.backup import RestoreLock

    _offline_project(tmp_path, monkeypatch)
    probe = RestoreLock(tmp_path / "parbaked.db")
    held: list[bool] = []
    real = migrations_mod.apply_migrations

    def spy(engine: object) -> object:
        held.append(not probe.acquire())
        return real(engine)

    monkeypatch.setattr(migrations_mod, "apply_migrations", spy)
    assert _run_cli(monkeypatch, "admin", "migrate", "--json") == 0
    assert held == [True]
    assert probe.acquire()
    probe.release()
