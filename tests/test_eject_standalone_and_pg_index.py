"""Standalone eject surfaces and PostgreSQL idempotency constraints."""

import ast
import csv
import json
import os
import sqlite3
import subprocess
import sys
import tomllib
from contextlib import closing
from importlib import import_module
from pathlib import Path
from uuid import UUID, uuid4

import bcrypt
import pytest
from sqlalchemy import (
    CHAR,
    CheckConstraint,
    Column,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import registry
from sqlalchemy.types import TypeDecorator
from sqlmodel import Session, SQLModel, create_engine
from typer.testing import CliRunner

from parbaked.auth.models import User, UserStatus
from parbaked.cli.main import app as cli_app
from parbaked.eject import eject
from parbaked.exceptions import EjectError
from parbaked.mcp.server import tool_eject
from parbaked.migrations._009_jobs_idem_unique import up as migrate_job_index
from parbaked.queue import JobRecord

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'source.db'}")
    (tmp_path / "parbaked.toml").write_text('app_name = "export-test"\n')
    previous_tables = set(SQLModel.metadata.tables)
    yield tmp_path
    for table in set(SQLModel.metadata.tables) - previous_tables:
        SQLModel.metadata.remove(SQLModel.metadata.tables[table])
    for name in ("models", "models.note"):
        sys.modules.pop(name, None)


def test_postgres_export_has_partial_unique_job_index(project: Path) -> None:
    out = eject(project / "default")
    ddl = (out / "schema.postgres.sql").read_text()
    statement = (
        "CREATE UNIQUE INDEX idx_jobs_idem_unique "
        "ON _parbaked_jobs (function_ref, idempotency_key) "
        "WHERE idempotency_key IS NOT NULL AND status IN ('pending', 'running', 'done');"
    )
    assert ddl.count(statement) == 1
    assert ddl.index("CREATE TABLE _parbaked_jobs") < ddl.index(statement)
    assert "COLLATE NOCASE" not in ddl
    assert not (out / "main.py").exists()
    assert not (out / "requirements.txt").exists()
    assert "parbaked.runtime:create_app" in (out / "Dockerfile").read_text()


@pytest.mark.parametrize("standalone", [False, True], ids=["default", "standalone"])
def test_sqlite_eject_round_trip_preserves_consumer_constraints(
    project: Path, standalone: bool
) -> None:
    Table(
        "product",
        SQLModel.metadata,
        Column("catalog_id", Integer, primary_key=True),
        Column("product_id", Integer, primary_key=True),
    )
    Table("category", SQLModel.metadata, Column("id", Integer, primary_key=True))
    Table(
        "stock",
        SQLModel.metadata,
        Column("id", Integer, primary_key=True),
        Column("catalog_id", Integer, nullable=False),
        Column("product_id", Integer, nullable=False),
        Column(
            "category_id",
            Integer,
            ForeignKey("category.id", ondelete="SET NULL", onupdate="RESTRICT"),
        ),
        Column("quantity", Integer, nullable=False),
        Column("label", String, CheckConstraint("label <> 'not\tallowed'"), nullable=False),
        Column(
            "state",
            Enum("ready", "held", native_enum=False, create_constraint=True),
            nullable=False,
        ),
        Column("owner_id", String, ForeignKey("users.id", ondelete="CASCADE")),
        CheckConstraint("quantity > 0", name="positive_quantity"),
        ForeignKeyConstraint(
            ["catalog_id", "product_id"],
            ["product.catalog_id", "product.product_id"],
            ondelete="CASCADE",
            onupdate="CASCADE",
            name="stock_product",
        ),
    )
    eject(project / "bootstrap")
    with sqlite3.connect(project / "source.db") as source:
        source.execute("PRAGMA foreign_keys = ON")
        source.execute("INSERT INTO product VALUES (1, 2)")
        source.execute("INSERT INTO category VALUES (3)")
        source.execute("INSERT INTO stock VALUES (4, 1, 2, 3, 5, 'not    allowed', 'ready', NULL)")

    out = eject(project / "export", standalone=standalone)
    ddl = (out / "schema.sqlite.sql").read_text()
    assert (out / "schema.sql").read_text() == ddl
    assert (out / "main.py").exists() is standalone
    with sqlite3.connect(project / "restored.db") as restored:
        restored.execute("PRAGMA foreign_keys = ON")
        restored.executescript(ddl)
        for table in ("product", "category", "stock"):
            with (out / f"data/{table}.csv").open(newline="") as rows:
                reader = csv.reader(rows)
                placeholders = ", ".join("?" for _ in next(reader))
                restored.executemany(
                    f"INSERT INTO {table} VALUES ({placeholders})",
                    ([None if cell == r"\N" else cell for cell in row] for row in reader),
                )

        assert restored.execute("PRAGMA foreign_key_check").fetchall() == []
        assert restored.execute("SELECT * FROM stock").fetchall() == [
            (4, 1, 2, 3, 5, "not    allowed", "ready", None)
        ]
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
            restored.execute("UPDATE stock SET product_id = 10")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
            restored.execute("UPDATE stock SET owner_id = 'missing'")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
            restored.execute("UPDATE category SET id = 10")
        for statement, value in (
            ("UPDATE stock SET quantity = ?", 0),
            ("UPDATE stock SET label = ?", "not\tallowed"),
            ("UPDATE stock SET state = ?", "unknown"),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                restored.execute(statement, (value,))

        restored.execute("UPDATE product SET catalog_id = 10, product_id = 11")
        assert restored.execute("SELECT catalog_id, product_id FROM stock").fetchall() == [(10, 11)]
        restored.execute("DELETE FROM category")
        assert restored.execute("SELECT category_id FROM stock").fetchall() == [(None,)]
        restored.execute("DELETE FROM product")
        assert restored.execute("SELECT id FROM stock").fetchall() == []


@pytest.mark.parametrize("standalone", [False, True], ids=["default", "standalone"])
def test_sqlite_eject_preserves_conditional_checks_on_enum_tables(
    project: Path, standalone: bool
) -> None:
    Table(
        "rating",
        SQLModel.metadata,
        Column("id", Integer, primary_key=True),
        Column("score", Integer, nullable=False),
        Column(
            "state",
            Enum("ready", "held", native_enum=False, create_constraint=True),
            nullable=False,
        ),
        CheckConstraint("score > 0", name="postgres_score").ddl_if(dialect="postgresql"),
        CheckConstraint("score < -1", name="disabled_score").ddl_if(
            callable_=lambda ddl, target, bind, *, state, **kw: state, state=False
        ),
    )
    eject(project / "bootstrap")
    with sqlite3.connect(project / "source.db") as source:
        source.execute("INSERT INTO rating VALUES (1, -1, 'ready')")

    out = eject(project / "export", standalone=standalone)
    assert (
        "CONSTRAINT postgres_score CHECK (score > 0)" in (out / "schema.postgres.sql").read_text()
    )
    ddl = (out / "schema.sqlite.sql").read_text()
    assert (out / "schema.sql").read_text() == ddl
    assert "postgres_score" not in ddl
    assert "disabled_score" not in ddl
    with sqlite3.connect(project / "restored.db") as restored:
        restored.executescript(ddl)
        with (out / "data/rating.csv").open(newline="") as rows:
            reader = csv.reader(rows)
            next(reader)
            restored.executemany("INSERT INTO rating VALUES (?, ?, ?)", reader)
        assert restored.execute("SELECT * FROM rating").fetchall() == [(1, -1, "ready")]
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            restored.execute("UPDATE rating SET state = 'unknown'")


@pytest.mark.parametrize("standalone", [False, True], ids=["default", "standalone"])
@pytest.mark.parametrize("fallback", [False, True], ids=["native", "csv"])
def test_sqlite_restore_decodes_null_before_checking_constraints(
    project: Path, standalone: bool, fallback: bool
) -> None:
    Table(
        "short note",
        SQLModel.metadata,
        Column("id", Integer, primary_key=True),
        Column("note", String, CheckConstraint("length(note) <= 1")),
    )
    Table(
        "bookmark",
        SQLModel.metadata,
        Column("owner", String, ForeignKey("users.id"), primary_key=True),
        Column("label", String),
    )
    Table(
        "bookmark_tags",
        SQLModel.metadata,
        Column("owner", String, ForeignKey("bookmark.owner"), primary_key=True),
    )
    eject(project / "bootstrap")
    with sqlite3.connect(project / "source.db") as source:
        source.execute("INSERT INTO \"short note\" VALUES (1, NULL), (2, '')")

    uid = uuid4()
    engine = create_engine(f"sqlite:///{project / 'source.db'}")
    with Session(engine) as session:
        session.add(
            User(id=uid, email="fallback@example.com", name="Fallback", password_hash="test")
        )
        session.commit()
    engine.dispose()

    with closing(sqlite3.connect(project / "source.db")) as source, source:
        source.execute("INSERT INTO bookmark VALUES (?, ?)", (uid.hex, str(uid)))
        source.execute("INSERT INTO bookmark_tags VALUES (?)", (uid.hex,))

    out = eject(project / "export", standalone=standalone)
    if fallback:
        (out / "data/restore.sqlite3").unlink()
        (out / "data/bookmark.csv").write_text(f"owner,label\n{uid},{uid}\n", encoding="utf-8")
        (out / "data/bookmark_tags.csv").write_text(f"owner\n{uid}\n", encoding="utf-8")
    database = project / "restored.db"
    assert "python restore_sqlite.py restored.db" in (out / "MANIFEST.md").read_text()
    command = [sys.executable, "-I", str(out / "restore_sqlite.py"), str(database)]
    proc = subprocess.run(command, cwd=project, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    refused = subprocess.run(command, cwd=project, capture_output=True, text=True)
    assert refused.returncode == 1
    assert "SQLite restore failed:" in refused.stderr
    engine = create_engine(f"sqlite:///{database}")
    with Session(engine) as session:
        assert session.get(User, uid) is not None
    engine.dispose()
    with sqlite3.connect(database) as restored:
        assert restored.execute("SELECT owner, label FROM bookmark").fetchall() == [
            (uid.hex, str(uid))
        ]
        assert restored.execute("SELECT owner FROM bookmark_tags").fetchall() == [(uid.hex,)]
        assert restored.execute('SELECT * FROM "short note" ORDER BY id').fetchall() == [
            (1, None),
            (2, ""),
        ]
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            restored.execute('UPDATE "short note" SET note = ?', ("ab",))


@pytest.mark.parametrize("standalone", [False, True], ids=["default", "standalone"])
def test_sqlite_eject_restores_rows_with_unmigrated_model_checks(
    project: Path, standalone: bool
) -> None:
    eject(project / "bootstrap")
    with sqlite3.connect(project / "source.db") as source:
        source.execute(
            "CREATE TABLE inventory (id INTEGER PRIMARY KEY, quantity INTEGER NOT NULL, "
            "CONSTRAINT quantity_limit CHECK (\nquantity <= 100\n))"
        )
        source.execute("INSERT INTO inventory VALUES (1, 0)")
    Table(
        "inventory",
        SQLModel.metadata,
        Column("id", Integer, primary_key=True),
        Column("quantity", Integer, nullable=False),
        CheckConstraint("quantity > 0", name="positive_quantity"),
    )

    out = eject(project / "export", standalone=standalone)
    ddl = (out / "schema.sqlite.sql").read_text()
    assert (out / "schema.sql").read_text() == ddl
    assert "positive_quantity" not in ddl
    assert "CONSTRAINT quantity_limit CHECK (\nquantity <= 100\n)" in ddl
    database = project / "restored.db"
    proc = subprocess.run(
        [sys.executable, "-I", "restore_sqlite.py", str(database)],
        cwd=out,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    with sqlite3.connect(database) as restored:
        assert restored.execute("SELECT * FROM inventory").fetchall() == [(1, 0)]
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            restored.execute("UPDATE inventory SET quantity = 101")


@pytest.mark.parametrize("standalone", [False, True], ids=["default", "standalone"])
def test_sqlite_restore_preserves_native_rows_in_a_private_db(
    project: Path, standalone: bool
) -> None:
    Table(
        "ledger",
        SQLModel.metadata,
        Column("id", Integer, primary_key=True),
        Column("val", String),
    )
    Table("empty", SQLModel.metadata, Column("id", Integer, primary_key=True))
    eject(project / "bootstrap")
    source_path = project / "source.db"
    source_engine = create_engine(f"sqlite:///{source_path}")
    uid = uuid4()
    with Session(source_engine) as session:
        session.add(User(id=uid, email="restore@example.com", name="Restore", password_hash="test"))
        session.commit()
    source_engine.dispose()
    rows = [
        (1, "+123", "required", 7, b"\x00\xff"),
        (2, "'+123", "required", 8, 1.25),
        (3, r"\N", "required", 9, None),
    ]
    with closing(sqlite3.connect(source_path)) as source, source:
        source.execute("DROP TABLE ledger")
        source.execute(
            "CREATE TABLE ledger (id INTEGER PRIMARY KEY, "
            "val TEXT CHECK (id != 1 OR substr(val, 1, 1) = '+'), "
            "required TEXT NOT NULL, live_default INTEGER DEFAULT 99, extra, "
            "generated TEXT GENERATED ALWAYS AS (upper(required)) STORED)"
        )
        source.executemany(
            "INSERT INTO ledger (id, val, required, live_default, extra) VALUES (?, ?, ?, ?, ?)",
            rows,
        )

    out = eject(project / "export", standalone=standalone)
    payload = out / "data/restore.sqlite3"
    with (out / "data/ledger.csv").open(newline="") as stream:
        assert list(csv.reader(stream)) == [
            ["id", "val"],
            ["1", "'+123"],
            ["2", "'+123"],
            ["3", r"\N"],
        ]
    database = project / "restored #1.db"
    command = [sys.executable, "-I", "restore_sqlite.py", str(database)]
    proc = subprocess.run(command, cwd=out, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    if os.name == "posix":
        assert database.stat().st_mode & 0o777 == 0o600
        assert payload.stat().st_mode & 0o777 == 0o600
    refused = subprocess.run(command, cwd=out, capture_output=True, text=True)
    assert refused.returncode == 1
    assert "File exists" in refused.stderr
    restored_engine = create_engine(f"sqlite:///{database}")
    with Session(restored_engine) as session:
        account = session.get(User, uid)
        assert account is not None
        assert account.email == "restore@example.com"
    restored_engine.dispose()
    with closing(sqlite3.connect(database)) as restored:
        assert restored.execute("SELECT * FROM ledger ORDER BY id").fetchall() == [
            (*row, "REQUIRED") for row in rows
        ]
        assert restored.execute("SELECT * FROM empty").fetchall() == []
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            restored.execute("UPDATE ledger SET val = 'wrong' WHERE id = 1")

    payload.write_bytes(b"not a SQLite database")
    invalid = project / "invalid.db"
    failed = subprocess.run([*command[:-1], str(invalid)], cwd=out, capture_output=True, text=True)
    assert failed.returncode == 1
    assert "file is not a database" in failed.stderr
    assert not invalid.exists()


def test_re_eject_does_not_replace_an_unrelated_sqlite_payload(project: Path) -> None:
    out = eject(project / "export")
    payload = out / "data/restore.sqlite3"
    payload.unlink()
    with closing(sqlite3.connect(payload)) as unrelated, unrelated:
        unrelated.execute("CREATE TABLE unrelated (value TEXT)")
        unrelated.execute("INSERT INTO unrelated VALUES ('keep me')")
    original = payload.read_bytes()
    with pytest.raises(EjectError, match="refusing to overwrite unrelated file"):
        eject(out, force=True)
    assert payload.read_bytes() == original


@pytest.mark.parametrize("standalone", [False, True], ids=["default", "standalone"])
def test_sqlite_csv_restore_preserves_partly_null_composite_keys(
    project: Path, standalone: bool
) -> None:
    Table(
        "collection",
        SQLModel.metadata,
        Column("owner", String, ForeignKey("users.id"), nullable=False),
        Column("label", String, nullable=False),
        UniqueConstraint("owner", "label"),
    )
    Table(
        "entry",
        SQLModel.metadata,
        Column("id", Integer, primary_key=True),
        Column("owner", String),
        Column("label", String),
        ForeignKeyConstraint(["owner", "label"], ["collection.owner", "collection.label"]),
    )
    eject(project / "bootstrap")
    uid = uuid4()
    engine = create_engine(f"sqlite:///{project / 'source.db'}")
    with Session(engine) as session:
        session.add(
            User(id=uid, email="composite@example.com", name="Composite", password_hash="test")
        )
        session.commit()
    engine.dispose()
    rows = [(1, "not a UUID", None), (2, str(uid), None), (3, uid.hex, "linked")]
    with closing(sqlite3.connect(project / "source.db")) as source, source:
        source.execute("PRAGMA foreign_keys = ON")
        source.execute("INSERT INTO collection VALUES (?, 'linked')", (uid.hex,))
        source.executemany("INSERT INTO entry VALUES (?, ?, ?)", rows)

    out = eject(project / "export", standalone=standalone)
    (out / "data/restore.sqlite3").unlink()
    with (out / "data/collection.csv").open("w", newline="", encoding="utf-8") as stream:
        csv.writer(stream).writerows([("owner", "label"), (str(uid), "linked")])
    with (out / "data/entry.csv").open("w", newline="", encoding="utf-8") as stream:
        csv.writer(stream).writerows(
            [
                ("id", "owner", "label"),
                (1, "not a UUID", r"\N"),
                (2, str(uid), r"\N"),
                (3, str(uid), "linked"),
            ]
        )
    database = project / "restored.db"
    command = [sys.executable, "-I", "restore_sqlite.py", str(database)]
    proc = subprocess.run(command, cwd=out, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    with closing(sqlite3.connect(database)) as restored:
        assert restored.execute("SELECT * FROM entry ORDER BY id").fetchall() == rows

    (out / "data/entry.csv").write_text("id,owner,label\n4,not a UUID,linked\n", encoding="utf-8")
    database.unlink()
    proc = subprocess.run(command, cwd=out, capture_output=True, text=True)
    assert proc.returncode == 1
    assert "foreign key violation in table 'entry'" in proc.stderr
    assert not database.exists()


@pytest.mark.parametrize("standalone", [False, True], ids=["default", "standalone"])
def test_sqlite_csv_restore_normalizes_partly_null_parent_key(
    project: Path, standalone: bool
) -> None:
    Table(
        "collection",
        SQLModel.metadata,
        Column("owner", Uuid, ForeignKey("users.id"), primary_key=True),
        Column("label", String, primary_key=True),
    )
    posts = Table(
        "posts",
        SQLModel.metadata,
        Column("owner", Uuid, primary_key=True),
        Column("label", String),
        ForeignKeyConstraint(["owner", "label"], ["collection.owner", "collection.label"]),
    )
    Table(
        "replies",
        SQLModel.metadata,
        Column("id", Integer, primary_key=True),
        Column("owner", Uuid, ForeignKey("posts.owner"), nullable=False),
    )
    eject(project / "bootstrap")
    uid = uuid4()
    with closing(sqlite3.connect(project / "source.db")) as source, source:
        source.execute("PRAGMA foreign_keys = ON")
        source.execute("INSERT INTO posts VALUES (?, NULL)", (uid.hex,))
        source.execute("INSERT INTO replies VALUES (1, ?)", (uid.hex,))

    out = eject(project / "export", standalone=standalone)
    (out / "data/restore.sqlite3").unlink()
    with (out / "data/posts.csv").open(newline="", encoding="utf-8") as stream:
        assert next(csv.DictReader(stream)) == {"owner": str(uid), "label": r"\N"}
    database = project / "restored.db"
    proc = subprocess.run(
        [sys.executable, "-I", "restore_sqlite.py", str(database)],
        cwd=out,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    with closing(sqlite3.connect(database)) as restored:
        assert restored.execute("PRAGMA foreign_key_check").fetchall() == []
        assert restored.execute("SELECT owner FROM replies").fetchall() == [(uid.hex,)]

    class Post:
        pass

    mapper = registry()
    mapper.map_imperatively(Post, posts)
    engine = create_engine(f"sqlite:///{database}")
    try:
        with Session(engine) as session:
            post = session.get(Post, uid)
            assert post is not None
            assert post.owner == uid
            assert post.label is None
    finally:
        engine.dispose()
        mapper.dispose()


@pytest.mark.parametrize("standalone", [False, True], ids=["default", "standalone"])
def test_sqlite_csv_restore_keeps_distinct_uuid_shaped_text_keys(
    project: Path, standalone: bool
) -> None:
    Table(
        "collection",
        SQLModel.metadata,
        Column("owner", Uuid, ForeignKey("users.id"), primary_key=True),
        Column("label", String, primary_key=True),
    )
    Table(
        "notes",
        SQLModel.metadata,
        Column("owner", Text, primary_key=True),
        Column("label", String),
        Column("text_code", CHAR(32)),
        ForeignKeyConstraint(["owner", "label"], ["collection.owner", "collection.label"]),
    )
    Table(
        "replies",
        SQLModel.metadata,
        Column("id", Integer, primary_key=True),
        Column("owner", Text, ForeignKey("notes.owner"), nullable=False),
    )
    eject(project / "bootstrap")
    uid = uuid4()
    keys = [str(uid), uid.hex]
    with closing(sqlite3.connect(project / "source.db")) as source, source:
        source.execute("PRAGMA foreign_keys = ON")
        source.executemany("INSERT INTO notes VALUES (?, NULL, ?)", [(key, key) for key in keys])
        source.executemany("INSERT INTO replies VALUES (?, ?)", enumerate(keys, start=1))

    out = eject(project / "export", standalone=standalone)
    (out / "data/restore.sqlite3").unlink()
    database = project / "restored.db"
    proc = subprocess.run(
        [sys.executable, "-I", "restore_sqlite.py", str(database)],
        cwd=out,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    with closing(sqlite3.connect(database)) as restored:
        assert restored.execute(
            "SELECT owner, label, text_code FROM notes ORDER BY owner"
        ).fetchall() == [(key, None, key) for key in sorted(keys)]
        assert restored.execute("SELECT owner FROM replies ORDER BY id").fetchall() == [
            (key,) for key in keys
        ]
        assert restored.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("standalone", [False, True], ids=["default", "standalone"])
@pytest.mark.parametrize("matching", ["collation", "affinity"])
def test_sqlite_csv_restore_matches_uuid_chains_like_sqlite(
    project: Path, standalone: bool, matching: str
) -> None:
    collation = matching == "collation"
    collection = Table(
        "collection",
        SQLModel.metadata,
        Column("owner", Text(collation="NOCASE" if collation else None), ForeignKey("users.id")),
        Column("label", Integer, nullable=False),
    )
    Index("ix_collection_key", collection.c.owner, collection.c.label, unique=True)
    Table(
        "replies",
        SQLModel.metadata,
        Column("owner", Text),
        Column("label", Text),
        ForeignKeyConstraint(["owner", "label"], ["collection.owner", "collection.label"]),
    )
    eject(project / "bootstrap")
    uid = UUID("abcdef12-1234-4321-8000-abcdef123456")
    engine = create_engine(f"sqlite:///{project / 'source.db'}")
    with Session(engine) as session:
        session.add(User(id=uid, email="chain@example.com", name="Chain", password_hash="test"))
        session.commit()
    engine.dispose()
    child_key = (uid.hex.upper(), "1") if collation else (uid.hex, "01")
    with closing(sqlite3.connect(project / "source.db")) as source, source:
        source.execute("PRAGMA foreign_keys = ON")
        source.execute("INSERT INTO collection VALUES (?, 1)", (uid.hex,))
        source.execute("INSERT INTO replies VALUES (?, ?)", child_key)

    out = eject(project / "export", standalone=standalone)
    (out / "data/restore.sqlite3").unlink()
    for table, values in (
        ("collection", (str(uid), "1")),
        ("replies", (str(uid).upper() if collation else str(uid), child_key[1])),
    ):
        with (out / f"data/{table}.csv").open("w", newline="", encoding="utf-8") as stream:
            csv.writer(stream).writerows([("owner", "label"), values])
    database = project / "restored.db"
    run_with_foreign_keys_enabled = """
import runpy
import sqlite3

connect = sqlite3.connect

class StagingConnection(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        if sql.startswith("SELECT") and 'FROM "collection"' in sql:
            plan = super().execute("EXPLAIN QUERY PLAN " + sql, parameters).fetchall()
            assert any(
                "SEARCH" in step[3] and "_parbaked_csv_fk_" in step[3] for step in plan
            ), plan
            print("Indexed staging lookup")
        return super().execute(sql, parameters)

def connect_with_fk_check(database, **kwargs):
    if database == ":memory:":
        kwargs["factory"] = StagingConnection
    connection = connect(database, **kwargs)
    connection.execute("PRAGMA foreign_keys = ON")
    assert connection.execute("PRAGMA foreign_keys").fetchone() == (1,)
    return connection

sqlite3.connect = connect_with_fk_check
runpy.run_path("restore_sqlite.py", run_name="__main__")
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", run_with_foreign_keys_enabled, str(database)],
        cwd=out,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Indexed staging lookup" in proc.stdout
    with closing(sqlite3.connect(database)) as restored:
        assert restored.execute("SELECT owner FROM collection").fetchall() == [(uid.hex,)]
        assert restored.execute("SELECT * FROM replies").fetchall() == [(uid.hex, child_key[1])]
        assert restored.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("standalone", [False, True], ids=["default", "standalone"])
@pytest.mark.parametrize(
    "storage", ["compact", "hyphenated", "mixed", "mixed-uppercase", "postgres-shaped"]
)
def test_sqlite_csv_restore_recognizes_uuid_type_override(
    project: Path, standalone: bool, storage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class TextUuid(TypeDecorator):
        impl = Text
        cache_ok = True

        def process_result_value(self, value, dialect):
            return None if value is None else UUID(value)

    mixed = storage in {"mixed", "mixed-uppercase"}
    widths = "32, 36" if mixed else ("36" if storage == "hyphenated" else "32")
    Table(
        "notes",
        SQLModel.metadata,
        Column("Maße", TextUuid, primary_key=True),
        Column("Masse", Text),
        CheckConstraint(f'length("Maße") IN ({widths})', name="uuid_storage_length"),
    )
    child_table = "middle" if storage == "mixed-uppercase" else "replies"
    Table(
        child_table,
        SQLModel.metadata,
        Column("owner", Text, ForeignKey("notes.Maße")),
    )
    eject(project / "bootstrap")
    uid = UUID("abcdef12-1234-4321-8000-abcdef123456") if storage == "mixed-uppercase" else uuid4()
    stored = str(uid) if storage == "hyphenated" else uid.hex
    keys = [stored, str(uid)] if mixed else [stored]
    if storage == "mixed-uppercase":
        keys[1] = str(uid).upper()
    with closing(sqlite3.connect(project / "source.db")) as source, source:
        source.execute("PRAGMA foreign_keys = ON")
        source.executemany("INSERT INTO notes VALUES (?, ?)", [(key, str(uid)) for key in keys])
        source.executemany(f"INSERT INTO {child_table} VALUES (?)", [(key,) for key in keys])

    if storage == "postgres-shaped":
        eject_module = import_module("parbaked.eject")
        classify = eject_module._uuid_column_formats
        source_formats = eject_module._source_uuid_formats

        class PostgresConnection:
            dialect = postgresql.dialect()

            def __init__(self, connection):
                self.execute = connection.execute

        monkeypatch.setattr(
            eject_module,
            "_uuid_column_formats",
            lambda conn, table, rows: classify(PostgresConnection(conn), table, rows),
        )
        monkeypatch.setattr(
            eject_module,
            "_source_uuid_formats",
            lambda conn, table, columns: source_formats(PostgresConnection(conn), table, columns),
        )

    out = eject(project / "export", standalone=standalone)
    (out / "data/restore.sqlite3").unlink()
    with (out / "data/notes.csv").open(newline="", encoding="utf-8") as stream:
        assert list(csv.DictReader(stream)) == [{"Maße": str(uid), "Masse": str(uid)}] * len(keys)
    database = project / "restored.db"
    proc = subprocess.run(
        [sys.executable, "-I", "restore_sqlite.py", str(database)],
        cwd=out,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    with closing(sqlite3.connect(database)) as restored:
        assert restored.execute("SELECT * FROM notes ORDER BY rowid").fetchall() == [
            (key, str(uid)) for key in keys
        ]
        assert restored.execute(f"SELECT * FROM {child_table} ORDER BY rowid").fetchall() == [
            (key,) for key in keys
        ]
        assert restored.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("standalone", [False, True], ids=["default", "standalone"])
def test_sqlite_native_restore_preserves_autoincrement(project: Path, standalone: bool) -> None:
    for table in ("ticket", "empty_ticket"):
        Table(
            table,
            SQLModel.metadata,
            Column("id", Integer, primary_key=True),
            sqlite_autoincrement=True,
        )
    eject(project / "bootstrap")
    with closing(sqlite3.connect(project / "source.db")) as source, source:
        source.execute("CREATE TABLE ignored (id INTEGER PRIMARY KEY AUTOINCREMENT)")
        source.execute("INSERT INTO ignored VALUES (900)")
        source.execute("INSERT INTO ticket VALUES (1), (100)")
        source.execute("DELETE FROM ticket WHERE id = 100")
        source.execute("INSERT INTO empty_ticket VALUES (200)")
        source.execute("DELETE FROM empty_ticket")

    out = eject(project / "export", standalone=standalone)
    with closing(sqlite3.connect(out / "data/restore.sqlite3")) as payload:
        assert payload.execute(
            "SELECT name, seq FROM sqlite_sequence ORDER BY name"
        ).fetchall() == [("empty_ticket", 200), ("ticket", 100)]
    database = project / "restored.db"
    proc = subprocess.run(
        [sys.executable, "-I", "restore_sqlite.py", str(database)],
        cwd=out,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    with closing(sqlite3.connect(database)) as restored:
        assert restored.execute("SELECT id FROM ticket").fetchall() == [(1,)]
        assert restored.execute("SELECT id FROM empty_ticket").fetchall() == []
        assert restored.execute("INSERT INTO ticket DEFAULT VALUES").lastrowid == 101
        assert restored.execute("INSERT INTO empty_ticket DEFAULT VALUES").lastrowid == 201


def test_postgres_export_omits_unique_job_index_after_sqlite_migration_conflict(project: Path):
    eject(project / "bootstrap")
    engine = create_engine(f"sqlite:///{project / 'source.db'}")
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP INDEX idx_jobs_idem_unique")
    with Session(engine) as session:
        for status in ("pending", "done"):
            session.add(
                JobRecord(
                    function_ref="worker.task",
                    args_json="{}",
                    idempotency_key="shared",
                    status=status,
                )
            )
        session.commit()
    with engine.begin() as connection:
        migrate_job_index(connection)
    engine.dispose()

    warnings = []
    out = eject(project / "export", warnings_out=warnings)
    assert (
        "CREATE UNIQUE INDEX idx_jobs_idem_unique" not in (out / "schema.postgres.sql").read_text()
    )
    assert "CREATE UNIQUE INDEX idx_jobs_idem_unique" not in (out / "schema.sqlite.sql").read_text()
    assert len((out / "data/_parbaked_jobs.csv").read_text().splitlines()) == 3
    assert any("Omitting idx_jobs_idem_unique" in warning for warning in warnings)


@pytest.mark.parametrize("surface", ["python", "mcp", "cli", "json"])
def test_standalone_eject_surfaces(project: Path, surface: str) -> None:
    out = project / "export"
    payload = None
    if surface == "python":
        assert eject(out, standalone=True) == out
    elif surface == "mcp":
        payload = tool_eject(target_dir="export", standalone=True)
    else:
        args = ["eject", "--output", "export", "--standalone"]
        if surface == "json":
            args.append("--json")
        result = CliRunner().invoke(cli_app, args)
        assert result.exit_code == 0, result.output
        if surface == "json":
            payload = json.loads(result.stdout)
    if payload is not None:
        assert payload["ok"] is True
        assert {"main.py", "requirements.txt", "pyproject.toml"} <= set(payload["files"])

    tree = ast.parse((out / "main.py").read_text())
    imports = [
        name
        for node in ast.walk(tree)
        for name in (
            [alias.name for alias in node.names]
            if isinstance(node, ast.Import)
            else [node.module]
            if isinstance(node, ast.ImportFrom)
            else []
        )
    ]
    assert not any(name and name.split(".")[0] == "parbaked" for name in imports)
    metadata = tomllib.loads((out / "pyproject.toml").read_text())["project"]
    requirements = (out / "requirements.txt").read_text().splitlines()
    assert metadata["name"] == "export-test"
    assert metadata["dependencies"] == requirements
    assert all("parbaked" not in requirement.lower() for requirement in requirements)
    assert len(requirements) >= 8
    dockerfile = (out / "Dockerfile").read_text()
    assert "pip install --no-cache-dir -r requirements.txt" in dockerfile
    assert '"uvicorn", "main:app"' in dockerfile
    assert '"--port", "8080"' in dockerfile
    assert "parbaked" not in dockerfile
    assert "internal_port = 8080" in (out / "fly.toml").read_text()
    assert "data/" in (out / ".dockerignore").read_text()
    manifest = (out / "MANIFEST.md").read_text()
    assert all(name in manifest for name in ("main.py", "requirements.txt", "uvicorn main:app"))
    assert "de-parbaked project metadata" in manifest
    assert "parbaked.runtime:create_app" not in manifest


@pytest.mark.parametrize("value", [None, "true", 1])
def test_mcp_rejects_non_boolean_standalone(project: Path, value: object) -> None:
    assert tool_eject(target_dir="invalid", standalone=value) == {
        "ok": False,
        "error": f"standalone must be a bool, got {type(value).__name__}",
    }
    assert not (project / "invalid").exists()


def test_standalone_rejects_invalid_consumer_toml(project: Path) -> None:
    (project / "pyproject.toml").write_text("[project")
    with pytest.raises(EjectError, match="Cannot convert pyproject.toml"):
        eject(project / "export", standalone=True)
    assert not (project / "export").exists()
    assert not (project / "source.db").exists()
    (project / "pyproject.toml").write_text('[project]\nname = "fixed"\nversion = "1.0"\n')
    assert (eject(project / "export", standalone=True) / "main.py").is_file()


@pytest.mark.parametrize("surface", ["mcp", "cli", "json"])
def test_standalone_artifact_collision_has_error_envelope(project: Path, surface: str) -> None:
    (project / "export/main.py").mkdir(parents=True)
    if surface == "mcp":
        payload = tool_eject(target_dir="export", standalone=True, force=True)
    else:
        args = ["eject", "--output", "export", "--standalone", "--force"]
        if surface == "json":
            args.append("--json")
        result = CliRunner().invoke(cli_app, args)
        assert result.exit_code == 1, result.output
        if surface == "cli":
            assert "Cannot write standalone export:" in result.output
            assert "main.py" in result.output
            return
        payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert "Cannot write standalone export:" in payload["error"]
    assert "main.py" in payload["error"]


def test_standalone_re_eject_protects_helpers_missing_from_prior_manifest(project: Path) -> None:
    out = eject(project / "export", standalone=True)
    manifest = out / "MANIFEST.md"
    helpers = ("_standalone_fts.py", "_standalone_seed.py")
    new_entries = tuple(f"- ``{name}``" for name in helpers)
    older_manifest = "".join(
        line
        for line in manifest.read_text().splitlines(keepends=True)
        if not line.startswith(new_entries)
    )
    manifest.write_text(older_manifest)
    for name in helpers:
        (out / name).write_text(f"# custom {name}\n")

    with pytest.raises(EjectError, match=r"_standalone_fts\.py, _standalone_seed\.py.*--force"):
        eject(out, standalone=True)
    assert manifest.read_text() == older_manifest
    for name in helpers:
        assert (out / name).read_text() == f"# custom {name}\n"

    eject(out, standalone=True, force=True)
    for name in helpers:
        assert (out / name).read_text() != f"# custom {name}\n"
        assert f"``{name}``" in manifest.read_text()
    assert eject(out, standalone=True) == out


def test_standalone_re_eject_after_default_refresh_retains_helper_ownership(project: Path) -> None:
    out = eject(project / "export", standalone=True)
    (out / "_standalone_fts.py").write_text("# replace on standalone refresh\n")
    (out / "_standalone_seed.py").unlink()

    for _ in range(2):
        assert eject(out) == out
        manifest = (out / "MANIFEST.md").read_text()
        assert "## Retained standalone helpers" in manifest
        assert "- ``_standalone_fts.py``" in manifest
        assert "- ``_standalone_seed.py``" not in manifest
    assert (out / "_standalone_fts.py").read_text() == "# replace on standalone refresh\n"

    assert eject(out, standalone=True) == out
    assert (out / "_standalone_seed.py").is_file()
    assert (out / "_standalone_fts.py").read_text().startswith('"""Opt-in SQLite FTS5')


def test_standalone_retains_consumer_dependencies_and_metadata(project: Path) -> None:
    (project / "pyproject.toml").write_text(
        """\
[project]
name = "custom-project"
version = "1.2.3"
dependencies = [
    "ParBaked[mcp]==1.4.1",
    "fastapi>=0.130",
    "httpx>=0.27", # needed by consumer routes
]
authors = [{name = "Consumer"}]

[project.optional-dependencies]
extra = ["parbaked @ https://example.com/build.whl", "rich~=13.0"]

[dependency-groups]
dev = [{include-group = "test"}, "parbaked"]
test = ["pytest"]

[tool.uv.sources]
parbaked = {path = "../kernel"}
"""
    )
    out = eject(project / "export", standalone=True)
    metadata = tomllib.loads((out / "pyproject.toml").read_text())
    package = metadata["project"]
    assert (package["name"], package["version"]) == ("custom-project", "1.2.3")
    assert package["authors"] == [{"name": "Consumer"}]
    assert package["dependencies"] == (out / "requirements.txt").read_text().splitlines()
    assert package["dependencies"][:2] == ["fastapi>=0.130", "httpx>=0.27"]
    assert "fastapi>=0.110,<0.137" in package["dependencies"]
    assert package["optional-dependencies"] == {"extra": ["rich~=13.0"]}
    assert metadata["dependency-groups"] == {"dev": [{"include-group": "test"}], "test": ["pytest"]}
    assert metadata["tool"]["uv"]["sources"] == {}
    assert "parbaked" not in (out / "pyproject.toml").read_text().lower()
    assert "ParBaked[mcp]" in (project / "pyproject.toml").read_text()


def test_standalone_enforces_pyjwt_floor_with_consumer_range(project: Path) -> None:
    from packaging.requirements import Requirement

    (project / "pyproject.toml").write_text(
        """\
[project]
name = "custom-project"
version = "1.2.3"
dependencies = [
    "parbaked[mcp]==1.7.0",
    "PyJWT>=2.8,<3",
]
"""
    )
    out = eject(project / "export", standalone=True)
    pyproject_deps = tomllib.loads((out / "pyproject.toml").read_text())["project"]["dependencies"]
    req_lines = (out / "requirements.txt").read_text().splitlines()
    for manifest in (pyproject_deps, req_lines):
        assert "pyjwt>=2.15.1" in manifest
        pyjwt_reqs = [
            Requirement(dep) for dep in manifest if Requirement(dep).name.lower() == "pyjwt"
        ]
        assert not all(req.specifier.contains("2.8.0") for req in pyjwt_reqs)
        assert all(req.specifier.contains("2.15.1") for req in pyjwt_reqs)


_BLOCK_KERNEL_IMPORTS = """\
import importlib.abc
import sys

class NoKernel(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "parbaked" or fullname.startswith("parbaked."):
            raise AssertionError(f"kernel import: {fullname}")

sys.meta_path.insert(0, NoKernel())
"""

_RUNTIME_CHECK = (
    _BLOCK_KERNEL_IMPORTS
    + """\
import asyncio
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError
from unittest.mock import patch
from main import app

async def check_streamed_size():
    async def chunks():
        for _ in range(3):
            yield b" " * (512 * 1024)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        response = await http.post(
            "/auth/login", headers={"Content-Type": "application/json"}, content=chunks()
        )
        assert response.status_code == 413, response.text
        upload = await http.post("/upload/", content=chunks())
        assert upload.json() == {"bytes": 1536 * 1024}, upload.text

account = {"email": "reader@example.com", "name": "Reader", "password": "local-test-pass"}
with TestClient(app) as client:
    health = client.get("/health")
    assert health.json() == {"status": "ok", "db": "ok"}
    with patch.object(app.state.engine, "connect", side_effect=OperationalError("", [], None)):
        unavailable = client.get("/health")
        assert unavailable.status_code == 503
        assert unavailable.json() == {"status": "degraded", "db": "error"}
    assert health.headers["x-content-type-options"] == "nosniff"
    assert app.title == "Independent"
    assert client.get("/").json() == {"home": True}
    assert client.get("/status/").json() == {"ready": True}
    assert client.get("/status/nested").json() == {"nested": True}
    assert client.get("/status/nested/", follow_redirects=False).json() == {"nested": True}
    assert client.get("/openapi.json/", follow_redirects=False).status_code == 200
    assert client.head("/health/", follow_redirects=False).status_code == 200
    openapi = client.get("/openapi.json").json()
    assert "/status/nested/" not in openapi["paths"]
    assert "/auth/signup/" not in openapi["paths"]
    for path, method, status, fields in (
        ("/auth/signup", "post", "201", {"user_id", "status", "email_sent"}),
        ("/auth/login", "post", "200", {"access_token", "token_type", "expires_in", "user"}),
        ("/auth/me", "get", "200", {"id", "email", "name", "status"}),
    ):
        schema = openapi["paths"][path][method]["responses"][status]["content"]["application/json"]
        model = schema["schema"]["$ref"].rsplit("/", 1)[1]
        assert set(openapi["components"]["schemas"][model]["properties"]) == fields
    assert client.get("/_hidden/").status_code == 404
    assert client.get("/api/profile/").status_code == 401
    page = client.get("/frontend/page", headers={"Accept": "text/html"})
    assert page.status_code == 200
    nonce = page.text.split('nonce="')[1].split('"')[0]
    assert f"'nonce-{nonce}'" in page.headers["content-security-policy"]
    assert client.get("/auth/unknown", headers={"Accept": "text/html"}).status_code == 404
    for reserved in ("/auth", "/admin/api", "/admin/api/unknown", "/health/unknown"):
        assert client.get(reserved, headers={"Accept": "text/html"}).status_code == 404
        assert client.head(reserved, headers={"Accept": "text/html"}).status_code == 404
    for method in ("GET", "HEAD"):
        assert client.request(
            method, "/admin/settings", headers={"Accept": "text/html"}
        ).status_code == 200
    for namespace in ("/api", "/webhooks", "/docs", "/redoc", "/openapi.json"):
        missing = client.get(namespace + "/missing", headers={"Accept": "text/html"})
        assert missing.status_code == 404 and missing.json() == {"detail": "Not Found"}
    reset = client.post("/auth/forgot-password", json={"email": account["email"]})
    assert reset.status_code == 501 and "not available" in reset.json()["detail"]
    for endpoint in ("/auth/signup", "/auth/login", "/auth/admin/login"):
        oversized = client.post(endpoint, headers={"Content-Length": str((1024 * 1024) + 1)})
        assert oversized.status_code == 413, oversized.text
    oversized_admin = client.post(
        "/admin/api/users/example/approve", headers={"Content-Length": str((1024 * 1024) + 1)}
    )
    assert oversized_admin.status_code == 413, oversized_admin.text
    upload = client.post("/upload/", content=b"x" * ((1024 * 1024) + 1))
    assert upload.json() == {"bytes": (1024 * 1024) + 1}, upload.text
    asyncio.run(check_streamed_size())
    assert client.get("/admin/api/users").status_code == 401
    assert client.get("/admin/api/users/", follow_redirects=False).status_code == 401
    assert client.post("/auth/admin/login", json={"password": "wrong"}).status_code == 401
    with sqlite3.connect("standalone.db") as conn:
        assert conn.execute("SELECT count(*) FROM notes").fetchone() == (0,)

    admin = client.post("/auth/admin/login", json={"password": "test-admin-only"})
    assert admin.status_code == 200, admin.text
    admin_auth = {"Authorization": "Bearer " + admin.json()["access_token"]}
    empty = {"ok": True, "users": [], "count": 0}
    assert client.get("/admin/api/users", headers=admin_auth).json() == empty
    assert client.post("/admin/api/users/missing/approve", headers=admin_auth).status_code == 404

    blank = client.post("/auth/signup", json={**account, "name": "   "})
    assert blank.status_code == 422
    assert blank.json()["detail"][0]["loc"] == ["body", "name"]
    assert client.get("/admin/api/users", headers=admin_auth).json() == empty
    signup = client.post("/auth/signup/", json=account, follow_redirects=False)
    assert signup.status_code == 201, signup.text
    user_id = signup.json()["user_id"]
    assert signup.json() == {"user_id": user_id, "status": "pending", "email_sent": False}
    duplicate = client.post("/auth/signup", json=account)
    assert duplicate.status_code == 201 and duplicate.json()["user_id"] != user_id
    login = {"email": account["email"], "password": account["password"]}
    assert client.post("/auth/login", json=login).status_code == 403
    assert client.get("/admin/api/users?status=pending", headers=admin_auth).json()["users"][0][
        "id"
    ] == user_id
    pending = client.get("/admin/api/users?status=pending", headers=admin_auth).json()
    assert pending["ok"] is True and pending["count"] == 1
    assert pending["users"][0]["created_at"].endswith("+00:00")
    assert pending["users"][0]["email_verified"] is False
    assert all(pending["users"][0][key] is None for key in (
        "email_verified_at", "approved_at", "revoked_at"
    ))
    approved = client.post(
        f"/admin/api/users/{user_id}/approve/", headers=admin_auth, follow_redirects=False
    )
    decision = approved.json()
    assert decision["ok"] is True
    assert decision["user"]["status"] == "active"
    assert decision["fired_hooks"] == ["on_approve"]
    assert client.post(f"/admin/api/users/{user_id}/approve", headers=admin_auth).json() == {
        **decision, "fired_hooks": []
    }
    assert client.get("/admin/api/users?status_filter=pending", headers=admin_auth).json() == empty
    active = client.get("/admin/api/users?status_filter=active", headers=admin_auth)
    assert active.json()["users"][0]["id"] == user_id
    active_user = active.json()["users"][0]
    assert active_user["email_verified"] is True
    assert active_user["email_verified_at"] == active_user["approved_at"]
    assert Path("verification.txt").read_text() == active_user["email_verified_at"]
    assert client.get("/admin/api/users?status_filter=typo", headers=admin_auth).status_code == 400
    signed_in = client.post("/auth/login/", json=login, follow_redirects=False)
    assert signed_in.status_code == 200, signed_in.text
    user_auth = {"Authorization": "Bearer " + signed_in.json()["access_token"]}
    assert client.get("/auth/me", headers=user_auth).json()["email"] == account["email"]
    assert client.get("/api/profile/", headers=user_auth).json() == {"email": account["email"]}
    assert client.get("/admin/api/users", headers=user_auth).status_code == 403
    rejected = client.post(f"/admin/api/users/{user_id}/reject", headers=admin_auth).json()
    assert rejected["ok"] is True and rejected["user"]["status"] == "rejected"
    assert rejected["user"]["revoked_at"] is not None
    assert rejected["fired_hooks"] == ["on_reject"]
    assert client.get("/auth/me", headers=user_auth).status_code == 401
    assert client.post("/auth/login", json=login).status_code == 403
    assert Path("events.txt").read_text().splitlines() == ["signup", "approve", "reject"]
    for _ in range(3):
        assert client.post("/auth/signup", json=account).status_code == 201
    assert client.post("/auth/signup", json=account).status_code == 429
assert not any(name == "parbaked" or name.startswith("parbaked.") for name in sys.modules)
"""
)


@pytest.mark.parametrize("package_models", [False, True])
def test_ejected_runtime_boots_with_kernel_imports_blocked(
    project: Path, package_models: bool
) -> None:
    (project / "routes/api").mkdir(parents=True)
    (project / "routes/index.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
        '@router.get("/")\ndef index():\n    return {"home": True}\n'
    )
    (project / "routes/status.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
        '@router.get("/")\ndef status():\n    return {"ready": True}\n'
        'nested = APIRouter()\n@nested.get("/nested")\ndef inner():\n'
        '    return {"nested": True}\n'
        "router.include_router(nested)\nrouter.routes.append(object())\n"
    )
    (project / "routes/api/profile.py").write_text(
        "from fastapi import APIRouter, Depends\n"
        "from parbaked import (current_user as user_dependency, BackgroundTasks)\n"
        "router = APIRouter()\n"
        '@router.get("/")\ndef profile(tasks: BackgroundTasks, user=Depends(user_dependency)):\n'
        '    return {"email": user.email}\n'
    )
    (project / "routes/upload.py").write_text(
        "from fastapi import APIRouter, Request\nrouter = APIRouter()\n"
        '@router.post("/")\nasync def upload(request: Request):\n'
        "    size = 0\n"
        "    async for chunk in request.stream():\n"
        "        size += len(chunk)\n"
        '    return {"bytes": size}\n'
    )
    (project / "routes/_hidden.py").write_text('raise AssertionError("private route imported")\n')
    model_file = Path("models.py")
    if package_models:
        Path("models").mkdir()
        model_file = Path("models/__init__.py")
    model_file.write_text(
        "from sqlmodel import Field, SQLModel\n"
        "class Note(SQLModel, table=True):\n"
        '    __tablename__ = "notes"\n'
        "    id: int | None = Field(default=None, primary_key=True)\n"
    )
    (project / "hooks.py").write_text(
        "from datetime import UTC\nfrom pathlib import Path\n"
        'def event(name):\n    with Path("events.txt").open("a") as out:\n'
        '        out.write(name + "\\n")\n'
        'def on_signup(user): event("signup")\n'
        'def on_approve(user):\n    event("approve")\n'
        "    verified_at = user.email_verified_at.replace(tzinfo=UTC).isoformat()\n"
        '    Path("verification.txt").write_text(verified_at)\n'
        'def on_reject(user): event("reject")\n'
    )
    (project / "web").mkdir()
    (project / "web/index.html").write_text('<script nonce="{{__CSP_NONCE__}}"></script>')

    out = eject(project / "export", standalone=True)
    assert (out / model_file).read_bytes() == model_file.read_bytes()
    for name in ("hooks.py", "routes/index.py", "web/index.html"):
        assert (out / name).read_bytes() == (project / name).read_bytes()
    assert "from main import" in (out / "routes/api/profile.py").read_text()
    assert "from parbaked import" in (project / "routes/api/profile.py").read_text()
    env = {
        **os.environ,
        "PYTHONPATH": "",
        "PARBAKED_DATABASE_URL": "sqlite:///./standalone.db",
        "JWT_SECRET": "test-secret-only-at-least-32-bytes",
        "PARBAKED_ADMIN_PASSWORD": "test-admin-only",
        "APP_NAME": "Independent",
        "ENV": "production",
    }
    env.pop("DATABASE_URL", None)
    env.pop("ADMIN_PASSWORD", None)
    proc = subprocess.run(
        [sys.executable, "-c", _RUNTIME_CHECK], cwd=out, env=env, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def _run_standalone(project: Path, script: str) -> Path:
    out = eject(project / "export", standalone=True)
    env = {
        **os.environ,
        "DATABASE_URL": "sqlite:///./standalone.db",
        "ENV": "test",
    }
    proc = subprocess.run(
        [sys.executable, "-E", "-c", _BLOCK_KERNEL_IMPORTS + script],
        cwd=out,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return out


@pytest.mark.parametrize("fts_import", ["parbaked", "parbaked.fts"])
def test_standalone_eject_ports_fts5(project: Path, fts_import: str) -> None:
    (project / "models.py").write_text(
        """\
from sqlmodel import Field, SQLModel

class Note(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    title: str
"""
    )
    (project / "routes").mkdir()
    (project / "routes/search.py").write_text(
        f"""\
from fastapi import APIRouter, Depends, HTTPException, Request
from parbaked import get_session
from {fts_import} import FTSError, FTSIndex as SearchIndex
from parbaked.fts import fts5_available
from sqlmodel import Session

from models import Note

router = APIRouter()
index = SearchIndex(Note, ["title"])

@router.get("/")
def search(request: Request, q: str, limit: int = 20, session: Session = Depends(get_session)):
    assert fts5_available(request.app.state.engine)
    index.ensure(request.app.state.engine)
    try:
        return [note.title for note in index.search(session, q, limit=limit)]
    except FTSError as exc:
        raise HTTPException(400, str(exc)) from exc
"""
    )
    _run_standalone(
        project,
        """\
from fastapi.testclient import TestClient
from sqlmodel import Session
from main import app
from models import Note

with TestClient(app) as client:
    with Session(app.state.engine) as session:
        session.add_all([Note(title="Searchable SQLite"), Note(title="Other note")])
        session.commit()
    assert client.get("/search/", params={"q": "sqlite"}).json() == ["Searchable SQLite"]
    assert client.get("/search/", params={"q": ""}).json() == []
    invalid = client.get("/search/", params={"q": "sqlite", "limit": 0})
    assert invalid.status_code == 400, invalid.text
""",
    )


@pytest.mark.parametrize("first_import", ["models", "seed"])
def test_standalone_fts_models_import_before_main(project: Path, first_import: str) -> None:
    (project / "models.py").write_text(
        """\
from typing import TYPE_CHECKING

from parbaked import FTSError, FTSHit, FTSIndex as SearchIndex
from sqlmodel import Field, SQLModel

if TYPE_CHECKING:
    from parbaked import BaseModel, FTSIndex as TypedIndex

class IndexedNote(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    title: str

index = SearchIndex(IndexedNote, ["title"])
"""
    )
    (project / "seed.py").write_text(
        "from models import IndexedNote\nfrom parbaked.seed import ensure_user\n"
    )
    (project / "routes").mkdir()
    (project / "routes/search.py").write_text(
        """\
from fastapi import APIRouter
from parbaked import (
    BackgroundTasks as Tasks,
    FTSIndex as SearchIndex,
)
if True: from parbaked import BackgroundTasks as InlineTasks, FTSError as SearchError
from models import IndexedNote, index

router = APIRouter()

@router.get("/")
def search(tasks: Tasks):
    assert Tasks is InlineTasks
    assert issubclass(SearchError, Exception)
    assert isinstance(index, SearchIndex)
    return {"table": IndexedNote.__tablename__}
"""
    )
    out = _run_standalone(
        project,
        f"""\
import os
from typing import get_type_hints
from fastapi.testclient import TestClient
from sqlmodel import SQLModel

os.environ["ENV"] = "production"
for name in ("JWT_SECRET", "ADMIN_PASSWORD", "PARBAKED_JWT_SECRET", "PARBAKED_ADMIN_PASSWORD"):
    os.environ.pop(name, None)

import {first_import}
from models import FTSError, FTSHit, SearchIndex, IndexedNote
from seed import IndexedNote as SeedNote, ensure_user
from _standalone_fts import FTSError as DirectError, FTSHit as DirectHit, FTSIndex

assert (FTSError, FTSHit, SearchIndex) == (DirectError, DirectHit, FTSIndex)
assert IndexedNote is SeedNote
assert get_type_hints(ensure_user)["return"] == tuple[SQLModel, bool]
assert "main" not in sys.modules

os.environ["JWT_SECRET"] = "test-secret-only-at-least-32-bytes"
os.environ["ADMIN_PASSWORD"] = "test-admin-only"
from main import app

with TestClient(app) as client:
    assert client.get("/search/").json() == {{"table": "indexednote"}}
""",
    )
    models = (out / "models.py").read_text()
    assert "    from parbaked import BaseModel\n" in models
    assert "    from _standalone_fts import FTSIndex as TypedIndex\n" in models


def test_standalone_eject_ports_realtime_submodule(project: Path) -> None:
    (project / "routes").mkdir()
    (project / "routes/events.py").write_text(
        """\
from fastapi import APIRouter, Request
from parbaked import RealtimeEvent
from parbaked.realtime import (
    format_sse_event,
    get_realtime_broker,
    publish_event as publish,
)

router = APIRouter()

@router.post("/")
def emit(request: Request, payload: dict):
    event = publish(request, "notes", "changed", payload)
    assert isinstance(event, RealtimeEvent)
    broker = get_realtime_broker(request)
    return {"id": event.id, "frame": format_sse_event(event, boot_nonce=broker.boot_nonce)}
"""
    )
    _run_standalone(
        project,
        """\
from fastapi.testclient import TestClient
from main import app

with TestClient(app) as client:
    assert not hasattr(app.state, "_parbaked_realtime")
    response = client.post("/events/", json={"note": 1})
    assert response.status_code == 200, response.text
    event = response.json()
    nonce = app.state._parbaked_realtime.boot_nonce
    assert event["id"] == 1
    assert event["frame"] == f'id: {nonce}:1\\nevent: changed\\ndata: {{"note": 1}}\\n\\n'
    assert client.post("/events/", json={}).json()["id"] == 2
    assert client.post("/events/", json=[]).status_code == 422
""",
    )


def test_standalone_eject_ports_seed_helpers(project: Path) -> None:
    (project / "models.py").write_text(
        """\
from sqlmodel import Field, SQLModel

class Note(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(unique=True)
    body: str
"""
    )
    seed = """\
from parbaked.seed import ensure_user, get_or_create
from models import Note

def seed(session, status="active"):
    _, user_created = ensure_user(
        session, " Reader@example.com ", name="Reader", password="fixture-pass", status=status
    )
    _, note_created = get_or_create(
        session, Note, title="Welcome", defaults={"body": "Sample note"}
    )
    return user_created, note_created
"""
    (project / "seed.py").write_text(seed)
    _run_standalone(
        project,
        """\
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from main import app
from models import Note
from seed import seed

with TestClient(app) as client:
    assert client.get("/health").status_code == 200
    with Session(app.state.engine) as session:
        assert session.exec(select(Note)).all() == []
        try:
            seed(session, status="invalid")
        except ValueError:
            pass
        else:
            raise AssertionError("invalid seed user status was accepted")
        assert seed(session) == (True, True)
        session.commit()
    with Session(app.state.engine) as session:
        assert seed(session) == (False, False)
        assert session.exec(select(Note)).one().body == "Sample note"
    login = client.post("/auth/login", json={"email": "reader@example.com",
                                            "password": "fixture-pass"})
    assert login.status_code == 200, login.text
""",
    )
    assert (project / "seed.py").read_text() == seed


def test_standalone_seed_import_does_not_require_production_credentials(project: Path) -> None:
    (project / "seed.py").write_text("from parbaked.seed import get_or_create\n")
    _run_standalone(
        project,
        """\
import os

os.environ["ENV"] = "production"
for name in ("JWT_SECRET", "ADMIN_PASSWORD", "PARBAKED_JWT_SECRET", "PARBAKED_ADMIN_PASSWORD"):
    os.environ.pop(name, None)

from seed import get_or_create

assert callable(get_or_create)
assert "main" not in sys.modules
""",
    )


def test_standalone_seed_can_be_imported_before_routes_that_use_it(project: Path) -> None:
    (project / "seed.py").write_text(
        'from parbaked.seed import ensure_user\nFIXTURE_NAME = "Reader"\n'
    )
    (project / "routes").mkdir()
    (project / "routes/fixture.py").write_text(
        """\
from fastapi import APIRouter
from seed import FIXTURE_NAME

router = APIRouter()

@router.get("/")
def fixture():
    return {"name": FIXTURE_NAME}
"""
    )
    _run_standalone(
        project,
        """\
from seed import FIXTURE_NAME
from fastapi.testclient import TestClient
from main import app

with TestClient(app) as client:
    assert client.get("/fixture/").json() == {"name": FIXTURE_NAME}
""",
    )


@pytest.mark.parametrize("environment", ["production", "development", "test"])
def test_standalone_hsts_only_in_production(project: Path, environment: str) -> None:
    out = eject(project / "export", standalone=True)
    runtime_check = """\
import sys
from fastapi.testclient import TestClient
from main import app

with TestClient(app, base_url="https://testserver") as client:
    for path, status in [("/health", 200), ("/missing", 404)]:
        response = client.get(path)
        assert response.status_code == status, response.text
        assert response.headers.get("Strict-Transport-Security") == (
            "max-age=31536000; includeSubDomains" if sys.argv[1] == "production" else None
        )
"""
    env = {
        **os.environ,
        "PYTHONPATH": "",
        "DATABASE_URL": "sqlite://",
        "JWT_SECRET": "test-secret-only-at-least-32-bytes",
        "ADMIN_PASSWORD": "test-admin-only",
        "ENV": environment,
    }
    proc = subprocess.run(
        [sys.executable, "-c", runtime_check, environment],
        cwd=out,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_standalone_ports_starter_reset_error_handling(project: Path) -> None:
    starter = (
        Path(__file__).resolve().parents[1] / "src/parbaked/cli/templates/starter/web/index.html"
    )
    (project / "web").mkdir()
    original = starter.read_text(encoding="utf-8")
    (project / "web/index.html").write_text(original, encoding="utf-8")
    out = eject(project / "export", standalone=True)
    exported = (out / "web/index.html").read_text(encoding="utf-8")
    form = exported.split("$('forgot-form').addEventListener('submit'", 1)[1]
    assert form.index("if (!r.ok)") < form.index("$('forgot-ok').textContent")
    assert "$('forgot-err').textContent = (await r.json()).detail" in form
    assert (project / "web/index.html").read_text(encoding="utf-8") == original


@pytest.mark.parametrize("hyphenated", [True, False])
def test_restored_accounts_authenticate_and_erased_accounts_stay_erased(
    project: Path, hyphenated: bool
) -> None:
    eject(project / "bootstrap")
    engine = create_engine(f"sqlite:///{project / 'source.db'}")
    account_id = uuid4()
    erased_id = uuid4()
    with Session(engine) as session:
        session.add(
            User(
                id=account_id,
                email="restore@example.com",
                name="Restored",
                password_hash=bcrypt.hashpw(b"local-test-pass", bcrypt.gensalt()).decode(),
                status=UserStatus.pending,
            )
        )
        session.add(
            User(
                id=erased_id,
                email="erased@example.com",
                name="Erased",
                password_hash="!deleted!",
                status=UserStatus.rejected,
            )
        )
        session.commit()
    engine.dispose()
    out = eject(project / "export", standalone=True)
    with sqlite3.connect(out / "runtime.db") as conn:
        conn.executescript((out / "schema.sqlite.sql").read_text())
        with (out / "data/users.csv").open(newline="") as users:
            for row in csv.DictReader(users):
                assert "-" in row["id"]
                if not hyphenated:
                    row["id"] = row["id"].replace("-", "")
                values = [None if value == r"\N" else value for value in row.values()]
                placeholders = ", ".join("?" for _ in row)
                conn.execute(
                    f"INSERT INTO users ({', '.join(row)}) VALUES ({placeholders})", values
                )
    runtime_check = f"""\
from fastapi.testclient import TestClient
from main import app
with TestClient(app) as client:
    admin = client.post("/auth/admin/login", json={{"password": "test-admin-only"}})
    admin_auth = {{"Authorization": "Bearer " + admin.json()["access_token"]}}
    approved = client.post("/admin/api/users/{account_id}/approve", headers=admin_auth)
    assert approved.json()["user"]["status"] == "active", approved.text
    login = client.post(
        "/auth/login", json={{"email": "restore@example.com", "password": "local-test-pass"}}
    )
    assert login.status_code == 200, login.text
    user_auth = {{"Authorization": "Bearer " + login.json()["access_token"]}}
    assert client.get("/auth/me", headers=user_auth).json()["id"] == "{account_id}"
    erased = client.post(
        "/auth/login", json={{"email": "erased@example.com", "password": "local-test-pass"}}
    )
    assert erased.status_code == 401, erased.text
    refusal = client.post("/admin/api/users/{erased_id}/approve", headers=admin_auth)
    assert refusal.status_code == 409, refusal.text
    rejected = client.get("/admin/api/users?status_filter=rejected", headers=admin_auth)
    assert rejected.json() == {{"ok": True, "users": [], "count": 0}}
    rejected = client.get(
        "/admin/api/users/?status_filter=rejected&include_deleted=true",
        headers=admin_auth, follow_redirects=False,
    )
    assert rejected.json()["count"] == 1
    assert [row["id"] for row in rejected.json()["users"]] == ["{erased_id}"]
"""
    env = {
        **os.environ,
        "PYTHONPATH": "",
        "DATABASE_URL": "sqlite:///./runtime.db",
        "ADMIN_PASSWORD": "test-admin-only",
        "JWT_SECRET": "test-secret-only-at-least-32-bytes",
        "ENV": "production",
    }
    proc = subprocess.run(
        [sys.executable, "-c", runtime_check], cwd=out, env=env, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
