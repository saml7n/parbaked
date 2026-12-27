"""Restore an eject archive into a new SQLite database."""

import argparse
import csv
import os
import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, suppress
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

SQLITE_PAYLOAD = Path("data/restore.sqlite3")
SQLITE_PAYLOAD_ID = 0x5042454A
_UUID_COLUMNS = {
    "users": {"id"},
    "_parbaked_invites": {"used_by_user_id"},
    "_parbaked_api_keys": {"id"},
}
_NULL_MARKER = r"\N"
_EXPORTED_UUID_COLUMNS: dict[str, list[str]] = {}
_EXPORTED_UUID_OVERRIDES: dict[str, dict[int, dict[str, str]]] = {}
_EXPORTED_BLOB_COLUMNS: dict[str, list[str]] = {}
_CSV_FIELD = re.compile(r'("[^"]*(?:""[^"]*)*"|[^,\r\n]*)(?:,|\r\n|\r|\n|$)')
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_KeyValue = str | int | float | bytes | None


class _ForeignKey(NamedTuple):
    table: str
    columns: tuple[str, ...]
    parent: str
    parent_columns: tuple[str, ...]


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sqlite_name(name: str) -> str:
    return name.translate(_ASCII_LOWER)


def _csv_rows(source: Iterable[str]) -> Iterator[list[str | None]]:
    """``csv.reader`` that yields None only for an unquoted NULL marker."""
    consumed: list[str] = []
    csv.field_size_limit(2**31 - 1)  # Binary hex and JSON cells can exceed 128 KiB.

    def lines() -> Iterator[str]:
        for line in source:
            consumed.append(line)
            yield line

    for row in csv.reader(lines()):
        if _NULL_MARKER in row:
            fields = _CSV_FIELD.findall("".join(consumed))
            pairs = zip(row, fields[: len(row)], strict=True)
            row = [None if raw == _NULL_MARKER else cell for cell, raw in pairs]
        consumed.clear()
        yield row


def _decode_csv_cell(cell: str | None, *, uuid_column: bool) -> str | None:
    if cell is None:
        return None
    if uuid_column:
        try:
            return UUID(cell).hex
        except ValueError:
            pass
    return cell


class _CsvUuidColumns:
    def __init__(
        self,
        connection: sqlite3.Connection,
        staging: sqlite3.Connection,
        archive: Path,
        tables: list[str],
    ) -> None:
        self.connection = connection
        self.staging = staging
        staging.execute("PRAGMA foreign_keys = OFF")
        staging.execute("PRAGMA ignore_check_constraints = ON")
        self.archive = archive
        self.table_names = {_sqlite_name(table): table for table in tables}
        self.declared = {
            _sqlite_name(table): set(map(_sqlite_name, names))
            for table, names in _EXPORTED_UUID_COLUMNS.items()
        }
        self.overrides = {
            _sqlite_name(table): {
                index: {_sqlite_name(name): value for name, value in columns.items()}
                for index, columns in rows.items()
            }
            for table, rows in _EXPORTED_UUID_OVERRIDES.items()
        }
        for table, names in _UUID_COLUMNS.items():
            self.declared.setdefault(table, set()).update(names)
        self.loaded: dict[str, list[str]] = {}
        self.queries: dict[tuple[str, tuple[str, ...]], str] = {}
        self.index_number = 0
        primary_keys = {
            _sqlite_name(table): [
                _sqlite_name(column)
                for (column,) in connection.execute(
                    "SELECT name FROM pragma_table_info(?, 'main') WHERE pk > 0 ORDER BY pk",
                    (table,),
                )
            ]
            for table in tables
        }
        self.references = self._uuid_references(connection, tables, primary_keys)

    def _uuid_references(
        self,
        connection: sqlite3.Connection,
        tables: list[str],
        primary_keys: dict[str, list[str]],
    ) -> dict[tuple[str, str], set[tuple[_ForeignKey, str]]]:
        foreign_keys = _foreign_keys(connection, tables, primary_keys)
        potential = {(table, col) for table, cols in self.declared.items() for col in cols}
        references: dict[tuple[str, str], set[tuple[_ForeignKey, str]]] = {}
        changed = True
        while changed:
            changed = False
            for fk in foreign_keys:
                for col, parent_col in zip(fk.columns, fk.parent_columns, strict=True):
                    if (fk.parent, parent_col) in potential:
                        child = (fk.table, col)
                        references.setdefault(child, set()).add((fk, parent_col))
                        if child not in potential:
                            potential.add(child)
                            changed = True
        return references

    def _load_parent(self, parent: str) -> list[str]:
        if parent not in self.loaded:
            filename = self.table_names[parent]
            (ddl,) = self.connection.execute(
                "SELECT sql FROM main.sqlite_master WHERE name = ? AND type = 'table'", (filename,)
            ).fetchone()
            self.staging.execute(ddl)
            with (self.archive / "data" / f"{filename}.csv").open(
                encoding="utf-8", newline=""
            ) as source:
                rows = _csv_rows(source)
                header = next(rows)
                folded_header = list(map(_sqlite_name, header))
                columns = ", ".join(map(_identifier, header))
                placeholders = ", ".join("?" for _ in header)
                self.staging.executemany(
                    f"INSERT INTO {_identifier(filename)} ({columns}) VALUES ({placeholders})",
                    (
                        self._source_row(parent, folded_header, index, row)
                        for index, row in enumerate(rows)
                    ),
                )
            self.loaded[parent] = list(map(_sqlite_name, header))
        return self.loaded[parent]

    def _matching_rows(
        self, fk: _ForeignKey, key: tuple[_KeyValue, ...]
    ) -> list[dict[str, _KeyValue]]:
        target = (fk.parent, fk.parent_columns)
        header = self._load_parent(fk.parent)
        if target not in self.queries:
            table = _identifier(fk.parent)
            columns = ", ".join(map(_identifier, header))
            key_columns = ", ".join(map(_identifier, fk.parent_columns))
            while True:
                self.index_number += 1
                index = f"_parbaked_csv_fk_{self.index_number}"
                if index not in self.table_names:
                    break
            self.staging.execute(f"CREATE INDEX {_identifier(index)} ON {table} ({key_columns})")
            # A bound parameter has no affinity, so only the parent column's
            # affinity and collation apply, just as in a SQLite FK comparison.
            where = " AND ".join(f"{_identifier(col)} = ?" for col in fk.parent_columns)
            self.queries[target] = f"SELECT {columns} FROM {table} WHERE {where}"
        return [
            dict(zip(header, row, strict=True))
            for row in self.staging.execute(self.queries[target], key)
        ]

    def _is_uuid(self, table: str, column: str, row: dict[str, _KeyValue]) -> bool:
        pending = [(table, column, row)]
        seen = set()
        while pending:
            table, column, row = pending.pop()
            if column in self.declared.get(table, ()):
                return True
            cell = (table, column, tuple(row.items()))
            if cell in seen:
                continue
            seen.add(cell)
            for fk, parent_col in self.references.get((table, column), ()):
                key = tuple(row.get(col) for col in fk.columns)
                if None in key:
                    continue
                if parent_col in self.declared.get(fk.parent, ()):
                    return True
                # A TEXT target is UUID-linked only if the matching row has an
                # active reference of its own, not because the schema permits one.
                pending.extend(
                    (fk.parent, parent_col, parent) for parent in self._matching_rows(fk, key)
                )
        return False

    def _source_row(
        self, table: str, header: list[str], index: int, values: list[str | None]
    ) -> list[str | None]:
        overrides = self.overrides.get(table, {}).get(index)
        if not overrides:
            return values
        return [
            raw if (raw := overrides.get(name)) is not None and str(UUID(raw)) == value else value
            for name, value in zip(header, values, strict=True)
        ]

    def decode(
        self, table: str, header: list[str], index: int, values: list[str | None]
    ) -> list[str | None]:
        values = self._source_row(table, header, index, values)
        row: dict[str, _KeyValue] = dict(zip(header, values, strict=True))
        return [
            _decode_csv_cell(value, uuid_column=self._is_uuid(table, name, row))
            for name, value in zip(header, values, strict=True)
        ]


def _foreign_keys(
    connection: sqlite3.Connection, tables: list[str], primary_keys: dict[str, list[str]]
) -> list[_ForeignKey]:
    references = []
    for table in tables:
        groups: dict[tuple[int, str], list[tuple[int, str, str | None]]] = {}
        for fk_id, seq, parent, child_col, parent_col in connection.execute(
            'SELECT id, seq, "table", "from", "to" FROM pragma_foreign_key_list(?, \'main\')',
            (table,),
        ):
            parent = _sqlite_name(parent)
            if parent_col is None:
                key = primary_keys.get(parent, [])
                parent_col = key[seq] if seq < len(key) else None
            groups.setdefault((fk_id, parent), []).append(
                (seq, _sqlite_name(child_col), parent_col)
            )
        for (_, parent), group in groups.items():
            ordered = sorted(group)
            parent_columns = tuple(_sqlite_name(col) for _, _, col in ordered if col is not None)
            if len(parent_columns) == len(ordered):
                references.append(
                    _ForeignKey(
                        _sqlite_name(table),
                        tuple(col for _, col, _ in ordered),
                        parent,
                        parent_columns,
                    )
                )
    return references


def _decode_blobs(table: str, header: list[str], values: list) -> list:
    blobs = {
        _sqlite_name(column)
        for name, columns in _EXPORTED_BLOB_COLUMNS.items()
        if _sqlite_name(name) == table
        for column in columns
    }
    return [
        bytes.fromhex(value[2:])
        if name in blobs and isinstance(value, str) and value.startswith("\\x")
        else value
        for name, value in zip(header, values, strict=True)
    ]


def _decode_json_floats(json_columns: set[str], header: list[str], values: list) -> list:
    """Parse floats here: some SQLite versions round them when reading text."""
    decoded = []
    for name, value in zip(header, values, strict=True):
        if name in json_columns and value is not None and any(c in value for c in ".eE"):
            with suppress(ValueError):
                value = float(value)
        decoded.append(value)
    return decoded


def _restore_table(
    connection: sqlite3.Connection,
    archive: Path,
    table: str,
    csv_uuid_columns: _CsvUuidColumns | None,
) -> None:
    name = _identifier(table)
    if csv_uuid_columns is None:
        columns = ", ".join(
            _identifier(column)
            for (column,) in connection.execute(
                "SELECT name FROM pragma_table_info(?, 'payload') ORDER BY cid", (table,)
            )
        )
        if not columns:
            raise sqlite3.DatabaseError(f"missing payload table {table!r}")
        connection.execute(
            f"INSERT INTO main.{name} ({columns}) SELECT {columns} FROM payload.{name}"
        )
    else:
        with (archive / "data" / f"{table}.csv").open(encoding="utf-8", newline="") as source:
            rows = _csv_rows(source)
            header = next(rows)
            folded_header = list(map(_sqlite_name, header))
            folded_table = _sqlite_name(table)
            columns = ", ".join(map(_identifier, header))
            placeholders = ", ".join("?" for _ in header)
            json_columns = {
                _sqlite_name(column)
                for (column,) in connection.execute(
                    "SELECT name FROM pragma_table_info(?, 'main') WHERE upper(type) = 'JSON'",
                    (table,),
                )
            }
            connection.executemany(
                f"INSERT INTO main.{name} ({columns}) VALUES ({placeholders})",
                (
                    _decode_json_floats(
                        json_columns,
                        folded_header,
                        _decode_blobs(
                            folded_table,
                            folded_header,
                            csv_uuid_columns.decode(folded_table, folded_header, index, row),
                        ),
                    )
                    for index, row in enumerate(rows)
                ),
            )


def _restore_sequences(connection: sqlite3.Connection) -> None:
    if any(
        connection.execute(
            f"SELECT 1 FROM {schema}.sqlite_master WHERE name = 'sqlite_sequence'"
        ).fetchone()
        is None
        for schema in ("main", "payload")
    ):
        return
    rows = connection.execute(
        "SELECT s.name, s.seq FROM payload.sqlite_sequence AS s "
        "JOIN main.sqlite_master AS t ON t.name = s.name WHERE t.type = 'table'"
    ).fetchall()
    connection.executemany(
        "DELETE FROM main.sqlite_sequence WHERE name = ?", ((n,) for n, _ in rows)
    )
    connection.executemany("INSERT INTO main.sqlite_sequence (name, seq) VALUES (?, ?)", rows)


def restore(archive: Path, database: Path) -> None:
    schema = (archive / "schema.sqlite.sql").read_bytes().decode("utf-8")
    payload = archive / SQLITE_PAYLOAD
    native = payload.exists()
    os.close(os.open(database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True)) as (
            connection
        ):
            if native:
                connection.execute(
                    "ATTACH DATABASE ? AS payload", (payload.resolve().as_uri() + "?mode=ro",)
                )
                if connection.execute("PRAGMA payload.application_id").fetchone() != (
                    SQLITE_PAYLOAD_ID,
                ):
                    raise sqlite3.DatabaseError("not a parbaked SQLite row payload")
            connection.executescript("PRAGMA foreign_keys = OFF; BEGIN;\n" + schema)
            tables = [
                name
                for (name,) in connection.execute(
                    "SELECT name FROM main.sqlite_master WHERE type = 'table' "
                    "AND name NOT GLOB 'sqlite_*' ORDER BY name"
                )
            ]
            if native:
                for table in tables:
                    _restore_table(connection, archive, table, None)
                _restore_sequences(connection)
            else:
                with closing(sqlite3.connect(":memory:")) as staging:
                    uuid_columns = _CsvUuidColumns(connection, staging, archive, tables)
                    for table in tables:
                        _restore_table(connection, archive, table, uuid_columns)
            violation = connection.execute("PRAGMA foreign_key_check").fetchone()
            if violation is not None:
                raise sqlite3.IntegrityError(f"foreign key violation in table {violation[0]!r}")
            connection.commit()
    except Exception:
        database.unlink()
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, help="path to a new SQLite database")
    args = parser.parse_args()
    try:
        restore(Path(__file__).resolve().parent, args.database)
    except (OSError, sqlite3.Error, csv.Error, StopIteration, ValueError) as exc:
        parser.exit(1, f"SQLite restore failed: {exc}\n")
