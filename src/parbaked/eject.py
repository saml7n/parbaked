"""``parbaked eject`` — give me the underlying files (#60, v1.0).

Produces a self-contained ``parbaked-export/`` directory the operator
can take anywhere: PostgreSQL-compatible schema, CSV data, the
generated deploy files, the env-var contract, and a MANIFEST.md
pointing at the public Data Format Guarantees (#61).

This is the off-boarding promise. The whole product is more credible
because you can walk away.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import tomllib
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote
from uuid import UUID

from pydantic import ValidationError as _PydValidationError
from sqlalchemy import (
    ARRAY,
    JSON,
    CheckConstraint,
    Table,
    Text,
    TypeDecorator,
    Uuid,
    case,
    cast,
    func,
    inspect,
    text,
    type_coerce,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy import column as sa_column
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.dialects.postgresql import CreateEnumType
from sqlalchemy.dialects.sqlite.base import SQLiteDDLCompiler
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.exc import InvalidRequestError as _InvalidRequestError
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.types import NullType, _Binary
from sqlmodel import Session, SQLModel, create_engine, select

from parbaked import __version__
from parbaked._eject_restore_sqlite import SQLITE_PAYLOAD, SQLITE_PAYLOAD_ID, _identifier
from parbaked._eject_standalone import _toml_document, standalone_project, write_standalone
from parbaked.auth.models import (
    AdminRevocation,
    AdminSigninNonce,
    ApiKey,
    InviteLink,
    SchemaVersion,
    User,
)
from parbaked.cli.deploy_gen import _read_template
from parbaked.cli.deploy_gen import generate as generate_deploy_files
from parbaked.config import ParbakedConfig
from parbaked.exceptions import EjectError
from parbaked.migrations._009_jobs_idem_unique import _ACTIVE_STATUSES
from parbaked.queue import JobRecord, RecurringJobRecord, WorkerHeartbeat, _load_job_records

logger = logging.getLogger("parbaked.eject")

DEFAULT_OUTPUT = Path("parbaked-export")

# First line of every parbaked-generated MANIFEST.md — the sentinel that
# distinguishes a prior eject (safe to overwrite without ``--force``) from
# a user-supplied directory we shouldn't be writing into (#290). The
# ``(v1)`` is the on-disk manifest version: a future breaking change to
# the export layout bumps this to ``(v2)`` so callers parsing the manifest
# can branch deliberately.
MANIFEST_SENTINEL = "# parbaked-export (v1)"
_STANDALONE_HELPERS = ("_standalone_fts.py", "_standalone_realtime.py", "_standalone_seed.py")
_RETAINED_HELPERS_HEADING = "Retained standalone helpers"

# The parbaked-owned tables — the off-boarding archive's stability contract
# is scoped to exactly these. Eject also walks ``SQLModel.metadata.tables``
# to include consumer tables (#287), and uses this set as the single source
# of truth for which entries are framework-owned vs consumer-defined.
#
# When a future parbaked migration adds another internal table, add it here.
_PARBAKED_OWNED_TABLES = frozenset(
    {
        "users",
        "_parbaked_schema_version",
        "_parbaked_admin_signin_nonce",  # post-#205
        "_parbaked_admin_revocations",  # post-#424
        "_parbaked_invites",
        "_parbaked_api_keys",
        "_parbaked_jobs",  # post-#308 part 1 / #445 — durable job queue
        "_parbaked_jobs_recurring",
        "_parbaked_worker_heartbeat",  # post-#701 — worker liveness heartbeat
    }
)

# The parbaked-owned model classes (used to drive schema.sql + CSV dumps for
# the framework-owned tables). Consumer tables are picked up dynamically from
# ``SQLModel.metadata.tables`` at eject time.
#
# ``JobRecord`` (``_parbaked_jobs``) joined the list in #504 — pre-fix the
# table was in ``_PARBAKED_OWNED_TABLES`` (so eject's "framework table"
# detection skipped it as a consumer table) but absent from
# ``_EXPORTED_TABLES`` (so it was never written to ``schema.sql`` or
# ``data/_parbaked_jobs.csv``). The result: an off-boarding archive that
# silently dropped every queued job row — terminal states included — and
# broke the v1.4.0a3 promise that
# ``_parbaked_jobs`` would land in the export.
#
# ``AdminRevocation`` (``_parbaked_admin_revocations``, post-#424) and
# ``AdminSigninNonce`` (``_parbaked_admin_signin_nonce``, post-#205)
# joined in #535 for the same reason — both tables were in
# ``_PARBAKED_OWNED_TABLES`` since they landed but neither was in this
# list, so eject silently dropped admin-session revocation history (a
# security-contract row that, on re-import, would un-revoke logged-out
# sessions) and the one-shot signin-nonce table definition.
#
# Workers' audit trail is load-bearing for the "you can leave parbaked"
# contract; this list is the single source of truth for which
# parbaked-owned tables get DDL + CSV coverage. The
# ``_EXPORTED_TABLES_COVER_OWNED_TABLES`` invariant below makes a
# future under-export impossible to ship silently — adding to
# ``_PARBAKED_OWNED_TABLES`` without a matching entry here fails at
# import time.
_EXPORTED_TABLES = [
    User,
    SchemaVersion,
    JobRecord,
    RecurringJobRecord,
    WorkerHeartbeat,
    AdminRevocation,
    AdminSigninNonce,
    InviteLink,
    ApiKey,
]

# Invariant guard: every name in ``_PARBAKED_OWNED_TABLES`` must have a
# corresponding model class in ``_EXPORTED_TABLES``. Pre-#504 / #535 the
# two lists drifted silently and the off-boarding archive dropped rows
# (workers, admin revocations) the operator didn't know to look for.
# Raising on import makes the next drift loud immediately.
_EXPORTED_TABLE_NAMES = frozenset(m.__tablename__ for m in _EXPORTED_TABLES)
_MISSING_EXPORTS = _PARBAKED_OWNED_TABLES - _EXPORTED_TABLE_NAMES
if _MISSING_EXPORTS:  # pragma: no cover — invariant violation, not a runtime path
    raise RuntimeError(
        "parbaked.eject: _EXPORTED_TABLES is missing a model class for "
        f"{sorted(_MISSING_EXPORTS)!r}. Adding to _PARBAKED_OWNED_TABLES "
        "without also adding the SQLModel class to _EXPORTED_TABLES "
        "silently drops rows from the off-boarding archive (#504 / #535). "
        "Add the matching model class above and re-run."
    )


def _collect_enum_types(consumer_tables: list | None = None) -> list[SAEnum]:
    """Walk the exported tables and return each distinct native Postgres
    ``Enum`` column type, in declaration order.

    Postgres needs a ``CREATE TYPE ... AS ENUM`` statement *before* any
    table DDL that references it (#165). SQLAlchemy's CreateTable
    compiler emits the column-side reference but not the type-side
    declaration, so eject would otherwise produce a schema.sql that
    fails to load with ``ERROR: type "..." does not exist``.
    """
    dialect = postgresql.dialect()
    found: dict[tuple[str | None, str], list[SAEnum]] = {}
    tables = [model.__table__ for model in _EXPORTED_TABLES] + list(consumer_tables or [])
    for table in tables:
        for column in table.columns:
            col_type = column.type.dialect_impl(dialect)
            if isinstance(col_type, TypeDecorator):
                col_type = col_type.impl_instance
            if isinstance(col_type, ARRAY):
                col_type = col_type.item_type.dialect_impl(dialect)
            if not isinstance(col_type, SAEnum) or not col_type.native_enum:
                continue
            found.setdefault((col_type.schema, col_type.name), []).append(col_type)
    enums: list[SAEnum] = []
    for (schema, name), col_types in found.items():
        # ``create_type=False`` marks a type managed outside the table DDL.
        if not any(getattr(col_type, "create_type", True) for col_type in col_types):
            continue
        labels = dict.fromkeys(label for col_type in col_types for label in col_type.enums)
        enums.append(postgresql.ENUM(*labels, name=name, schema=schema))
    return enums


def _tidy_ddl(raw: str) -> str:
    """Clean up SQLAlchemy CreateTable output for human consumption.

    Replaces leading tabs with four-space indents and strips the
    trailing whitespace SQLAlchemy emits after each column. The DDL
    is the user-facing artifact of leaving parbaked, so the polish
    matters (#165 bonus).
    """
    lines = []
    for line in raw.splitlines():
        line = line.replace("\t", "    ").rstrip()
        lines.append(line)
    return "\n".join(lines)


def _consumer_tables_in_live_db(engine) -> tuple[list, list[str]]:
    """Return the consumer-defined tables alongside the names that were
    skipped because they're declared in models.py but missing from the
    live DB.

    Tables declared in ``models.py`` but not yet materialised in the DB
    (e.g. the consumer added a table after the last ``parbaked dev``
    boot) are skipped with a warning rather than crashing the export —
    eject must always succeed (#287).

    Returns ``(consumer_tables, skipped_names)``. Pre-#931 this returned
    only the ``consumer_tables`` list and the skipped names were
    available only via ``logger.warning`` on stderr — an agent calling
    ``tool_eject`` saw ``ok=True`` with no structured signal that any
    consumer data had been skipped. Surfacing skipped names lets the
    envelope explicitly report partial-success.
    """
    live_names = set(inspect(engine).get_table_names())
    consumer = []
    skipped: list[str] = []
    for name, table in SQLModel.metadata.tables.items():
        if name in _PARBAKED_OWNED_TABLES:
            continue
        if name not in live_names:
            logger.warning(
                "Skipping consumer table %r: declared in models but missing "
                "from the live DB. Run `parbaked dev` to materialise it, "
                "then re-eject.",
                name,
            )
            skipped.append(name)
            continue
        consumer.append(table)
    return consumer, skipped


def _live_sqlite_table_ddl(engine, tables: list[Table]) -> dict[str, str]:
    if not tables or engine.dialect.name != "sqlite":
        return {}
    names = {table.name for table in tables}
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT name, sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL")
        )
        return {name: sql for name, sql in rows if name in names}


def _write_sqlite_payload(engine, path: Path, table_columns: dict[str, set[str] | None]) -> None:
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=".restore-sqlite-")
    os.close(fd)
    temporary = Path(filename)
    try:
        with closing(sqlite3.connect(temporary)) as payload, engine.connect() as source:
            payload.execute(f"PRAGMA application_id = {SQLITE_PAYLOAD_ID}")
            source.exec_driver_sql("BEGIN")
            if inspect(source).has_table("sqlite_sequence"):
                # SQLite creates sqlite_sequence only upon creating an AUTOINCREMENT table.
                payload.execute("CREATE TABLE sequence_init (id INTEGER PRIMARY KEY AUTOINCREMENT)")
                payload.execute("DROP TABLE sequence_init")
                with source.exec_driver_sql("SELECT name, seq FROM main.sqlite_sequence") as rows:
                    payload.executemany(
                        "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
                        ((name, seq) for name, seq in rows if name in table_columns),
                    )
            for table, exported in table_columns.items():
                # Generated columns are recomputed by the live DDL during restore.
                columns = [
                    _identifier(name)
                    for (name,) in source.exec_driver_sql(
                        "SELECT name FROM pragma_table_xinfo(?, 'main') "
                        "WHERE hidden = 0 ORDER BY cid",
                        (table,),
                    )
                    if exported is None or name in exported
                ]
                absent = (
                    not columns and exported is not None and not inspect(source).has_table(table)
                )
                if absent:
                    columns = list(map(_identifier, sorted(exported or ())))
                name = _identifier(table)
                column_list = ", ".join(columns)
                # No declared types: keep SQLite storage classes without applying affinity.
                payload.execute(f"CREATE TABLE {name} ({column_list})")
                if absent:
                    continue
                placeholders = ", ".join("?" for _ in columns)
                with source.exec_driver_sql(f"SELECT {column_list} FROM main.{name}") as rows:
                    payload.executemany(
                        f"INSERT INTO {name} VALUES ({placeholders})", (tuple(row) for row in rows)
                    )
            payload.commit()
        _check_existing_sqlite_payload(path)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _check_existing_sqlite_payload(path: Path) -> bool:
    if not path.is_symlink() and not path.exists():
        return False
    if not path.is_symlink() and path.is_file():
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                if db.execute("PRAGMA application_id").fetchone() == (SQLITE_PAYLOAD_ID,):
                    return True
        except sqlite3.Error:
            pass
    raise EjectError(f"refusing to overwrite unrelated file {str(path)!r}")


def _live_sqlite_indexes(
    engine,
    exported_table_columns: dict[str, set[str]],
    *,
    warnings_out: list[str] | None = None,
) -> dict[str, list[tuple[str, str]]]:
    """Return ``{table_name: [(index_name, raw_ddl), ...]}`` for every
    user-defined index in the live SQLite DB whose columns are all
    present in the corresponding eject CREATE TABLE.

    Reads ``sqlite_master`` directly so we capture indexes the
    SQLModel metadata can't express portably (#840) — the headline
    cases are:

    - ``ix_users_email`` with ``COLLATE NOCASE`` (the case-insensitive
      email uniqueness that migration ``_003`` adds; not in the model
      because expressing it as a column collation would break the
      Postgres-dialect eject — see ``_runner._run_fresh_db_post_create_steps``).
    - ``idx_jobs_idem_unique``, the *partial* UNIQUE index on
      ``_parbaked_jobs(function_ref, idempotency_key) WHERE …`` from
      migration ``_009`` — partial-index ``WHERE`` clauses aren't a
      thing SQLAlchemy's ``create_all`` knows how to round-trip.

    The raw DDL strings are what ``sqlite3 <db> < schema.sqlite.sql``
    will execute verbatim — exact byte-for-byte round-trip of the
    live database's index set, including UNIQUE constraints.

    ``sqlite_autoindex_*`` rows have ``sql IS NULL`` (they're implicit
    indexes SQLite synthesises for ``PRIMARY KEY`` / ``UNIQUE``
    columns at table-create time), so they're skipped automatically —
    re-creating the table will re-create them.

    Restricted to ``exported_table_columns.keys()`` so a partial export
    (parbaked-owned + chosen consumer tables only) doesn't dump indexes
    on tables we aren't writing DDL for.

    Indexes that reference columns missing from the emitted CREATE
    TABLE are skipped with a warning. The canonical example is
    ``ix_users_google_sub`` on a v1.2+ DB: migration ``_001`` added
    ``google_sub VARCHAR`` (since reverted in v1.2 — see
    ``migrations/_001_v08_columns.py``) and the index never got
    dropped, so a live DB still carries it on a table whose model no
    longer declares the column. Emitting the index verbatim would
    raise ``no such column: google_sub`` at restore time. The skip
    keeps the restore loadable; the orphan index is migration-side
    cleanup, not an eject concern.

    Only runs on SQLite engines; returns ``{}`` for Postgres / others.
    Postgres-dialect schema files emit indexes from SQLModel metadata
    via :func:`_metadata_indexes_for`.
    """
    if engine.dialect.name != "sqlite":
        return {}
    rows: dict[str, list[tuple[str, str]]] = {}
    with engine.connect() as conn:
        # ``tbl_name`` is the table the index is attached to; ``name`` is
        # the index name; ``sql`` is the verbatim DDL SQLite parsed at
        # CREATE INDEX time. Ordered by name for deterministic output —
        # an eject re-run on the same DB must produce the same file.
        result = conn.execute(
            text(
                "SELECT tbl_name, name, sql FROM sqlite_master "
                "WHERE type = 'index' AND sql IS NOT NULL "
                "ORDER BY tbl_name, name"
            )
        ).all()
        for tbl_name, index_name, sql in result:
            if tbl_name not in exported_table_columns:
                continue
            # Read the index's column list via PRAGMA so we can filter
            # out orphan-column indexes (see docstring).
            index_cols = {
                col_name
                for _seqno, _cid, col_name, *_ in conn.execute(
                    text(f"PRAGMA index_info({index_name!r})")
                )
            }
            exported_cols = exported_table_columns[tbl_name]
            missing = index_cols - exported_cols
            if missing:
                logger.warning(
                    "Skipping index %r on %r in eject schema: references "
                    "column(s) %r not present in the exported table DDL "
                    "(likely a migration orphan). The live DB still has "
                    "this index; the export deliberately omits it so the "
                    "restore loads.",
                    index_name,
                    tbl_name,
                    sorted(missing),
                )
                if warnings_out is not None:
                    warnings_out.append(
                        f"Skipping index {index_name!r} on {tbl_name!r}: "
                        f"references column(s) {sorted(missing)!r} not "
                        "present in the exported table DDL (likely a "
                        "migration orphan)."
                    )
                continue
            rows.setdefault(tbl_name, []).append((index_name, sql))
    return rows


def _metadata_indexes_for(table: Table) -> list:
    """Return SQLAlchemy ``Index`` objects declared on ``table``'s
    metadata, in deterministic name order.

    Used by the Postgres-dialect renderer: SQLAlchemy's
    ``CreateIndex.compile(dialect=postgresql.dialect())`` produces a
    portable ``CREATE [UNIQUE] INDEX … ON …`` statement. The
    migration-only ``idx_jobs_idem_unique`` is handled separately by
    the PostgreSQL renderer. SQLite captures it and the SQLite-only
    ``COLLATE NOCASE`` on ``ix_users_email`` via :func:`_live_sqlite_indexes`.
    """
    return sorted(table.indexes, key=lambda ix: ix.name or "")


class _EjectSQLiteDDLCompiler(SQLiteDDLCompiler):
    def create_table_constraints(self, table: Table, **kwargs) -> str:
        # Compile the original constraints so their ddl_if rules still apply.
        constraints = super().create_table_constraints(table, **kwargs)
        rendered = [constraints] if constraints else []
        for col in table.columns:
            if not col.system and isinstance(col.type, SAEnum) and not col.type.create_constraint:
                values = sa_column(col.name, type_=col.type).in_(col.type.enums)
                rendered.append(
                    self.visit_check_constraint(CheckConstraint(values, name=col.type.name))
                )
        return ", \n\t".join(rendered)


class _EjectSQLiteDialect(sqlite.dialect):
    ddl_compiler = _EjectSQLiteDDLCompiler


def _render_postgres_schema_sql(
    consumer_tables: list | None = None, *, include_jobs_idem_unique: bool = True
) -> str:
    """Return PostgreSQL-dialect DDL for parbaked-owned + consumer tables.

    Every CREATE TABLE is compiled against the Postgres dialect. Enum
    column types get their ``CREATE TYPE ... AS ENUM`` declaration emitted
    ahead of the referencing CREATE TABLE — without this, the dump fails
    to load with ``ERROR: type "..." does not exist`` (#165).

    Indexes declared in SQLModel metadata (e.g. ``ix_users_email`` from
    ``Field(unique=True, index=True)``) are emitted as ``CREATE [UNIQUE]
    INDEX`` statements after the relevant CREATE TABLE so a restore
    rebuilds the same uniqueness / lookup-acceleration constraints the
    live DB has (#840). The migration-only partial ``idx_jobs_idem_unique``
    is emitted explicitly (#970), unless an export from SQLite lacks
    that constraint. SQLite's ``COLLATE NOCASE`` stays SQLite-only.

    The schema loads cleanly into Postgres with ``psql < schema.postgres.sql``.
    """
    if consumer_tables is None:
        consumer_tables = []

    chunks = []
    chunks.append("-- parbaked schema (PostgreSQL dialect).")
    chunks.append(f"-- Generated by parbaked eject (parbaked v{__version__}).")
    chunks.append(
        "-- Load with: psql <db> < schema.postgres.sql. See docs/data-format-guarantees.md."
    )
    chunks.append("")

    # Enum types first — must precede any CREATE TABLE that references them.
    enum_types = _collect_enum_types(consumer_tables)
    if enum_types:
        for enum_type in enum_types:
            ddl = str(CreateEnumType(enum_type).compile(dialect=postgresql.dialect())).strip()
            chunks.append(ddl + ";")
        chunks.append("")

    for model in _EXPORTED_TABLES:
        table = model.__table__
        ddl = str(CreateTable(table).compile(dialect=postgresql.dialect())).strip()
        chunks.append(_tidy_ddl(ddl) + ";")
        for ix in _metadata_indexes_for(table):
            ix_ddl = str(CreateIndex(ix).compile(dialect=postgresql.dialect())).strip()
            chunks.append(ix_ddl + ";")
        if include_jobs_idem_unique and table.name == "_parbaked_jobs":
            statuses = ", ".join(f"'{status}'" for status in _ACTIVE_STATUSES)
            chunks.append(
                "CREATE UNIQUE INDEX idx_jobs_idem_unique "
                "ON _parbaked_jobs (function_ref, idempotency_key) "
                f"WHERE idempotency_key IS NOT NULL AND status IN ({statuses});"
            )
        chunks.append("")

    if consumer_tables:
        chunks.append("-- Consumer tables — defined by your application's models.py.")
        chunks.append(
            "-- parbaked makes no stability commitment about these columns; "
            "you defined them, you own them."
        )
        chunks.append("")
        for table in consumer_tables:
            ddl = str(CreateTable(table).compile(dialect=postgresql.dialect())).strip()
            chunks.append(_tidy_ddl(ddl) + ";")
            for ix in _metadata_indexes_for(table):
                ix_ddl = str(CreateIndex(ix).compile(dialect=postgresql.dialect())).strip()
                chunks.append(ix_ddl + ";")
            chunks.append("")

    return "\n".join(chunks)


def _render_sqlite_schema_sql(
    consumer_tables: list | None = None,
    live_indexes: dict[str, list[tuple[str, str]]] | None = None,
    *,
    live_table_ddl: dict[str, str] | None = None,
) -> str:
    """Return SQLite-dialect DDL for parbaked-owned + consumer tables.

    Loads cleanly with ``sqlite3 <db> < schema.sqlite.sql``. The
    parbaked-owned ``users.status`` enum column becomes
    ``VARCHAR + CHECK (status IN (...))`` — preserves the value-set
    enforcement Postgres's native ENUM gave us without requiring a
    SQLite extension.

    Indexes (#840). Pre-fix the schema described table columns but
    omitted every ``CREATE INDEX`` — including the ``ix_users_email``
    UNIQUE index that enforces the auth-model email-uniqueness
    invariant. A consumer restoring from ``schema.sqlite.sql`` + the
    CSVs got a DB where duplicate-email user inserts silently
    succeeded. Fix: when ``live_indexes`` is supplied, emit the
    verbatim ``sqlite_master`` DDL for every user-defined index on
    each exported table. The raw DDL preserves SQLite-specific
    constructs the SQLModel metadata can't express portably —
    ``COLLATE NOCASE`` on ``ix_users_email``, the partial
    ``WHERE`` clause on ``idx_jobs_idem_unique``, and orphan
    migration indexes — so the round-trip is byte-for-byte the
    real DB's index set, UNIQUE constraints included.

    When ``live_indexes`` is ``None`` (the back-compat shim
    :func:`_render_schema_sql`), no CREATE INDEX block is emitted —
    callers asking for the dialect-only DDL without engine context
    keep the historical shape.
    """
    if consumer_tables is None:
        consumer_tables = []
    if live_indexes is None:
        live_indexes = {}
    if live_table_ddl is None:
        live_table_ddl = {}

    dialect = _EjectSQLiteDialect()
    chunks = []
    chunks.append("-- parbaked schema (SQLite dialect).")
    chunks.append(f"-- Generated by parbaked eject (parbaked v{__version__}).")
    chunks.append(
        "-- Load with: sqlite3 <db> < schema.sqlite.sql. See docs/data-format-guarantees.md."
    )
    chunks.append("")

    def _emit_indexes_for(table_name: str) -> None:
        # Live-DB CREATE INDEX statements (#840). Verbatim from
        # ``sqlite_master.sql`` so partial-index WHERE clauses,
        # ``COLLATE NOCASE``, and any other SQLite-only construct
        # round-trips exactly.
        for _index_name, ddl in live_indexes.get(table_name, []):
            chunks.append(ddl.rstrip(";") + ";")

    for model in _EXPORTED_TABLES:
        ddl = str(CreateTable(model.__table__).compile(dialect=dialect)).strip()
        chunks.append(_tidy_ddl(ddl) + ";")
        _emit_indexes_for(model.__tablename__)
        chunks.append("")

    if consumer_tables:
        chunks.append("-- Consumer tables — defined by your application's models.py.")
        chunks.append(
            "-- parbaked makes no stability commitment about these columns; "
            "you defined them, you own them."
        )
        chunks.append("")
        for table in consumer_tables:
            # The live definition excludes model constraints that have not been migrated.
            ddl = live_table_ddl.get(table.name)
            if ddl is None:
                ddl = str(CreateTable(table).compile(dialect=dialect)).strip()
            chunks.append(ddl.rstrip(";") + ";")
            _emit_indexes_for(table.name)
            chunks.append("")

    return "\n".join(chunks)


# Back-compat shim: callers that imported the pre-#577 single-file renderer
# keep working. Returns the Postgres rendering — the historical default.
def _render_schema_sql(consumer_tables: list | None = None) -> str:
    return _render_postgres_schema_sql(consumer_tables)


# OWASP CSV Injection trigger characters (#403). A cell whose first
# character is one of these is interpreted as a formula by Excel /
# LibreOffice Calc / Google Sheets on open. The eject contract
# explicitly tells operators to open users.csv, and the ``name`` field
# is reachable from the public ``/auth/signup`` endpoint — so a malicious
# signup ("=HYPERLINK(...)") would land in users.csv verbatim and
# execute when the operator opened the file. Prefix-with-apostrophe is
# OWASP's recommended mitigation; the apostrophe is consumed by the
# spreadsheet app and renders as text-only.
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_NEGATIVE_NUMBER = re.compile(r"-([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?")


def _safe_csv_cell(value: str) -> str:
    """Prefix formula-trigger characters with a single quote so the
    cell is treated as text, not a formula, when opened in Excel /
    LibreOffice Calc / Google Sheets (#403, OWASP CSV Injection).

    The single-quote prefix is consumed by the spreadsheet app and not
    visible in the rendered cell — round-trips cleanly if the file is
    re-imported by parbaked too (we strip leading apostrophes on a
    'restore' path if/when that ships).

    Applied to every cell the eject writer emits — not just the
    user-controlled ``name`` field — for defence in depth. Other
    fields (``email`` validated against RFC, role/status enums,
    timestamps) shouldn't have formula prefixes in practice, but
    a per-cell call costs nothing. Negative numeric literals such as
    ``-1`` are not formulas and stay verbatim, so they restore unchanged.
    """
    if value and value[0] in _CSV_FORMULA_PREFIXES and not _NEGATIVE_NUMBER.fullmatch(value):
        return "'" + value
    return value


def _csv_field(value) -> str:
    """Render one CSV field. SQL NULL is the only unquoted string, so a
    literal ``\\N`` value stays distinct from it under Postgres ``COPY``.
    """
    if value is None:
        return _NULL_MARKER
    cell = _serialize_cell(value)
    if isinstance(cell, str):
        return '"' + cell.replace('"', '""') + '"'
    return str(cell)


def _write_csv(csv_path: Path, header: list[str], rows) -> None:
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        fh.write(",".join(map(_csv_field, header)) + "\r\n")
        for row in rows:
            fh.write(",".join(map(_csv_field, row)) + "\r\n")


def _dump_table_csv(engine, model, csv_path: Path) -> int:
    """Write every row of ``model`` to ``csv_path``. Returns row count.

    Plain UTF-8 + quoted strings. Columns are listed in declaration
    order so the file shape matches the schema DDL. Every cell is
    passed through :func:`_safe_csv_cell` so formula-trigger
    characters in user-controlled fields can't execute when the
    operator opens the file in a spreadsheet app (#403).

    #921: extends the #913 ``_CORRUPT_ROW_EXC`` family-collapse to the
    eject surface — pre-fix, an off-band corrupt ``_parbaked_jobs`` row
    (raw-sqlite tampering of a timestamp column) leaked a raw
    ``ValueError`` / ``ValidationError`` / ``InvalidRequestError``
    traceback from SQLAlchemy's row decoder during the CSV dump.
    Non-JSON ``parbaked eject`` ended with **RC=0** despite the
    traceback (so ``parbaked eject && tar czf export.tgz
    parbaked-export`` silently tarred an incomplete export); ``--json``
    broke the envelope contract. Surface the same friendly-envelope
    shape ``jobs list`` produces by raising :class:`EjectError` so the
    existing CLI / MCP catches turn it into ``{"ok": false, "error":
    "..."}`` with RC=1.

    Same family as #913: collapse the whole row-deserialisation-failure
    family at the materialisation site rather than spot-fixing each
    corruption shape. See :data:`parbaked.cli.jobs._CORRUPT_ROW_EXC`
    for the empirical justification of the three exception types.
    """
    column_names = [c.name for c in inspect(model.__table__).columns]
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    if model is ApiKey and not inspect(engine).has_table(model.__tablename__):
        _write_csv(csv_path, column_names, [])
        return 0
    with Session(engine) as session:
        try:
            if model is JobRecord:
                rows = _load_job_records(session, select(JobRecord))
            elif model in {RecurringJobRecord, WorkerHeartbeat} and not inspect(
                session.connection()
            ).has_table(model.__tablename__):
                rows = []
            else:
                rows = session.exec(select(model)).all()
        except (ValueError, _PydValidationError, _InvalidRequestError) as exc:
            # #921 — off-band row corruption (raw-sqlite tampering) of
            # the source table. Mirrors the friendly-envelope wording
            # from :func:`parbaked.cli.jobs._corrupt_row_error` so the
            # CLI / MCP / eject surfaces speak the same recovery
            # language. ``model.__tablename__`` names the offending
            # table so the operator knows where to look — eject walks
            # multiple tables, so the generic "_parbaked_jobs"-hardcoded
            # wording from the jobs surface wouldn't be precise enough.
            raise EjectError(
                f"{model.__tablename__} row failed to deserialise during "
                "eject — likely off-band row corruption (hand-edited DB "
                f"or raw SQL write). Open the DB directly to inspect: "
                f'`sqlite3 parbaked.db "SELECT * FROM '
                f'{model.__tablename__}"`. Underlying error: '
                f"{type(exc).__name__}: {exc}"
            ) from exc
        _write_csv(
            csv_path, column_names, ([getattr(row, name) for name in column_names] for row in rows)
        )
    return len(rows)


def _uuid_column_formats(conn, table, rows):
    uuid_samples: dict[str, UUID] = {}
    other_values: set[str] = set()
    for row in rows:
        for name, value in row.items():
            if isinstance(value, UUID):
                uuid_samples.setdefault(name, value)
            elif value is not None:
                other_values.add(name)
    candidates = [
        column
        for column in table.columns
        if isinstance(column.type, Uuid)
        or (column.name in uuid_samples and column.name not in other_values)
    ]
    dialect = sqlite.dialect()
    compact = []
    use_source = []
    for column in candidates:
        if conn.dialect.name == "sqlite":
            use_source.append(column)
            continue
        sample = uuid_samples.get(column.name, UUID(int=0))
        processor = column.type.dialect_impl(dialect).bind_processor(dialect)
        try:
            value = processor and processor(
                str(sample) if isinstance(column.type, Uuid) and not column.type.as_uuid else sample
            )
        except (AttributeError, TypeError, ValueError, NotImplementedError):
            value = None
        if isinstance(value, str) and value.lower() == sample.hex:
            compact.append(column.name)
        elif not isinstance(value, str) or value.lower() != str(sample):
            source_type = column.type.dialect_impl(conn.dialect)
            if isinstance(getattr(source_type, "impl", source_type), Uuid):
                compact.append(column.name)
            else:
                use_source.append(column)
    return compact, use_source


def _storage_type(column, dialect):
    col_type = column.type.dialect_impl(dialect)
    return col_type.impl_instance if isinstance(col_type, TypeDecorator) else col_type


def _export_columns(table, dialect) -> list:
    """Select JSON, enum and binary columns as stored, skipping Python decoding."""
    selected = []
    for column in table.columns:
        col_type = _storage_type(column, dialect)
        if isinstance(col_type, JSON) and dialect.name == "sqlite":
            # ``JSON`` has numeric affinity, and casting a REAL to TEXT rounds it.
            selected.append(
                case(
                    (func.typeof(column) == "real", type_coerce(column, NullType)),
                    else_=cast(column, Text),
                ).label(column.name)
            )
        elif isinstance(col_type, (JSON, SAEnum)):
            selected.append(cast(column, Text).label(column.name))
        elif isinstance(col_type, _Binary):
            selected.append(type_coerce(column, NullType).label(column.name))
        else:
            selected.append(column)
    return selected


def _safe_json_cell(value):
    """Keep valid JSON verbatim: a negative number is not a formula."""
    if isinstance(value, str):
        try:
            json.loads(value)
        except ValueError:
            return _safe_csv_cell(value)
    return value


def _source_uuid_formats(conn, table, columns):
    column_count = len(table.columns)
    # Read typed CSV values and their storage spellings from the same rows.
    raw_columns = (
        [type_coerce(col, NullType) for col in columns]
        if conn.dialect.name == "sqlite"
        else [cast(col, Text) for col in columns]
    )
    statement = select(*_export_columns(table, conn.dialect), *raw_columns)
    result = conn.execute(statement).all()
    compact = []
    overrides = {}
    for index, column in enumerate(columns, start=column_count):
        spellings = [
            (row_number, row[index])
            for row_number, row in enumerate(result)
            if row[index] is not None
        ]
        if spellings and all(
            isinstance(raw, str) and re.fullmatch(r"[0-9a-f]{32}", raw) for _, raw in spellings
        ):
            compact.append(column.name)
        else:
            for row_number, raw in spellings:
                if not isinstance(raw, str):
                    continue
                try:
                    canonical = str(UUID(raw))
                except ValueError:
                    continue
                if raw != canonical:
                    overrides.setdefault(row_number, {})[column.name] = raw
    return [row[:column_count] for row in result], compact, overrides


def _dump_consumer_table_csv(engine, table, csv_path: Path):
    """Write consumer rows to CSV. Return the row count and UUID storage metadata.

    Mirrors :func:`_dump_table_csv` but operates on a raw SQLAlchemy
    ``Table`` (no ORM model class to ``select()`` against). Same
    UTF-8 + quoted-string encoding as ``users.csv`` so consumer data
    rides on exactly the same off-boarding format guarantees (#287).
    Same per-cell CSV-injection sanitisation as the parbaked-owned
    writer (#403) — consumer tables are an even larger surface area
    for user-controlled text columns, so the mitigation must apply
    globally.
    """
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with engine.connect() as conn:
        result = conn.execute(select(*_export_columns(table, conn.dialect))).all()
        uuid_columns, use_source = _uuid_column_formats(
            conn, table, (row._mapping for row in result)
        )
        overrides = {}
        if use_source:
            rows, source_columns, overrides = _source_uuid_formats(conn, table, use_source)
            uuid_columns.extend(source_columns)
        else:
            rows = result
    storage_types = [_storage_type(column, engine.dialect) for column in table.columns]
    json_positions = {i for i, col_type in enumerate(storage_types) if isinstance(col_type, JSON)}
    cells = (
        [
            _JsonText(json.dumps(value))
            if i in json_positions and isinstance(value, float)
            else _JsonText(value)
            if i in json_positions and isinstance(value, str)
            else value
            for i, value in enumerate(row)
        ]
        for row in rows
    )
    _write_csv(csv_path, [column.name for column in table.columns], cells)
    blob_columns = [
        column.name
        for column, col_type in zip(table.columns, storage_types, strict=True)
        if isinstance(col_type, _Binary)
    ]
    return len(rows), uuid_columns, overrides, blob_columns


# Canonical NULL marker for the eject CSV format (#811).
#
# Pre-fix, ``None`` was serialised as ``""`` — indistinguishable from
# a genuine empty string in the destination column. On re-hydration
# through SQLModel an ``""`` cell handed to a ``datetime | None`` field
# raised a validation error (``""`` isn't a parseable timestamp), so the
# off-boarding archive round-tripped cleanly only for tables with no
# nullable non-string columns.
#
# The marker is the PostgreSQL ``COPY`` convention (``\N``). Picked
# because (a) it's the de-facto standard for "this CSV cell is SQL
# NULL," (b) Postgres ``COPY ... WITH (NULL '\N')`` recognises it
# natively, and (c) it's visually obvious to a human eyeballing the
# CSV that an empty cell is empty-string and ``\N`` is NULL. Applied
# uniformly to ALL nullable columns (datetime, int, str, …) so the
# eject reader has one rule.
_NULL_MARKER = "\\N"


class _JsonText(str):
    """Stored text of a JSON column."""


def _serialize_cell(value):
    """Turn a Python value into something the csv module accepts.

    ``None`` becomes the canonical NULL marker (:data:`_NULL_MARKER`,
    ``\\N``) so a re-hydrating reader can distinguish "SQL NULL" from
    "empty string" (#811). datetimes go to ISO 8601 UTC strings (Postgres
    / SQLite both parse them on import). UUIDs go to canonical string
    form. Booleans stay as 0/1 so the column-type stays integer-importable.
    Binary values use Postgres' ``bytea`` hex form (``\\x0aff``).
    String-shaped cells (everything else) go through :func:`_safe_csv_cell`
    so any formula-trigger leading character (``=``, ``+``, ``-``, ``@``,
    ``\\t``, ``\\r``) is neutralised before the spreadsheet app sees it
    (#403, OWASP CSV Injection).
    """
    if value is None:
        return _NULL_MARKER
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, datetime):
        return value.isoformat()
    # Numeric values must bypass the CSV-safe-cell prefix — ``str(-5)``
    # starts with ``-`` which is a formula-trigger char, so the
    # apostrophe prefix would mangle every negative number written by
    # consumer tables (account balances, offsets, etc.). Numerics can't
    # carry a formula payload to a spreadsheet app anyway (Devin caught
    # this — #403 / #405). ``Decimal`` is the SQLAlchemy default for
    # ``Numeric(p, s)`` columns (the standard type for financial data)
    # and is NOT a subclass of ``int`` / ``float``, so it needs an
    # explicit branch.
    if isinstance(value, (int, float, Decimal)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(value).hex()
    if isinstance(value, _JsonText):
        return _safe_json_cell(str(value))
    return _safe_csv_cell(str(value))


def _deserialize_cell(value: str):
    """Inverse of :func:`_serialize_cell` for the NULL marker (#811).

    The bare minimum the re-hydration round-trip needs: map the
    canonical NULL marker (:data:`_NULL_MARKER`) back to Python
    ``None`` before handing the cell to SQLModel. Every other value
    is returned verbatim — SQLModel's Pydantic validators handle the
    type coercion (ISO 8601 → datetime, "1" / "0" → bool, etc.).

    Symmetric with :func:`_serialize_cell` so the contract is one
    line: write ``\\N`` for NULL on the way out, read ``\\N`` as
    None on the way back in. Operators using ``psql``'s ``COPY ...
    WITH (NULL '\\N')`` get the same semantics natively — see
    ``docs/data-format-guarantees.md``.
    """
    if value == _NULL_MARKER:
        return None
    return value


# Consumer-code copy whitelist (#812).
#
# Pre-fix, eject copied ONLY the kernel runtime artifacts (schema, CSVs,
# Dockerfile, fly.toml, .env.example, MANIFEST). The "you can leave
# anytime" promise was materially incomplete — the operator got their
# data but not the consumer code that talked to it. Moving to a
# non-parbaked deploy meant re-implementing every route, hook, and
# SQLModel from scratch.
#
# This list pins what eject copies from the project root into the
# export. Whitelist (not blacklist) by design — a blacklist would
# silently pull in ``.env`` / ``.git`` / ``.venv`` / SQLite DBs / any
# secret file the consumer happened to keep in the project root the
# first time it gained a new shape. The exclusions further below are
# defence-in-depth for the recursive directory walks.
#
# - Top-level FILES: ``hooks.py`` (auth lifecycle hooks; #288),
#   ``models.py`` (consumer SQLModel tables; #302), ``seed.py`` (fixtures; #1029),
#   ``pyproject.toml`` (project metadata and dependencies).
# - Top-level DIRECTORIES (recursive): ``routes/`` (FastAPI route
#   modules auto-discovered at boot; #181), ``models/`` (the package
#   form of ``models.py`` — ``_autoload_consumer_models`` accepts
#   either), ``web/`` (the SPA / static frontend the starter scaffolds).
#
# Adding a new whitelist entry: update both ``_CONSUMER_CODE_FILES`` /
# ``_CONSUMER_CODE_DIRS`` and the manifest's "consumer code" section
# in :func:`_render_manifest`. The test ``test_eject_completeness.py``
# pins the contract; a future scaffold addition (e.g. ``cli/``) that
# should round-trip belongs here.
_CONSUMER_CODE_FILES = (
    "hooks.py",
    "models.py",
    "parbaked.toml",
    "pyproject.toml",
    "seed.py",
)
_CONSUMER_CODE_DIRS = (
    "routes",
    "models",  # package form of ``models.py``
    "web",
)

# Names that NEVER get copied when walking a whitelisted directory.
# Defence-in-depth against:
#
# - ``__pycache__`` — compiled bytecode caches; binary, regenerable,
#   noise in the export.
# - ``.git`` / ``.venv`` / ``.parbaked`` — version-control state,
#   virtualenv binaries, parbaked's own runtime state (secrets file
#   ``.parbaked.json`` lives here). Pulling any of these into the
#   export would leak machine paths, GB of binaries, or the
#   per-deploy secrets file.
# - ``.env`` / ``.env.*`` — production secrets. The whitelist above
#   doesn't include them, but a future routes-subdirectory ``.env``
#   (some consumers split per-route config) would otherwise ride
#   along with the recursive copy.
# - ``*.db`` / ``*.sqlite*`` — SQLite databases. The data already
#   ships as CSVs in ``data/``; the raw DB file would duplicate the
#   payload AND carry every internal kernel table (admin nonces,
#   revocations) the operator may not want round-tripped verbatim.
# - ``.DS_Store`` / ``*.pyc`` — OS / Python noise.
#
# Names match either exactly (``.env``, ``__pycache__``) or by glob
# (``*.db``, ``.env.*``). The walk applies both forms.
_CONSUMER_CODE_EXCLUDE_NAMES = frozenset(
    {
        "__pycache__",
        ".git",
        ".venv",
        ".parbaked",
        ".env",
        ".DS_Store",
    }
)
_CONSUMER_CODE_EXCLUDE_GLOBS = (
    ".env.*",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
    "*.sqlite-journal",
    "*.pyc",
)


def _is_excluded_consumer_path(name: str) -> bool:
    """Return True if ``name`` matches the eject exclusion list (#812).

    Applied to every entry the recursive consumer-code copy walks. The
    whitelist above pins WHAT we copy from the project root; this
    function pins what we PRUNE during the per-directory walk. A
    ``.env`` file living three levels deep inside ``routes/`` is
    excluded by the same rule as a top-level ``.env`` — the operator
    never has to audit the export for secret bleed.
    """
    if name in _CONSUMER_CODE_EXCLUDE_NAMES:
        return True
    import fnmatch

    return any(fnmatch.fnmatch(name, pat) for pat in _CONSUMER_CODE_EXCLUDE_GLOBS)


def _is_export_local_database(url: object) -> bool:
    """Whether ``url`` is a SQLite database that stays inside the export."""
    if not isinstance(url, str):
        return False
    try:
        parsed = make_url(url)
    except (ArgumentError, ValueError):
        return False
    if parsed.get_backend_name() != "sqlite":
        return False
    database = parsed.database or ""
    if database.startswith("file:"):
        database = unquote(database.removeprefix("file:"))
    # ``PureWindowsPath`` sees POSIX roots, drive letters and both separators.
    path = PureWindowsPath(database)
    return not (path.drive or path.root) and ".." not in path.parts


def _detach_source_database(toml_path: Path, *, warnings_out: list[str] | None = None) -> bool:
    """Drop a ``database_url`` that would point the export at the source database.

    Returns False if the file could not be checked and was removed.
    """

    def _warn(msg: str) -> None:
        logger.warning(msg)
        if warnings_out is not None:
            warnings_out.append(msg)

    try:
        source = toml_path.read_text(encoding="utf-8")
        data = tomllib.loads(source)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        toml_path.unlink()
        _warn("parbaked.toml was not exported: it could not be parsed.")
        return False
    if "database_url" not in data or _is_export_local_database(data.pop("database_url")):
        return True
    rewritten = re.sub(
        r"""(?m)^[ \t]*(["']?)database_url\1[ \t]*=.*$""",
        "# database_url was removed by parbaked eject.",
        source,
        count=1,
    )
    try:
        removed_cleanly = tomllib.loads(rewritten) == data
    except tomllib.TOMLDecodeError:
        removed_cleanly = False
    toml_path.write_text(
        rewritten if removed_cleanly else _toml_document(data) + "\n", encoding="utf-8"
    )
    _warn(
        "Removed database_url from the exported parbaked.toml: it pointed outside "
        "the export. The ejected app uses its own default database unless you set "
        "PARBAKED_DATABASE_URL (DATABASE_URL with --standalone)."
    )
    return True


def _copy_consumer_code(
    project_root: Path,
    output_dir: Path,
    *,
    warnings_out: list[str] | None = None,
) -> list[str]:
    """Copy the consumer's project files into ``output_dir`` (#812).

    Walks :data:`_CONSUMER_CODE_FILES` and :data:`_CONSUMER_CODE_DIRS`
    (a whitelist — never a blacklist) from ``project_root`` and copies
    each entry into ``output_dir`` preserving relative structure.
    Missing entries (the consumer hasn't scaffolded everything) are
    skipped silently; ``hooks.py`` is optional, ``models.py`` is
    optional, etc.

    Symlinks are deliberately NOT followed: a symlinked ``routes/``
    pointing at ``/etc/passwd`` would otherwise traverse the FS via
    the recursive copy. ``shutil.copy2`` on a file copies content +
    metadata; for directories we use ``shutil.copytree`` with
    ``symlinks=True`` so links are preserved as links (not chased),
    and an ``ignore`` callback prunes the exclusion list at every
    level of the walk.

    Returns the sorted list of relative paths copied — used by the
    manifest renderer to tell the operator what's inside the
    consumer-code section. An empty list (e.g. ``parbaked new x &&
    cd x && parbaked eject`` before the consumer has written anything
    custom — actually still lists the scaffold) is fine; the manifest
    section is just omitted.

    The output_dir must NOT itself be inside ``project_root`` in a
    way that would create a recursive copy. The whitelist of explicit
    names sidesteps this for the default case (``parbaked-export/``
    isn't in the list), but if a consumer somehow added
    ``parbaked-export`` to one of the whitelist dir names we'd still
    skip it at the dir-walk level — the resolved output path is the
    sentinel.
    """
    copied: list[str] = []
    resolved_output = output_dir.resolve()

    def _ignore(src_dir: str, names: list[str]) -> list[str]:
        # ``shutil.copytree``'s ignore callback fires once per
        # directory visited; return the entries to skip. Filters
        # both the exclusion-name set AND any path that resolves
        # back into the output directory (the symlink-loop guard).
        pruned: list[str] = []
        for name in names:
            if _is_excluded_consumer_path(name):
                pruned.append(name)
                continue
            try:
                full = (Path(src_dir) / name).resolve()
            except OSError:
                pruned.append(name)
                continue
            if full == resolved_output or resolved_output in full.parents:
                pruned.append(name)
        return pruned

    for filename in _CONSUMER_CODE_FILES:
        src = project_root / filename
        if not src.is_file():
            continue
        # Refuse to follow a symlink at the top level — a malicious
        # ``hooks.py -> /etc/passwd`` shouldn't leak.
        if src.is_symlink():
            logger.warning(
                "Skipping consumer file %r: symlinks are not copied by eject (security).",
                filename,
            )
            if warnings_out is not None:
                warnings_out.append(
                    f"Skipping consumer file {filename!r}: symlinks are "
                    "not copied by eject (security)."
                )
            continue
        dest = output_dir / filename
        shutil.copy2(src, dest)
        if filename == "parbaked.toml" and not _detach_source_database(
            dest, warnings_out=warnings_out
        ):
            continue
        copied.append(filename)

    for dirname in _CONSUMER_CODE_DIRS:
        src = project_root / dirname
        if not src.is_dir():
            continue
        if src.is_symlink():
            logger.warning(
                "Skipping consumer directory %r: symlinks are not followed by eject (security).",
                dirname,
            )
            if warnings_out is not None:
                warnings_out.append(
                    f"Skipping consumer directory {dirname!r}: symlinks "
                    "are not followed by eject (security)."
                )
            continue
        dest = output_dir / dirname
        # If a prior eject left a copy in place, overwrite — eject's
        # idempotency contract (#290) extends to consumer code.
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(
            src,
            dest,
            symlinks=True,
            ignore=_ignore,
        )
        # Walk what landed so the manifest enumerates the files, not
        # just the directory name.
        for path in sorted(dest.rglob("*")):
            if path.is_file():
                copied.append(str(path.relative_to(output_dir)))

    return sorted(copied)


def _prepare_runtime_image(
    project_root: Path,
    output_dir: Path,
    copied: list[str],
    *,
    standalone: bool = False,
    warnings_out: list[str] | None = None,
) -> None:
    """Make ``docker build`` work in a kernel-runtime export without baking in its data."""
    for name in ("uv.lock", ".dockerignore"):
        if (output_dir / name).is_symlink():
            raise EjectError(f"Refusing to overwrite symlink {output_dir / name}")
    try:
        lock = project_root / "uv.lock"
        exported_lock = output_dir / "uv.lock"
        # ``copy2`` would silently copy *into* a directory.
        if exported_lock.is_dir():
            raise EjectError(f"Refusing to overwrite directory {exported_lock}")
        manifest = output_dir / "MANIFEST.md"
        if not standalone and lock.is_file() and not lock.is_symlink():
            shutil.copy2(lock, exported_lock)
            copied.append("uv.lock")
            copied.sort()
        # Only a lock an earlier eject copied is stale; keep one made in the export.
        elif manifest.is_file() and "- ``uv.lock``" in manifest.read_text(errors="ignore").split(
            "\n"
        ):
            exported_lock.unlink(missing_ok=True)
        has_lock = exported_lock.is_file()
        if standalone:
            return
        if not has_lock and (project_root / "pyproject.toml").is_file():
            dockerfile = output_dir / "Dockerfile"
            dockerfile.write_text(
                dockerfile.read_text().replace(
                    "RUN uv sync --frozen ",
                    "# No uv.lock was exported: dependencies resolve at build time.\nRUN uv sync ",
                )
            )
            msg = (
                "No uv.lock in the project: the exported Dockerfile resolves dependencies "
                "at build time. Run `uv lock` and re-eject to pin them."
            )
            logger.warning(msg)
            if warnings_out is not None:
                warnings_out.append(msg)
        (output_dir / ".dockerignore").write_text(_read_template("dockerignore.tpl") + "\ndata/\n")
    except OSError as exc:
        raise EjectError(f"Could not write the export's deploy files: {exc}") from exc


class _EnvFieldMeta:
    """Per-field rendering metadata for ``_render_env_example`` (#925, #926).

    Replaces the substring-match secret detection and ``str(current)``
    fallback that produced (a) false-positive secret tags on
    ``password_reset_expiry_hours`` / ``ratelimit_password_reset``
    (substring match on ``"password"``) and (b) repr-shaped, invalid
    env-var syntax for nested-BaseModel fields like ``email`` / ``frontend``
    (``str(EmailSubjects(...))`` is not pydantic-settings-parseable).

    ``shape``:

    * ``"scalar"`` — emit ``# PARBAKED_FOO=value``.
    * ``"nested_dunder"`` — expand into one ``# PARBAKED_FOO_BAR_BAZ=...``
      line per leaf, matching the ``env_nested_delimiter="_"`` /
      ``env_nested_max_split=2`` config in :class:`ParbakedConfig`.
    * ``"json"`` — emit ``# PARBAKED_FOO={"k":"v"}`` (used for
      ``frontend: FrontendConfig | None`` where nested-dunder is unreliable
      for ``Optional[BaseModel]`` and pydantic-settings accepts JSON).
    * ``"skip"`` — omit entirely (e.g. ``model_config``).

    ``is_secret`` is an explicit allow-list — no more substring matching.
    """

    __slots__ = ("shape", "is_secret", "note")

    def __init__(
        self,
        shape: str,
        *,
        is_secret: bool = False,
        note: str = "",
    ) -> None:
        self.shape = shape
        self.is_secret = is_secret
        self.note = note


# Explicit per-field metadata table for every ``ParbakedConfig`` field
# (#925 sibling-sweep: every field, audited individually). Adding a new
# field to ``ParbakedConfig`` without adding it here will raise at
# render-time so the contract stays watertight.
_ENV_FIELD_METADATA: dict[str, _EnvFieldMeta] = {
    # ---- Environment ----------------------------------------------------
    "env": _EnvFieldMeta("scalar"),
    # ---- Branding -------------------------------------------------------
    "app_name": _EnvFieldMeta("scalar"),
    "app_url": _EnvFieldMeta("scalar"),
    "login_path": _EnvFieldMeta("scalar"),
    # ---- Auth secrets ---------------------------------------------------
    "jwt_secret": _EnvFieldMeta("scalar", is_secret=True),
    "jwt_expiry_days": _EnvFieldMeta("scalar"),
    "approval_token_secret": _EnvFieldMeta("scalar", is_secret=True),
    "approval_token_expiry_hours": _EnvFieldMeta("scalar"),
    # #925: NOT a secret — duration knob. Was substring-matched as "password".
    "password_reset_expiry_hours": _EnvFieldMeta("scalar"),
    "magic_link_login_enabled": _EnvFieldMeta("scalar"),
    "login_failure_threshold": _EnvFieldMeta("scalar"),
    "login_lockout_duration_minutes": _EnvFieldMeta("scalar"),
    "magic_link_expiry_minutes": _EnvFieldMeta("scalar"),
    "invite_token_expiry_hours": _EnvFieldMeta("scalar"),
    # ---- Admin ----------------------------------------------------------
    "admin_email": _EnvFieldMeta("scalar"),
    # ---- Email transport -----------------------------------------------
    "resend_key": _EnvFieldMeta("scalar", is_secret=True),
    "mail_from": _EnvFieldMeta("scalar"),
    "smtp_host": _EnvFieldMeta("scalar"),
    "smtp_port": _EnvFieldMeta("scalar"),
    "smtp_user": _EnvFieldMeta("scalar", is_secret=True),
    "smtp_pass": _EnvFieldMeta("scalar", is_secret=True),
    "from_email": _EnvFieldMeta("scalar"),
    "email_subject_magic_link": _EnvFieldMeta("scalar"),
    # ---- Migrations -----------------------------------------------------
    "auto_migrate": _EnvFieldMeta("scalar"),
    # ---- Database -------------------------------------------------------
    "database_url": _EnvFieldMeta("scalar"),
    # ---- Routes ---------------------------------------------------------
    "routes_dir": _EnvFieldMeta("scalar"),
    # ---- Logging --------------------------------------------------------
    "log_format": _EnvFieldMeta("scalar"),
    "log_redact_pii": _EnvFieldMeta("scalar"),
    # ---- Networking / proxy ---------------------------------------------
    "trust_proxy_headers": _EnvFieldMeta("scalar"),
    # ---- fly.io deploy --------------------------------------------------
    "fly_region": _EnvFieldMeta("scalar"),
    "fly_max_machines": _EnvFieldMeta("scalar"),
    "fly_memory": _EnvFieldMeta("scalar"),
    # ---- Nested blocks --------------------------------------------------
    # #926: ``email`` is a required BaseModel field — env_nested_delimiter
    # round-trips reliably (PARBAKED_EMAIL_SUBJECTS_USER_VERIFY=... lands
    # on config.email.subjects.user_verify). Expand into one line per leaf.
    "email": _EnvFieldMeta("nested_dunder"),
    "backups": _EnvFieldMeta("nested_dunder"),
    # #926: ``frontend: FrontendConfig | None`` — env_nested_delimiter is
    # unreliable for ``Optional[BaseModel]`` in pydantic-settings (setting
    # one nested var instantiates the model but doesn't apply the value).
    # JSON is the documented escape hatch.
    "frontend": _EnvFieldMeta(
        "json",
        note=(
            "frontend is a [frontend] block in parbaked.toml — env-var "
            "override requires JSON because the field is Optional[BaseModel]"
        ),
    ),
    "uploads": _EnvFieldMeta(
        "json",
        note=(
            "uploads is a [uploads] block in parbaked.toml — configures local-disk "
            "file upload root, size cap, allowed MIME types, and signed URL TTL"
        ),
    ),
    # ---- Durable queue --------------------------------------------------
    "queue_max_pending": _EnvFieldMeta("scalar"),
    # ---- Rate limiting --------------------------------------------------
    "ratelimit_signup": _EnvFieldMeta("scalar"),
    "ratelimit_login": _EnvFieldMeta("scalar"),
    # #925: NOT a secret — slowapi rate-limit string. Was substring-matched
    # on "password".
    "ratelimit_password_reset": _EnvFieldMeta("scalar"),
    "ratelimit_reset_token": _EnvFieldMeta("scalar"),
    "ratelimit_admin_login": _EnvFieldMeta("scalar"),
    "ratelimit_admin_reset": _EnvFieldMeta("scalar"),
    "ratelimit_global": _EnvFieldMeta("scalar"),
    # ---- Body size limit ------------------------------------------------
    "max_body_kb": _EnvFieldMeta("scalar"),
    # ---- Per-user API keys (#1028) --------------------------------------
    "api_keys_max_per_user": _EnvFieldMeta("scalar"),
    "api_key_max_expiry_days": _EnvFieldMeta("scalar"),
}


def _format_scalar(value: object) -> str:
    """Format a scalar config value for an env-var line.

    ``None`` becomes empty (``PARBAKED_ADMIN_EMAIL=``) — matches the
    pydantic-settings "unset" round-trip. Booleans render as
    ``true``/``false`` (lowercase) — pydantic-settings parses both
    case-insensitively but ``true``/``false`` is the conventional shape
    in .env files. Everything else is ``str()``.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _expand_nested_dunder(
    env_prefix: str,
    current: object,
    field_default_factory: object,
) -> list[str]:
    """Expand a nested BaseModel field into one ``PARBAKED_FOO_BAR_BAZ=value``
    line per leaf — matches the ``env_nested_delimiter="_"`` /
    ``env_nested_max_split=2`` config in :class:`ParbakedConfig`.

    ``current`` may be ``None`` (for ``Optional[BaseModel]``); in that
    case the default-factory instance is used to enumerate the leaf
    fields. Returns an empty list if no instance can be constructed.
    """
    from pydantic import BaseModel

    instance: object | None = current
    if instance is None and callable(field_default_factory):
        try:
            instance = field_default_factory()
        except Exception:  # pragma: no cover — defensive
            return []
    if not isinstance(instance, BaseModel):
        return []

    lines: list[str] = []

    def walk(model: object, prefix: str) -> None:
        if not isinstance(model, BaseModel):
            lines.append(f"# {prefix}={_format_scalar(model)}")
            return
        for sub_name, _sub_field in model.__class__.model_fields.items():
            sub_value = getattr(model, sub_name)
            sub_prefix = f"{prefix}_{sub_name.upper()}"
            if isinstance(sub_value, BaseModel):
                walk(sub_value, sub_prefix)
            else:
                lines.append(f"# {sub_prefix}={_format_scalar(sub_value)}")

    walk(instance, env_prefix)
    return lines


def _render_env_example(config: ParbakedConfig) -> str:
    """Produce a .env.example listing every PARBAKED_* knob the deployed
    app would expect, with the in-use values commented out as starting
    points.

    Rendering is driven by :data:`_ENV_FIELD_METADATA` — a per-field
    metadata table with explicit ``is_secret`` flags (#925 — no more
    substring matching on ``"password"`` / ``"key"``) and an explicit
    ``shape`` dispatch (#926 — nested-BaseModel fields no longer leak
    ``str(model)`` repr into the .env file).

    Invariant: every emitted line is valid env-var syntax that
    pydantic-settings can parse back into the same shape. No repr.
    No substring-match secret flags.
    """
    lines = [
        "# parbaked env-var contract — every knob the deployed app respected.",
        "# Lines are commented out so you can pick which to set explicitly.",
        "# Full descriptions: https://github.com/saml7n/parbaked/blob/main/AGENTS.md",
        "",
    ]
    known_fields = set(_ENV_FIELD_METADATA)
    actual_fields = set(config.__class__.model_fields) - {"model_config"}
    missing = actual_fields - known_fields
    if missing:
        # Fail-loud: a new ParbakedConfig field must be added to
        # ``_ENV_FIELD_METADATA`` so its env-var shape is audited
        # explicitly (per #925 / #926 — the previous heuristic-based
        # renderer silently misclassified new fields).
        raise EjectError(
            f"_ENV_FIELD_METADATA is missing entries for ParbakedConfig "
            f"field(s) {sorted(missing)!r}. Every config field must be "
            f"categorised explicitly (#925, #926) — add an entry to "
            f"parbaked.eject._ENV_FIELD_METADATA naming the shape "
            f"('scalar' / 'nested_dunder' / 'json' / 'skip') and "
            f"is_secret flag."
        )

    for field_name, field in config.__class__.model_fields.items():
        if field_name == "model_config":
            continue
        meta = _ENV_FIELD_METADATA[field_name]
        env_name = f"PARBAKED_{field_name.upper()}"
        current = getattr(config, field_name)

        if meta.shape == "skip":
            continue

        if meta.is_secret:
            # Comment-only, no value — don't leak secret material into
            # the exported .env.example.
            lines.append(f"# {env_name}=  # secret — set explicitly")
            continue

        if meta.shape == "scalar":
            value = _format_scalar(current)
            default = field.default
            suffix = "" if current == default else "  # was in use"
            lines.append(f"# {env_name}={value}{suffix}")
            continue

        if meta.shape == "nested_dunder":
            nested = _expand_nested_dunder(env_name, current, field.default_factory)
            if nested:
                lines.append(f"# {env_name} — nested block, expand per leaf:")
                lines.extend(nested)
            else:  # pragma: no cover — defensive
                lines.append(f"# {env_name}=  # nested block (see parbaked.toml)")
            continue

        if meta.shape == "json":
            note = meta.note or "use JSON for nested override"
            if current is None:
                lines.append(f"# {env_name}=  # {note}")
            else:
                try:
                    # pydantic BaseModel → JSON via model_dump_json
                    serialized = current.model_dump_json()  # type: ignore[union-attr]
                except AttributeError:
                    serialized = json.dumps(current, default=str)
                lines.append(f"# {env_name}={serialized}  # {note}")
            continue

        raise EjectError(  # pragma: no cover — defensive
            f"_ENV_FIELD_METADATA[{field_name!r}].shape={meta.shape!r} is "
            f"not a known shape — must be one of 'scalar', 'nested_dunder', "
            f"'json', 'skip'."
        )

    lines.append("")
    return "\n".join(lines)


def _copy_uploads_dir(
    project_root: Path,
    output_dir: Path,
    config: ParbakedConfig,
) -> tuple[bool, int]:
    """Copy the configured local uploads directory into ``output_dir / 'uploads'`` (#705).

    Returns ``(exported, file_count)``. Skips symlinks that escape the uploads root.
    """
    raw_root = Path(config.uploads.root)
    src_root = raw_root.resolve() if raw_root.is_absolute() else (project_root / raw_root).resolve()
    if not src_root.is_dir():
        return False, 0

    dest_root = output_dir / "uploads"
    resolved_dest = dest_root.resolve()
    if src_root == resolved_dest or src_root.is_relative_to(resolved_dest):
        return False, 0
    if dest_root.exists():
        shutil.rmtree(dest_root)
    file_count = 0
    for item in sorted(src_root.rglob("*")):
        try:
            resolved = item.resolve()
            if not resolved.is_relative_to(src_root):
                continue
        except OSError:
            continue
        if item.is_file():
            rel = item.relative_to(src_root)
            target = dest_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            file_count += 1
    if file_count == 0 and not dest_root.exists():
        dest_root.mkdir(parents=True, exist_ok=True)
    return True, file_count


def _render_manifest(
    config: ParbakedConfig,
    row_counts: dict[str, int],
    consumer_table_names: list[str] | None = None,
    live_dialect: str = "sqlite",
    consumer_code_files: list[str] | None = None,
    *,
    standalone: bool = False,
    retained_standalone_helpers: tuple[str, ...] = (),
    uploads_exported: bool = False,
    uploads_file_count: int = 0,
) -> str:
    consumer_table_names = consumer_table_names or []
    consumer_code_files = consumer_code_files or []
    parbaked_rows = "\n".join(
        f"- ``data/{name}.csv`` — {count} row(s)"
        for name, count in row_counts.items()
        if name in _PARBAKED_OWNED_TABLES
    )
    if consumer_table_names:
        consumer_rows = "\n".join(
            f"- ``data/{name}.csv`` — {row_counts.get(name, 0)} row(s)"
            for name in consumer_table_names
        )
        consumer_block = f"""

### Consumer tables — defined by your ``models.py``

You defined these tables; parbaked just exported them. No
column-by-column stability contract. Per-dialect DDL is in
``schema.postgres.sql`` and ``schema.sqlite.sql``. For a SQLite source,
``schema.sqlite.sql`` uses the live consumer table definitions.

{consumer_rows}"""
    else:
        consumer_block = ""

    copy_description = (
        "Copied from your project root, with supported framework imports rewritten "
        "and the project dependencies updated."
        if standalone
        else "Copied verbatim from your project root"
    )
    if consumer_code_files:
        consumer_code_rows = "\n".join(f"- ``{path}``" for path in consumer_code_files)
        consumer_code_block = f"""

### Consumer code — your application source

{copy_description} The export is a
self-contained project layout (#812). The whitelist is
intentional and conservative: ``hooks.py`` / ``models.py`` / ``seed.py`` /
``parbaked.toml`` / ``pyproject.toml`` (plus ``uv.lock`` without
``--standalone``) + ``routes/`` / ``models/`` / ``web/``. The
following are **never** copied (security): ``.env`` / ``.env.*`` /
``.parbaked/`` / ``.venv/`` / ``.git/`` / ``__pycache__/`` /
``*.db`` / ``*.sqlite*``. Audit before redistributing if you
added secrets to ``parbaked.toml``, ``pyproject.toml`` or a route module.
A ``database_url`` pointing outside the export is removed from ``parbaked.toml``.

{consumer_code_rows}"""
    else:
        consumer_code_block = ""

    if standalone:
        launch_command = "uvicorn main:app --timeout-graceful-shutdown 5"
        dockerfile_description = f"installs dependencies and runs ``{launch_command}``."
        runtime_block = f"""\
## Standalone runtime

- ``main.py`` — independent FastAPI entrypoint. Install dependencies
  with ``pip install -r requirements.txt``, then run ``{launch_command}``.
- ``_standalone_fts.py`` — SQLite FTS5 search helpers.
- ``_standalone_realtime.py`` — in-process SSE helpers used by the entrypoint.
- ``_standalone_seed.py`` — helpers for consumer fixtures in ``seed.py``.
- ``requirements.txt`` — runtime and consumer dependencies.
- ``pyproject.toml`` — de-parbaked project metadata and dependencies.
- ``Dockerfile`` — installs from ``requirements.txt`` and runs on port 8080.
- ``.dockerignore`` — keeps exported data and local secrets out of the image.

Set ``DATABASE_URL``, ``JWT_SECRET``, ``ADMIN_PASSWORD``, ``APP_NAME``,
and ``ENV`` as needed (the ``PARBAKED_`` aliases also work). Production
requires a JWT secret of at least 32 bytes and an admin password. Use a
unique secret for this app. For existing data, restore the schema
and CSVs before starting the app; startup does not import exported rows.
For a non-SQLite database, add the driver for your SQLAlchemy URL.

POST JSON ``{{"password": "..."}}`` to ``/auth/admin/login`` to get an
admin Bearer token for ``/admin/api/users`` and approve/reject operations.
Users sign in again after migration; kernel JWTs and admin cookies are
not accepted. Signup goes straight to manual approval without email.
There is no bundled password reset, admin dashboard, mail transport,
or queue worker.

Supported ``from parbaked import ...`` imports of ``current_user``,
``require_admin``, ``ratelimit``, and ``BackgroundTasks`` are ported to ``main``.
Imports of ``FTSIndex``, ``FTSError``, and ``FTSHit`` from ``parbaked`` and
imports from ``parbaked.fts`` or ``parbaked.realtime`` are ported to their
standalone modules. Rebuild derived FTS5 indexes with
``FTSIndex.ensure(...)`` after restoring SQLite data.
Imports of ``ensure_user`` and ``get_or_create`` from ``parbaked.seed`` are
also ported. Call your ``seed.py`` hook with a session on the standalone
database after creating its tables; the export does not bundle the
``parbaked seed`` command.
Adapt other framework-specific consumer code before running it. The runner
serves ``web/`` directly; build a custom frontend into that directory before
packaging it.
"""
    else:
        dockerfile_description = (
            "runs ``uvicorn parbaked.runtime:create_app --factory`` using the parbaked runtime."
        )
        runtime_block = """\
## Parbaked runtime

This archive uses the parbaked runtime. ``.dockerignore`` keeps ``data/``
out of the image. To export a standalone FastAPI
entrypoint and Dockerfile instead, run ``parbaked eject --standalone``.
"""
        if retained_standalone_helpers:
            retained = "\n".join(f"- ``{name}``" for name in retained_standalone_helpers)
            runtime_block += f"\n## {_RETAINED_HELPERS_HEADING}\n\n{retained}\n"

    portability_code = (
        "are copied with the standalone adjustments described below."
        if standalone
        else "are copied verbatim from your project root."
    )
    portability_deploy = (
        "are generated for the standalone runtime."
        if standalone
        else "are generated from ``parbaked.toml``, as in ``parbaked deploy``."
    )

    if uploads_exported:
        uploads_block = (
            f"\n- ``uploads/`` — {uploads_file_count} uploaded file(s) copied from "
            f"``{config.uploads.root}``, laid out as ``uploads/<table>/<row-id>/<filename>``. "
            "Model file columns store the relative path ``<table>/<row-id>/<filename>``; "
            "to re-attach after ejecting, mount ``uploads/`` alongside your SQLite database "
            "and point ``[uploads] root`` (or your app's file-serving directory) at it."
        )
    else:
        uploads_block = ""

    return f"""\
{MANIFEST_SENTINEL}

Generated by ``parbaked eject`` on {datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")}
from parbaked **v{__version__}**.

## What's inside

- ``schema.postgres.sql`` — PostgreSQL-dialect DDL for every table in
  the export. Load with ``psql <db> < schema.postgres.sql``. Includes
  the ``CREATE TYPE userstatus AS ENUM (...)`` declaration that the
  ``users.status`` column references.
- ``schema.sqlite.sql`` — SQLite-dialect DDL for every table. Load
  with ``sqlite3 <db> < schema.sqlite.sql``. The ``users.status`` enum
  is enforced via a ``CHECK (status IN (...))`` constraint — same
  value-set as Postgres's native ENUM (#577).
- ``schema.sql`` — a copy of ``schema.{live_dialect}.sql`` (the dialect
  of the parbaked engine you ejected from). Kept for back-compat; prefer
  the dialect-suffixed files for new tooling.
- ``restore_sqlite.py`` — run ``python restore_sqlite.py restored.db``
  to load the SQLite schema and data into a new database. Requires only
  Python's standard library.
- ``data/restore.sqlite3`` — SQLite-source exports include this native row
  payload for lossless restore. Keep it with the export and protect it
  like the source database. It is not a runnable application database.
- ``data/`` — one CSV per table, parbaked-owned and consumer-defined,
  UTF-8, quoted strings. **NULL marker:** SQL NULL cells are written
  as an unquoted ``\\N``; a quoted ``"\\N"`` or ``""`` is a literal
  string. JSON columns hold JSON text and binary columns ``\\x``-prefixed
  hex. Load with
  ``\\copy <table> FROM '<table>.csv' WITH (FORMAT csv, HEADER, NULL
  '\\N')`` for native Postgres semantics. When the native payload is absent,
  ``restore_sqlite.py`` falls back to CSV and binds NULL markers before insert.

### Parbaked-owned tables

{parbaked_rows}{consumer_block}

- ``Dockerfile`` — {dockerfile_description}
- ``fly.toml`` — fly.io deploy config with cost-cap defaults and the
  ``parbaked_data`` volume mount.
- ``.env.example`` — every ``PARBAKED_*`` knob the deployed app expected.
  Secrets are listed by name only; copy your live values from your
  secret store.{consumer_code_block}{uploads_block}

## Format details

- **Password hashes:** bcrypt, version ``2b``, cost factor 12. Round-trip
  with any bcrypt-compliant library (`bcrypt` in Python, `bcryptjs` in
  Node, etc).
- **Session tokens:** RFC 7519 JWT, HS256. Claims: ``sub`` (user UUID
  string), ``iat`` (epoch seconds), ``exp`` (epoch seconds), ``iss``
  (issuer, the per-deployment string ``parbaked:{{app_name}}`` —
  verified on every decode so a token minted by one deployment is
  rejected by another even if ``PARBAKED_JWT_SECRET`` is accidentally
  shared, the cross-app-token-confusion defense per #537 / #747).
  Signed with the secret from ``PARBAKED_JWT_SECRET``.
- **Magic-link tokens** (verify, approve, reset, admin sign-in) use
  the same HS256 algorithm with distinct ``aud`` claims —
  ``parbaked-verify``, ``parbaked-approval``,
  ``parbaked-password-reset``, ``parbaked-admin-signin``.
- **Audit events:** parbaked logs lifecycle events (signup, verify,
  login, approve, reject, password-reset) as one JSON object per
  stdout line under the ``parbaked.audit`` logger. There is **no
  audit-events SQL table** to export — the events are in whatever log
  shipper you were running.

## Data, code, and deploy files

- **Data.** Parbaked-owned tables AND your ``models.py`` tables ship
  as CSVs (per-dialect DDL in ``schema.postgres.sql`` /
  ``schema.sqlite.sql``). No parbaked-specific decoder needed.
- **Consumer code.** ``hooks.py`` / ``models.py`` / ``seed.py`` / ``routes/`` /
  ``web/`` / ``parbaked.toml`` / ``pyproject.toml`` (plus the package-form ``models/``
  directory) {portability_code}
- **Deploy files.** ``Dockerfile`` + ``fly.toml`` {portability_deploy}
  Edit them freely.

Net: you can take your data + this archive + your cloud account and
walk away.

{runtime_block.rstrip()}

## Full contract

The complete stability commitment — column-by-column schema notes,
what counts as breaking, how to import elsewhere — lives in the
parbaked repository:

  https://github.com/saml7n/parbaked/blob/main/docs/data-format-guarantees.md

Read that page before adopting parbaked, and re-read it before
migrating away. It's the same contract this export is built against.
"""


def _looks_like_prior_eject(output_dir: Path) -> bool:
    """Return True if ``output_dir`` contains a MANIFEST.md whose first
    line is the parbaked-export sentinel.

    The sentinel is :data:`MANIFEST_SENTINEL`. We compare the manifest's
    first line as a prefix match against ``"# parbaked-export"`` so a
    future version bump (``(v2)``, ``(v3)``) still recognises a prior
    eject — the gate is "this is a parbaked export," not "this is
    exactly this version of a parbaked export." (#290)
    """
    manifest = output_dir / "MANIFEST.md"
    if not manifest.is_file():
        return False
    try:
        with manifest.open("r", encoding="utf-8") as fh:
            first_line = fh.readline().rstrip("\n")
    except OSError:
        return False
    # Accept the new ``# parbaked-export (v1)`` sentinel AND the old
    # ``# parbaked export manifest`` heading from pre-#290 exports —
    # without this, an upgrade re-eject over an existing
    # ``parbaked-export/`` would be refused (#290 Devin).
    return first_line.startswith("# parbaked-export") or first_line.startswith(
        "# parbaked export manifest"
    )


def _prior_table_names(output_dir: Path) -> list[str]:
    """Return the table names listed in a prior MANIFEST.md's
    ``data/<name>.csv`` lines, in the order they appear.

    Used for the bounded stale-CSV sweep: when re-ejecting over a prior
    export, eject deletes any ``data/<old-table>.csv`` that was in the
    prior manifest but isn't in the current export. The sweep is bounded
    to filenames listed in the manifest — never a broader glob, and
    never anything outside ``data/`` (#290).
    """
    manifest = output_dir / "MANIFEST.md"
    try:
        body = manifest.read_text(encoding="utf-8")
    except OSError:
        return []
    # Manifest references each CSV as ``data/<name>.csv`` inside a
    # double-backtick code span — see ``_render_manifest``.
    names: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r"data/([A-Za-z0-9_]+)\.csv", body):
        name = match.group(1)
        if name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _gate_output_dir(output_dir: Path, *, force: bool) -> None:
    """Refuse to write into a non-empty directory without consent (#290).

    Three accepted shapes:

    1. ``output_dir`` doesn't exist → caller is creating a fresh export.
    2. ``output_dir`` exists and is empty → caller pointed at a holding
       directory.
    3. ``output_dir`` exists, is non-empty, AND either has a valid
       MANIFEST.md sentinel (this is a prior eject) OR the caller
       passed ``force=True``.

    Anything else raises :class:`EjectError`. Critically, no
    ``shutil.rmtree`` runs — eject overwrites file-by-file instead, so
    a user-supplied directory's unrelated contents survive.
    """
    if not output_dir.exists():
        return
    if not output_dir.is_dir():
        raise EjectError(f"output_dir {output_dir!s} exists but is not a directory.")
    # ``iterdir`` is lazy — short-circuit on the first entry rather than
    # listing the whole tree.
    is_empty = next(output_dir.iterdir(), None) is None
    if is_empty:
        return
    if _looks_like_prior_eject(output_dir):
        return
    if force:
        return
    # CLI-facing remediation (#502): pre-fix this message read
    # ``Use force=True (or --force from the CLI) to overwrite``, which
    # bled the Python-kwarg name into a message agents read after
    # invoking the CLI. Result: agents would retry as
    # ``parbaked eject --force=True`` or hallucinate Python kwarg
    # syntax for the next CLI call. The eject function IS also a
    # Python API surface, so we mention both shapes — but lead with
    # the CLI flag the agent is most likely consuming the message
    # from.
    raise EjectError(
        f"output_dir {output_dir!s} is not empty and doesn't look like a "
        "prior parbaked-export (no MANIFEST.md with the parbaked-export "
        "sentinel). Pass --force to overwrite (or `force=True` from the "
        "Python API), or point at an empty path."
    )


def _prior_standalone_helpers(output_dir: Path) -> set[str]:
    manifest = output_dir / "MANIFEST.md"
    if manifest.is_symlink():
        return set()
    try:
        body = manifest.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return set()
    headings = f"Standalone runtime|{re.escape(_RETAINED_HELPERS_HEADING)}"
    runtime = re.search(rf"(?ms)^## (?:{headings})\n(.*?)(?=^## |\Z)", body)
    if runtime is None:
        return set()
    return set(re.findall(r"(?m)^- ``([^`]+)``", runtime[1])).intersection(_STANDALONE_HELPERS)


def _gate_standalone_helpers(existing: tuple[str, ...], prior_helpers: set[str]) -> None:
    conflicts = [name for name in existing if name not in prior_helpers]
    if conflicts:
        raise EjectError(
            "Refusing to overwrite files not listed in the prior standalone export manifest: "
            f"{', '.join(conflicts)}. Move them aside or pass --force to overwrite "
            "(or `force=True` from the Python API)."
        )


def eject(
    output_dir: Path = DEFAULT_OUTPUT,
    *,
    config: ParbakedConfig | None = None,
    force: bool = False,
    standalone: bool = False,
    skipped_tables_out: list[str] | None = None,
    warnings_out: list[str] | None = None,
) -> Path:
    """Run the full eject. Returns the absolute path of the output dir.

    With ``standalone=True``, also generate an independent FastAPI runtime.

    ``skipped_tables_out`` and ``warnings_out`` are optional out-parameter
    lists. When passed, ``eject`` appends the names of any consumer
    tables that were skipped (declared in models.py but missing from the
    live DB — see :func:`_consumer_tables_in_live_db`) to
    ``skipped_tables_out``, and human-readable warning strings (broken
    ``models.py`` autoload, skipped symlinks under
    :func:`_copy_consumer_code`, orphan-index skips in
    :func:`_live_sqlite_indexes`) to ``warnings_out``. Existing callers
    that pass neither see the legacy ``Path``-only return value with no
    shape change (#931 back-compat).

    Refuses to write into a non-empty directory unless either:

    - The directory already contains a ``MANIFEST.md`` whose first line
      starts with ``# parbaked-export`` — proving it's a prior eject the
      caller intends to overwrite, OR
    - ``force=True`` — the caller has explicitly said "I know what's in
      there; overwrite it anyway."

    Empty / non-existent directories proceed without ceremony.

    Eject **never** runs ``shutil.rmtree`` on the output dir (#290).
    Files are overwritten by name. When re-ejecting over a prior export,
    a bounded sweep deletes ``data/<old-table>.csv`` for any table that
    was in the prior MANIFEST but isn't in the new export — bounded to
    ``data/``, never touching anything else.

    The export contains parbaked-owned tables (the framework's auth +
    bookkeeping) AND any consumer tables declared in ``models.py`` that
    exist in the live DB (#287) — the "walk away with your data"
    promise is meaningless if the user's actual data stays locked up.

    Eject autoloads the consumer's ``models.py`` at entry (#302) so
    ``SQLModel.metadata.tables`` contains the consumer tables before
    the metadata-walk in :func:`_consumer_tables_in_live_db`. Without
    this, callers that didn't go through ``create_app()`` (the CLI
    ``parbaked eject``, the MCP ``tool_eject``, ad-hoc scripts) would
    silently miss every consumer-defined table — the #287 fix only
    worked when ``create_app()`` had already imported models.py for
    its own create_all. A broken ``models.py`` is not fatal for the
    parbaked-owned slice of the export: log a WARNING naming the
    failure and proceed; the user still walks away with users.csv +
    schema.sql for the framework tables rather than nothing.

    Eject materialises the parbaked-owned schema if the live DB has
    never been booted (#349). On
    ``parbaked new x && cd x && parbaked eject`` the SQLite file
    doesn't exist yet and the CSV dump would crash with ``no such
    table: users``. We probe for the ``users`` table; if it's missing,
    we run ``apply_migrations`` to create it. Already-booted DBs skip
    this step, preserving the contract that consumer tables declared
    in metadata but not yet materialised in the DB are reported with
    a warning rather than silently created (#287). The
    parbaked-owned-schema parallel to the #302 autoload.
    """
    if config is None:
        config = ParbakedConfig()

    # Populate ``SQLModel.metadata.tables`` with consumer-defined
    # tables BEFORE ``_consumer_tables_in_live_db`` walks metadata
    # (#302). The CLI/MCP entry points don't go through
    # ``create_app()``, so without this call metadata only contains
    # the parbaked-owned tables and the consumer's data is silently
    # dropped from the export — exactly the failure #287's internal
    # logic was supposed to prevent.
    #
    # ``_autoload_consumer_models`` raises ``RuntimeError`` on a
    # broken models.py (matching the boot-time contract from #181).
    # In eject we degrade instead: a broken file is the consumer's
    # bug to fix, but the off-boarding archive for the parbaked-owned
    # tables shouldn't be held hostage to it.
    from parbaked.runtime import _autoload_consumer_models

    try:
        _autoload_consumer_models()
    except RuntimeError as exc:
        msg = (
            f"Consumer tables not exported: {exc}. The parbaked-owned "
            "tables (users, _parbaked_*) still landed in the export; "
            "fix models.py and re-run eject to include consumer data."
        )
        logger.warning(msg)
        if warnings_out is not None:
            warnings_out.append(msg)

    output_dir = output_dir.resolve()
    # #999: path-containment lives HERE, at the operation layer, so
    # every surface gates through one check — CLI human mode, CLI
    # ``--json`` (via ``tool_eject``), MCP, and direct Python callers.
    # Pre-#999 the strict-subdirectory guard lived only in
    # ``tool_eject`` (#285/#280), so ``parbaked eject -o /tmp/outside``
    # in HUMAN mode wrote the export (including .env.example and the
    # data dumps) outside the project with RC=0 — a mode-asymmetric
    # guard, the same family as #765. ``tool_eject`` keeps its own
    # pre-check as defence-in-depth (it answers before config-load and
    # owns the MCP envelope wording); the wording here matches it
    # byte-for-byte so the rejection text is surface-independent.
    cwd = Path.cwd().resolve()
    if output_dir == cwd:
        raise EjectError(
            "eject target_dir must be a STRICT subdirectory of the "
            "current working directory — pointing at cwd itself would "
            "scatter export files across the project tree."
        )
    if not output_dir.is_relative_to(cwd):
        raise EjectError(
            "eject target_dir must be a STRICT subdirectory of the "
            "current working directory — the resolved target "
            f"({output_dir}) is outside the current working directory "
            f"({cwd})."
        )
    _gate_output_dir(output_dir, force=force)
    prior_export = _looks_like_prior_eject(output_dir)
    existing_helpers = tuple(
        name
        for name in _STANDALONE_HELPERS
        if (output_dir / name).exists() or (output_dir / name).is_symlink()
    )
    prior_helpers = (
        _prior_standalone_helpers(output_dir) if prior_export and existing_helpers else set()
    )
    if standalone and not force:
        _gate_standalone_helpers(existing_helpers, prior_helpers)
    standalone_metadata = standalone_project(cwd, config.app_name) if standalone else None

    # Capture the prior export's table list BEFORE we overwrite the
    # manifest — needed for the bounded stale-CSV sweep below.
    prior_tables = _prior_table_names(output_dir) if prior_export else []
    payload_path = output_dir / SQLITE_PAYLOAD
    if payload_path.parent.resolve() != payload_path.parent:
        raise EjectError("eject data/ must not be a symbolic link")
    _check_existing_sqlite_payload(payload_path)

    # #744: wrap the mkdir in ``except OSError`` so a read-only ``/``,
    # a permission-denied ``/usr/...``, or a vanishing parent surfaces
    # as the friendly ``✗ cannot create ...`` line + exit 1 (via the
    # ``EjectError`` catch in ``eject_cmd`` / ``tool_eject``) instead
    # of a Rich-formatted ``PermissionError`` / ``OSError`` traceback.
    # ``PermissionError`` / ``IsADirectoryError`` / ``FileNotFoundError``
    # are all ``OSError`` subclasses — one catch covers them. Mirrors
    # the #736 mkdir wrap in ``parbaked new``.
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "data").mkdir(exist_ok=True)
    except OSError as exc:
        # ``exc.strerror`` is the human-readable reason ("Read-only
        # file system", "Permission denied"); fall back to ``str(exc)``
        # if the platform omits it.
        reason = exc.strerror or str(exc)
        raise EjectError(f"cannot create {str(output_dir)!r}: {reason}") from exc

    # Build engine first so we can inspect the live DB to discover which
    # consumer tables actually exist (models.py may declare tables that
    # haven't been materialised yet — skip those with a warning rather
    # than crash the export).
    engine = create_engine(config.database_url)

    # Materialise the parbaked-owned schema if the DB has never been
    # booted (#349). On ``parbaked new x && cd x && parbaked eject``,
    # the SQLite file doesn't exist and the CSV dump loop would crash
    # with ``sqlite3.OperationalError: no such table: users``. We gate
    # on the users-table existence (the same probe ``apply_migrations``
    # uses internally for its fresh-DB branch) so this is a no-op
    # against any DB that's been through ``parbaked dev`` — the
    # post-boot eject path is unchanged.
    #
    # Gating on the users-table check (rather than calling
    # ``apply_migrations`` unconditionally) is load-bearing for the
    # "consumer added a model but hasn't booted yet" contract from #287:
    # ``apply_migrations`` runs ``SQLModel.metadata.create_all``, which
    # would materialise the phantom consumer table in the live DB —
    # exactly what ``_consumer_tables_in_live_db`` is meant to detect
    # and skip with a warning. By only migrating when the parbaked
    # tables don't yet exist (the fresh-project case), we keep the
    # "phantom table" detection working for partially-booted DBs.
    from parbaked.migrations._runner import _users_table_exists

    if not _users_table_exists(engine):
        from parbaked.migrations import apply_migrations

        apply_migrations(engine)

    consumer_tables, skipped_consumer_names = _consumer_tables_in_live_db(engine)
    if skipped_tables_out is not None:
        skipped_tables_out.extend(skipped_consumer_names)
    if warnings_out is not None:
        for name in skipped_consumer_names:
            warnings_out.append(
                f"Skipping consumer table {name!r}: declared in models but "
                "missing from the live DB. Run `parbaked dev` to "
                "materialise it, then re-eject."
            )

    # Schema DDL — emit per-dialect files (#577). Pre-fix the single
    # ``schema.sql`` mixed Postgres CREATE TYPE for parbaked-owned tables
    # with SQLite-dialect consumer tables, so neither pure-Postgres nor
    # pure-SQLite could parse it. We now write one file per dialect and
    # keep a back-compat ``schema.sql`` copy of whichever matches the
    # live engine.
    #
    # Walk the live DB's ``sqlite_master`` for actual index DDL (#840)
    # — captures the COLLATE NOCASE on ``ix_users_email`` and the
    # partial ``idx_jobs_idem_unique`` that the SQLModel metadata
    # doesn't carry. Restricted to tables we're actually exporting,
    # AND to indexes whose columns all appear in the emitted CREATE
    # TABLE (so an orphan migration index like ``ix_users_google_sub``
    # on a since-reverted column doesn't poison the restore — see
    # ``_live_sqlite_indexes`` docstring). Ignored for non-SQLite
    # engines (the Postgres path emits metadata indexes via
    # ``CreateIndex``).
    exported_table_columns: dict[str, set[str]] = {
        m.__tablename__: {c.name for c in m.__table__.columns} for m in _EXPORTED_TABLES
    }
    for t in consumer_tables:
        exported_table_columns[t.name] = {c.name for c in t.columns}
    live_indexes = _live_sqlite_indexes(
        engine,
        exported_table_columns,
        warnings_out=warnings_out,
    )
    live_dialect = engine.dialect.name
    include_jobs_idem_unique = live_dialect != "sqlite" or any(
        name == "idx_jobs_idem_unique" for name, _ in live_indexes.get("_parbaked_jobs", [])
    )
    if not include_jobs_idem_unique:
        msg = (
            "Omitting idx_jobs_idem_unique from the PostgreSQL schema because the source "
            "SQLite database lacks it. Resolve any duplicate job keys before adding it."
        )
        logger.warning(msg)
        if warnings_out is not None:
            warnings_out.append(msg)
    postgres_ddl = _render_postgres_schema_sql(
        consumer_tables, include_jobs_idem_unique=include_jobs_idem_unique
    )
    sqlite_ddl = _render_sqlite_schema_sql(
        consumer_tables,
        live_indexes=live_indexes,
        live_table_ddl=_live_sqlite_table_ddl(engine, consumer_tables),
    )
    (output_dir / "schema.postgres.sql").write_bytes(postgres_ddl.encode("utf-8"))
    (output_dir / "schema.sqlite.sql").write_bytes(sqlite_ddl.encode("utf-8"))
    # ``schema.sql`` mirrors the live engine's dialect. Postgres/SQLite
    # map straight through; anything else (MySQL etc — not currently a
    # supported parbaked engine) falls back to the SQLite copy because
    # it's the closer of the two to a generic SQL dump.
    fallback_ddl = sqlite_ddl if live_dialect != "postgresql" else postgres_ddl
    (output_dir / "schema.sql").write_bytes(fallback_ddl.encode("utf-8"))

    # Data CSVs — parbaked-owned first, then consumer.
    row_counts: dict[str, int] = {}
    for model in _EXPORTED_TABLES:
        csv_path = output_dir / "data" / f"{model.__tablename__}.csv"
        row_counts[model.__tablename__] = _dump_table_csv(engine, model, csv_path)

    consumer_table_names: list[str] = []
    uuid_columns = {}
    uuid_overrides = {}
    blob_columns = {}
    for table in consumer_tables:
        csv_path = output_dir / "data" / f"{table.name}.csv"
        row_counts[table.name], names, overrides, blobs = _dump_consumer_table_csv(
            engine, table, csv_path
        )
        if blobs:
            blob_columns[table.name] = blobs
        if names:
            uuid_columns[table.name] = sorted(names)
        if overrides:
            uuid_overrides[table.name] = overrides
        consumer_table_names.append(table.name)

    restore_script = (
        Path(__file__).with_name("_eject_restore_sqlite.py").read_text(encoding="utf-8")
    )
    (output_dir / "restore_sqlite.py").write_bytes(
        restore_script.replace(
            "_EXPORTED_UUID_COLUMNS: dict[str, list[str]] = {}",
            f"_EXPORTED_UUID_COLUMNS: dict[str, list[str]] = {uuid_columns!r}",
            1,
        )
        .replace(
            "_EXPORTED_UUID_OVERRIDES: dict[str, dict[int, dict[str, str]]] = {}",
            f"_EXPORTED_UUID_OVERRIDES: dict[str, dict[int, dict[str, str]]] = {uuid_overrides!r}",
            1,
        )
        .replace(
            "_EXPORTED_BLOB_COLUMNS: dict[str, list[str]] = {}",
            f"_EXPORTED_BLOB_COLUMNS: dict[str, list[str]] = {blob_columns!r}",
            1,
        )
        .encode("utf-8")
    )

    if live_dialect == "sqlite":
        _write_sqlite_payload(
            engine,
            payload_path,
            {
                name: None if name in consumer_table_names else columns
                for name, columns in exported_table_columns.items()
            },
        )
    elif _check_existing_sqlite_payload(payload_path):
        payload_path.unlink()

    # Bounded stale-CSV sweep: only filenames the prior MANIFEST listed,
    # only inside ``data/``. Never a glob, never a parent traversal.
    current_table_names = set(row_counts.keys())
    for stale in prior_tables:
        if stale in current_table_names:
            continue
        stale_csv = output_dir / "data" / f"{stale}.csv"
        # Defence in depth: confirm the resolved path is still under
        # ``output_dir / "data"`` before unlinking. A pathological
        # manifest with ``../`` in a table name shouldn't escape.
        try:
            resolved = stale_csv.resolve()
            resolved.relative_to((output_dir / "data").resolve())
        except (OSError, ValueError):
            logger.warning(
                "Skipping stale CSV cleanup for %r: resolved path escapes data/.",
                stale,
            )
            if warnings_out is not None:
                warnings_out.append(
                    f"Skipping stale CSV cleanup for {stale!r}: resolved path escapes data/."
                )
            continue
        if stale_csv.is_file():
            # ``stale`` came from the prior MANIFEST.md's table
            # list (not user input); the resolved path was just
            # confirmed to live under ``output_dir / "data"``.
            # safety: sandbox + sentinel — bounded path, known name.
            stale_csv.unlink()

    # Deploy targets (Dockerfile + fly.toml) — same code path as #48.
    generate_deploy_files(output_dir, config)

    # Env-var contract.
    (output_dir / ".env.example").write_text(_render_env_example(config))

    # Consumer code (#812). Copy hooks.py / models.py / seed.py / routes/ /
    # pyproject.toml from the project root so the operator gets a
    # self-contained project layout — not just the kernel runtime +
    # DB. Whitelist of explicit names sidesteps secret bleed
    # (``.env`` / ``.parbaked/`` / SQLite files); see
    # :data:`_CONSUMER_CODE_FILES` / :data:`_CONSUMER_CODE_DIRS`
    # and :func:`_copy_consumer_code` for the contract. Project
    # root is cwd (the directory containing parbaked.toml — same
    # convention as ``require_in_project`` / ``_autoload_consumer_models``).
    project_root = Path.cwd()
    consumer_code_files = _copy_consumer_code(
        project_root,
        output_dir,
        warnings_out=warnings_out,
    )
    uploads_exported, uploads_file_count = _copy_uploads_dir(
        project_root,
        output_dir,
        config,
    )
    if standalone_metadata is not None:
        project_toml, dependencies = standalone_metadata
        write_standalone(
            output_dir,
            project_toml,
            dependencies,
            consumer_code_files,
            project_root=project_root,
        )
    _prepare_runtime_image(
        project_root,
        output_dir,
        consumer_code_files,
        standalone=standalone,
        warnings_out=warnings_out,
    )

    # Manifest pointing at the public Data Format Guarantees doc.
    # ``live_dialect`` lets the manifest tell the operator which of the
    # per-dialect schema files ``schema.sql`` is a copy of (#577).
    manifest_dialect = "sqlite" if live_dialect != "postgresql" else "postgres"
    (output_dir / "MANIFEST.md").write_text(
        _render_manifest(
            config,
            row_counts,
            consumer_table_names,
            live_dialect=manifest_dialect,
            consumer_code_files=consumer_code_files,
            standalone=standalone,
            retained_standalone_helpers=tuple(
                name for name in existing_helpers if name in prior_helpers
            ),
            uploads_exported=uploads_exported,
            uploads_file_count=uploads_file_count,
        )
    )

    return output_dir
