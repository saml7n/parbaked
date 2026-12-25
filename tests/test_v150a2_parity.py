"""Regression coverage for MCP eject, MCP approval, and HTTP signup."""

import csv
import os
import subprocess
import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Field, Session, SQLModel, create_engine, select

from parbaked.auth._email_shape import DISPLAY_NAME_EMAIL_ERROR
from parbaked.auth.models import User
from parbaked.mcp.server import tool_eject, tool_users_approve

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'source.db'}")
    (tmp_path / "parbaked.toml").write_text('app_name = "parity-test"\n')
    return tmp_path


@pytest.mark.parametrize("package", [False, True], ids=["module", "package"])
def test_mcp_eject_exports_previously_imported_consumer_tables(
    project: Path, monkeypatch: pytest.MonkeyPatch, package: bool
) -> None:
    class OutsideModelsNote(SQLModel, table=True):
        id: int = Field(primary_key=True)

    monkeypatch.delitem(sys.modules, "models", raising=False)
    if package:
        (project / "models").mkdir()
        (project / "models/__init__.py").write_text("from .notes import ExportParityNote\n")
        model_file = project / "models/notes.py"
    else:
        model_file = project / "models.py"
    model_file.write_text(
        textwrap.dedent("""\
        from sqlmodel import Field, SQLModel

        class ExportParityNote(SQLModel, table=True):
            id: int = Field(primary_key=True)
            body: str
        """)
    )

    try:
        first = tool_eject("first")
        assert first["ok"] and not first["warnings"], first
        engine = create_engine(f"sqlite:///{project / 'source.db'}")
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql("INSERT INTO exportparitynote VALUES (1, 'keep me')")
        finally:
            engine.dispose()

        second = tool_eject("second")
        assert second["ok"] and not second["warnings"], second
        assert second["skipped_tables"] == []
        assert "data/exportparitynote.csv" in second["files"]
        with (project / "second/data/exportparitynote.csv").open(newline="") as dump:
            assert list(csv.DictReader(dump)) == [{"id": "1", "body": "keep me"}]
        for dialect in ("sqlite", "postgres"):
            assert (
                "CREATE TABLE exportparitynote"
                in (project / f"second/schema.{dialect}.sql").read_text()
            )

        with model_file.open("a") as source:
            source.write(
                "\nclass ExportParityTag(SQLModel, table=True):\n"
                "    id: int = Field(primary_key=True)\n"
                "    label: str\n"
            )
        engine = create_engine(f"sqlite:///{project / 'source.db'}")
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "CREATE TABLE exportparitytag (id INTEGER PRIMARY KEY, label TEXT NOT NULL)"
                )
                connection.exec_driver_sql("INSERT INTO exportparitytag VALUES (2, 'new')")
        finally:
            engine.dispose()

        after_edit = tool_eject("after_edit")
        assert after_edit["ok"] and not after_edit["warnings"], after_edit
        assert after_edit["skipped_tables"] == []
        assert {"data/exportparitynote.csv", "data/exportparitytag.csv"} <= set(after_edit["files"])
        assert SQLModel.metadata.tables["outsidemodelsnote"] is OutsideModelsNote.__table__
        assert "data/outsidemodelsnote.csv" in after_edit["files"]
        with (project / "after_edit/data/exportparitytag.csv").open(newline="") as dump:
            assert list(csv.DictReader(dump)) == [{"id": "2", "label": "new"}]
    finally:
        for name in ("models", "models.notes"):
            sys.modules.pop(name, None)
        for name in ("exportparitynote", "exportparitytag", "outsidemodelsnote"):
            if (table := SQLModel.metadata.tables.get(name)) is not None:
                SQLModel.metadata.remove(table)


def test_mcp_eject_retries_after_partial_models_import(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(sys.modules, "models", raising=False)
    (project / "models").mkdir()
    entry = project / "models/__init__.py"
    imports = "from .retry import ReloadRetryNote\n"
    entry.write_text(imports)
    (project / "models/retry.py").write_text(
        textwrap.dedent("""\
        from sqlmodel import Field, SQLModel

        class ReloadRetryNote(SQLModel, table=True):
            id: int = Field(primary_key=True)
        """)
    )

    try:
        initial = tool_eject("initial")
        assert initial["ok"] and not initial["warnings"], initial
        entry.write_text(imports + 'raise RuntimeError("incomplete models edit")\n')
        failed = tool_eject("broken")
        assert failed["ok"] and any("incomplete models edit" in msg for msg in failed["warnings"])
        assert "reloadretrynote" not in SQLModel.metadata.tables
        assert "models" not in sys.modules
        assert "models.retry" not in sys.modules

        entry.write_text(imports + "# Fixed\n")
        recovered = tool_eject("recovered")
        assert recovered["ok"] and not recovered["warnings"], recovered
        assert "data/reloadretrynote.csv" in recovered["files"]
    finally:
        for name in ("models", "models.retry"):
            sys.modules.pop(name, None)
        if (table := SQLModel.metadata.tables.get("reloadretrynote")) is not None:
            SQLModel.metadata.remove(table)


@pytest.mark.parametrize(
    ("url_setting", "marker", "running", "expected"),
    [
        (None, "8765", True, "http://localhost:8765"),
        ("PARBAKED_APP_URL", "8765", True, "https://app.example.com"),
        ("parbaked_app_url", "8765", True, "https://app.example.com"),
        (None, "8765", False, "http://localhost:8000"),
        (None, "²", False, "http://localhost:8000"),
        (None, "9" * 5000, False, "http://localhost:8000"),
    ],
    ids=[
        "dev-port",
        "explicit-base-url",
        "lowercase-base-url",
        "stale-port",
        "non-ascii-port",
        "oversized-port",
    ],
)
def test_mcp_approve_uses_resolved_base_url(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    url_setting: str | None,
    marker: str,
    running: bool,
    expected: str,
) -> None:
    if url_setting:
        monkeypatch.setenv(url_setting, "https://app.example.com/")
    (project / ".parbaked").mkdir()
    (project / ".parbaked/dev_port").write_text(f"{marker}\n", encoding="utf-8")
    monkeypatch.setattr(
        "parbaked.cli.ops._port_in_use", lambda host, port: running and port == 8765
    )

    engine = create_engine(f"sqlite:///{project / 'source.db'}")
    try:
        User.__table__.create(engine)
        with Session(engine) as session:
            session.add(
                User(
                    email="alice@example.com",
                    name="Alice",
                    password_hash="unused",
                    email_verified_at=datetime.now(UTC),
                )
            )
            session.commit()
    finally:
        engine.dispose()

    result = tool_users_approve("alice@example.com")
    assert result["ok"] and result["changed"], result
    assert f"\n  {expected}/\n" in result["email_preview"]
    assert f'href="{expected}/"' in result["email_preview"]


@pytest.mark.parametrize(
    "address",
    ["Alice <alice@example.com>", "<alice@example.com>", f"{'A' * 255} <alice@example.com>"],
)
def test_http_signup_rejects_display_name_email(
    client: TestClient, engine, email_buffer, address: str
) -> None:
    response = client.post(
        "/auth/signup",
        json={"email": address, "name": "Alice", "password": "longenoughpassword"},
    )
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail[0]["loc"] == ["body", "email"]
    assert DISPLAY_NAME_EMAIL_ERROR in detail[0]["msg"]
    with Session(engine) as session:
        assert session.exec(select(User)).first() is None
    assert email_buffer.getvalue() == ""


def test_ejected_standalone_signup_requires_bare_email(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    out = tool_eject("standalone", standalone=True)
    assert out["ok"], out
    check = """
import sys
from fastapi.testclient import TestClient
from main import app

assert str(app.state.engine.url) == "sqlite://"
payload = {"email": "Alice <alice@example.com>", "name": "Alice", "password": "test-password"}
with TestClient(app) as client:
    rejected = client.post("/auth/signup", json=payload)
    assert rejected.status_code == 422, rejected.text
    detail = rejected.json()["detail"][0]
    assert detail["loc"] == ["body", "email"], detail
    assert sys.argv[1] in detail["msg"], detail
    accepted = client.post("/auth/signup", json={**payload, "email": "alice@example.com"})
    assert accepted.status_code == 201, accepted.text
"""
    result = subprocess.run(
        [sys.executable, "-c", check, DISPLAY_NAME_EMAIL_ERROR],
        cwd=project / "standalone",
        env={**os.environ, "ENV": "test", "PARBAKED_DATABASE_URL": "sqlite://", "PYTHONPATH": ""},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
