"""Opt-in SQLite FTS5 search over existing SQLModel tables."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import groupby
from typing import Generic, TypeVar

from sqlalchemy import Column, Integer, UniqueConstraint, column, func, literal_column, table
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql import quoted_name
from sqlalchemy.sql.elements import UnaryExpression
from sqlmodel import Session, SQLModel, select

from parbaked.exceptions import ParbakedError

T = TypeVar("T", bound=SQLModel)
_SQL_TOKENS = re.compile(
    r"""--[^\n]*|/\*.*?\*/|"(?:[^"]|"")*"|'(?:[^']|'')*'|`(?:[^`]|``)*`|\[[^\]]*\]|[\w$]+|\S""",
    re.DOTALL,
)


class FTSError(ParbakedError):
    """An invalid FTS5 configuration or a failed SQLite FTS5 operation."""


@dataclass
class FTSHit(Generic[T]):
    """A matching model, its BM25 score (lower is better), and its snippets."""

    item: T
    rank: float
    snippets: dict[str, str]


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", value):
        raise FTSError(f"Invalid FTS5 SQL identifier: {value!r}")
    return f'"{value}"'


def _referenced_tables(ddl: str, kind: str) -> Iterator[tuple[str | None, str]]:
    tokens = [t.lower() for t in _SQL_TOKENS.findall(ddl) if not t.startswith(("--", "/*"))]
    body_markers = {"as"} if kind == "view" else {"when", "begin"}
    start = next((i for i, t in enumerate(tokens) if t in body_markers), len(tokens))
    from_levels: set[int] = set()
    depth = 0
    for pos in range(start, len(tokens)):
        token = tokens[pos]
        if token == "(":
            depth += 1
        elif token == ")":
            from_levels.discard(depth)
            depth -= 1
        elif token in {
            "where",
            "group",
            "order",
            "having",
            "limit",
            "returning",
            "union",
            "except",
            "intersect",
            ";",
        } or (token == "window" and tokens[pos + 2 : pos + 3] == ["as"]):
            from_levels.discard(depth)
        elif token == "from":
            from_levels.add(depth)
        from_source = token in {"from", "join"} or (token == "," and depth in from_levels)
        if not from_source and token not in {"into", "update"}:
            continue

        name_pos = pos + 1
        if token == "update" and tokens[name_pos : name_pos + 1] == ["or"]:
            name_pos += 2
        while name_pos < len(tokens) and tokens[name_pos] == "(":
            if from_source and tokens[name_pos + 1 : name_pos + 2] not in (
                ["select"],
                ["with"],
                ["values"],
            ):
                from_levels.add(depth + name_pos - pos)
            name_pos += 1
        schema = None
        if name_pos + 2 < len(tokens) and tokens[name_pos + 1] == ".":
            schema = _unquote_sql_name(tokens[name_pos])
            name_pos += 2
        if name_pos < len(tokens):
            yield schema, _unquote_sql_name(tokens[name_pos])


def _unquote_sql_name(token: str) -> str:
    if token.startswith("["):
        return token[1:-1]
    if token[0] in "\"'`":
        return token[1:-1].replace(token[0] * 2, token[0])
    return token


def _dependent_trigger(conn: Connection, table_name: str, owned_triggers: set[str]) -> str | None:
    objects = conn.exec_driver_sql(
        "SELECT 'main' AS db, type, name, sql FROM main.sqlite_schema "
        "WHERE type IN ('table', 'view', 'trigger') "
        "UNION ALL SELECT 'temp', type, name, sql FROM temp.sqlite_schema "
        "WHERE type IN ('table', 'view', 'trigger') ORDER BY db, name"
    ).all()
    temp_relations = {
        obj.name.lower() for obj in objects if obj.db == "temp" and obj.type != "trigger"
    }

    def references(obj) -> set[tuple[str, str]]:
        return {
            (schema or ("temp" if obj.db == "temp" and name in temp_relations else "main"), name)
            for schema, name in _referenced_tables(obj.sql, obj.type)
        }

    dependent = {("main", table_name.lower())}
    views = {(obj.db, obj.name.lower()): references(obj) for obj in objects if obj.type == "view"}
    while related := {key for key, refs in views.items() if refs & dependent} - dependent:
        dependent.update(related)
    for obj in objects:
        if (
            obj.type == "trigger"
            and not (obj.db == "main" and obj.name in owned_triggers)
            and references(obj) & dependent
        ):
            return obj.name
    return None


def _unique_column(col: Column) -> bool:
    source = col.table
    if (
        (col.primary_key and len(source.primary_key.columns) == 1)
        or col.unique
        or any(
            isinstance(constraint, UniqueConstraint)
            and len(constraint.columns) == 1
            and constraint.columns.contains_column(col)
            for constraint in source.constraints
        )
    ):
        return True
    for index in source.indexes:
        if (
            not index.unique
            or len(index.expressions) != 1
            or index.dialect_options["sqlite"].get("where") is not None
        ):
            continue
        expr = index.expressions[0]
        while isinstance(expr, UnaryExpression):
            expr = expr.element
        if expr is col:
            return True
    return False


def _dialect(bind: Engine | Session):
    return (bind.get_bind() if isinstance(bind, Session) else bind).dialect


@contextmanager
def _connect(bind: Engine | Session) -> Iterator[Connection]:
    if isinstance(bind, Session):
        yield bind.connection()
    else:
        with bind.begin() as conn:
            yield conn


def _fts5_available(conn: Connection) -> bool:
    return (
        conn.exec_driver_sql("SELECT 1 FROM pragma_module_list WHERE name = 'fts5'").scalar() == 1
    )


def fts5_available(engine_or_session: Engine | Session) -> bool:
    """Return whether the bound SQLite connection has the FTS5 module."""
    if _dialect(engine_or_session).name != "sqlite":
        return False
    with _connect(engine_or_session) as conn:
        return _fts5_available(conn)


def escape_fts_query(query: str, *, prefix: bool = False) -> str:
    """Quote Unicode words for literal FTS5 AND search, optionally as prefixes.

    Punctuation is ignored, and words such as OR never become operators.
    For phrases, column filters or custom tokenizer syntax, use raw search.
    """
    words = (
        "".join(chars)
        for is_word, chars in groupby(query, key=lambda ch: unicodedata.category(ch)[0] in "LNM")
        if is_word
    )
    suffix = "*" if prefix else ""
    return " ".join(f'"{word}"{suffix}' for word in words)


class FTSIndex(Generic[T]):
    """A derived FTS5 index on a SQLModel table with a unique integer row ID.

    Call `ensure(engine)` after the source table exists. SQLite triggers
    maintain the index across ordinary inserts, updates and deletes, including
    SQL executed outside the ORM. Prefer UPSERT to SQLite's REPLACE, whose
    implicit deletes only fire triggers when recursive triggers are enabled.

    Eject exports the source rows, not the index. Call `ensure` again after
    restoring a SQLite export. Lifecycle methods commit when given an Engine;
    with a Session, the caller owns the transaction, unless the SQLite
    connection uses autocommit, in which case each operation commits on success.
    """

    def __init__(
        self,
        model: type[T],
        columns: Sequence[str],
        *,
        table_name: str | None = None,
        rowid_column: str = "id",
        tokenizer: str = "unicode61",
    ) -> None:
        if (
            not isinstance(model, type)
            or not issubclass(model, SQLModel)
            or not model.model_config.get("table")
            or model.__table__.schema is not None
        ):
            raise FTSError("FTS5 requires a SQLModel table=True model without a schema")
        self.model = model
        source_name = model.__table__.name
        self.table_name = f"{source_name}_fts" if table_name is None else table_name
        self._source = _identifier(source_name)
        self._fts = _identifier(self.table_name)
        self._rowid = _identifier(rowid_column)
        if self.table_name.lower() == source_name.lower():
            raise FTSError("FTS5 index name must differ from the source table name")
        if isinstance(columns, str) or not columns:
            raise FTSError("FTS5 requires a non-empty sequence of indexed columns")
        self.columns = tuple(columns)
        self._quoted_columns = tuple(_identifier(name) for name in self.columns)
        if len(set(self.columns)) != len(self.columns):
            raise FTSError("FTS5 indexed columns must be distinct")
        by_name = {col.name: col for col in model.__table__.columns}
        if self.table_name.lower() in {name.lower() for name in by_name}:
            raise FTSError("FTS5 index name must differ from the source column names")
        for name in (*self.columns, rowid_column):
            if name not in by_name:
                raise FTSError(f"Unknown FTS5 source column {name!r} on {source_name!r}")
        self._rowid_column: Column = by_name[rowid_column]
        if self._rowid_column.nullable and not self._rowid_column.primary_key:
            raise FTSError("FTS5 row ID column must not be nullable")
        if not isinstance(self._rowid_column.type, Integer) or not _unique_column(
            self._rowid_column
        ):
            raise FTSError("FTS5 row ID column must be a uniquely constrained integer")
        if not isinstance(tokenizer, str) or not re.fullmatch(r"\w+(?: \w+)*", tokenizer, re.ASCII):
            raise FTSError(f"Invalid FTS5 tokenizer: {tokenizer!r}")
        self._tokenizer = tokenizer

    @contextmanager
    def _write(self, bind: Engine | Session) -> Iterator[Connection]:
        if _dialect(bind).name != "sqlite":
            raise FTSError("FTS5 requires SQLite")
        try:
            with _connect(bind) as conn:
                if not _fts5_available(conn):
                    raise FTSError("FTS5 is not available in this SQLite connection")
                # sqlite3 legacy transaction mode does not begin on DDL or SAVEPOINT.
                driver = conn.connection.driver_connection
                autocommit = getattr(driver, "autocommit", False) is True or (
                    not hasattr(driver, "autocommit")
                    and getattr(driver, "isolation_level", "") is None
                )
                autocommit_session = isinstance(bind, Session) and autocommit
                needs_begin = not driver.in_transaction and not autocommit_session
                if needs_begin:
                    conn.exec_driver_sql("BEGIN")
                explicit_end = needs_begin and isinstance(bind, Engine)
                try:
                    with conn.begin_nested():
                        yield conn
                    if explicit_end:
                        conn.exec_driver_sql("COMMIT")
                except BaseException:
                    if explicit_end and driver.in_transaction:
                        conn.exec_driver_sql("ROLLBACK")
                    raise
        except OperationalError as exc:
            raise FTSError(f"SQLite FTS5 operation failed: {exc.orig}") from exc

    def _definitions(self) -> Iterator[tuple[str, str, str]]:
        cols = ", ".join(self._quoted_columns)
        yield (
            "TABLE",
            self.table_name,
            f"CREATE VIRTUAL TABLE {self._fts} USING fts5("
            f"{cols}, content={self._source}, "
            f"content_rowid={self._rowid}, tokenize='{self._tokenizer}')",
        )
        new_values = ", ".join(f"new.{col}" for col in self._quoted_columns)
        old_values = ", ".join(f"old.{col}" for col in self._quoted_columns)
        insert = (
            f'INSERT INTO {self._fts} ("rowid", {cols}) VALUES (new.{self._rowid}, {new_values})'
        )
        delete = (
            f'INSERT INTO {self._fts} ({self._fts}, "rowid", {cols}) '
            f"VALUES ('delete', old.{self._rowid}, {old_values})"
        )
        for event, body in (
            ("INSERT", insert),
            ("UPDATE", f"{delete}; {insert}"),
            ("DELETE", delete),
        ):
            name = f"{self.table_name}_{event.lower()}"
            yield (
                "TRIGGER",
                name,
                f"CREATE TRIGGER {_identifier(name)} AFTER {event} ON {self._source} "
                f"BEGIN {body}; END",
            )

    @staticmethod
    def _schema_entry(conn: Connection, kind: str, name: str):
        return conn.exec_driver_sql(
            "SELECT name, sql, tbl_name FROM main.sqlite_schema "
            "WHERE type = ? AND name = ? COLLATE NOCASE",
            (kind.lower(), name),
        ).one_or_none()

    def _exists(self, conn: Connection, kind: str, name: str, ddl: str) -> bool:
        row = self._schema_entry(conn, kind, name)
        if row is not None and row.sql != ddl:
            raise FTSError(
                f"Existing SQLite {kind.lower()} {name!r} does not match this FTS5 index"
            )
        return row is not None

    def _rebuild(self, conn: Connection) -> None:
        conn.exec_driver_sql(f"INSERT INTO main.{self._fts} ({self._fts}) VALUES ('rebuild')")

    def ensure(self, engine_or_session: Engine | Session) -> None:
        """Create the virtual table and sync triggers; backfill if any were missing."""
        with self._write(engine_or_session) as conn:
            backfill = False
            for kind, name, ddl in self._definitions():
                if not self._exists(conn, kind, name, ddl):
                    conn.exec_driver_sql(ddl)
                    backfill = True
            if backfill:
                self._rebuild(conn)

    def rebuild(self, engine_or_session: Engine | Session) -> None:
        """Refresh the index from all existing rows in the source table."""
        with self._write(engine_or_session) as conn:
            if not self._exists(conn, *next(self._definitions())):
                raise FTSError(f"FTS5 index {self.table_name!r} has not been created")
            self._rebuild(conn)

    def _owns_virtual_table(self, ddl: str) -> bool:
        name = re.escape(self.table_name)
        prefix = (
            rf"""CREATE\s+VIRTUAL\s+TABLE\s+(?:"{name}"|'{name}'|`{name}`|\[{name}\]|{name})"""
            r"""\s+USING\s+(?:"fts5"|'fts5'|`fts5`|\[fts5\]|fts5)\s*\("""
        )
        match = re.match(prefix, ddl, re.IGNORECASE)
        if match is None:
            return False
        args = ddl[match.end() : -1]
        options = re.finditer(
            r"""(?:[^,"'`\[]+|"(?:[^"]|"")*"|'(?:[^']|'')*'|`(?:[^`]|``)*`|\[[^\]]*\])+""",
            args,
        )
        source_option = f"content={self._source}".lower()
        return any(option[0].strip().lower() == source_option for option in options)

    def drop(self, engine_or_session: Engine | Session) -> None:
        """Remove the index and its triggers unless a custom trigger uses it."""
        with self._write(engine_or_session) as conn:
            existing = self._schema_entry(conn, "TABLE", self.table_name)
            if existing is not None and not self._owns_virtual_table(existing.sql):
                raise FTSError(
                    f"Existing SQLite table {self.table_name!r} does not match an FTS5 index"
                )
            target = _identifier(existing.name) if existing is not None else self._fts
            owned_triggers: set[str] = set()
            for event in ("INSERT", "UPDATE", "DELETE"):
                trigger = self._schema_entry(conn, "TRIGGER", f"{self.table_name}_{event.lower()}")
                if trigger is None:
                    continue
                if (
                    existing is None
                    and trigger.tbl_name.lower() != self.model.__table__.name.lower()
                ):
                    continue
                name = _identifier(trigger.name)
                source = trigger.tbl_name.replace('"', '""')
                columns = '"rowid"' if event == "INSERT" else f'{target}, "rowid"'
                prefix = (
                    f'CREATE TRIGGER {name} AFTER {event} ON "{source}" BEGIN INSERT INTO {target} '
                    f"({columns},"
                )
                if trigger.sql.lower().startswith(prefix.lower()):
                    owned_triggers.add(trigger.name)
            if existing is not None:
                trigger = _dependent_trigger(conn, existing.name, owned_triggers)
                if trigger is not None:
                    raise FTSError(
                        f"Cannot drop FTS5 index {existing.name!r}: "
                        f"custom trigger {trigger!r} still references it"
                    )
            for name in sorted(owned_triggers):
                conn.exec_driver_sql(f"DROP TRIGGER main.{_identifier(name)}")
            if existing is not None:
                conn.exec_driver_sql(f"DROP TABLE main.{target}")

    def _search(
        self,
        session: Session,
        query: str,
        *,
        limit: int,
        offset: int,
        raw: bool,
        prefix: bool,
        snippet_args: tuple[str, str, str, int] | None = None,
    ):
        if not isinstance(limit, int) or limit < 1:
            raise FTSError("FTS5 search limit must be an integer of at least 1")
        if not isinstance(offset, int) or offset < 0:
            raise FTSError("FTS5 search offset must be a non-negative integer")
        match = query.strip() if raw else escape_fts_query(query, prefix=prefix)
        if not match:
            return []
        if _dialect(session).name != "sqlite":
            raise FTSError("FTS5 requires SQLite")

        index = table(quoted_name(self.table_name, True), column("rowid"), schema="main")
        fts = literal_column(self._fts)
        rank = func.bm25(fts)
        snippets = (
            [func.snippet(fts, i, *snippet_args) for i in range(len(self.columns))]
            if snippet_args is not None
            else []
        )
        statement = (
            select(self.model, rank, *snippets)
            .join(index, self._rowid_column == index.c.rowid)
            .where(fts.match(match))
            .order_by(rank, index.c.rowid)
            .limit(limit)
            .offset(offset)
        )
        try:
            return session.exec(statement).all()
        except OperationalError as exc:
            raise FTSError(f"SQLite FTS5 search failed: {exc.orig}") from exc

    def search(
        self,
        session: Session,
        query: str,
        *,
        limit: int = 20,
        offset: int = 0,
        raw: bool = False,
        prefix: bool = False,
    ) -> list[T]:
        """Return matches in BM25 order, with row ID as the tie-breaker."""
        return [
            row[0]
            for row in self._search(
                session, query, limit=limit, offset=offset, raw=raw, prefix=prefix
            )
        ]

    def search_hits(
        self,
        session: Session,
        query: str,
        *,
        limit: int = 20,
        offset: int = 0,
        raw: bool = False,
        prefix: bool = False,
        snippet_tokens: int = 16,
        highlight_start: str = "<mark>",
        highlight_end: str = "</mark>",
        ellipsis: str = "…",
    ) -> list[FTSHit[T]]:
        """Return matches with BM25 scores and unescaped text snippets per column."""
        if not isinstance(snippet_tokens, int) or not 1 <= snippet_tokens <= 64:
            raise FTSError("FTS5 snippet_tokens must be an integer from 1 to 64")
        rows = self._search(
            session,
            query,
            limit=limit,
            offset=offset,
            raw=raw,
            prefix=prefix,
            snippet_args=(highlight_start, highlight_end, ellipsis, snippet_tokens),
        )
        return [
            FTSHit(
                item=item,
                rank=rank,
                snippets=dict(zip(self.columns, (text or "" for text in snippets), strict=True)),
            )
            for item, rank, *snippets in rows
        ]
