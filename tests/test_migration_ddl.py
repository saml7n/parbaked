import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import Connection
from sqlmodel import Session

from parbaked import migrations
from parbaked.auth.models import SchemaVersion
from parbaked.migrations import LATEST_VERSION, apply_migrations


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.parametrize(
    "autocommit",
    [
        pytest.param(None, id="legacy"),
        pytest.param(
            True,
            id="autocommit",
            marks=pytest.mark.skipif(
                not hasattr(sqlite3, "LEGACY_TRANSACTION_CONTROL"), reason="requires Python 3.12"
            ),
        ),
        pytest.param(
            False,
            id="pep249",
            marks=pytest.mark.skipif(
                not hasattr(sqlite3, "LEGACY_TRANSACTION_CONTROL"), reason="requires Python 3.12"
            ),
        ),
    ],
)
def test_failed_ddl_migration_rolls_back_and_can_retry(
    tmp_path: Path, monkeypatch, autocommit: bool | None
) -> None:
    connect_args = {} if autocommit is None else {"autocommit": autocommit}
    engine = create_engine(f"sqlite:///{tmp_path / 'ddl.db'}", connect_args=connect_args)
    apply_migrations(engine)
    version = LATEST_VERSION()
    failing = True

    def migration(conn: Connection) -> None:
        conn.exec_driver_sql("CREATE TABLE example (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("ALTER TABLE users ADD COLUMN example TEXT")
        if failing:
            raise RuntimeError("failed after DDL")

    monkeypatch.setattr(migrations, "MIGRATIONS", [*migrations.MIGRATIONS, migration])
    with pytest.raises(RuntimeError, match="failed after DDL"):
        apply_migrations(engine)

    assert not inspect(engine).has_table("example")
    assert "example" not in {c["name"] for c in inspect(engine).get_columns("users")}
    with Session(engine) as session:
        assert session.get(SchemaVersion, 1).version == version

    failing = False
    result = apply_migrations(engine)
    assert (result.from_version, result.to_version, result.applied) == (version, version + 1, 1)
    assert inspect(engine).has_table("example")
    assert "example" in {c["name"] for c in inspect(engine).get_columns("users")}
