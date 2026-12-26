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


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _decode_csv_cell(cell: str, *, uuid_column: bool) -> str | None:
    if cell == r"\N":
        return None
    return UUID(cell).hex if uuid_column else cell


def _restore_table(connection: sqlite3.Connection, archive: Path, table: str, native: bool) -> None:
    name = _identifier(table)
    if native:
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
            columns = ", ".join(map(_identifier, header))
            placeholders = ", ".join("?" for _ in header)
            connection.executemany(
                f"INSERT INTO main.{name} ({columns}) VALUES ({placeholders})",
                (
                    [
                        _decode_csv_cell(cell, uuid_column=column in _UUID_COLUMNS.get(table, ()))
                        for column, cell in zip(header, row, strict=True)
                    ]
                    for row in rows
                ),
            )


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
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT GLOB 'sqlite_*' ORDER BY name"
            ).fetchall()
            for (table,) in tables:
                _restore_table(connection, archive, table, native)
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
