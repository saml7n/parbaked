"""``parbaked eject`` CSV → SQLModel re-hydration round-trip (#811).

The off-boarding promise is "you can walk away with your data." That's
only true if the CSVs the eject writer emits can be loaded back through
the SQLModel schema they came from. Pre-#811 a ``datetime | None`` column
serialised an unset value as ``""`` — indistinguishable from an empty
string, and rejected by Pydantic on the read side (``""`` isn't a
parseable ISO 8601 timestamp). The archive looked complete but couldn't
round-trip.

These tests pin the canonical NULL marker contract (``\\N``, the
PostgreSQL ``COPY`` default) at the write side AND verify the symmetric
:func:`_deserialize_cell` helper turns it back into Python ``None``
before SQLModel construction. Every nullable type — datetime, str, int —
rides on the same one rule.
"""

from __future__ import annotations

import csv
import importlib
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, text
from sqlmodel import Field, Session, SQLModel, create_engine

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.eject import (
    _NULL_MARKER,
    _PARBAKED_OWNED_TABLES,
    _deserialize_cell,
    _serialize_cell,
    eject,
)
from parbaked.email import ConsoleEmail


def _clear_consumer_tables() -> None:
    """Drop any consumer SQLModel registrations leaked in by a prior test.

    SQLModel's metadata is a global registry — tables declared in one
    test would otherwise persist into the next and affect eject's
    metadata-walk (#287).
    """
    for name in list(SQLModel.metadata.tables):
        if name not in _PARBAKED_OWNED_TABLES:
            SQLModel.metadata.remove(SQLModel.metadata.tables[name])


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)
    _clear_consumer_tables()
    yield
    _clear_consumer_tables()


# ---------- canonical-marker unit checks ----------


def test_serialize_cell_emits_canonical_null_marker_for_none() -> None:
    """``None`` serialises to ``\\N`` (the PostgreSQL ``COPY``
    convention) — not ``""`` — so the round-trip can distinguish
    SQL NULL from an empty string (#811).
    """
    assert _serialize_cell(None) == _NULL_MARKER
    assert _NULL_MARKER == "\\N"


def test_deserialize_cell_is_inverse_of_serialize_cell_for_null() -> None:
    """The shared marker contract: ``_serialize_cell(None)`` round-trips
    through ``_deserialize_cell`` back to ``None`` (#811). Anything else
    passes through verbatim — SQLModel handles the type coercion.
    """
    assert _deserialize_cell(_serialize_cell(None)) is None
    # Non-null values are unchanged on read — SQLModel's validators
    # handle ISO 8601 → datetime, "1"/"0" → bool, etc.
    assert _deserialize_cell("") == ""  # genuine empty string, NOT null
    assert _deserialize_cell("alice@example.com") == "alice@example.com"
    assert _deserialize_cell("2026-05-23T10:00:00+00:00") == (
        "2026-05-23T10:00:00+00:00"
    )
    assert _deserialize_cell(r"\\N", format_version=1) == r"\\N"
    assert _deserialize_cell(r"\\N") == r"\\N"
    assert _deserialize_cell("'+15550123") == "'+15550123"


# ---------- integration: SQLModel re-hydration ----------


def _seed_db_with_unverified_user(tmp_path: Path) -> ParbakedConfig:
    """Bring up parbaked + insert one user whose ``email_verified_at``,
    ``approved_at``, and ``revoked_at`` are all ``None``. The signup
    path auto-verifies when no admin-approval flow is configured (the
    audit-list-only mode of #629), so go directly to the DB to land an
    unverified row — that's the bug repro state for #811 (every empty
    datetime cell is the hard case).
    """
    app = FastAPI()
    db_path = tmp_path / "parbaked.db"
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{db_path}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    engine = create_engine(pb.config.database_url)
    with Session(engine) as session:
        session.add(User(
            id=uuid4(),
            email="alice@example.com",
            name="Alice",
            password_hash="$2b$12$" + "x" * 53,
            status=UserStatus.pending,
            email_verified_at=None,
            approved_at=None,
            revoked_at=None,
        ))
        session.commit()
    return pb.config


def _read_users_csv(out: Path) -> list[dict[str, str]]:
    csv_path = out / "data" / "users.csv"
    with csv_path.open(newline="") as fh:
        return list(csv.DictReader(fh))


def test_eject_csv_round_trip_with_empty_datetime(tmp_path: Path) -> None:
    """The headline #811 repro: a fresh-signup ``User`` row has
    ``email_verified_at`` / ``approved_at`` / ``revoked_at`` all ``None``.
    Eject the project, read the CSV, push each row through the shared
    NULL-marker decoder, hand the dict to ``User(**row)`` — SQLModel
    must accept it and produce a row equivalent to the source.

    Pre-#811 the empty datetime cell was ``""``, which SQLModel /
    Pydantic rejected as not parseable to ``datetime`` — the archive
    couldn't round-trip. Post-#811 the cell is ``\\N``, mapped to
    ``None`` by :func:`_deserialize_cell` before construction.
    """
    config = _seed_db_with_unverified_user(tmp_path)
    out = eject(tmp_path / "export", config=config)
    rows = _read_users_csv(out)
    assert len(rows) == 1
    raw = rows[0]

    # The on-disk CSV uses the canonical NULL marker for each unset
    # datetime column — pin the format so a future "let's write empty
    # string instead" regression fails this assertion.
    assert raw["email_verified_at"] == _NULL_MARKER
    assert raw["approved_at"] == _NULL_MARKER
    assert raw["revoked_at"] == _NULL_MARKER

    # Re-hydrate via the shared decoder + SQLModel constructor.
    hydrated_kwargs = {k: _deserialize_cell(v) for k, v in raw.items()}
    rehydrated = User(**hydrated_kwargs)

    assert rehydrated.email == "alice@example.com"
    assert rehydrated.email_verified_at is None
    assert rehydrated.approved_at is None
    assert rehydrated.revoked_at is None
    # ``created_at`` is non-nullable + set on insert — must NOT be None.
    assert rehydrated.created_at is not None


def test_eject_csv_round_trip_with_empty_string_vs_null(
    tmp_path: Path,
) -> None:
    """The canonical marker distinguishes "SQL NULL" from "empty string."

    The ``email_change_nonce`` column defaults to ``""`` (empty string)
    on every new user — it's a real value, NOT a null. The nullable
    datetime columns default to ``None`` — those are nulls. Both states
    must survive the round-trip with their original semantics; pre-#811
    every "" and every None serialised to the same on-disk ``""`` cell,
    so the read side couldn't tell them apart.
    """
    config = _seed_db_with_unverified_user(tmp_path)
    out = eject(tmp_path / "export", config=config)
    rows = _read_users_csv(out)
    raw = rows[0]

    # The empty-string field stays as an empty cell on disk — NOT the
    # NULL marker. (csv.DictReader returns the empty cell as "".)
    assert raw["email_change_nonce"] == ""
    # The unset datetime fields use the NULL marker.
    assert raw["email_verified_at"] == _NULL_MARKER

    # Through the decoder + SQLModel constructor: the empty string
    # stays empty, the null marker becomes ``None``.
    hydrated = {k: _deserialize_cell(v) for k, v in raw.items()}
    assert hydrated["email_change_nonce"] == ""
    assert hydrated["email_verified_at"] is None

    rehydrated = User(**hydrated)
    assert rehydrated.email_change_nonce == ""  # empty string preserved
    assert rehydrated.email_verified_at is None  # NULL preserved


def test_eject_csv_handles_other_nullable_types(tmp_path: Path) -> None:
    """The canonical NULL marker applies to every nullable column type,
    not just datetime. Define a consumer table with nullable int, str,
    and datetime columns; insert a row with all three set to ``None``;
    eject; re-hydrate; assert each field is ``None`` (not ``""``, not
    ``0``, not ``"None"``).

    The eject contract is: one rule for NULL, applied uniformly. A
    future re-introduction of per-type NULL encoding (e.g. ``-1`` for
    int, ``""`` for str) fails this assertion.
    """
    class Widget(SQLModel, table=True):
        __tablename__ = "widgets"

        id: int | None = Field(default=None, primary_key=True)
        name: str = Field(max_length=100)
        # Three nullable columns of three different types — all start as None.
        nullable_str: str | None = Field(default=None)
        nullable_int: int | None = Field(default=None)
        nullable_dt: datetime | None = Field(default=None)

    # Stand up an isolated DB with both the parbaked-owned tables and
    # the consumer Widget table materialised.
    app = FastAPI()
    db_path = tmp_path / "parbaked.db"
    pb = Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{db_path}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    engine = create_engine(pb.config.database_url)
    SQLModel.metadata.create_all(engine, tables=[Widget.__table__])

    with Session(engine) as session:
        session.add(Widget(
            name="gizmo",
            nullable_str=None,
            nullable_int=None,
            nullable_dt=None,
        ))
        session.commit()

    out = eject(tmp_path / "export", config=pb.config)
    csv_path = out / "data" / "widgets.csv"
    assert csv_path.exists(), "consumer widgets.csv must land in the export"

    with csv_path.open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    raw = rows[0]

    # Every nullable type uses the same marker — no per-type encoding.
    assert raw["nullable_str"] == _NULL_MARKER
    assert raw["nullable_int"] == _NULL_MARKER
    assert raw["nullable_dt"] == _NULL_MARKER

    # Re-hydrate the row through the decoder + Widget constructor.
    hydrated = {k: _deserialize_cell(v) for k, v in raw.items()}
    # ``id`` round-trips as a string from CSV — let SQLModel coerce.
    rehydrated = Widget(**hydrated)

    assert rehydrated.name == "gizmo"
    assert rehydrated.nullable_str is None
    assert rehydrated.nullable_int is None
    assert rehydrated.nullable_dt is None


def test_eject_restores_consumer_constraints_and_literal_null_markers(tmp_path: Path) -> None:
    class EjectParent(SQLModel, table=True):
        id: int = Field(primary_key=True)

    class EjectChild(SQLModel, table=True):
        __table_args__ = (
            ForeignKeyConstraint(
                ["parent_id"], ["ejectparent.id"], ondelete="CASCADE", onupdate="CASCADE"
            ),
            CheckConstraint("quantity > 0", name="positive_quantity"),
        )

        id: int = Field(primary_key=True)
        parent_id: int
        quantity: int
        note: str | None = None

    config = _seed_db_with_unverified_user(tmp_path)
    engine = create_engine(config.database_url)
    notes = [None, r"\N", r"\\N", "", r"data\N"]
    with Session(engine) as session:
        session.add(EjectParent(id=1))
        session.commit()
        for ident, note in enumerate(notes, 1):
            session.add(EjectChild(id=ident, parent_id=1, quantity=1, note=note))
        session.commit()

    out = eject(tmp_path / "export", config=config)
    with (out / "data" / "ejectchild.csv").open(newline="") as fh:
        rows = sorted(csv.DictReader(fh), key=lambda row: int(row["id"]))
    assert [row["note"] for row in rows] == [r"\N", r"\\N", r"\\\N", "", r"data\N"]

    ddl = (out / "schema.sqlite.sql").read_text()
    assert (out / "schema.sql").read_text() == ddl
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(ddl)
        conn.execute("INSERT INTO ejectparent VALUES (1)")
        conn.executemany(
            "INSERT INTO ejectchild (id, parent_id, quantity, note) VALUES (?, ?, ?, ?)",
            [
                tuple(
                    _deserialize_cell(row[col], format_version=2)
                    for col in ("id", "parent_id", "quantity", "note")
                )
                for row in rows
            ],
        )
        assert conn.execute("SELECT note FROM ejectchild ORDER BY id").fetchall() == [
            (note,) for note in notes
        ]
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
            conn.execute("INSERT INTO ejectchild VALUES (6, 99, 1, NULL)")
        with pytest.raises(sqlite3.IntegrityError, match="positive_quantity"):
            conn.execute("INSERT INTO ejectchild VALUES (6, 1, 0, NULL)")
        conn.execute("UPDATE ejectparent SET id = 2 WHERE id = 1")
        assert conn.execute("SELECT DISTINCT parent_id FROM ejectchild").fetchall() == [(2,)]
        conn.execute("DELETE FROM ejectparent WHERE id = 2")
        assert conn.execute("SELECT count(*) FROM ejectchild").fetchone() == (0,)


def test_eject_sqlite_uses_live_checks_and_restores_escaped_phone(tmp_path: Path) -> None:
    config = _seed_db_with_unverified_user(tmp_path)
    engine = create_engine(config.database_url)

    class EjectContact(SQLModel, table=True):
        __table_args__ = (CheckConstraint("phone IS NULL", name="model_only_check"),)
        id: int = Field(primary_key=True)
        phone: str | None = None

    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE ejectcontact (id INTEGER PRIMARY KEY, phone TEXT, "
                "CONSTRAINT live_phone CHECK (substr(phone, 1, 1) = '+'))"
            )
        )
        conn.execute(text("INSERT INTO ejectcontact VALUES (1, '+15550123')"))

    out = eject(tmp_path / "export", config=config)
    with (out / "data" / "ejectcontact.csv").open(newline="") as fh:
        row = next(csv.DictReader(fh))
    assert row["phone"] == "'+15550123"
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript((out / "schema.sqlite.sql").read_text())
        conn.execute(
            "INSERT INTO ejectcontact VALUES (?, ?)",
            (row["id"], _deserialize_cell(row["phone"], format_version=2)),
        )
        assert conn.execute("SELECT phone FROM ejectcontact").fetchone() == ("+15550123",)
        with pytest.raises(sqlite3.IntegrityError, match="live_phone"):
            conn.execute("INSERT INTO ejectcontact VALUES (2, 'invalid')")


@pytest.mark.parametrize(
    "value", ["", "=formula", "+phone", "-x", "@x", "\ttab", "\rcr", "'+x", "''+x", "'name", "'"]
)
def test_v2_spreadsheet_escaping_preserves_literal_apostrophes(value: str) -> None:
    assert _deserialize_cell(_serialize_cell(value), format_version=2) == value


def test_eject_sqlite_drops_foreign_key_to_omitted_parent(tmp_path: Path) -> None:
    config = _seed_db_with_unverified_user(tmp_path)
    engine = create_engine(config.database_url)

    class EjectMissingParent(SQLModel, table=True):
        id: int = Field(primary_key=True)

    class EjectOptionalChild(SQLModel, table=True):
        id: int = Field(primary_key=True)
        parent_id: int | None = Field(default=None, foreign_key="ejectmissingparent.id")

    EjectOptionalChild.__table__.create(engine)
    with Session(engine) as session:
        session.add(EjectOptionalChild(id=1))
        session.commit()
    skipped: list[str] = []
    out = eject(tmp_path / "export", config=config, skipped_tables_out=skipped)
    assert "ejectmissingparent" in skipped
    with (out / "data" / "ejectoptionalchild.csv").open(newline="") as fh:
        row = next(csv.DictReader(fh))
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript((out / "schema.sqlite.sql").read_text())
        conn.execute(
            "INSERT INTO ejectoptionalchild VALUES (?, ?)",
            (row["id"], _deserialize_cell(row["parent_id"], format_version=2)),
        )
        assert conn.execute("SELECT * FROM ejectoptionalchild").fetchone() == (1, None)


@pytest.mark.parametrize("failure", ["dump", "publish"])
def test_failed_re_eject_preserves_v1_csv_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    config = _seed_db_with_unverified_user(tmp_path)
    out = eject(tmp_path / "export", config=config)
    manifest = out / "MANIFEST.md"
    users = out / "data" / "users.csv"
    old_manifest = manifest.read_text().replace("# parbaked-export (v2)", "# parbaked-export (v1)")
    manifest.write_text(old_manifest)
    old_csv = users.read_bytes()
    engine = create_engine(config.database_url)
    with engine.begin() as conn:
        conn.execute(text("UPDATE users SET name = :name"), {"name": r"\N"})

    if failure == "dump":
        module = importlib.import_module("parbaked.eject")
        dump = module._dump_table_csv

        def fail_after_users(engine, model, path):
            if model is not User:
                raise OSError("synthetic eject failure")
            return dump(engine, model, path)

        monkeypatch.setattr(module, "_dump_table_csv", fail_after_users)
    else:
        replace = Path.replace

        def fail_at_manifest(path, target):
            if target == manifest and path.name == manifest.name:
                assert users.read_bytes() != old_csv
                assert not manifest.exists()
                raise OSError("synthetic eject failure")
            return replace(path, target)

        monkeypatch.setattr(Path, "replace", fail_at_manifest)

    with pytest.raises(OSError, match="synthetic eject failure"):
        eject(out, config=config)
    assert users.read_bytes() == old_csv
    assert manifest.read_text() == old_manifest


def test_eject_csv_round_trip_after_verification(tmp_path: Path) -> None:
    """A *verified* user has a non-NULL ``email_verified_at`` and a
    NULL ``approved_at`` (admin hasn't approved yet). Make sure the
    mixed-null-and-value case round-trips too — the marker must NOT
    consume real ISO 8601 timestamps as if they were null.
    """
    config = _seed_db_with_unverified_user(tmp_path)
    # Forcibly mark alice as verified.
    engine = create_engine(config.database_url)
    with Session(engine) as session:
        from sqlmodel import select

        alice = session.exec(select(User).where(User.email == "alice@example.com")).one()
        alice.email_verified_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        session.add(alice)
        session.commit()

    out = eject(tmp_path / "export", config=config)
    rows = _read_users_csv(out)
    raw = rows[0]

    assert raw["email_verified_at"] != _NULL_MARKER
    assert "2026-01-01" in raw["email_verified_at"]
    assert raw["approved_at"] == _NULL_MARKER

    hydrated = {k: _deserialize_cell(v) for k, v in raw.items()}
    rehydrated = User(**hydrated)

    # Real datetime ISO 8601 cells survive the round-trip unchanged
    # (SQLModel ``table=True`` doesn't coerce on construct; the on-disk
    # ISO 8601 string is what Postgres / SQLite parse on a real
    # ``COPY ... FROM`` load — pin that the cell is non-null AND the
    # ISO 8601 shape).
    assert rehydrated.email_verified_at is not None
    assert "2026-01-01" in str(rehydrated.email_verified_at)
    assert rehydrated.approved_at is None


def test_null_marker_is_postgres_copy_convention() -> None:
    """Pin the marker value so a future "let's pick a different
    convention" change must update the doc + the tests together.

    The PostgreSQL ``COPY`` command's default NULL representation is
    ``\\N``. Operators using ``\\copy users FROM 'users.csv' WITH (NULL
    '\\N')`` get native round-trip semantics from psql — no parbaked
    decoder needed. The marker is the contract.
    """
    assert _NULL_MARKER == "\\N"
