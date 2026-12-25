"""Migration runner — applies any pending migrations, records the version.

Called from :meth:`Parbaked.install` in place of the bare ``create_all``
that v0.8 and earlier used. Behaviour:

- A virgin DB gets ``SQLModel.metadata.create_all`` (creates ``users`` +
  ``_parbaked_schema_version`` at the latest shape), then migrations run
  idempotently and the version row is stamped.
- An existing v0.7/v0.8 DB has ``users`` already but no version table.
  ``create_all`` adds the version table; the migration's PRAGMA-guarded
  ALTERs add any missing columns.
- An up-to-date DB short-circuits — version row equals LATEST, no
  migrations run, no SQL emitted.

If any migration raises, the runner re-raises so :class:`Parbaked` can
refuse to boot. Failed migrations should never silently leave a
partially-migrated DB.
"""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, text
from sqlalchemy.engine import Connection, Engine
from sqlmodel import Session, SQLModel, select


@dataclass(frozen=True)
class MigrationResult:
    """Outcome of an :func:`apply_migrations` pass (#982).

    Lets callers (notably ``parbaked admin migrate --json``) distinguish
    "the DB was already current — nothing ran" from "we just advanced the
    schema N steps" instead of always reporting ``up_to_date``.

    - ``from_version`` — the recorded schema version *before* this pass.
      ``0`` for a brand-new DB that ``create_all`` just populated.
    - ``to_version`` — the recorded schema version *after* this pass
      (always :func:`LATEST_VERSION` on success).
    - ``applied`` — how many forward migration steps actually ran. ``0``
      when the DB was already current (or freshly created at the latest
      shape — no historical steps to replay).

    ``apply_migrations`` returns this; existing call sites that invoke it
    as a bare statement (app boot, eject, the human ``admin migrate``
    banner) simply ignore the value — fully back-compatible.
    """

    from_version: int
    to_version: int
    applied: int

    @property
    def migrated(self) -> bool:
        """True when this pass advanced the schema (≥1 step ran)."""
        return self.applied > 0


class MigrationStateCorrupt(RuntimeError):
    """Raised when ``_parbaked_schema_version`` holds an unrecognisable shape (#807).

    The schema-version table is contractually one row whose ``version``
    is a known migration index (``0 <= version <= LATEST_VERSION``).
    Three corruption shapes break that contract and used to be silently
    accepted by SQLAlchemy's ``.first()`` lookup:

    1. **Multi-row state** — a concurrent insert race (or a hand-edit
       gone wrong) leaves two-plus rows. ``.first()`` picked one and
       hid the others; subsequent migrate calls behaved as if the
       hidden rows didn't exist.
    2. **Future-version state** — a downgrade install (newer-parbaked
       wheel uninstalled, older wheel reinstalled against the same
       DB) finds ``version > LATEST_VERSION``. ``apply_migrations``
       short-circuited as "already up to date" while the on-disk
       schema actually had columns the running install didn't know
       how to read.
    3. **Unknown-version state** — a hand-issued
       ``UPDATE ... SET version=999`` (or a partially-aborted
       migration that ran ahead of its stamp) leaves the row at a
       version that isn't a real index. The runner would refuse to
       advance past it and report ``ok: true`` against a DB whose
       actual schema is whatever the last successful migration left.

    The fix surfaces all three loudly. ``parbaked admin migrate``
    catches this exception and emits the standard friendly envelope
    (``{"ok": false, "error": "schema_version corruption: ..."}``)
    with recovery steps embedded in the message — never a raw
    Python traceback.

    Subclasses ``RuntimeError`` (not :class:`ParbakedError`) because
    this is a data-integrity invariant violation, not a
    business-logic input rejection — the operator needs to manually
    repair the table before parbaked can boot. The exception is
    re-exported from :mod:`parbaked.migrations` for tests + CLI
    callers.
    """


def existing_columns(conn: Connection) -> set[str]:
    """Return the column names of the ``users`` table.

    PRAGMA-based — used by migrations to guard ``ALTER TABLE ADD
    COLUMN`` calls so they're idempotent against DBs where
    ``create_all`` already added the column (fresh v0.9+ installs) and
    DBs where a prior boot already ran the migration.

    Lives here rather than in each migration module so every
    PRAGMA-guarded migration shares one helper.
    """
    rows = conn.execute(text("PRAGMA table_info(users)")).fetchall()
    return {row[1] for row in rows}


def _latest_version_const() -> int:
    """Late-import to avoid circular: migrations.__init__ imports this module."""
    from parbaked.migrations import MIGRATIONS

    return len(MIGRATIONS)


def _current_version(session: Session) -> int:
    """Read the recorded version, or 0 if no row exists yet.

    #807 — fails loudly via :class:`MigrationStateCorrupt` if the
    ``_parbaked_schema_version`` table is in any of three corrupt
    shapes that ``.first()`` used to silently accept:

    - **More than one row** — a concurrent-insert race or a hand-edit
      that didn't UPSERT correctly. ``.first()`` would pick ONE row
      and the others stayed invisible.
    - **Version higher than the latest known migration index** — the
      caller installed an older parbaked wheel against a DB that a
      newer wheel had already migrated forward. Continuing would
      report ``ok: true`` against a schema the running install can't
      actually read end-to-end.
    - **Version not a valid migration index** (negative, or larger
      than ``LATEST_VERSION``, or any other unrecognised value) —
      a hand-issued ``UPDATE _parbaked_schema_version SET
      version=999`` or a partially-aborted migration that stamped
      ahead of its DDL. The runner would short-circuit as
      "up to date" without re-applying the missing steps.

    Empirically verified on a27 wheel: each of these shapes used to
    silently pass; ``parbaked admin migrate`` would print ``ok: true,
    schema_version: <LATEST>`` while the DB held something else
    entirely. See ticket #807 for the corruption transcripts.
    """
    from parbaked.auth.models import SchemaVersion

    # COUNT(*) first — cheaper than fetching all rows, and we MUST
    # raise on multi-row state before any ``.first()`` lookup can hide
    # the corruption.
    row_count = session.exec(
        select(func.count()).select_from(SchemaVersion)  # type: ignore[arg-type]
    ).one()
    # SQLAlchemy returns ``int`` for ``func.count()``, but be defensive
    # in case the underlying driver wraps it (some adapters return a
    # single-element tuple).
    if isinstance(row_count, tuple):
        row_count = row_count[0]

    if row_count == 0:
        return 0
    if row_count > 1:
        raise MigrationStateCorrupt(
            f"schema_version table has {row_count} rows; expected 1. "
            "Manual recovery needed: "
            "SELECT * FROM _parbaked_schema_version, then DELETE all "
            "but the correct row."
        )

    row = session.exec(select(SchemaVersion)).first()
    # Belt-and-braces — COUNT said 1, so ``first()`` MUST return a row.
    # If it doesn't, the DB raced under us in a way that no recovery
    # advice can fix; raise rather than silently returning 0.
    if row is None:  # pragma: no cover — race between COUNT and SELECT
        raise MigrationStateCorrupt(
            "schema_version table had 1 row at COUNT but no row at "
            "SELECT — concurrent DDL is rewriting the table. Stop "
            "other parbaked instances and retry."
        )

    version = row.version
    latest = _latest_version_const()
    # #12 (a31 LOWs) — NULL ``version`` is an 8th corruption shape in the
    # #807 / #850 family. A hand-edit (``UPDATE _parbaked_schema_version
    # SET version=NULL``) or a half-applied driver-side migration can
    # leave the column NULL. Pre-fix, ``version < 0`` below raises a raw
    # ``TypeError: '<' not supported between instances of 'NoneType' and
    # 'int'`` — outside the :class:`MigrationStateCorrupt` envelope every
    # other corruption shape produces, so the caller (``admin migrate``
    # / ``parbaked dev`` pre-flight / ``status``) leaks a traceback
    # instead of a friendly recovery hint.
    if version is None:
        raise MigrationStateCorrupt(
            f"schema_version row holds version=NULL, which is not a known "
            f"migration index (expected 0..{latest}). "
            f"Manual recovery: inspect _parbaked_schema_version, then "
            f"SET version=<the actual applied index>."
        )
    # #12 structural expand (a31, TESTER's Phase 8 sibling-probe finding):
    # SQLite type-affinity is loose enough that a string can end up in an
    # INTEGER-affinity column via hand-edits (``UPDATE
    # _parbaked_schema_version SET version='bogus'``) or a partial driver-
    # side write. Pre-fix the ``<`` comparison below raises a raw
    # ``TypeError: '<' not supported between instances of 'str' and
    # 'int'`` — outside the :class:`MigrationStateCorrupt` envelope every
    # other corruption shape produces. Catch any non-int value before the
    # range check, so the (NULL, str, float, bytes, …) family all route
    # through the same friendly envelope. Per [[feedback-structural-over-
    # spot-fix]]: the NULL branch above + this isinstance guard collapse
    # the whole "unexpected version-column type" family at the one
    # fix-site, not one branch per shape.
    if not isinstance(version, int):
        raise MigrationStateCorrupt(
            f"schema_version row holds version={version!r} of type "
            f"{type(version).__name__}, expected int between 0 and "
            f"{latest}. Manual recovery: inspect _parbaked_schema_version, "
            f"then SET version=<the actual applied index>."
        )
    if version < 0 or version > latest:
        if version > latest:
            raise MigrationStateCorrupt(
                f"Database is at schema version {version} but this "
                f"parbaked install only knows up to version {latest}. "
                "Don't downgrade — install a newer parbaked or "
                "restore from backup."
            )
        # Negative or otherwise non-sensical version — hand-edit gone
        # wrong, no recovery path from here.
        raise MigrationStateCorrupt(
            f"schema_version row holds version={version}, which is "
            f"not a known migration index (expected 0..{latest}). "
            "Manual recovery: inspect _parbaked_schema_version, then "
            "SET version=<the actual applied index>."
        )
    return version


# Public alias for use by status surfaces (`parbaked status`, MCP
# `tool_status`) so they probe the schema-version table through the
# same corruption-detecting helper the migrate path uses. #848/#849:
# pre-fix, status used a raw ``.first()`` lookup that silently accepted
# multi-row and future-version corruption while ``admin migrate``
# (correctly) raised — two commands disagreeing on the same DB state.
current_version = _current_version


def _set_version(session: Session, version: int) -> None:
    from parbaked.auth.models import SchemaVersion

    row = session.exec(select(SchemaVersion)).first()
    if row is None:
        row = SchemaVersion(id=1, version=version)
    else:
        row.version = version
    session.add(row)
    session.commit()


@contextmanager
def _migration_transaction(engine: Engine) -> Iterator[Connection]:
    """Begin SQLite DDL explicitly when the driver has no transaction.

    With sqlite3 autocommit=True, DBAPI commit/rollback are no-ops even
    after SQL BEGIN, so that mode also needs explicit SQL to end the DDL
    transaction. Other modes let SQLAlchemy finish the transaction.
    """
    with engine.begin() as conn:
        if conn.dialect.name != "sqlite":
            yield conn
            return
        driver = conn.connection.driver_connection
        if not driver.in_transaction:
            conn.exec_driver_sql("BEGIN")
        if getattr(driver, "autocommit", None) is not True:
            yield conn
            return
        try:
            yield conn
            conn.exec_driver_sql("COMMIT")
        except BaseException:
            if driver.in_transaction:
                conn.exec_driver_sql("ROLLBACK")
            raise


def _users_table_exists(engine: Engine) -> bool:
    """Tells "fresh DB" from "existing v0.7/v0.8 DB" so we can pick the
    right starting version for the migration loop."""
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
        ).first()
    return row is not None


def _harden_sqlite_db_perms(engine: Engine) -> None:
    """chmod the SQLite DB file to 0600 (#805 MED).

    SQLite's default file creation honours the process umask, which on
    most distros leaves the file at 0644 (world-readable). For
    parbaked's DB that means bcrypt password hashes, user emails, and
    session-revocation rows are readable by any local user on a shared
    host (CI runners, dev boxes with multiple operators, fly.io VMs
    with multiple processes, etc.). Re-chmod to 0600 — owner-only — so
    the secrets at rest match the secrets-file contract that already
    locks ``.parbaked.json`` at 0600.

    Best-effort: only fires for the SQLite dialect (Postgres / MySQL
    own their own at-rest permissions), only when the URL resolves to
    a path we can stat, and silently swallows OS errors (e.g.
    read-only filesystems on container images, or in-memory
    ``sqlite:///:memory:`` URLs that have no on-disk file).
    """
    if engine.dialect.name != "sqlite":
        return
    db_path_str = engine.url.database
    if not db_path_str or db_path_str == ":memory:":
        return
    db_path = Path(db_path_str)
    try:
        if not db_path.exists():
            return
        current_mode = stat.S_IMODE(db_path.stat().st_mode)
        if current_mode != 0o600:
            os.chmod(db_path, 0o600)
    except OSError as exc:
        # Don't block startup or migrations on a chmod failure — the
        # operator can fix permissions out-of-band. Log a warning so the
        # condition is visible.
        logging.getLogger("parbaked.migrations").warning(
            "could not chmod 0600 on %s: %s", db_path, exc
        )


def apply_migrations(engine: Engine) -> MigrationResult:
    """Bring the parbaked DB up to the latest schema. Forward-only.

    Returns a :class:`MigrationResult` describing the before/after
    schema version and how many forward steps ran (#982) so callers — the
    ``parbaked admin migrate --json`` envelope in particular — can tell
    "already current" from "just migrated N steps". Existing callers that
    invoke this as a bare statement (app boot, eject, the human-banner
    migrate path) ignore the return value; the change is back-compatible.

    Concurrent-safe: when two processes invoke ``apply_migrations`` at
    once on a fresh-ish DB, both can race past ``_users_table_exists``
    and into ``create_all``. SQLite serialises the actual writes, so the
    loser of the race sees ``IntegrityError: table users already
    exists`` (or one of its sibling messages — index already exists,
    UNIQUE constraint on the schema-version PK, etc.). Pre-a31 those
    raw SQLAlchemy exceptions bubbled out of ``apply_migrations`` past
    the CLI envelope, breaking parbaked's no-raw-tracebacks contract
    on the most-used boot path. Same family as #850's
    :class:`MigrationStateCorrupt` envelope; re-raise as such so the
    ``admin migrate`` / ``parbaked dev`` pre-flight / status paths
    surface the standard friendly recovery hint.
    """
    from sqlalchemy.exc import IntegrityError, OperationalError

    from parbaked.migrations import MIGRATIONS

    # If this is a fresh DB, ``create_all`` does the right thing and the
    # migrations below become idempotent no-ops. If users exists already
    # (v0.7/v0.8 upgrade) ``create_all`` only adds the version table —
    # then the migrations bring the users table up to date.
    was_fresh = not _users_table_exists(engine)
    try:
        SQLModel.metadata.create_all(engine)
    except (IntegrityError, OperationalError) as exc:
        # "table already exists" / "index already exists" / UNIQUE
        # constraint on the version-table PK — all benign symptoms of a
        # concurrent peer winning the race to ``create_all``. Whichever
        # process raises here can safely treat the schema as already-
        # initialised: the peer's write is durable. Re-raise as the
        # standard envelope class so the CLI surfaces a friendly
        # ``migration race:`` line rather than a raw traceback.
        message = str(exc).lower()
        race_markers = ("already exists", "unique constraint")
        if any(marker in message for marker in race_markers):
            raise MigrationStateCorrupt(
                "migration race: another parbaked instance already "
                "initialised this database. Retry the operation; if "
                "the race recurs, ensure only one process runs "
                "``apply_migrations`` at startup. Underlying error: "
                f"{exc.__class__.__name__}"
            ) from exc
        # Some OTHER IntegrityError / OperationalError that isn't a
        # race symptom — let it through unmodified rather than mask a
        # real DB problem behind a misleading race envelope.
        raise

    # #805 MED — chmod the SQLite file to 0600 immediately after
    # ``create_all`` so a fresh DB never sits at the default 0644
    # umask. Re-applied on every migration pass so an out-of-band
    # ``chmod 644 parbaked.db`` gets corrected at the next boot too.
    _harden_sqlite_db_perms(engine)

    with Session(engine) as session:
        current = _current_version(session)

    latest = _latest_version_const()

    if was_fresh and current == 0:
        # Brand-new DB — create_all gave us the latest schema. Most
        # migrations would be no-ops, but ``_003`` (email
        # COLLATE NOCASE) DOES need to run: ``create_all`` builds the
        # email index without the collation clause, and we want fresh
        # v1.3+ DBs to have the same case-insensitive uniqueness
        # guarantee as upgraded ones (#261 item 5). The migration is
        # idempotent (DROP INDEX IF EXISTS + CREATE UNIQUE INDEX),
        # so calling it here is safe. Other migrations stay skipped
        # to preserve the v1.3 orphan-column contract (_002).
        #
        # A fresh DB is "up to date", not "migrated N steps": there is
        # no historical schema to advance from, so ``applied`` is 0 and
        # ``from_version`` is 0 (#982).
        _run_fresh_db_post_create_steps(engine)
        with Session(engine) as session:
            _set_version(session, latest)
        return MigrationResult(from_version=0, to_version=latest, applied=0)

    if current >= latest:
        # Already up to date — nothing ran.
        return MigrationResult(from_version=current, to_version=current, applied=0)

    for idx in range(current, latest):
        migration = MIGRATIONS[idx]
        # New transaction per migration so a failure halfway down the
        # list still records what completed.
        with _migration_transaction(engine) as conn:
            migration(conn)
        with Session(engine) as session:
            _set_version(session, idx + 1)

    return MigrationResult(from_version=current, to_version=latest, applied=latest - current)


def _run_fresh_db_post_create_steps(engine: Engine) -> None:
    """Idempotent migrations that must apply even when ``create_all``
    just produced the latest schema.

    ``create_all`` honours SQLModel field declarations but cannot
    express SQLite's per-index ``COLLATE NOCASE`` clause without leaking
    a SQLite-only column collation into the model (which breaks the
    Postgres-compatible eject DDL — #165). So the COLLATE clause lives
    in migration _003, and we call it here so fresh DBs get the same
    case-insensitive uniqueness guarantee as upgraded ones.

    Migration ``_009`` (partial UNIQUE index on
    ``_parbaked_jobs(function_ref, idempotency_key)``) is in the same
    bucket — ``create_all`` doesn't know how to emit SQLite's
    partial-index ``WHERE`` clause portably (#475 (1)). Without running
    it here, a fresh DB would boot with no unique index protecting the
    idempotency dedupe path and the race we just fixed would
    silently come back on every fresh install. Calling the migration on
    the fresh-DB path is safe because its DDL uses
    ``CREATE UNIQUE INDEX IF NOT EXISTS`` and the ``DROP INDEX IF
    EXISTS`` for the legacy non-unique name is a no-op when the legacy
    index never existed in the first place.

    Other migrations (_001 revoked_at, _002 is_admin) are deliberately
    NOT invoked on fresh DBs: _001 is subsumed by ``create_all``, and
    _002 would add an orphan ``is_admin`` column to a fresh v1.3+ DB
    that the User model no longer maps (the orphan contract is "kept on
    upgrade, absent on fresh" — see #157 / migrations.__init__).
    """
    from parbaked.migrations._003_email_lowercase import up as _003
    from parbaked.migrations._009_jobs_idem_unique import up as _009

    with _migration_transaction(engine) as conn:
        _003(conn)
        _009(conn)


# Re-export for tests + the parbaked admin migrate CLI.
LATEST_VERSION = _latest_version_const
