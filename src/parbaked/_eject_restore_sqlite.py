"""Restore an eject archive into a new SQLite database."""

import argparse
import csv
import sqlite3
from contextlib import closing
from pathlib import Path


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def restore(archive: Path, database: Path) -> None:
    schema = (archive / "schema.sqlite.sql").read_bytes().decode("utf-8")
    database.touch(exist_ok=False)
    try:
        with closing(sqlite3.connect(database)) as connection:
            connection.executescript("PRAGMA foreign_keys = OFF; BEGIN;\n" + schema)
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT GLOB 'sqlite_*' ORDER BY name"
            ).fetchall()
            for (table,) in tables:
                with (archive / "data" / f"{table}.csv").open(
                    encoding="utf-8", newline=""
                ) as source:
                    rows = csv.reader(source)
                    header = next(rows)
                    columns = ", ".join(map(_identifier, header))
                    placeholders = ", ".join("?" for _ in header)
                    connection.executemany(
                        f"INSERT INTO {_identifier(table)} ({columns}) VALUES ({placeholders})",
                        ([None if cell == r"\N" else cell for cell in row] for row in rows),
                    )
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
