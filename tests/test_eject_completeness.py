"""``parbaked eject`` is complete — DB CSVs round-trip, and the consumer
code rides along (#811, #812).

The off-boarding promise is "you can walk away with your data AND your
code." Pre-#811 / #812 eject only delivered half of that:

- #811: CSV round-trip silently broke on nullable datetime columns —
  the writer emitted ``""`` for SQL NULL, indistinguishable from a
  genuine empty string, and SQLModel rejected ``""`` as a non-parseable
  timestamp on re-import.
- #812: eject copied schema + CSVs + Dockerfile + fly.toml but NOT the
  consumer's actual application code (``hooks.py``, ``models.py``,
  ``routes/``, ``pyproject.toml``). The operator got the DB but had
  to rewrite every route, hook, and SQLModel from scratch to redeploy.

These tests pin the joint contract: the on-disk CSVs round-trip
byte-identical for empty datetime cells via the canonical NULL marker
(``\\N``), AND the export contains a self-contained project layout the
operator can deploy without parbaked. The whitelist guard pins what
must NOT leak (``.env``, ``.parbaked/``, ``.venv/``, ``*.db``) — eject
is a "you give me a directory, I give you the world's most boring
zip of your service" tool, not a tarpit for secrets.
"""

from __future__ import annotations

import csv
import os
import sys
from io import StringIO
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from sqlmodel import Session, SQLModel, create_engine

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.eject import (
    _CONSUMER_CODE_DIRS,
    _CONSUMER_CODE_FILES,
    _NULL_MARKER,
    _PARBAKED_OWNED_TABLES,
    _deserialize_cell,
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
    # Eject calls ``_autoload_consumer_models`` which imports the
    # cwd's ``models.py`` (if any) into ``sys.modules['models']``.
    # Our fixture scaffolds a stub ``models.py`` in ``tmp_path``;
    # without this cleanup, the cached module leaks into
    # ``tests/test_examples.py`` and breaks its
    # ``from models import UserProfile`` import for the
    # ``per_user_data`` example fixture. Pop before AND after so
    # we're robust to whatever order pytest interleaves tests in.
    sys.modules.pop("models", None)
    yield
    sys.modules.pop("models", None)
    _clear_consumer_tables()


def _bring_up_parbaked(tmp_path: Path) -> ParbakedConfig:
    """Stand up a parbaked instance in ``tmp_path`` with one user
    inserted directly into the DB (status=pending so every nullable
    datetime column is ``None`` — the #811 hard case).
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
        session.add(
            User(
                id=uuid4(),
                email="alice@example.com",
                name="Alice",
                password_hash="$2b$12$" + "x" * 53,
                status=UserStatus.pending,
                email_verified_at=None,
                approved_at=None,
                revoked_at=None,
            )
        )
        session.commit()
    return pb.config


def _scaffold_consumer_project(tmp_path: Path) -> None:
    """Drop the four whitelist files into ``tmp_path`` so eject has
    something to copy. Mirrors the starter scaffold's shape: a
    top-level ``hooks.py`` / ``models.py`` / ``pyproject.toml`` plus a
    ``routes/`` package with one module.

    Each file gets a distinct content marker so the round-trip test
    can assert the actual bytes landed in the export (not just the
    filename).
    """
    # parbaked.toml so ``require_in_project`` is happy if a future
    # variant of the test routes through the CLI.
    (tmp_path / "parbaked.toml").write_text("# test scaffold\n")

    (tmp_path / "hooks.py").write_text(
        "# consumer hooks scaffold — #812 fixture\ndef on_signup(user):\n    pass\n"
    )
    (tmp_path / "models.py").write_text(
        "# consumer models scaffold — #812 fixture\n"
        "# (intentionally no SQLModel decls so we don't pollute metadata)\n"
    )
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "myapp"\nversion = "0.1.0"\n')
    routes = tmp_path / "routes"
    routes.mkdir()
    (routes / "__init__.py").write_text("")
    (routes / "hello.py").write_text(
        "# consumer route scaffold — #812 fixture\n"
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('/hello')\n"
        "def hello():\n"
        "    return {'ok': True}\n"
    )


# ---------------------------------------------------------------- #811


def test_csv_round_trip_byte_identical_for_empty_datetime(tmp_path: Path) -> None:
    """The #811 byte-identical round-trip: eject the project, read the
    users.csv back, write the rehydrated rows out again with the same
    encoder, assert the bytes are unchanged.

    This is the deeper contract behind the marker — the writer is
    deterministic AND symmetric with the reader. A future change that
    silently broke either side (e.g. ``None`` → ``""`` again) would
    fail at the byte-comparison step even before SQLModel got involved.
    """
    config = _bring_up_parbaked(tmp_path)
    out = eject(tmp_path / "export", config=config)

    csv_bytes_before = (out / "data" / "users.csv").read_bytes()

    # Read, decode through the documented helper, and re-encode using
    # csv.writer with the same dialect parbaked emits.
    with (out / "data" / "users.csv").open(newline="") as fh:
        reader = csv.reader(fh)
        rows = list(reader)

    # Round-trip each cell through the deserialize → re-serialize cycle.
    # ``_deserialize_cell`` is the public reader contract.
    from parbaked.eject import _serialize_cell

    header = rows[0]
    rebuilt = [header]
    for row in rows[1:]:
        rebuilt_row = []
        for column, cell in zip(header, row, strict=True):
            decoded = _deserialize_cell(cell)
            # The CSV reader yields strings; restore the new integer column
            # as a typed import would before writing with QUOTE_NONNUMERIC.
            if column == "failed_login_attempts":
                decoded = int(decoded)
            rebuilt_row.append(_serialize_cell(decoded))
        rebuilt.append(rebuilt_row)

    # Write the rebuilt rows out with the exact same csv settings the
    # eject writer uses (QUOTE_NONNUMERIC, default dialect, UTF-8).
    sink = StringIO()
    writer = csv.writer(sink, quoting=csv.QUOTE_NONNUMERIC)
    for row in rebuilt:
        writer.writerow(row)
    csv_bytes_after = sink.getvalue().encode("utf-8")

    assert csv_bytes_before == csv_bytes_after, (
        "CSV round-trip is not byte-identical for empty-datetime rows. "
        'Pre-#811 the unset datetime cell wrote as "" and re-emitted as \\N '
        "(or vice versa); this test pins the contract that the marker "
        "survives a full read/write cycle unchanged."
    )


def test_csv_empty_datetime_decodes_to_python_none(tmp_path: Path) -> None:
    """The headline #811 promise from the data-format-guarantees doc:
    a CSV cell containing ``\\N`` decodes to Python ``None``, not the
    string ``"\\N"`` and not the empty string. Pin this on a row whose
    ``email_verified_at`` / ``approved_at`` / ``revoked_at`` were all
    NULL at insert time.
    """
    config = _bring_up_parbaked(tmp_path)
    out = eject(tmp_path / "export", config=config)

    with (out / "data" / "users.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    raw = rows[0]

    # On disk: canonical NULL marker.
    assert raw["email_verified_at"] == _NULL_MARKER
    assert raw["approved_at"] == _NULL_MARKER
    assert raw["revoked_at"] == _NULL_MARKER

    # Through the decoder: Python None.
    assert _deserialize_cell(raw["email_verified_at"]) is None
    assert _deserialize_cell(raw["approved_at"]) is None
    assert _deserialize_cell(raw["revoked_at"]) is None


# ---------------------------------------------------------------- #812


def test_eject_copies_consumer_hooks_py(tmp_path: Path) -> None:
    """``hooks.py`` at the project root must land in the export
    verbatim (#812). Pre-fix the file was silently dropped — operators
    moving to a non-parbaked deploy lost every auth-lifecycle callback
    they'd written.
    """
    config = _bring_up_parbaked(tmp_path)
    _scaffold_consumer_project(tmp_path)
    out = eject(tmp_path / "export", config=config)

    copied = out / "hooks.py"
    assert copied.is_file(), "hooks.py must land in the export"
    assert "on_signup" in copied.read_text()


def test_eject_copies_consumer_models_py(tmp_path: Path) -> None:
    """``models.py`` at the project root must land in the export
    verbatim (#812). The CSVs alone don't reconstruct the consumer's
    SQLModel class definitions — those live in models.py.
    """
    config = _bring_up_parbaked(tmp_path)
    _scaffold_consumer_project(tmp_path)
    out = eject(tmp_path / "export", config=config)

    copied = out / "models.py"
    assert copied.is_file()
    assert "consumer models scaffold" in copied.read_text()


def test_eject_copies_consumer_routes_dir(tmp_path: Path) -> None:
    """The ``routes/`` directory must round-trip recursively (#812).
    Pre-fix the operator's actual HTTP surface was missing from the
    export — they got the schema but not the routes that served it.
    """
    config = _bring_up_parbaked(tmp_path)
    _scaffold_consumer_project(tmp_path)
    out = eject(tmp_path / "export", config=config)

    assert (out / "routes").is_dir()
    assert (out / "routes" / "__init__.py").is_file()
    assert (out / "routes" / "hello.py").is_file()
    assert "@router.get('/hello')" in (out / "routes" / "hello.py").read_text()


def test_eject_copies_pyproject_toml(tmp_path: Path) -> None:
    """``pyproject.toml`` must land in the export (#812). Without it
    the operator can't reproduce the dependency set the running app
    relied on — they'd have to reverse-engineer requirements.txt from
    every import.
    """
    config = _bring_up_parbaked(tmp_path)
    _scaffold_consumer_project(tmp_path)
    out = eject(tmp_path / "export", config=config)

    copied = out / "pyproject.toml"
    assert copied.is_file()
    assert 'name = "myapp"' in copied.read_text()


def test_eject_consumer_code_listed_in_manifest(tmp_path: Path) -> None:
    """Every copied consumer file should appear in MANIFEST.md's
    consumer-code section so the operator can audit what's inside
    without untarring (#812).
    """
    config = _bring_up_parbaked(tmp_path)
    _scaffold_consumer_project(tmp_path)
    out = eject(tmp_path / "export", config=config)

    manifest = (out / "MANIFEST.md").read_text()
    assert "Consumer code" in manifest
    assert "hooks.py" in manifest
    assert "models.py" in manifest
    assert "pyproject.toml" in manifest
    assert "routes/hello.py" in manifest


def test_eject_skips_missing_whitelist_entries(tmp_path: Path) -> None:
    """The whitelist is permissive about absences — a consumer who
    hasn't written ``hooks.py`` yet still gets a successful eject
    (#812). Eject must not crash on a half-scaffolded project.
    """
    config = _bring_up_parbaked(tmp_path)
    # Only land models.py, no hooks/routes/pyproject — the bare-minimum
    # post-``parbaked new`` shape might already have all of them, but the
    # partial shape must work too.
    (tmp_path / "models.py").write_text("# only models\n")

    out = eject(tmp_path / "export", config=config)
    assert (out / "models.py").is_file()
    assert not (out / "hooks.py").exists()
    assert not (out / "routes").exists()
    # ``pyproject.toml`` may NOT exist in the export (consumer never
    # scaffolded it).
    assert not (out / "pyproject.toml").exists()


# ---------------------------------------------------------------- whitelist guard


def test_eject_does_not_copy_dot_env(tmp_path: Path) -> None:
    """``.env`` is the canonical place consumers put production
    secrets (DB URLs, JWT secrets, API keys). It must NEVER land in
    the export (#812 security). Pre-fix a naive "copy everything in
    the project root" approach would have shipped these to the
    operator's eject archive and out into whatever Slack channel /
    bug-tracker attachment they pasted the tarball into.
    """
    config = _bring_up_parbaked(tmp_path)
    (tmp_path / ".env").write_text("PARBAKED_JWT_SECRET=super-secret-do-not-leak\n")

    out = eject(tmp_path / "export", config=config)

    assert not (out / ".env").exists(), (
        ".env must NEVER be copied — consumer production secrets live there"
    )


def test_eject_does_not_copy_env_dot_variants(tmp_path: Path) -> None:
    """``.env.local`` / ``.env.production`` / etc. — every dotenv
    variant convention. Same security contract as ``.env``: explicit
    block at the exclusion layer (#812).
    """
    config = _bring_up_parbaked(tmp_path)
    (tmp_path / ".env.local").write_text("SECRET=local\n")
    (tmp_path / ".env.production").write_text("SECRET=prod\n")
    # ``.env.example`` is fine in the consumer's project, but eject
    # ALWAYS writes its own parbaked-runtime ``.env.example`` and
    # never copies a consumer-supplied one (which could itself
    # contain real values by mistake).

    out = eject(tmp_path / "export", config=config)

    assert not (out / ".env.local").exists()
    assert not (out / ".env.production").exists()


def test_eject_does_not_copy_dot_parbaked_dir(tmp_path: Path) -> None:
    """``.parbaked/`` contains the runtime secrets file
    (``.parbaked.json`` with the JWT secret + admin password). It is
    NEVER copied (#812 security). Operators reading the export
    archive must not also receive the live signing key.
    """
    config = _bring_up_parbaked(tmp_path)
    parbaked_dir = tmp_path / ".parbaked"
    parbaked_dir.mkdir()
    (parbaked_dir / "secrets.json").write_text('{"jwt_secret": "live-key"}\n')

    out = eject(tmp_path / "export", config=config)

    assert not (out / ".parbaked").exists()


def test_eject_does_not_copy_dot_venv(tmp_path: Path) -> None:
    """``.venv/`` is GB of platform-specific binaries (every consumer's
    Python interpreter is in there, plus every wheel they've installed).
    Copying it into the export would bloat the archive by orders of
    magnitude AND leak machine-specific paths. (#812)
    """
    config = _bring_up_parbaked(tmp_path)
    venv = tmp_path / ".venv"
    venv.mkdir()
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")

    out = eject(tmp_path / "export", config=config)

    assert not (out / ".venv").exists()


def test_eject_does_not_copy_sqlite_db_files(tmp_path: Path) -> None:
    """SQLite DB files at the project root must not be copied (#812).
    The CSVs in ``data/`` already carry the row data; the raw .db
    file would duplicate the payload AND carry internal kernel state
    (admin nonces, revocations) the operator may not want round-tripped
    verbatim. Glob match — ``*.db`` / ``*.sqlite`` / ``*.sqlite3``.
    """
    config = _bring_up_parbaked(tmp_path)
    # The bring-up already created parbaked.db at the project root.
    # Belt-and-braces: also drop a consumer-named DB.
    (tmp_path / "myapp.db").write_text("not really a db, just bytes")
    (tmp_path / "cache.sqlite3").write_text("ditto")

    out = eject(tmp_path / "export", config=config)

    assert not (out / "parbaked.db").exists()
    assert not (out / "myapp.db").exists()
    assert not (out / "cache.sqlite3").exists()


def test_eject_does_not_copy_pycache(tmp_path: Path) -> None:
    """``__pycache__`` directories within a copied ``routes/`` (or
    ``models/``) directory must be pruned by the exclusion walk (#812).
    Pre-fix the recursive copy would have shipped compiled .pyc files
    keyed to the consumer's Python version — noise that breaks on any
    other interpreter.
    """
    config = _bring_up_parbaked(tmp_path)
    routes = tmp_path / "routes"
    routes.mkdir()
    (routes / "__init__.py").write_text("")
    (routes / "hello.py").write_text("# real route\n")
    pycache = routes / "__pycache__"
    pycache.mkdir()
    (pycache / "hello.cpython-312.pyc").write_bytes(b"\x00\x00fake bytecode")

    out = eject(tmp_path / "export", config=config)

    assert (out / "routes" / "hello.py").exists()
    assert not (out / "routes" / "__pycache__").exists(), (
        "__pycache__ must be pruned from copied directories"
    )


def test_eject_does_not_copy_dot_git(tmp_path: Path) -> None:
    """``.git/`` directories must not ride along (#812). The repo
    history is the consumer's; bundling it into the eject archive
    would leak commit metadata + branch names + (worst case) any
    accidentally-committed secrets in the history.
    """
    config = _bring_up_parbaked(tmp_path)
    git = tmp_path / ".git"
    git.mkdir()
    (git / "config").write_text("[core]\n  bare = false\n")

    out = eject(tmp_path / "export", config=config)

    assert not (out / ".git").exists()


def test_whitelist_constants_are_intentionally_narrow() -> None:
    """Pin the exact whitelist. A future PR adding to either tuple
    must update this assertion AND the manifest renderer's "consumer
    code" section AND the docs/data-format-guarantees.md page. The
    explicit assertion makes "we accidentally widened the surface"
    a loud test failure.
    """
    assert _CONSUMER_CODE_FILES == ("hooks.py", "models.py", "pyproject.toml", "seed.py")
    assert _CONSUMER_CODE_DIRS == ("routes", "models", "web")


# ---------------------------------------------------------------- combined


def test_eject_complete_round_trip(tmp_path: Path) -> None:
    """Headline contract: a fully-scaffolded consumer project ejects
    into a self-contained archive containing both the data (CSVs that
    round-trip through the NULL marker) AND the code (hooks, models,
    routes, pyproject). The operator can take ``parbaked-export/``
    anywhere and have everything they need to redeploy without
    parbaked.
    """
    config = _bring_up_parbaked(tmp_path)
    _scaffold_consumer_project(tmp_path)
    out = eject(tmp_path / "export", config=config)

    # Kernel runtime artifacts (preserved from #60 contract).
    assert (out / "schema.postgres.sql").is_file()
    assert (out / "schema.sqlite.sql").is_file()
    assert (out / "schema.sql").is_file()
    assert (out / "data" / "users.csv").is_file()
    assert (out / "Dockerfile").is_file()
    assert (out / "fly.toml").is_file()
    assert (out / ".env.example").is_file()
    assert (out / "MANIFEST.md").is_file()

    # Consumer code (new in #812).
    assert (out / "hooks.py").is_file()
    assert (out / "models.py").is_file()
    assert (out / "pyproject.toml").is_file()
    assert (out / "routes" / "hello.py").is_file()

    # CSV NULL contract (#811).
    with (out / "data" / "users.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["email_verified_at"] == _NULL_MARKER
    assert _deserialize_cell(rows[0]["email_verified_at"]) is None
