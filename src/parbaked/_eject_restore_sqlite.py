"""Restore an eject archive into a new SQLite database."""

import argparse
import csv
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

SQLITE_PAYLOAD = Path("data/restore.sqlite3")
SQLITE_PAYLOAD_ID = 0x5042454A
_UUID_COLUMNS = {"users": {"id"}, "_parbaked_invites": {"used_by_user_id"}}
_UUIDRules = dict[str, set[tuple[str, ...]]]


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _decode_csv_cell(cell: str, *, uuid_column: bool) -> str | None:
    if cell == r"\N":
        return None
    if uuid_column:
        try:
            return UUID(cell).hex
        except ValueError:
            pass
    return cell


def _csv_uuid_columns(connection: sqlite3.Connection, tables: list[str]) -> dict[str, _UUIDRules]:
    columns = {table: {name: {()} for name in names} for table, names in _UUID_COLUMNS.items()}
    primary_keys = {
        table.casefold(): [
            name.casefold()
            for (name,) in connection.execute(
                "SELECT name FROM pragma_table_info(?, 'main') WHERE pk > 0 ORDER BY pk", (table,)
            )
        ]
        for table in tables
    }
    references = []
    for table in tables:
        group_columns: dict[int, list[str]] = {}
        table_references = []
        for fk_id, seq, parent, child_col, parent_col in connection.execute(
            'SELECT id, seq, "table", "from", "to" FROM pragma_foreign_key_list(?, \'main\')',
            (table,),
        ):
            child_col = child_col.casefold()
            group_columns.setdefault(fk_id, []).append(child_col)
            parent = parent.casefold()
            if parent_col is None:
                key = primary_keys.get(parent, [])
                if seq >= len(key):
                    continue
                parent_col = key[seq]
            table_references.append((fk_id, child_col, parent, parent_col.casefold()))
        references.extend(
            (table.casefold(), child_col, parent, parent_col, tuple(group_columns[fk_id]))
            for fk_id, child_col, parent, parent_col in table_references
        )
    changed = True
    while changed:
        changed = False
        for child, child_col, parent, parent_col, group in references:
            parent_rules = columns.get(parent, {}).get(parent_col)
            if parent_rules is not None:
                # An inbound reference must see a canonical target even when its
                # target row's own outgoing composite reference is inactive.
                parent_rules.add(())
                rules = columns.setdefault(child, {}).setdefault(child_col, set())
                if group not in rules:
                    rules.add(group)
                    changed = True
    return columns


def _decode_csv_row(header: list[str], row: list[str], rules: _UUIDRules) -> list[str | None]:
    cells = dict(zip(header, row, strict=True))
    return [
        _decode_csv_cell(
            cell,
            uuid_column=any(
                all(cells.get(member, r"\N") != r"\N" for member in group)
                for group in rules.get(column, ())
            ),
        )
        for column, cell in zip(header, row, strict=True)
    ]


def _restore_table(
    connection: sqlite3.Connection,
    archive: Path,
    table: str,
    csv_uuid_columns: _UUIDRules | None,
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
                (_decode_csv_row(folded_header, row, csv_uuid_columns) for row in rows),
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
            uuid_columns = {} if native else _csv_uuid_columns(connection, tables)
            for table in tables:
                _restore_table(
                    connection,
                    archive,
                    table,
                    None if native else uuid_columns.get(table.casefold(), {}),
                )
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
