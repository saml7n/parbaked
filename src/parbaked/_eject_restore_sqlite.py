"""Restore an eject archive into a new SQLite database."""

import argparse
import csv
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

SQLITE_PAYLOAD = Path("data/restore.sqlite3")
SQLITE_PAYLOAD_ID = 0x5042454A
_UUID_COLUMNS = {"users": {"id"}, "_parbaked_invites": {"used_by_user_id"}}
_NULL_MARKER = r"\N"
_EXPORTED_UUID_COLUMNS: dict[str, list[str]] = {}


class _ForeignKey(NamedTuple):
    table: str
    columns: tuple[str, ...]
    parent: str
    parent_columns: tuple[str, ...]


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _decode_csv_cell(cell: str, *, uuid_column: bool) -> str | None:
    if cell == _NULL_MARKER:
        return None
    if uuid_column:
        try:
            return UUID(cell).hex
        except ValueError:
            pass
    return cell


class _CsvUuidColumns:
    def __init__(self, connection: sqlite3.Connection, archive: Path, tables: list[str]) -> None:
        self.archive = archive
        self.table_names = {table.casefold(): table for table in tables}
        self.declared = {
            table.casefold(): set(map(str.casefold, names))
            for table, names in _EXPORTED_UUID_COLUMNS.items()
        }
        for table, names in _UUID_COLUMNS.items():
            self.declared.setdefault(table, set()).update(names)
        self.indexes: dict[
            tuple[str, tuple[str, ...]], dict[tuple[str, ...], list[dict[str, str]]]
        ] = {}
        primary_keys = {
            table.casefold(): [
                column.casefold()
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

    def _matching_rows(self, fk: _ForeignKey, key: tuple[str, ...]) -> list[dict[str, str]]:
        target = (fk.parent, fk.parent_columns)
        if target not in self.indexes:
            index: dict[tuple[str, ...], list[dict[str, str]]] = {}
            filename = self.table_names[fk.parent]
            with (self.archive / "data" / f"{filename}.csv").open(
                encoding="utf-8", newline=""
            ) as source:
                rows = csv.reader(source)
                header = [name.casefold() for name in next(rows)]
                for values in rows:
                    row = dict(zip(header, values, strict=True))
                    parent_key = tuple(row.get(col, _NULL_MARKER) for col in fk.parent_columns)
                    if _NULL_MARKER not in parent_key:
                        index.setdefault(parent_key, []).append(row)
            self.indexes[target] = index
        return self.indexes[target].get(key, [])

    def _is_uuid(self, table: str, column: str, row: dict[str, str]) -> bool:
        pending = [(table, column, row)]
        seen = set()
        while pending:
            table, column, row = pending.pop()
            if column in self.declared.get(table, ()):
                return True
            cell = (table, column, id(row))
            if cell in seen:
                continue
            seen.add(cell)
            for fk, parent_col in self.references.get((table, column), ()):
                key = tuple(row.get(col, _NULL_MARKER) for col in fk.columns)
                if _NULL_MARKER in key:
                    continue
                if parent_col in self.declared.get(fk.parent, ()):
                    return True
                # A TEXT target is UUID-linked only if the matching row has an
                # active reference of its own, not because the schema permits one.
                pending.extend(
                    (fk.parent, parent_col, parent) for parent in self._matching_rows(fk, key)
                )
        return False

    def decode(self, table: str, header: list[str], values: list[str]) -> list[str | None]:
        row = dict(zip(header, values, strict=True))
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
            parent = parent.casefold()
            if parent_col is None:
                key = primary_keys.get(parent, [])
                parent_col = key[seq] if seq < len(key) else None
            groups.setdefault((fk_id, parent), []).append((seq, child_col.casefold(), parent_col))
        for (_, parent), group in groups.items():
            ordered = sorted(group)
            parent_columns = tuple(col.casefold() for _, _, col in ordered if col is not None)
            if len(parent_columns) == len(ordered):
                references.append(
                    _ForeignKey(
                        table.casefold(),
                        tuple(col for _, col, _ in ordered),
                        parent,
                        parent_columns,
                    )
                )
    return references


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
            rows = csv.reader(source)
            header = next(rows)
            folded_header = [column.casefold() for column in header]
            columns = ", ".join(map(_identifier, header))
            placeholders = ", ".join("?" for _ in header)
            connection.executemany(
                f"INSERT INTO main.{name} ({columns}) VALUES ({placeholders})",
                (csv_uuid_columns.decode(table.casefold(), folded_header, row) for row in rows),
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
            uuid_columns = None if native else _CsvUuidColumns(connection, archive, tables)
            for table in tables:
                _restore_table(connection, archive, table, uuid_columns)
            if native:
                _restore_sequences(connection)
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
