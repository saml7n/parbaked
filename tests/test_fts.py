from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import Index, UniqueConstraint, text
from sqlalchemy.engine import Engine
from sqlmodel import Field, Session, SQLModel, create_engine

import parbaked
import parbaked.fts
from parbaked import FTSError, FTSHit, FTSIndex, ParbakedError, create_app, get_session
from parbaked.eject import eject
from parbaked.fts import escape_fts_query, fts5_available

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")


@pytest.fixture(scope="module")
def note_model():
    class SearchNote(SQLModel, table=True):
        __tablename__ = "fts_test_note"

        id: int | None = Field(default=None, primary_key=True)
        title: str
        body: str | None = None

    yield SearchNote
    SQLModel.metadata.remove(SearchNote.__table__)


@pytest.fixture
def notes_db(note_model):
    engine = create_engine("sqlite://")
    note_model.__table__.create(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def index(note_model):
    return FTSIndex(note_model, ["title", "body"])


def test_public_api():
    assert {"FTSIndex", "FTSHit", "FTSError"} <= set(parbaked.__all__)
    assert issubclass(FTSError, ParbakedError)


def test_availability_checks_engine_and_session(notes_db):
    assert fts5_available(notes_db)
    with Session(notes_db) as session:
        assert fts5_available(session)


def test_no_fts5(notes_db, index, monkeypatch):
    monkeypatch.setattr(parbaked.fts, "_fts5_available", lambda _: False)
    assert not fts5_available(notes_db)
    with pytest.raises(FTSError, match="not available"):
        index.ensure(notes_db)


def test_non_sqlite(index, monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(engine.dialect, "name", "postgresql")
    assert not fts5_available(engine)
    with pytest.raises(FTSError, match="SQLite"):
        index.ensure(engine)
    with Session(engine) as session, pytest.raises(FTSError, match="SQLite"):
        index.search(session, "notes")


@pytest.mark.parametrize(
    ("query", "escaped"),
    [
        ("", ""),
        (" \n\t", ""),
        (' - "* () :', ""),
        ('C++, "rock-n-roll" OR dogs*', '"C" "rock" "n" "roll" "OR" "dogs"'),
        ("Cafe\u0301 naïve 東京", '"Cafe\u0301" "naïve" "東京"'),
        ("q\u0307x / क़लम", '"q\u0307x" "क़लम"'),
    ],
)
def test_escape_fts_query(query, escaped):
    assert escape_fts_query(query) == escaped


def test_escape_prefix_query():
    assert escape_fts_query("win* OR café", prefix=True) == '"win"* "OR"* "café"*'


def test_ensure_backfills_and_triggers_sync(notes_db, note_model, index):
    with Session(notes_db) as session:
        session.add(note_model(id=1, title="Before", body="seed"))
        session.commit()
    index.ensure(notes_db)
    with Session(notes_db) as session:
        assert [item.id for item in index.search(session, "seed")] == [1]
        index.ensure(session)
        session.commit()
        session.add(note_model(id=2, title="Added", body="created"))
        assert [item.id for item in index.search(session, "created")] == [2]
        session.commit()
    with notes_db.begin() as conn:
        conn.exec_driver_sql("UPDATE fts_test_note SET id=3, body='updated' WHERE id=2")
    with Session(notes_db) as session:
        assert index.search(session, "created") == []
        assert [item.id for item in index.search(session, "updated")] == [3]
        session.delete(session.get(note_model, 3))
        session.commit()
        assert index.search(session, "updated") == []
        assert [item.id for item in index.search(session, "seed")] == [1]


def test_ensure_backfills_after_source_table_is_replaced(notes_db, note_model, index):
    index.ensure(notes_db)
    with Session(notes_db) as session:
        session.add(note_model(id=1, title="oldword"))
        session.commit()
    with notes_db.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE new_note (id INTEGER PRIMARY KEY, title TEXT NOT NULL, body TEXT)"
        )
        conn.exec_driver_sql("INSERT INTO new_note (id, title) VALUES (1, 'newword')")
        conn.exec_driver_sql("DROP TABLE fts_test_note")
        conn.exec_driver_sql("ALTER TABLE new_note RENAME TO fts_test_note")
    index.ensure(notes_db)
    with Session(notes_db) as session:
        assert index.search(session, "oldword") == []
        assert [item.id for item in index.search(session, "newword")] == [1]


def test_search_preserves_combining_marks(notes_db, note_model):
    index = FTSIndex(note_model, ["title"], tokenizer="trigram")
    index.ensure(notes_db)
    with Session(notes_db) as session:
        session.add(note_model(id=1, title="e\u0301x q\u0307y"))
        assert [item.id for item in index.search(session, "e\u0301x q\u0307y")] == [1]


def test_search_rank_pagination_and_snippets(notes_db, note_model, index):
    index.ensure(notes_db)
    with Session(notes_db) as session:
        session.add_all(
            [
                note_model(id=10, title="apple", body="apple apple apple"),
                note_model(id=3, title="Stem", body="an apple in a tree"),
                note_model(id=2, title="Twig", body="an apple in a tree"),
                note_model(id=20, title="grape"),
            ]
        )
        hits = index.search_hits(session, "apple")
        assert all(isinstance(hit, FTSHit) for hit in hits)
        assert [hit.item.id for hit in hits] == [10, 2, 3]
        assert hits[0].rank < hits[1].rank == hits[2].rank
        assert hits[0].snippets == {
            "title": "<mark>apple</mark>",
            "body": "<mark>apple</mark> <mark>apple</mark> <mark>apple</mark>",
        }
        assert index.search_hits(session, "grape")[0].snippets["body"] == ""
        page = index.search_hits(
            session,
            "apple",
            limit=1,
            offset=1,
            snippet_tokens=1,
            highlight_start="[",
            highlight_end="]",
            ellipsis="..",
        )
        assert [hit.item.id for hit in page] == [2]
        assert page[0].snippets["body"] == "..[apple].."
        assert [item.id for item in index.search(session, "apple", limit=1, offset=2)] == [3]


def test_search_user_queries_and_raw_syntax(notes_db, note_model, index):
    index.ensure(notes_db)
    with Session(notes_db) as session:
        session.add_all(
            [
                note_model(id=1, title="C++ OR Rust", body="café with lemon"),
                note_model(id=2, title="C++", body="lemon with café"),
                note_model(id=3, title="Rust"),
            ]
        )
        assert [item.id for item in index.search(session, 'C++ "OR" -Rust*')] == [1]
        assert {item.id for item in index.search(session, "Cafe\u0301 lemon")} == {1, 2}
        assert index.search(session, "Rus") == []
        assert {item.id for item in index.search(session, "Rus", prefix=True)} == {1, 3}
        assert {
            item.id for item in index.search(session, 'body:"café with" OR title:Rust', raw=True)
        } == {1, 3}
        for blank in ("", " \t\n"):
            assert index.search(session, blank, raw=True) == []
            assert index.search_hits(session, blank) == []
        assert index.search(session, '!"-*') == []
        for search in (index.search, index.search_hits):
            with pytest.raises(FTSError, match="FTS5 search failed"):
                search(session, '"unclosed', raw=True)


def test_rebuild_and_drop(notes_db, note_model, index):
    index.ensure(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO fts_test_note (title) VALUES ('pineapple')")
        conn.exec_driver_sql(
            "INSERT INTO fts_test_note_fts (\"fts_test_note_fts\") VALUES ('delete-all')"
        )
    with Session(notes_db) as session:
        assert index.search(session, "pineapple") == []
    index.rebuild(notes_db)
    with Session(notes_db) as session:
        assert [item.title for item in index.search(session, "pineapple")] == ["pineapple"]
    index.drop(notes_db)
    index.drop(notes_db)
    with notes_db.connect() as conn:
        assert (
            conn.exec_driver_sql(
                "SELECT name FROM sqlite_schema WHERE name GLOB 'fts_test_note_fts*'"
            ).all()
            == []
        )
    with Session(notes_db) as session:
        assert session.get(note_model, 1).title == "pineapple"
        session.add(note_model(title="pear"))
        session.commit()
        with pytest.raises(FTSError, match="search failed"):
            index.search(session, "pear")
    with pytest.raises(FTSError, match="has not been created"):
        index.rebuild(notes_db)


def test_lifecycle_respects_session_rollback(notes_db, note_model, index):
    with Session(notes_db) as session:
        index.ensure(session)
        session.add(note_model(title="transaction"))
        assert len(index.search(session, "transaction")) == 1
        session.rollback()
    with Session(notes_db) as session, pytest.raises(FTSError, match="search failed"):
        index.search(session, "transaction")

    index.ensure(notes_db)
    with Session(notes_db) as session:
        index.drop(session)
        session.rollback()
        assert index.search(session, "transaction") == []


def test_drop_stale_index_after_column_rename(notes_db, note_model, index):
    index.ensure(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO fts_test_note (title, body) VALUES ('fresh', 'stale')")
        conn.exec_driver_sql("ALTER TABLE fts_test_note RENAME COLUMN body TO old_body")
        conn.exec_driver_sql("ALTER TABLE fts_test_note ADD COLUMN body TEXT")

    replacement = FTSIndex(note_model, ["title"])
    with pytest.raises(FTSError, match="does not match"):
        replacement.ensure(notes_db)
    replacement.drop(notes_db)
    with notes_db.connect() as conn:
        assert (
            conn.exec_driver_sql(
                "SELECT name FROM sqlite_schema WHERE name GLOB 'fts_test_note_fts*'"
            ).all()
            == []
        )
        assert conn.exec_driver_sql("SELECT old_body FROM fts_test_note").scalar_one() == "stale"
    replacement.ensure(notes_db)
    with Session(notes_db) as session:
        assert [item.title for item in replacement.search(session, "fresh")] == ["fresh"]
        assert replacement.search(session, "stale") == []


@pytest.mark.parametrize("source_name", ["fts_test_note", "fts_test_note_v2"])
def test_drop_cleans_up_triggers_after_recasing_or_source_rename(
    notes_db, note_model, index, source_name
):
    index.ensure(notes_db)
    if source_name == "fts_test_note_v2":
        with notes_db.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE fts_test_note RENAME TO fts_test_note_v2")
        index.drop(notes_db)
    else:
        FTSIndex(note_model, ["title", "body"], table_name="FTS_Test_Note_FTS").drop(notes_db)

    with notes_db.begin() as conn:
        conn.exec_driver_sql(f"INSERT INTO {source_name} (id, title) VALUES (1, 'new')")
        conn.exec_driver_sql(f"UPDATE {source_name} SET title = 'edited' WHERE id = 1")
        assert conn.exec_driver_sql(f"SELECT title FROM {source_name}").scalar_one() == "edited"
        conn.exec_driver_sql(f"DELETE FROM {source_name} WHERE id = 1")
        assert conn.exec_driver_sql(f"SELECT count(*) FROM {source_name}").scalar_one() == 0
        assert not conn.exec_driver_sql(
            "SELECT name FROM sqlite_schema WHERE lower(name) GLOB 'fts_test_note_fts*'"
        ).all()


@pytest.mark.parametrize(
    "args",
    [
        "title",
        'title, content="another_source"',
        '"content=""fts_test_note"""',
    ],
)
def test_drop_refuses_fts5_tables_not_owned_by_index(notes_db, index, args):
    with notes_db.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE another_source (title TEXT)")
        conn.exec_driver_sql(f"CREATE VIRTUAL TABLE fts_test_note_fts USING fts5({args})")
    with pytest.raises(FTSError, match="does not match"):
        index.drop(notes_db)
    with notes_db.connect() as conn:
        assert (
            conn.exec_driver_sql(
                "SELECT name FROM sqlite_schema WHERE name = 'fts_test_note_fts'"
            ).scalar_one()
            == "fts_test_note_fts"
        )


def test_drop_preserves_unrelated_trigger_with_reserved_trigger_name(notes_db, index):
    index.ensure(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE update_log (title TEXT)")
        conn.exec_driver_sql("DROP TRIGGER fts_test_note_fts_update")
        conn.exec_driver_sql(
            'CREATE TRIGGER "fts_test_note_fts_update" AFTER UPDATE ON "fts_test_note" '
            "BEGIN INSERT INTO update_log VALUES ('INSERT INTO \"fts_test_note_fts\" '); END"
        )
        conn.exec_driver_sql("INSERT INTO fts_test_note (title) VALUES ('old')")
    index.drop(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("UPDATE fts_test_note SET title = 'new'")
        assert conn.exec_driver_sql("SELECT count(*) FROM update_log").scalar_one() == 1


@pytest.mark.parametrize("target", ['"FTS_TEST_NOTE_FTS"', "fts_test_note_fts"])
def test_drop_refuses_to_strand_custom_trigger_that_writes_without_rowid(notes_db, index, target):
    index.ensure(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER fts_test_note_fts_insert")
        conn.exec_driver_sql(
            'CREATE TRIGGER "fts_test_note_fts_insert" AFTER INSERT ON "fts_test_note" '
            f'BEGIN INSERT INTO {target} ("title") VALUES (new."title"); END'
        )
    with pytest.raises(FTSError, match="custom trigger 'fts_test_note_fts_insert'"):
        index.drop(notes_db)
    with notes_db.begin() as conn:
        assert conn.exec_driver_sql(
            "SELECT name FROM sqlite_schema WHERE name IN "
            "('fts_test_note_fts', 'fts_test_note_fts_insert', "
            "'fts_test_note_fts_update', 'fts_test_note_fts_delete') ORDER BY name"
        ).scalars().all() == [
            "fts_test_note_fts",
            "fts_test_note_fts_delete",
            "fts_test_note_fts_insert",
            "fts_test_note_fts_update",
        ]
        conn.exec_driver_sql("INSERT INTO fts_test_note (title) VALUES ('still searchable')")
        assert (
            conn.exec_driver_sql(
                "SELECT rowid FROM fts_test_note_fts WHERE fts_test_note_fts MATCH 'searchable'"
            ).scalar_one()
            == 1
        )


def test_drop_refuses_to_strand_trigger_on_another_table_that_reads_index(notes_db, index):
    index.ensure(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE report_request (id INTEGER)")
        conn.exec_driver_sql(
            "CREATE TRIGGER prepare_report AFTER INSERT ON report_request BEGIN "
            "SELECT count(*) FROM main./* table */[FTS_TEST_NOTE_FTS]; END"
        )
    with pytest.raises(FTSError, match="custom trigger 'prepare_report'"):
        index.drop(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO report_request (id) VALUES (1)")
        conn.exec_driver_sql("DROP TRIGGER prepare_report")
    index.drop(notes_db)


@pytest.mark.parametrize(
    ("setup", "trigger_type", "trigger_name", "source"),
    [
        pytest.param(
            ("CREATE VIEW report_view AS SELECT * FROM fts_test_note_fts",),
            "",
            "prepare_report",
            "report_view",
            id="main-view",
        ),
        pytest.param(
            (),
            "",
            "prepare_report",
            "'FTS_TEST_NOTE_FTS'",
            id="single-quoted-index",
        ),
        pytest.param(
            ("""CREATE VIEW "report's view" AS SELECT * FROM 'fts_test_note_fts'""",),
            "",
            "prepare_report",
            "'REPORT''S VIEW'",
            id="single-quoted-view-with-escaped-quote",
        ),
        pytest.param(
            (
                "CREATE VIEW report_view AS SELECT * FROM fts_test_note_fts",
                "CREATE TEMP VIEW report_summary AS SELECT * FROM main.report_view",
            ),
            "TEMP ",
            "prepare_report",
            "report_summary",
            id="cross-schema-view-chain",
        ),
        pytest.param(
            (),
            "",
            "prepare_report",
            "report_request AS outer_request, (report_request AS inner_request, fts_test_note_fts)",
            id="parenthesized-comma-join",
        ),
        pytest.param(
            (),
            "",
            "prepare_report",
            "report_request window, fts_test_note_fts",
            id="window-alias-before-comma",
        ),
        pytest.param(
            (),
            "TEMP ",
            "fts_test_note_fts_insert",
            "main.fts_test_note_fts",
            id="temp-trigger-with-owned-name",
        ),
    ],
)
def test_drop_refuses_indirect_and_temp_trigger_dependencies(
    notes_db, index, setup, trigger_type, trigger_name, source
):
    index.ensure(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE report_request (id INTEGER)")
        for stmt in setup:
            conn.exec_driver_sql(stmt)
        conn.exec_driver_sql(
            f"CREATE {trigger_type}TRIGGER {trigger_name} AFTER INSERT ON report_request BEGIN "
            f"SELECT count(*) FROM {source}; END"
        )
    with pytest.raises(FTSError, match=f"custom trigger '{trigger_name}'"):
        index.drop(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO report_request (id) VALUES (1)")
        schema = "temp" if trigger_type else "main"
        conn.exec_driver_sql(f"DROP TRIGGER {schema}.{trigger_name}")
    index.drop(notes_db)


def test_drop_allows_temp_trigger_that_references_only_a_shadowing_view(notes_db, index):
    index.ensure(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("CREATE TEMP VIEW fts_test_note_fts AS SELECT 1")
        conn.exec_driver_sql(
            "CREATE TEMP TRIGGER prepare_note AFTER INSERT ON main.fts_test_note BEGIN "
            "SELECT count(*) FROM fts_test_note_fts; END"
        )
    index.drop(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO fts_test_note (title) VALUES ('still works')")


def test_drop_refuses_to_strand_writable_view(notes_db, index):
    index.ensure(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("CREATE VIEW note_titles AS SELECT title FROM fts_test_note_fts")
        conn.exec_driver_sql(
            "CREATE TRIGGER write_note INSTEAD OF INSERT ON note_titles BEGIN "
            "INSERT INTO fts_test_note (title) VALUES (new.title); END"
        )
    with pytest.raises(FTSError, match="custom trigger 'write_note'"):
        index.drop(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO note_titles (title) VALUES ('through the view')")
        assert conn.exec_driver_sql("SELECT title FROM fts_test_note").scalar_one() == (
            "through the view"
        )


def test_drop_refuses_to_strand_trigger_with_view_in_when_condition(notes_db, index):
    index.ensure(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO fts_test_note (title) VALUES ('indexed')")
        conn.exec_driver_sql('CREATE VIEW "note`titles" AS SELECT title FROM fts_test_note_fts')
        conn.exec_driver_sql("CREATE TABLE report_request (title TEXT)")
        conn.exec_driver_sql("CREATE TABLE report_log (title TEXT)")
        conn.exec_driver_sql(
            "CREATE TRIGGER prepare_report AFTER INSERT ON report_request "
            "WHEN new.title IN `note``titles` BEGIN "
            "INSERT INTO report_log VALUES (new.title); END"
        )
    with pytest.raises(FTSError, match="custom trigger 'prepare_report'"):
        index.drop(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO report_request (title) VALUES ('indexed')")
        assert conn.exec_driver_sql("SELECT title FROM report_log").scalar_one() == "indexed"


def test_drop_ignores_index_name_in_trigger_comments_and_string(notes_db, index):
    index.ensure(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE report_log (title TEXT)")
        conn.exec_driver_sql(
            "CREATE TRIGGER log_note AFTER INSERT ON fts_test_note BEGIN "
            "-- fts_test_note_fts\n"
            "/* fts_test_note_fts */ INSERT INTO report_log VALUES ('it''s fts_test_note_fts'); END"
        )
    index.drop(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO fts_test_note (title) VALUES ('still works')")
        assert conn.exec_driver_sql("SELECT title FROM report_log").scalar_one() == (
            "it's fts_test_note_fts"
        )


def test_drop_without_index_only_cleans_up_triggers_on_source_table(notes_db, index):
    index.ensure(notes_db)
    with notes_db.begin() as conn:
        conn.exec_driver_sql("DROP TABLE fts_test_note_fts")
        conn.exec_driver_sql("DROP TRIGGER fts_test_note_fts_insert")
        conn.exec_driver_sql("CREATE TABLE unrelated_notes (id INTEGER, title TEXT)")
        conn.exec_driver_sql(
            'CREATE TRIGGER "fts_test_note_fts_insert" AFTER INSERT ON "unrelated_notes" '
            'BEGIN INSERT INTO "fts_test_note_fts" ("rowid", "title") '
            'VALUES (new."id", new."title"); END'
        )
    index.drop(notes_db)
    with notes_db.connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT name, tbl_name FROM sqlite_schema WHERE name GLOB 'fts_test_note_fts*'"
        ).all() == [("fts_test_note_fts_insert", "unrelated_notes")]


@pytest.mark.skipif(not hasattr(sqlite3.Connection, "autocommit"), reason="requires Python 3.12")
def test_engine_lifecycle_ends_explicit_transactions_in_autocommit(tmp_path, note_model, index):
    path = tmp_path / "notes.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"autocommit": True})
    try:
        note_model.__table__.create(engine)
        with closing(sqlite3.connect(path)) as reader:
            reader.executescript(
                "CREATE TRIGGER fts_test_note_fts_update AFTER UPDATE ON fts_test_note "
                "BEGIN SELECT 1; END;"
            )
            with pytest.raises(FTSError, match="trigger.*does not match"):
                index.ensure(engine)
            reader.executescript(
                "DROP TRIGGER fts_test_note_fts_update;"
                "INSERT INTO fts_test_note (title) VALUES ('visible');"
            )
            index.ensure(engine)
            assert reader.execute(
                "SELECT rowid FROM fts_test_note_fts WHERE fts_test_note_fts MATCH 'visible'"
            ).fetchall() == [(1,)]
            index.drop(engine)
            assert (
                reader.execute(
                    "SELECT name FROM sqlite_schema WHERE name GLOB 'fts_test_note_fts*'"
                ).fetchall()
                == []
            )
    finally:
        engine.dispose()


@pytest.mark.skipif(not hasattr(sqlite3.Connection, "autocommit"), reason="requires Python 3.12")
@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_session_autocommit_leaves_index_visible_and_releases_lock(
    tmp_path, note_model, index, finish
):
    path = tmp_path / "notes.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"autocommit": True})
    try:
        note_model.__table__.create(engine)
        with Session(engine) as session, closing(sqlite3.connect(path, timeout=0.1)) as reader:
            index.ensure(session)
            getattr(session, finish)()
            with reader:
                reader.execute("INSERT INTO fts_test_note (title) VALUES ('visible')")
            assert reader.execute(
                "SELECT rowid FROM fts_test_note_fts WHERE fts_test_note_fts MATCH 'visible'"
            ).fetchall() == [(1,)]
    finally:
        engine.dispose()


@pytest.mark.skipif(hasattr(sqlite3.Connection, "autocommit"), reason="requires legacy sqlite3")
def test_session_legacy_autocommit_publishes_fts_changes(tmp_path, note_model, index):
    path = tmp_path / "notes.db"
    engine = create_engine(f"sqlite:///{path}", isolation_level="AUTOCOMMIT")
    try:
        note_model.__table__.create(engine)
        with Session(engine) as session, closing(sqlite3.connect(path, timeout=0.1)) as reader:
            index.ensure(session)
            with reader:
                reader.execute("INSERT INTO fts_test_note (title) VALUES ('visible')")
            session.rollback()
            assert reader.execute(
                "SELECT rowid FROM fts_test_note_fts WHERE fts_test_note_fts MATCH 'visible'"
            ).fetchall() == [(1,)]
    finally:
        engine.dispose()


def test_ensure_does_not_take_over_existing_table(notes_db, index):
    with notes_db.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE fts_test_note_fts (value TEXT)")
        conn.exec_driver_sql("INSERT INTO fts_test_note_fts VALUES ('kept')")
    for change in (index.ensure, index.rebuild, index.drop):
        with pytest.raises(FTSError, match="does not match"):
            change(notes_db)
    with notes_db.connect() as conn:
        assert conn.exec_driver_sql("SELECT value FROM fts_test_note_fts").scalar() == "kept"


def test_ensure_rolls_back_partial_schema_on_trigger_conflict(notes_db, index):
    with notes_db.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER fts_test_note_fts_update AFTER UPDATE ON fts_test_note "
            "BEGIN SELECT 1; END"
        )
    with pytest.raises(FTSError, match="trigger.*does not match"):
        index.ensure(notes_db)
    with notes_db.connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT name FROM sqlite_schema WHERE name GLOB 'fts_test_note_fts*'"
        ).scalars().all() == ["fts_test_note_fts_update"]


def test_custom_names_and_tokenizer():
    class SearchArticle(SQLModel, table=True):
        key: int = Field(primary_key=True, sa_column_kwargs={"name": "order"})
        summary: str = Field(sa_column_kwargs={"name": "group"})

    engine = create_engine("sqlite://")
    try:
        SearchArticle.__table__.create(engine)
        index = FTSIndex(
            SearchArticle, ["group"], table_name="select", rowid_column="order", tokenizer="porter"
        )
        index.ensure(engine)
        with Session(engine) as session:
            session.add(SearchArticle(key=42, summary="running"))
            assert [item.key for item in index.search(session, "run")] == [42]
    finally:
        engine.dispose()
        SQLModel.metadata.remove(SearchArticle.__table__)


def test_requires_table_model():
    class RequestModel(SQLModel):
        value: str

    with pytest.raises(FTSError, match="table=True"):
        FTSIndex(RequestModel, ["value"])


@pytest.fixture(scope="module")
def rowid_model():
    class SearchKeys(SQLModel, table=True):
        __table_args__ = (
            UniqueConstraint("constrained"),
            Index("ix_search_keys_indexed", "indexed", unique=True),
            Index(
                "ix_search_keys_partial", "partial", unique=True, sqlite_where=text("partial > 0")
            ),
            Index("ix_search_keys_composite", "composite", "title", unique=True),
        )

        primary_a: int = Field(primary_key=True)
        primary_b: int = Field(primary_key=True)
        flagged: int = Field(unique=True)
        constrained: int
        indexed: int
        descending: int
        ascending: int
        partial: int
        composite: int
        string_key: str = Field(unique=True)
        title: str

    Index("ix_search_keys_desc", SearchKeys.__table__.c.descending.desc(), unique=True)
    Index("ix_search_keys_asc", SearchKeys.__table__.c.ascending.asc(), unique=True)
    yield SearchKeys
    SQLModel.metadata.remove(SearchKeys.__table__)


@pytest.mark.parametrize(
    "rowid_column", ["flagged", "constrained", "indexed", "descending", "ascending"]
)
def test_accepts_single_column_integer_unique_keys(rowid_model, rowid_column):
    engine = create_engine("sqlite://")
    try:
        rowid_model.__table__.create(engine)
        index = FTSIndex(rowid_model, ["title"], rowid_column=rowid_column)
        index.ensure(engine)
        with Session(engine) as session:
            session.add(
                rowid_model(
                    primary_a=1,
                    primary_b=1,
                    flagged=2,
                    constrained=3,
                    indexed=4,
                    descending=7,
                    ascending=8,
                    partial=5,
                    composite=6,
                    string_key="unique",
                    title="searchable",
                )
            )
            assert [item.title for item in index.search(session, "searchable")] == ["searchable"]
    finally:
        engine.dispose()


@pytest.mark.parametrize("rowid_column", ["primary_a", "partial", "composite", "string_key"])
def test_rejects_keys_that_are_not_globally_unique_integers(rowid_model, rowid_column):
    with pytest.raises(FTSError, match="uniquely constrained integer"):
        FTSIndex(rowid_model, ["title"], rowid_column=rowid_column)


@pytest.mark.parametrize(
    ("columns", "kwargs", "message"),
    [
        ([], {}, "non-empty"),
        (["body", "body"], {}, "distinct"),
        (["missing"], {}, "Unknown FTS5 source column"),
        (["title"], {"rowid_column": "missing"}, "Unknown FTS5 source column"),
        (["title"], {"rowid_column": "body"}, "must not be nullable"),
        (["bad name"], {}, "identifier"),
        (["body"], {"rowid_column": "ID)"}, "identifier"),
        (["title"], {"table_name": "bad;name"}, "identifier"),
        (["title"], {"table_name": "FTS_TEST_NOTE"}, "source table name"),
        (["body"], {"table_name": "TiTLe"}, "source column names"),
        (["title"], {"tokenizer": "unicode61'"}, "tokenizer"),
    ],
)
def test_configuration_validation(note_model, columns, kwargs, message):
    with pytest.raises(FTSError, match=message):
        FTSIndex(note_model, columns, **kwargs)


def test_unknown_tokenizer_reports_fts_error_without_partial_schema(notes_db, note_model):
    index = FTSIndex(note_model, ["title"], tokenizer="not_a_real_tokenizer")
    with pytest.raises(FTSError, match="no such tokenizer"):
        index.ensure(notes_db)
    with notes_db.connect() as conn:
        assert (
            conn.exec_driver_sql(
                "SELECT name FROM sqlite_schema WHERE name GLOB 'fts_test_note_fts*'"
            ).all()
            == []
        )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"limit": 0}, "limit"),
        ({"offset": -1}, "offset"),
        ({"snippet_tokens": 65}, "snippet_tokens"),
    ],
)
def test_invalid_search_options(notes_db, index, kwargs, message):
    with Session(notes_db) as session, pytest.raises(FTSError, match=message):
        index.search_hits(session, "query", **kwargs)


def test_runtime_search_and_eject(tmp_path, monkeypatch, config, note_model, index):
    monkeypatch.chdir(tmp_path)
    config.database_url = f"sqlite:///{tmp_path / 'runtime.db'}"
    app = create_app(
        config=config,
        admin_password="test-admin-password",
        secrets_file=tmp_path / ".parbaked.json",
        banner=False,
    )
    engine: Engine = app.state.parbaked.engine
    index.ensure(engine)

    @app.get("/find")
    def find(q: str, session: Session = Depends(get_session)):
        return [item.title for item in index.search(session, q)]

    with Session(engine) as session:
        session.add(note_model(title="Portable note", body="A searchable record"))
        session.commit()
    with TestClient(app) as client:
        response = client.get("/find", params={"q": "searchable"})
        assert response.status_code == 200
        assert response.json() == ["Portable note"]

    output = eject(tmp_path / "export", config=config)
    assert "Portable note" in (output / "data" / "fts_test_note.csv").read_text()
    assert sorted((output / "data").glob("fts_test_note*.csv")) == [
        output / "data" / "fts_test_note.csv"
    ]
    for schema in output.glob("schema*.sql"):
        assert "fts_test_note" in schema.read_text()
        assert index.table_name not in schema.read_text()
    with closing(sqlite3.connect(output / "data" / "restore.sqlite3")) as payload:
        assert payload.execute("SELECT title FROM fts_test_note").fetchall() == [("Portable note",)]
        assert (
            payload.execute(
                "SELECT name FROM sqlite_schema WHERE name GLOB 'fts_test_note_fts*'"
            ).fetchall()
            == []
        )
