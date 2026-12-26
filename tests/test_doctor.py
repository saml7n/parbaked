"""Regression tests for ``parbaked doctor`` CLI and MCP ``doctor`` tool (#1026)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from collections import namedtuple
from pathlib import Path

import pytest
from sqlmodel import SQLModel, create_engine
from typer.testing import CliRunner

from parbaked.cli.main import app
from parbaked.mcp import server as mcp
from parbaked.migrations import LATEST_VERSION, apply_migrations

runner = CliRunner()

_DiskUsage = namedtuple("usage", ["total", "used", "free"])


def _init_healthy_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a minimal healthy parbaked project with an initialised SQLite DB."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "docapp"\napp_url = "http://localhost:8000"\n',
        encoding="utf-8",
    )
    db_file = tmp_path / "app.db"
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "s" * 40)
    monkeypatch.setenv("PARBAKED_ADMIN_PASSWORD", "super-strong-pass-123")
    monkeypatch.setenv("PARBAKED_ENV", "development")

    import parbaked.auth.models  # noqa: F401
    import parbaked.queue  # noqa: F401

    engine = create_engine(f"sqlite:///{db_file}")
    try:
        SQLModel.metadata.create_all(engine)
        apply_migrations(engine)
    finally:
        engine.dispose()
    return db_file


def _checks_by_name(payload: dict) -> dict[str, dict]:
    return {c["name"]: c for c in payload["checks"]}


class TestDoctorHealthy:
    def test_healthy_project_mcp_and_cli_json(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        _init_healthy_project(tmp_path, monkeypatch)

        assert "doctor" in mcp.TOOLS
        payload = mcp.tool_doctor()
        assert payload["ok"] is True
        assert payload["healthy"] is True
        assert payload["summary"]["fail"] == 0
        checks = _checks_by_name(payload)
        assert checks["sqlite_integrity"]["status"] == "pass"
        assert checks["schema_drift"]["status"] == "pass"
        assert checks["disk_headroom"]["status"] == "pass"
        assert checks["secrets"]["status"] == "pass"
        assert checks["migrations"]["status"] == "pass"
        assert checks["email"]["status"] == "pass"
        assert checks["fly_readiness"]["status"] == "pass"

        res = runner.invoke(app, ["doctor", "--json"])
        assert res.exit_code == 0, res.output
        cli_payload = json.loads(res.stdout)
        assert cli_payload["ok"] is True
        assert cli_payload["healthy"] is True
        assert _checks_by_name(cli_payload)["sqlite_integrity"]["status"] == "pass"

    def test_healthy_project_cli_human(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        _init_healthy_project(tmp_path, monkeypatch)

        res = runner.invoke(app, ["doctor"])
        assert res.exit_code == 0, res.output
        assert "sqlite_integrity" in res.output
        assert "schema_drift" in res.output
        assert "migrations" in res.output


class TestDoctorSqliteIntegrity:
    def test_corrupt_sqlite_db_fails(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        db_file = _init_healthy_project(tmp_path, monkeypatch)
        db_file.write_bytes(b"not a valid sqlite database header" * 16)

        payload = mcp.tool_doctor()
        assert payload["ok"] is False
        assert payload["healthy"] is False
        checks = _checks_by_name(payload)
        assert checks["sqlite_integrity"]["status"] == "fail"

        res = runner.invoke(app, ["doctor", "--json"])
        assert res.exit_code == 1
        assert json.loads(res.stdout)["ok"] is False


class TestDoctorSchemaDrift:
    def test_missing_column_after_models_edit_fails(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        db_file = _init_healthy_project(tmp_path, monkeypatch)

        # Create initial models.py and create its table in the DB.
        (tmp_path / "models.py").write_text(
            "from sqlmodel import Field, SQLModel\n\n"
            "class Note(SQLModel, table=True):\n"
            "    id: int | None = Field(default=None, primary_key=True)\n"
            "    body: str\n",
            encoding="utf-8",
        )
        conn = sqlite3.connect(db_file)
        try:
            conn.execute("CREATE TABLE note (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
            conn.commit()
        finally:
            conn.close()

        # Healthy before edit.
        before = mcp.tool_doctor()
        assert _checks_by_name(before)["schema_drift"]["status"] == "pass"

        # Edit models.py to add a new column without migrating the DB.
        (tmp_path / "models.py").write_text(
            "from sqlmodel import Field, SQLModel\n\n"
            "class Note(SQLModel, table=True):\n"
            "    id: int | None = Field(default=None, primary_key=True)\n"
            "    body: str\n"
            "    priority: int = 0\n",
            encoding="utf-8",
        )

        after = mcp.tool_doctor()
        assert after["ok"] is False
        drift = _checks_by_name(after)["schema_drift"]
        assert drift["status"] == "fail"
        assert "priority" in drift["message"]
        assert drift["detail"]["missing_columns"]["note"] == ["priority"]


class TestDoctorDiskHeadroom:
    def test_low_and_critical_disk_headroom(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        _init_healthy_project(tmp_path, monkeypatch)

        # Warn threshold (< 500 MB, >= 100 MB)
        monkeypatch.setattr(
            shutil,
            "disk_usage",
            lambda _path: _DiskUsage(
                total=10 * 1024**3,
                used=9 * 1024**3,
                free=250 * 1024**2,
            ),
        )
        warn_payload = mcp.tool_doctor()
        assert warn_payload["ok"] is True
        assert _checks_by_name(warn_payload)["disk_headroom"]["status"] == "warn"

        # Fail threshold (< 100 MB)
        monkeypatch.setattr(
            shutil,
            "disk_usage",
            lambda _path: _DiskUsage(
                total=10 * 1024**3,
                used=10 * 1024**3,
                free=50 * 1024**2,
            ),
        )
        fail_payload = mcp.tool_doctor()
        assert fail_payload["ok"] is False
        assert _checks_by_name(fail_payload)["disk_headroom"]["status"] == "fail"


class TestDoctorSecrets:
    def test_weak_secrets_and_no_value_leak(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        _init_healthy_project(tmp_path, monkeypatch)
        secret_val = "short-secret-value-xyz"
        monkeypatch.setenv("PARBAKED_JWT_SECRET", secret_val)
        monkeypatch.setenv("PARBAKED_ADMIN_PASSWORD", "tiny")

        # In dev, short secrets warn rather than fail.
        dev_payload = mcp.tool_doctor()
        assert _checks_by_name(dev_payload)["secrets"]["status"] == "warn"
        assert secret_val not in json.dumps(dev_payload)

        # In production, short jwt_secret fails fast with error envelope and no secret leak.
        monkeypatch.setenv("PARBAKED_ENV", "production")
        monkeypatch.setenv("PARBAKED_APP_URL", "https://example.com")
        prod_payload = mcp.tool_doctor()
        assert prod_payload["ok"] is False
        assert secret_val not in json.dumps(prod_payload)

        # In production with persisted approval_token_secret in .parbaked.json, secrets check fails.
        monkeypatch.setenv("PARBAKED_JWT_SECRET", "s" * 40)
        monkeypatch.delenv("PARBAKED_APPROVAL_TOKEN_SECRET", raising=False)
        (tmp_path / ".parbaked.json").write_text(
            json.dumps({"approval_token_secret": "persisted" + "x" * 32}),
            encoding="utf-8",
        )
        prod_persisted = mcp.tool_doctor()
        assert prod_persisted["ok"] is False
        assert ".parbaked.json" in _checks_by_name(prod_persisted)["secrets"]["message"]
        assert "persisted" not in json.dumps(prod_persisted)


class TestDoctorMigrations:
    def test_pending_migrations_fail(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        db_file = _init_healthy_project(tmp_path, monkeypatch)
        latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
        assert latest >= 2

        conn = sqlite3.connect(db_file)
        try:
            conn.execute("UPDATE _parbaked_schema_version SET version = ?", (latest - 1,))
            conn.commit()
        finally:
            conn.close()

        payload = mcp.tool_doctor()
        assert payload["ok"] is False
        mig = _checks_by_name(payload)["migrations"]
        assert mig["status"] == "fail"
        assert "Pending migrations" in mig["message"]


class TestDoctorEmail:
    @pytest.mark.parametrize(
        ("env", "sender_env", "status"),
        [
            ("production", None, "fail"),
            ("production", "PARBAKED_FROM_EMAIL", "pass"),
            ("production", "PARBAKED_MAIL_FROM", "pass"),
            ("development", None, "warn"),
        ],
    )
    def test_smtp_sender_preflight(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
        env: str,
        sender_env: str | None,
        status: str,
    ) -> None:
        _init_healthy_project(tmp_path, monkeypatch)
        monkeypatch.setenv("PARBAKED_ENV", env)
        monkeypatch.setenv("PARBAKED_APP_URL", "https://example.com")
        monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "a" * 48)
        monkeypatch.setenv("PARBAKED_SMTP_HOST", "smtp.example.com")
        if sender_env:
            monkeypatch.setenv(sender_env, "sender@example.com")

        healthy = status != "fail"
        human = runner.invoke(app, ["doctor"])
        structured = runner.invoke(app, ["doctor", "--json"])
        for result in (human, structured):
            assert result.exit_code == (0 if healthy else 1), result.output
            if sender_env is None:
                hint = "PARBAKED_FROM_EMAIL or PARBAKED_MAIL_FROM"
                assert hint in " ".join(result.output.split())

        payload = json.loads(structured.stdout)
        assert payload["ok"] is healthy
        assert payload["healthy"] is healthy
        assert payload["summary"]["fail"] == int(not healthy)
        email_check = _checks_by_name(payload)["email"]
        assert email_check["status"] == status
        assert email_check["detail"]["mode"] == "smtp"

    def test_resend_sandbox_sender_warns(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        _init_healthy_project(tmp_path, monkeypatch)
        monkeypatch.setenv("PARBAKED_RESEND_KEY", "re_test_1234567890")
        monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
        monkeypatch.delenv("PARBAKED_MAIL_FROM", raising=False)

        payload = mcp.tool_doctor()
        email_check = _checks_by_name(payload)["email"]
        assert email_check["status"] == "warn"
        assert "onboarding@resend.dev" in email_check["message"]


class TestDoctorOutsideProject:
    def test_outside_project_mcp_and_cli_subprocess(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        monkeypatch.chdir(tmp_path)

        mcp_payload = mcp.tool_doctor()
        assert mcp_payload["ok"] is False
        assert "parbaked.toml" in mcp_payload["error"]

        # Use a real subprocess to verify stdout is empty and JSON goes to stderr,
        # even when an invalid PARBAKED_ENV is present in the environment.
        env = dict(os.environ)
        env["PARBAKED_ENV"] = "prod"
        proc = subprocess.run(
            [sys.executable, "-m", "parbaked.cli.main", "doctor", "--json"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1
        assert proc.stdout == ""
        err_payload = json.loads(proc.stderr)
        assert err_payload["ok"] is False
        assert "parbaked.toml" in err_payload["error"]


class TestDoctorEdgeCases:
    def test_models_print_does_not_corrupt_json_stdout(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        _init_healthy_project(tmp_path, monkeypatch)
        (tmp_path / "models.py").write_text('print("noisy model import")\n', encoding="utf-8")

        res = runner.invoke(app, ["doctor", "--json"])
        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert payload["ok"] is True

    def test_sqlite_uri_and_hash_in_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        db_dir = tmp_path / "dir#1"
        db_dir.mkdir()
        monkeypatch.chdir(tmp_path)
        (tmp_path / "parbaked.toml").write_text(
            'app_name = "docapp"\napp_url = "http://localhost:8000"\n',
            encoding="utf-8",
        )
        db_file = db_dir / "app.db"
        monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{db_file}")
        monkeypatch.setenv("PARBAKED_JWT_SECRET", "s" * 40)
        monkeypatch.setenv("PARBAKED_ENV", "development")

        import parbaked.auth.models  # noqa: F401
        import parbaked.queue  # noqa: F401

        engine = create_engine(f"sqlite:///{db_file}")
        try:
            SQLModel.metadata.create_all(engine)
            apply_migrations(engine)
        finally:
            engine.dispose()

        payload = mcp.tool_doctor()
        assert _checks_by_name(payload)["sqlite_integrity"]["status"] == "pass"

        # SQLite file: URI form
        monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///file:{db_file}?mode=ro&uri=true")
        uri_payload = mcp.tool_doctor()
        assert _checks_by_name(uri_payload)["sqlite_integrity"]["status"] == "pass"

    def test_percent_encoded_sqlite_file_uri_catches_drift_and_pending_migration(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        db_dir = tmp_path / "dir with space#1"
        db_dir.mkdir()
        monkeypatch.chdir(tmp_path)
        (tmp_path / "parbaked.toml").write_text(
            'app_name = "docapp"\napp_url = "http://localhost:8000"\n',
            encoding="utf-8",
        )
        db_file = db_dir / "app.db"
        monkeypatch.setenv("PARBAKED_JWT_SECRET", "s" * 40)
        monkeypatch.setenv("PARBAKED_ENV", "development")

        import parbaked.auth.models  # noqa: F401
        import parbaked.queue  # noqa: F401

        engine = create_engine(f"sqlite:///{db_file}")
        try:
            SQLModel.metadata.create_all(engine)
            apply_migrations(engine)
        finally:
            engine.dispose()

        # Introduce both a pending migration and a missing model column.
        latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
        conn = sqlite3.connect(db_file)
        try:
            conn.execute("UPDATE _parbaked_schema_version SET version = ?", (latest - 1,))
            conn.commit()
        finally:
            conn.close()

        (tmp_path / "models.py").write_text(
            "from sqlmodel import Field, SQLModel\n\n"
            "class UriDriftItem(SQLModel, table=True):\n"
            "    id: int | None = Field(default=None, primary_key=True)\n"
            "    title: str\n",
            encoding="utf-8",
        )

        # Percent-encoded relative SQLite file: URI matching SQLite URI syntax.
        monkeypatch.setenv(
            "PARBAKED_DATABASE_URL",
            "sqlite:///file:dir%20with%20space%231/app.db?mode=ro&uri=true",
        )

        res = runner.invoke(app, ["doctor", "--json"])
        assert res.exit_code == 1, res.output
        payload = json.loads(res.stdout)
        checks = _checks_by_name(payload)
        assert checks["sqlite_integrity"]["status"] == "pass"
        assert checks["schema_drift"]["status"] == "fail"
        assert checks["migrations"]["status"] == "fail"

    def test_fly_readiness_with_build_dir_fly_toml(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        _init_healthy_project(tmp_path, monkeypatch)
        (tmp_path / ".parbaked" / "build").mkdir(parents=True)
        (tmp_path / ".parbaked" / "deploy.json").write_text(
            '{"fly_app_name": "my-fly-app"}', encoding="utf-8"
        )
        (tmp_path / ".parbaked" / "build" / "fly.toml").write_text(
            'app = "my-fly-app"\n', encoding="utf-8"
        )

        payload = mcp.tool_doctor()
        assert _checks_by_name(payload)["fly_readiness"]["status"] == "pass"

    def test_external_db_url_redacts_password(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        from parbaked.config import ParbakedConfig
        from parbaked.operations.doctor import _check_sqlite_integrity

        cfg = ParbakedConfig(
            app_name="docapp",
            database_url="postgresql://user:supersecretpw@db.example.com/app",
        )
        check = _check_sqlite_integrity(cfg, tmp_path)
        assert "supersecretpw" not in json.dumps(check.to_dict())

    def test_production_missing_approval_secret_and_admin_password_fail(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hermetic_parbaked_env: None,
    ) -> None:
        _init_healthy_project(tmp_path, monkeypatch)
        monkeypatch.setenv("PARBAKED_ENV", "production")
        monkeypatch.setenv("PARBAKED_APP_URL", "https://example.com")
        monkeypatch.delenv("PARBAKED_ADMIN_PASSWORD", raising=False)
        monkeypatch.delenv("PARBAKED_APPROVAL_TOKEN_SECRET", raising=False)

        payload = mcp.tool_doctor()
        assert payload["ok"] is False
        secrets_check = _checks_by_name(payload)["secrets"]
        assert secrets_check["status"] == "fail"
        assert "PARBAKED_APPROVAL_TOKEN_SECRET" in secrets_check["message"]
        assert "PARBAKED_ADMIN_PASSWORD" in secrets_check["message"]
