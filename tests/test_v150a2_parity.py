"""Regression coverage for MCP eject, MCP approval, and HTTP signup."""

import csv
import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, select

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
    monkeypatch.delitem(sys.modules, "models", raising=False)
    if package:
        (project / "models").mkdir()
        model_file = project / "models/__init__.py"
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
    finally:
        sys.modules.pop("models", None)
        table = SQLModel.metadata.tables.get("exportparitynote")
        if table is not None:
            SQLModel.metadata.remove(table)


@pytest.mark.parametrize(
    ("app_url", "running", "expected"),
    [
        (None, True, "http://localhost:8765"),
        ("https://app.example.com/", True, "https://app.example.com"),
        (None, False, "http://localhost:8000"),
    ],
    ids=["dev-port", "explicit-base-url", "stale-port"],
)
def test_mcp_approve_uses_resolved_base_url(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    app_url: str | None,
    running: bool,
    expected: str,
) -> None:
    if app_url:
        monkeypatch.setenv("PARBAKED_APP_URL", app_url)
    (project / ".parbaked").mkdir()
    (project / ".parbaked/dev_port").write_text("8765\n")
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
