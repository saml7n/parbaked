"""Restore an eject archive into a new SQLite database."""

import argparse
import csv
import os
import sqlite3
from contextlib import closing
from pathlib import Path

SQLITE_PAYLOAD = Path("data/restore.sqlite3")


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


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
                ([None if cell == r"\N" else cell for cell in row] for row in rows),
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
    except (OSError, sqlite3.Error, csv.Error, StopIteration) as exc:
        parser.exit(1, f"SQLite restore failed: {exc}\n")
