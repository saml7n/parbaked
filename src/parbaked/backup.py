"""SQLite backup, retention and restore (#704).

Backups use SQLite's online backup API so they are consistent while the
server is running. Files are plain SQLite databases, so they remain
portable after ``parbaked eject``.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import IO, Any

from sqlalchemy.engine import make_url

from parbaked.config import ParbakedConfig
from parbaked.exceptions import ParbakedConfigError

logger = logging.getLogger("parbaked.backup")

SCHEDULED_NAME_RE = re.compile(r"^parbaked-(\d{4}-\d{2}-\d{2})\.db$")
LOCK_SUFFIX = ".server.lock"
RESTORE_LOCK_SUFFIX = ".restore.lock"
#: Seconds an offline CLI/MCP write waits for a running restore to finish.
OFFLINE_WRITE_WAIT = 5.0
MANUAL_MANIFEST = ".manual-backups"


class BackupError(Exception):
    """Operator-facing backup/restore failure with a friendly message."""


class RestoreInProgressError(ParbakedConfigError):
    """An offline CLI/MCP write refused because a restore holds the database.

    A ``ParbakedConfigError`` so the CLI and MCP surfaces render it as their
    standard ``{"ok": false, "error": ...}`` envelope."""


@dataclass(frozen=True)
class BackupInfo:
    name: str
    path: Path
    size_bytes: int
    modified_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": str(self.path),
            "size_bytes": self.size_bytes,
            "modified_at": self.modified_at.isoformat(),
        }


def sqlite_db_path(database_url: str) -> Path:
    """Return the on-disk SQLite file for ``database_url`` or raise."""
    try:
        url = make_url(database_url)
    except Exception as exc:  # noqa: BLE001 — surface any parse failure uniformly
        raise BackupError(f"PARBAKED_DATABASE_URL is not a valid URL: {exc}") from exc
    if url.get_backend_name() != "sqlite":
        raise BackupError(
            "Backups support SQLite databases only; "
            f"PARBAKED_DATABASE_URL uses {url.get_backend_name()!r}."
        )
    database = url.database or ""
    if not database or database == ":memory:" or database.startswith("file::memory:"):
        raise BackupError("Backups need a file-backed SQLite database, not an in-memory one.")
    if database.startswith("file:"):
        raise BackupError("Backups need a plain sqlite:///path database URL, not a file: URI.")
    return Path(database)


def backup_dir(config: ParbakedConfig, project_root: Path | None = None) -> Path:
    """Resolve the configured backup directory against ``project_root``."""
    path = Path(config.backups.dir).expanduser()
    if path.is_absolute():
        return path
    return (project_root or Path.cwd()) / path


def scheduled_backup_name(day: date) -> str:
    return f"parbaked-{day.isoformat()}.db"


def _connect_ro(path: Path, *, immutable: bool = False) -> sqlite3.Connection:
    """Read-only connection. ``immutable`` (only for files nothing writes,
    and only when no ``-wal`` exists) stops SQLite creating ``-wal``/``-shm``."""
    real = path.resolve()
    flags = "mode=ro"
    if immutable and not any(real.with_name(real.name + s).exists() for s in ("-wal", "-journal")):
        # A WAL or hot journal needs SQLite's normal recovery, so only
        # sidecar-free files are opened immutable.
        flags += "&immutable=1"
    return sqlite3.connect(f"{real.as_uri()}?{flags}", uri=True)


def create_backup(db_path: Path, out_path: Path, *, quiescent: bool = False) -> BackupInfo:
    """Write a consistent copy of ``db_path`` to ``out_path``.

    Writes to a temporary sibling first and renames, so a crash never
    leaves a truncated file under the final name. The copy is always in
    rollback-journal mode, so reading it never creates sidecar files.
    ``quiescent`` marks a source nothing is writing (a backup file).
    """
    if not db_path.is_file():
        raise BackupError(f"Database file not found: {db_path}")
    if out_path.exists() and out_path.is_dir():
        raise BackupError(f"Backup output path is a directory: {out_path}")
    live = db_path.resolve()
    reserved = {live} | {live.with_name(live.name + s) for s in ("-wal", "-shm", "-journal")}
    if out_path.resolve() in reserved:
        raise BackupError("Backup output path must differ from the live database and its files.")
    if _locked(out_path):
        raise BackupError(f"Backup output path {out_path} is a running parbaked server's database.")
    lock_suffixes = (LOCK_SUFFIX, RESTORE_LOCK_SUFFIX)
    if out_path.name.endswith(lock_suffixes) or out_path.resolve().name.endswith(lock_suffixes):
        raise BackupError(f"Backup output path {out_path} is a parbaked server lock file.")
    if out_path.name.endswith(("-wal", "-shm", "-journal")):
        raise BackupError(
            f"Backup output path {out_path} looks like a SQLite -wal/-shm/-journal file."
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".{out_path.name}.tmp-{os.getpid()}")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        src = _connect_ro(db_path, immutable=quiescent)
        try:
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")
            finally:
                dst.close()
        finally:
            src.close()
        os.replace(tmp, out_path)
        # The old file's sidecars would be replayed against the new copy.
        for suffix in ("-wal", "-shm", "-journal"):
            with contextlib.suppress(FileNotFoundError):
                out_path.with_name(out_path.name + suffix).unlink()
    except sqlite3.Error as exc:
        raise BackupError(f"SQLite backup failed: {exc}") from exc
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
    with contextlib.suppress(OSError):
        os.chmod(out_path, 0o600)
    return _info(out_path)


def _info(path: Path) -> BackupInfo:
    stat = path.stat()
    return BackupInfo(
        name=path.name,
        path=path,
        size_bytes=stat.st_size,
        modified_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
    )


def _exists(path: Path) -> bool:
    """``Path.exists`` that treats any OSError (e.g. a too-long name) as absent."""
    try:
        return path.exists()
    except OSError:
        return False


def _resolve(path: Path) -> Path:
    """``Path.resolve`` that falls back to ``path`` on a symlink loop or OSError."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def _lock_file_present(path: Path) -> bool:
    """A lock file sits beside ``path`` (or the file a symlink points at)."""
    return any(_exists(p.with_name(p.name + LOCK_SUFFIX)) for p in (path, _resolve(path)))


def _locked(path: Path) -> bool:
    """A live process holds the server lock for ``path``; a stale file doesn't
    count. A lock file we can't open is assumed held."""
    if not _lock_file_present(path):
        return False
    real = _resolve(path)
    try:
        fh = real.with_name(real.name + LOCK_SUFFIX).open("a+")
    except OSError:
        return True
    try:
        if _try_lock(fh):
            _unlock(fh)
            return False
        return True
    finally:
        fh.close()


def _looks_live(path: Path) -> bool:
    """A DB a server has open (lock file) or with uncheckpointed sidecars.

    Files with a WAL/journal (including pre-restore copies kept for
    recovery) are hidden: a single-file download would miss committed
    data. Even a stale lock file counts: listing errs on the side of hiding."""
    if _lock_file_present(path):
        return True
    return any(
        _exists(p.with_name(p.name + s))
        for p in (path, _resolve(path))
        for s in ("-wal", "-journal")
    )


def list_backups(directory: Path, *, live: Path | None = None) -> list[BackupInfo]:
    """Return ``*.db`` files in ``directory``, newest first.

    ``live`` (the configured database) is never listed."""
    if not directory.is_dir():
        return []
    live_real = _resolve(live) if live is not None else None
    items = []
    for p in directory.iterdir():
        if p.suffix != ".db" or p.name.startswith(".") or _looks_live(p):
            continue
        if live_real is not None and _resolve(p) == live_real:
            continue
        try:
            if p.is_file():
                items.append(_info(p))
        except FileNotFoundError:  # pruned by retention mid-listing
            continue
    return sorted(items, key=lambda i: (i.modified_at, i.name), reverse=True)


def _manual_names(directory: Path) -> set[str]:
    try:
        text = (directory / MANUAL_MANIFEST).read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return set()
    return {line.strip() for line in text.splitlines() if line.strip()}


def manual_backup_names(directory: Path) -> set[str]:
    """Names in ``directory`` exempted from retention as manual backups."""
    return _manual_names(directory)


def protect_manual_backup(path: Path, directory: Path) -> bool:
    """Exempt a ``--out`` backup inside ``directory`` from retention when its
    name matches the scheduled ``parbaked-YYYY-MM-DD.db`` pattern. Call it
    before writing the file, so the scheduler never sees it unprotected.
    Returns True when the name was newly added."""
    if not SCHEDULED_NAME_RE.match(path.name):
        return False
    if _resolve(path.parent) != _resolve(directory):
        return False
    with _manifest_lock(directory):
        names = _manual_names(directory)
        if path.name in names:
            return False
        _write_manual_names(directory, names | {path.name})
    return True


def unprotect_manual_backup(path: Path, directory: Path) -> None:
    """Undo ``protect_manual_backup`` (the manual write failed)."""
    with _manifest_lock(directory):
        names = _manual_names(directory)
        if path.name in names:
            _write_manual_names(directory, names - {path.name})


def manual_backup_lock(directory: Path) -> contextlib.AbstractContextManager[None]:
    """Hold while checking the manual manifest and writing a dated backup."""
    return _manifest_lock(directory)


@contextlib.contextmanager
def _manifest_lock(directory: Path, timeout: float = 30.0) -> Iterator[None]:
    """Serialise read-modify-write of the manual-backup manifest."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{MANUAL_MANIFEST}.lock").open("a+") as fh:
        deadline = time.monotonic() + timeout
        while not _try_lock(fh):
            if time.monotonic() > deadline:
                raise BackupError(f"Timed out waiting for {fh.name}")
            time.sleep(0.05)
        try:
            yield
        finally:
            _unlock(fh)


def _write_manual_names(directory: Path, names: set[str]) -> None:
    manifest = directory / MANUAL_MANIFEST
    tmp = manifest.with_name(f"{manifest.name}.tmp-{os.getpid()}")
    tmp.write_text("".join(f"{n}\n" for n in sorted(names)), encoding="utf-8")
    os.replace(tmp, manifest)


def apply_retention(
    directory: Path, *, daily: int, weekly: int, protect: Path | None = None
) -> list[Path]:
    """Delete scheduled backups outside the retention window.

    Keeps the newest ``daily`` dated files plus the newest file of each of
    the ``weekly`` most recent ISO weeks. Only ``parbaked-YYYY-MM-DD.db``
    files are considered; manual ``--out`` (see ``protect_manual_backup``)
    and pre-restore files are kept. ``protect`` (the live database) is
    never deleted.
    """
    if not directory.is_dir():
        return []
    # Hold the manifest lock so a manual backup can't be reserved mid-prune.
    with _manifest_lock(directory):
        return _apply_retention(directory, daily, weekly, protect)


def _apply_retention(directory: Path, daily: int, weekly: int, protect: Path | None) -> list[Path]:
    manual = _manual_names(directory)
    protected = _resolve(protect) if protect is not None else None
    dated: list[tuple[date, Path]] = []
    for path in directory.iterdir():
        match = SCHEDULED_NAME_RE.match(path.name)
        if not match or path.name in manual or not path.is_file():
            continue
        # The live DB is never pruned, so it doesn't take a retention slot.
        if _resolve(path) == protected or _locked(path):
            continue
        try:
            dated.append((date.fromisoformat(match.group(1)), path))
        except ValueError:
            continue
    dated.sort(reverse=True)
    keep = {p for _, p in dated[:daily]}
    weeks_seen: list[tuple[int, int]] = []
    for day, path in dated:
        week = day.isocalendar()[:2]
        if week in weeks_seen:
            continue
        if len(weeks_seen) >= weekly:
            break
        weeks_seen.append(week)
        keep.add(path)
    removed = []
    for _, path in dated:
        if path not in keep and not _locked(path):  # recheck: a server may have just started
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            removed.append(path)
    return removed


def run_scheduled_backup(
    db_path: Path,
    directory: Path,
    *,
    daily: int,
    weekly: int,
    today: date | None = None,
    refresh: bool = False,
) -> BackupInfo | None:
    """Create today's scheduled backup, then apply retention.

    An existing snapshot for today is kept unless ``refresh`` is set (used
    when the interval is shorter than a day, so each tick captures new data).
    """
    target = directory / scheduled_backup_name(today or datetime.now(UTC).date())
    with _manifest_lock(directory):
        keep = target.exists() and (
            not refresh or target.name in _manual_names(directory) or _locked(target)
        )
        info = None if keep else create_backup(db_path, target)
    apply_retention(directory, daily=daily, weekly=weekly, protect=db_path)
    return info


def backup_schema_version(path: Path) -> int:
    """Validate ``path`` as a parbaked SQLite DB and return its schema version."""
    if not path.is_file():
        raise BackupError(f"Backup file not found: {path}")
    try:
        with path.open("rb") as fh:
            header = fh.read(16)
    except OSError as exc:
        raise BackupError(f"Cannot read backup file {path}: {exc}") from exc
    if header != b"SQLite format 3\x00":
        raise BackupError(f"{path} is not a SQLite database.")
    try:
        conn = _connect_ro(path, immutable=True)
        try:
            check = conn.execute("PRAGMA quick_check").fetchone()
            if not check or check[0] != "ok":
                raise BackupError(f"{path} failed SQLite integrity check: {check and check[0]}")
            # Select ``id`` too: the migration runner reads it at boot.
            rows = conn.execute("SELECT version, id FROM _parbaked_schema_version").fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise BackupError(
            f"{path} is not a parbaked database (no readable _parbaked_schema_version): {exc}"
        ) from exc
    # Mirror migrations._runner._current_version: no row means version 0.
    if not rows:
        return 0
    if len(rows) != 1 or not isinstance(rows[0][0], int) or rows[0][0] < 0:
        raise BackupError(f"{path} has an unrecognised _parbaked_schema_version table.")
    return rows[0][0]


def lock_path(db_path: Path) -> Path:
    # Keyed on the real file so a symlinked path and its target share a lock.
    real = db_path.resolve()
    return real.with_name(real.name + LOCK_SUFFIX)


def _try_lock(fh: IO[str]) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fh: IO[str]) -> None:
    with contextlib.suppress(OSError):
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class ServerLock:
    """OS file lock a running server holds on ``<db>.server.lock``.

    The kernel releases it automatically when the process exits, so a
    crashed server never leaves a stale lock behind.
    """

    suffix = LOCK_SUFFIX

    def __init__(self, db_path: Path) -> None:
        real = db_path.resolve()
        self.path = real.with_name(real.name + self.suffix)
        self._fh: IO[str] | None = None
        #: True when no lock file exists and none can be created (e.g. a
        #: read-only dir), so no server can be holding one either.
        self.unavailable = False

    def acquire(self) -> bool:
        # A holder's release() unlinks the file; if we locked that old inode,
        # reopen so every holder locks the file actually at ``self.path``.
        for _ in range(5):
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fh = self.path.open("a+")
            except OSError:
                self.unavailable = not _exists(self.path)
                return False
            if not _try_lock(fh):
                fh.close()
                return False
            if _same_file(fh, self.path):
                break
            _unlock(fh)
            fh.close()
        else:
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        with contextlib.suppress(OSError):
            self.path.unlink()
        _unlock(self._fh)
        self._fh.close()
        self._fh = None


class RestoreLock(ServerLock):
    """Lock on ``<db>.restore.lock``: held by a restore for its whole run,
    and by offline CLI/MCP writes for each transaction, so a write can
    never land between the pre-restore copy and the swap."""

    suffix = RESTORE_LOCK_SUFFIX


# Restore locks this process's offline writes hold, keyed by lock path,
# shared (with a count) by every engine and connection writing that DB.
_WRITE_LOCKS: dict[Path, list[Any]] = {}
_WRITE_LOCKS_GUARD = threading.Lock()
_READ_ONLY_STATEMENTS = frozenset({"SELECT", "PRAGMA", "EXPLAIN"})


def _hold_write_lock(db_path: Path) -> Path | None:
    lock = RestoreLock(db_path)
    with _WRITE_LOCKS_GUARD:
        entry = _WRITE_LOCKS.get(lock.path)
        if entry is not None:
            entry[1] += 1
            return lock.path
        deadline = time.monotonic() + OFFLINE_WRITE_WAIT
        while not lock.acquire():
            if lock.unavailable:
                return None
            if time.monotonic() >= deadline:
                raise RestoreInProgressError(
                    f"A `parbaked restore` is running against {db_path}; retry once it finishes."
                )
            time.sleep(0.05)
        _WRITE_LOCKS[lock.path] = [lock, 1]
        return lock.path


def _drop_write_lock(key: Path) -> None:
    with _WRITE_LOCKS_GUARD:
        entry = _WRITE_LOCKS.get(key)
        if entry is None:
            return
        entry[1] -= 1
        if entry[1] <= 0:
            del _WRITE_LOCKS[key]
            entry[0].release()


@contextlib.contextmanager
def offline_write_lock(db_path: Path) -> Iterator[None]:
    """Hold the restore lock across several transactions (e.g. a migration
    run, whose schema change and version bump commit separately)."""
    key = _hold_write_lock(db_path)
    try:
        yield
    finally:
        if key is not None:
            _drop_write_lock(key)


_LOCK_KEY = "parbaked_restore_lock"
_LOCK_DONE = "parbaked_restore_lock_done"


def _release_finished(info: dict[Any, Any]) -> None:
    # The ``commit`` event fires before SQLite commits, so the lock is let
    # go only once the connection is reused or returned to the pool.
    if info.pop(_LOCK_DONE, False) and _LOCK_KEY in info:
        key = info.pop(_LOCK_KEY)
        if key is not None:
            _drop_write_lock(key)


def guard_offline_writes(engine: Any, db_path: Path) -> None:
    """Make each write transaction on ``engine`` hold the restore lock until
    it has committed or rolled back.

    The lock is taken at the transaction's first write statement; one that
    can't get it within ``OFFLINE_WRITE_WAIT`` seconds raises
    :class:`RestoreInProgressError` before writing. Reads never wait.
    """
    from sqlalchemy import event

    def _before_execute(conn: Any, _cursor: Any, statement: str, *_a: Any) -> None:
        _release_finished(conn.info)
        if _LOCK_KEY in conn.info:
            return
        words = statement.lstrip().split(None, 1)
        if not words or words[0].upper() in _READ_ONLY_STATEMENTS:
            return
        conn.info[_LOCK_KEY] = _hold_write_lock(db_path)

    def _end(conn: Any) -> None:
        if _LOCK_KEY in conn.info:
            conn.info[_LOCK_DONE] = True

    def _begin(conn: Any) -> None:
        _release_finished(conn.info)

    def _checkin(_dbapi_conn: Any, record: Any) -> None:
        _release_finished(record.info)

    event.listen(engine, "before_cursor_execute", _before_execute)
    event.listen(engine, "begin", _begin)
    event.listen(engine, "commit", _end)
    event.listen(engine, "rollback", _end)
    event.listen(engine, "checkin", _checkin)


def _same_file(fh: IO[str], path: Path) -> bool:
    try:
        st = os.stat(path)
    except OSError:
        return False
    fst = os.fstat(fh.fileno())
    return (st.st_dev, st.st_ino) == (fst.st_dev, fst.st_ino)


def server_running(db_path: Path) -> bool:
    """True when another process holds the server lock for ``db_path``."""
    path = lock_path(db_path)
    if not _exists(path):
        return False
    try:
        fh = path.open("a+")
    except OSError:
        return False
    try:
        if _try_lock(fh):
            _unlock(fh)
            return False
        return True
    finally:
        fh.close()


def _private_copy(src: Path, dst: Path) -> None:
    """Copy ``src`` to ``dst``, creating ``dst`` as 0600 before any byte lands."""
    with contextlib.suppress(FileNotFoundError):
        dst.unlink()
    fd = os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as out, src.open("rb") as inp:
        shutil.copyfileobj(inp, out)


def _move_private(src: Path, dst: Path) -> None:
    try:
        os.replace(src, dst)
    except OSError:  # different filesystem: copy as 0600, then drop the source
        _private_copy(src, dst)
        src.unlink()


def _raw_copy(db_path: Path, out_path: Path) -> None:
    """Keep the raw bytes of a DB SQLite cannot read, with its WAL or hot
    rollback journal so the previous committed state stays recoverable."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _private_copy(db_path, out_path)
    for suffix in ("-wal", "-journal"):
        side = db_path.with_name(db_path.name + suffix)
        if side.is_file():
            _private_copy(side, out_path.with_name(out_path.name + suffix))


def _replace_db_file(backup_path: Path, db_path: Path) -> None:
    """Swap the live file for a copy of ``backup_path`` when SQLite cannot
    write into it (e.g. the live file is corrupt). Only safe with no server
    running, which the caller has checked."""
    db_path = db_path.resolve()  # replace a symlink's target, not the link
    tmp = db_path.with_name(f".{db_path.name}.restore-{os.getpid()}")
    sides = [db_path.with_name(db_path.name + s) for s in ("-wal", "-shm", "-journal")]
    moved: list[tuple[Path, Path]] = []
    try:
        create_backup(backup_path, tmp)
        # Set the old WAL/journal aside rather than deleting them, so a failed
        # swap can put them back without losing committed transactions.
        try:
            for side in sides:
                if side.exists():
                    aside = side.with_name(f".{side.name}.restore-{os.getpid()}")
                    os.replace(side, aside)
                    moved.append((side, aside))
            os.replace(tmp, db_path)
        except OSError:
            for side, aside in reversed(moved):
                os.replace(aside, side)
            moved.clear()
            raise
        for _, aside in moved:
            with contextlib.suppress(FileNotFoundError):
                aside.unlink()
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def restore_backup(
    backup_path: Path,
    db_path: Path,
    *,
    latest_version: int,
    pre_restore_dir: Path,
) -> dict[str, Any]:
    """Replace the live DB contents with ``backup_path``.

    Refuses while a server holds the lock or when the backup's schema is
    newer than this install. Saves a pre-restore copy of the current DB
    first so the restore itself can be undone.
    """
    if backup_path.resolve() == db_path.resolve():
        raise BackupError("Backup path is the live database; choose a backup file.")
    with _staged_source(backup_path) as source:
        return _restore_from(
            source,
            backup_path,
            db_path,
            latest_version=latest_version,
            pre_restore_dir=pre_restore_dir,
        )


@contextlib.contextmanager
def _staged_source(backup_path: Path) -> Iterator[Path]:
    """Yield a sidecar-free file to read ``backup_path`` from.

    A backup with a WAL or journal beside it is copied with them into a
    private temp dir and recovered there, so SQLite never writes beside
    the operator's file.
    """
    real = backup_path.resolve()
    sidecars = [s for s in ("-wal", "-journal") if real.with_name(real.name + s).is_file()]
    if not sidecars:
        yield backup_path
        return
    stage_dir = Path(tempfile.mkdtemp(prefix="parbaked-restore-"))
    try:
        staged = stage_dir / "backup.db"
        try:
            shutil.copyfile(real, staged)
            for suffix in sidecars:
                shutil.copyfile(
                    real.with_name(real.name + suffix), stage_dir / f"backup.db{suffix}"
                )
            # Opening read-write runs recovery (journal rollback / WAL
            # checkpoint); DELETE mode then removes the sidecars.
            with contextlib.closing(sqlite3.connect(staged)) as conn:
                conn.execute("PRAGMA journal_mode=DELETE")
        except (OSError, sqlite3.Error) as exc:
            raise BackupError(f"Could not read backup {backup_path}: {exc}") from exc
        yield staged
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def _restore_from(
    source: Path,
    backup_path: Path,
    db_path: Path,
    *,
    latest_version: int,
    pre_restore_dir: Path,
) -> dict[str, Any]:
    try:
        backup_schema_version(source)  # clear errors for the operator's file
    except BackupError as exc:
        if source == backup_path:
            raise
        raise BackupError(str(exc).replace(str(source), str(backup_path))) from exc
    # Hold the server lock (keyed on the configured path, like the server)
    # for the whole restore, so no server or second restore can start mid-way.
    lock = ServerLock(db_path)
    # A lock file that can't be created (read-only dir) can't be held by a
    # server either; any other failure means another process holds it.
    if not lock.acquire() and not lock.unavailable:
        raise BackupError(
            "A parbaked server is running against this database. Stop it "
            "(`parbaked dev` / the deployed app) before restoring."
        )
    # Offline CLI/MCP writes take this lock per transaction; wait out any
    # in flight, then keep new ones out until the restore is done.
    writes = RestoreLock(db_path)
    deadline = time.monotonic() + OFFLINE_WRITE_WAIT
    while not writes.acquire():
        if writes.unavailable:
            break
        if time.monotonic() >= deadline:
            lock.release()
            raise BackupError("Another restore or offline write holds the database; retry.")
        time.sleep(0.05)
    # Work on the real file, not a symlink to it.
    target = db_path.resolve()
    # Validate and restore from a private snapshot, so a backup file replaced
    # after validation can never be what lands in the live database.
    target.parent.mkdir(parents=True, exist_ok=True)
    snapshot = target.parent / f".{target.name}.incoming-{os.getpid()}"
    try:
        create_backup(source, snapshot, quiescent=True)
        result = _restore_snapshot(
            snapshot,
            backup_path,
            target,
            latest_version=latest_version,
            pre_restore_dir=pre_restore_dir,
        )
        result["database"] = str(db_path)
        return result
    finally:
        with contextlib.suppress(FileNotFoundError):
            snapshot.unlink()
        writes.release()
        lock.release()


def _restore_snapshot(
    snapshot: Path,
    backup_path: Path,
    db_path: Path,
    *,
    latest_version: int,
    pre_restore_dir: Path,
) -> dict[str, Any]:
    try:
        version = backup_schema_version(snapshot)
    except BackupError as exc:
        raise BackupError(str(exc).replace(str(snapshot), str(backup_path))) from None
    if version > latest_version:
        raise BackupError(
            f"Backup is at schema version {version} but this parbaked install only "
            f"knows up to version {latest_version}. Upgrade parbaked before restoring."
        )
    if db_path.exists():
        _carry_revocations(db_path, snapshot)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    if not db_path.exists():
        # Nothing to preserve but orphaned WAL/journal files, which SQLite
        # would otherwise apply to the restored data: move them aside first.
        orphans = pre_restore_dir / f"orphaned-{stamp}.db"
        moved: list[tuple[Path, Path]] = []
        try:
            for suffix in ("-wal", "-shm", "-journal"):
                side = db_path.with_name(db_path.name + suffix)
                if side.exists():
                    pre_restore_dir.mkdir(parents=True, exist_ok=True)
                    aside = orphans.with_name(orphans.name + suffix)
                    _move_private(side, aside)
                    moved.append((side, aside))
            # Move the snapshot into place (no second copy).
            os.replace(snapshot, db_path)
        except OSError:
            # Put the orphans back so a failed restore loses nothing.
            for side, aside in reversed(moved):
                _move_private(aside, side)
            raise
        return _restore_result(backup_path, db_path, version, None)
    pre_restore: Path | None = None
    live_readable = True
    if db_path.exists():
        pre_restore = pre_restore_dir / f"pre-restore-{stamp}.db"
        try:
            create_backup(db_path, pre_restore)
        except BackupError:
            # Live DB unreadable by SQLite (corrupt): keep its raw bytes.
            _raw_copy(db_path, pre_restore)
            live_readable = False
    if not live_readable:
        # Don't let SQLite open the corrupt file: it may discard its WAL.
        _replace_db_file(snapshot, db_path)
        return _restore_result(backup_path, db_path, version, pre_restore)
    try:
        src = _connect_ro(snapshot)
        try:
            dst = sqlite3.connect(db_path)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
    except sqlite3.DatabaseError:
        _replace_db_file(snapshot, db_path)
    except sqlite3.Error as exc:
        raise BackupError(f"SQLite restore failed: {exc}") from exc
    return _restore_result(backup_path, db_path, version, pre_restore)


def _carry_revocations(live: Path, snapshot: Path) -> None:
    """Copy unexpired admin-session revocations from the live DB into the
    snapshot, so restoring an older backup can't revive a logged-out session."""
    try:
        with contextlib.closing(_connect_ro(live)) as conn:
            rows = conn.execute(
                "SELECT jti, exp FROM _parbaked_admin_revocations WHERE exp > ?", (time.time(),)
            ).fetchall()
    except sqlite3.Error as exc:
        logger.warning("Could not read admin-session revocations from %s: %s", live, exc)
        return
    if not rows:
        return
    try:
        with contextlib.closing(sqlite3.connect(snapshot)) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS _parbaked_admin_revocations ("
                "jti VARCHAR(64) PRIMARY KEY, exp FLOAT NOT NULL)"
            )
            conn.executemany(
                "INSERT INTO _parbaked_admin_revocations (jti, exp) VALUES (?, ?) "
                "ON CONFLICT(jti) DO UPDATE SET exp = max(exp, excluded.exp)",
                rows,
            )
    except sqlite3.Error as exc:
        raise BackupError(
            f"Could not carry admin-session revocations into the restore: {exc}"
        ) from exc


def _restore_result(
    backup_path: Path, db_path: Path, version: int, pre_restore: Path | None
) -> dict[str, Any]:
    return {
        "restored_from": str(backup_path),
        "database": str(db_path),
        "schema_version": version,
        "pre_restore_backup": str(pre_restore) if pre_restore else None,
    }


class BackupScheduler:
    """Daemon thread that takes the scheduled backup every ``hours``."""

    def __init__(
        self, db_path: Path, directory: Path, *, daily: int, weekly: int, hours: int
    ) -> None:
        self.db_path = db_path
        self.directory = directory
        self.daily = daily
        self.weekly = weekly
        self.interval = hours * 3600
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def tick(self) -> BackupInfo | None:
        try:
            return run_scheduled_backup(
                self.db_path,
                self.directory,
                daily=self.daily,
                weekly=self.weekly,
                refresh=self.interval < 24 * 3600,
            )
        except (BackupError, OSError) as exc:
            logger.error("Scheduled backup failed: %s", exc)
            return None

    def _run(self) -> None:
        while not self._stop.is_set():
            self.tick()
            self._stop.wait(self.interval)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="parbaked-backups", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
