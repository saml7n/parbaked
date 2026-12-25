"""Preflight health checks for ``parbaked doctor`` (#1026).

Single Python entry point shared by the CLI (``parbaked doctor`` /
``parbaked doctor --json``) and the MCP tool (``doctor`` /
``tool_doctor``).

Checks:
- ``sqlite_integrity``: SQLite ``PRAGMA integrity_check`` (read-only).
- ``schema_drift``: SQLModel metadata (including project ``models.py``)
  vs. live DB tables and columns.
- ``disk_headroom``: free disk space on the DB / project filesystem.
- ``secrets``: missing/weak secrets and ``.parbaked.json`` permissions
  (never returns or prints secret values).
- ``migrations``: pending or corrupt schema migrations.
- ``email``: active email transport and Resend sandbox-sender check.
- ``fly_readiness``: Fly.io deploy config presence.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import shutil
import sqlite3
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import make_url
from sqlmodel import Session, SQLModel, create_engine

from parbaked.config import ParbakedConfig
from parbaked.migrations import LATEST_VERSION, MigrationStateCorrupt, current_version
from parbaked.operations.email_status import get_email_status

CheckStatus = Literal["pass", "warn", "fail"]

DISK_FAIL_MB = 100
DISK_WARN_MB = 500
MIN_JWT_SECRET_LEN = 32
MIN_ADMIN_PASSWORD_LEN = 12


@dataclass(frozen=True)
class DoctorCheck:
    """Single preflight check outcome."""

    name: str
    status: CheckStatus
    message: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "message": self.message,
        }
        if self.detail:
            payload["detail"] = self.detail
        return payload


@dataclass(frozen=True)
class DoctorReport:
    """Aggregate preflight health report."""

    checks: list[DoctorCheck]

    @property
    def summary(self) -> dict[str, int]:
        counts = {"pass": 0, "warn": 0, "fail": 0}
        for check in self.checks:
            counts[check.status] += 1
        return counts

    @property
    def healthy(self) -> bool:
        return all(c.status != "fail" for c in self.checks)

    def to_dict(self) -> dict[str, Any]:
        healthy = self.healthy
        return {
            "ok": healthy,
            "healthy": healthy,
            "summary": self.summary,
            "checks": [c.to_dict() for c in self.checks],
        }


def _resolve_sqlite_path(database_url: str, project_root: Path) -> Path | None:
    """Return the filesystem path for a file-backed SQLite URL, else None."""
    try:
        url = make_url(database_url)
    except Exception:
        return None
    if not url.drivername.startswith("sqlite"):
        return None
    db = url.database
    if not db or db == ":memory:":
        return None
    if db.startswith("file:"):
        db = db[len("file:") :].split("?", 1)[0]
        if db.startswith("//"):
            db = "/" + db[2:].split("/", 1)[1] if "/" in db[2:] else ""
        db = unquote(db)
        if not db or db == ":memory:":
            return None
    path = Path(db)
    if not path.is_absolute():
        path = (project_root / path).resolve()
    return path


def _create_doctor_engine(config: ParbakedConfig, db_path: Path | None) -> Any:
    """Create a SQLAlchemy engine for doctor checks, using read-only URI for SQLite files."""
    if db_path is not None:
        ro_uri = f"{db_path.as_uri()}?mode=ro"
        return create_engine("sqlite://", creator=lambda: sqlite3.connect(ro_uri, uri=True))
    return create_engine(config.database_url)


def _check_sqlite_integrity(config: ParbakedConfig, project_root: Path) -> DoctorCheck:
    db_path = _resolve_sqlite_path(config.database_url, project_root)
    if db_path is None:
        safe_url = config.database_url
        with contextlib.suppress(Exception):
            safe_url = make_url(config.database_url).render_as_string(hide_password=True)
        return DoctorCheck(
            name="sqlite_integrity",
            status="pass",
            message="Non-file SQLite or external database URL; integrity check skipped.",
            detail={"database_url": safe_url},
        )
    if not db_path.exists():
        return DoctorCheck(
            name="sqlite_integrity",
            status="warn",
            message="No SQLite database file yet; run `parbaked dev` once to initialise.",
            detail={"path": str(db_path)},
        )
    try:
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
        try:
            rows = conn.execute("PRAGMA integrity_check;").fetchall()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return DoctorCheck(
            name="sqlite_integrity",
            status="fail",
            message=f"SQLite integrity check failed: {exc}",
            detail={"path": str(db_path)},
        )
    if rows == [("ok",)]:
        return DoctorCheck(
            name="sqlite_integrity",
            status="pass",
            message="SQLite integrity check passed.",
            detail={"path": str(db_path)},
        )
    issues = [r[0] for r in rows]
    return DoctorCheck(
        name="sqlite_integrity",
        status="fail",
        message=f"SQLite integrity check reported errors: {'; '.join(issues[:3])}",
        detail={"path": str(db_path), "issues": issues[:10]},
    )


def _check_schema_drift(config: ParbakedConfig, project_root: Path) -> DoctorCheck:
    db_path = _resolve_sqlite_path(config.database_url, project_root)
    if db_path is not None and not db_path.exists():
        return DoctorCheck(
            name="schema_drift",
            status="warn",
            message="Skipped schema drift check (no database file yet).",
        )

    if config.database_url.startswith("sqlite") and db_path is None:
        return DoctorCheck(
            name="schema_drift",
            status="pass",
            message="In-memory SQLite database — skipping schema drift check.",
        )

    # Ensure core parbaked tables are registered in SQLModel.metadata.
    import parbaked.auth.models  # noqa: F401
    import parbaked.queue  # noqa: F401
    from parbaked.runtime import (
        _PARBAKED_OWNED_TABLES,
        ensure_project_root_importable,
    )

    models_file = project_root / "models.py"
    models_pkg = project_root / "models"
    has_models = models_file.exists() or models_pkg.is_dir()

    # Clear any previously-imported consumer tables from SQLModel.metadata
    # so re-importing an edited models.py in the same process picks up new
    # columns without raising SQLAlchemy "Table already defined" errors.
    if has_models:
        stale = [
            table
            for name, table in list(SQLModel.metadata.tables.items())
            if name not in _PARBAKED_OWNED_TABLES
        ]
        for table in stale:
            SQLModel.metadata.remove(table)
        for mod_name in [
            name for name in list(sys.modules) if name == "models" or name.startswith("models.")
        ]:
            sys.modules.pop(mod_name, None)
        added = ensure_project_root_importable(project_root)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                importlib.import_module("models")
        except Exception as exc:
            return DoctorCheck(
                name="schema_drift",
                status="fail",
                message=f"Failed to import models.py: {exc!r}",
            )
        finally:
            if added:
                with contextlib.suppress(ValueError):
                    sys.path.remove(str(project_root.resolve()))

    try:
        engine = _create_doctor_engine(config, db_path)
        try:
            inspector = sa_inspect(engine)
            db_tables = set(inspector.get_table_names())
            missing_tables: list[str] = []
            missing_columns: dict[str, list[str]] = {}

            for table_name, table in sorted(SQLModel.metadata.tables.items()):
                if table_name not in db_tables:
                    missing_tables.append(table_name)
                    continue
                db_cols = {col["name"] for col in inspector.get_columns(table_name)}
                model_cols = [col.name for col in table.columns]
                diff = [col for col in model_cols if col not in db_cols]
                if diff:
                    missing_columns[table_name] = diff
        finally:
            engine.dispose()
    except Exception as exc:
        return DoctorCheck(
            name="schema_drift",
            status="fail",
            message=f"Failed to inspect database schema: {exc}",
        )

    if missing_tables or missing_columns:
        parts: list[str] = []
        if missing_tables:
            parts.append(f"missing tables: {', '.join(missing_tables)}")
        if missing_columns:
            col_strs = [
                f"{tbl}({', '.join(cols)})" for tbl, cols in sorted(missing_columns.items())
            ]
            parts.append(f"missing columns: {', '.join(col_strs)}")
        return DoctorCheck(
            name="schema_drift",
            status="fail",
            message="Schema drift detected — " + "; ".join(parts) + ".",
            detail={
                "missing_tables": missing_tables,
                "missing_columns": missing_columns,
            },
        )

    return DoctorCheck(
        name="schema_drift",
        status="pass",
        message="Model definitions match live database schema.",
    )


def _check_disk_headroom(config: ParbakedConfig, project_root: Path) -> DoctorCheck:
    db_path = _resolve_sqlite_path(config.database_url, project_root)
    target = db_path.parent if db_path is not None and db_path.parent.exists() else project_root
    try:
        usage = shutil.disk_usage(target)
    except OSError as exc:
        return DoctorCheck(
            name="disk_headroom",
            status="fail",
            message=f"Could not determine disk headroom: {exc}",
            detail={"path": str(target)},
        )

    free_mb = usage.free // (1024 * 1024)
    detail = {"free_mb": free_mb, "path": str(target)}
    if free_mb < DISK_FAIL_MB:
        return DoctorCheck(
            name="disk_headroom",
            status="fail",
            message=f"Critically low disk space: {free_mb} MB free (< {DISK_FAIL_MB} MB).",
            detail=detail,
        )
    if free_mb < DISK_WARN_MB:
        return DoctorCheck(
            name="disk_headroom",
            status="warn",
            message=f"Low disk space: {free_mb} MB free (< {DISK_WARN_MB} MB).",
            detail=detail,
        )
    return DoctorCheck(
        name="disk_headroom",
        status="pass",
        message=f"Disk headroom OK ({free_mb} MB free).",
        detail=detail,
    )


def _check_secrets(config: ParbakedConfig, project_root: Path) -> DoctorCheck:
    """Check secret presence, strength, and file permissions. Never leaks values."""
    fails: list[str] = []
    warns: list[str] = []
    is_prod = config.env == "production"

    jwt_secret = getattr(config, "jwt_secret", None) or ""
    if not jwt_secret:
        msg = "PARBAKED_JWT_SECRET is missing"
        (fails if is_prod else warns).append(msg)
    elif len(jwt_secret) < MIN_JWT_SECRET_LEN:
        msg = f"PARBAKED_JWT_SECRET is shorter than {MIN_JWT_SECRET_LEN} characters"
        (fails if is_prod else warns).append(msg)

    approval_secret = getattr(config, "approval_token_secret", None) or ""
    if not approval_secret:
        if is_prod:
            fails.append("PARBAKED_APPROVAL_TOKEN_SECRET is missing")
    elif len(approval_secret) < MIN_JWT_SECRET_LEN:
        warns.append(
            f"PARBAKED_APPROVAL_TOKEN_SECRET is shorter than {MIN_JWT_SECRET_LEN} characters"
        )

    dotenv_vals: dict[str, str | None] = {}
    dotenv_file = project_root / ".env"
    if dotenv_file.exists():
        with contextlib.suppress(Exception):
            from dotenv import dotenv_values

            dotenv_vals = dotenv_values(dotenv_file)

    def _has_env_secret(env_key: str) -> bool:
        if env_key in os.environ:
            return bool(os.environ[env_key])
        return bool(dotenv_vals.get(env_key))

    if is_prod and not config.admin_email:
        admin_pw = getattr(config, "admin_password", None) or os.environ.get(
            "PARBAKED_ADMIN_PASSWORD", ""
        )
        if not admin_pw:
            fails.append("PARBAKED_ADMIN_PASSWORD is missing in password mode")

    secrets_file = project_root / ".parbaked.json"
    if secrets_file.exists():
        if is_prod:
            cached_data: dict[str, Any] = {}
            with contextlib.suppress(OSError, ValueError):
                raw_cache = json.loads(secrets_file.read_text(encoding="utf-8"))
                if isinstance(raw_cache, dict):
                    cached_data = raw_cache
            cache_supplies_secret = any(
                bool(cached_data.get(cache_key)) and not _has_env_secret(env_key)
                for cache_key, env_key in (
                    ("jwt_secret", "PARBAKED_JWT_SECRET"),
                    ("approval_token_secret", "PARBAKED_APPROVAL_TOKEN_SECRET"),
                    ("admin_password", "PARBAKED_ADMIN_PASSWORD"),
                )
                if cache_key != "admin_password" or not config.admin_email
            )
            if cache_supplies_secret:
                fails.append(".parbaked.json must not be used in prod (use env vars)")
            else:
                warns.append(
                    ".parbaked.json exists on disk in prod (unused because env vars are set)"
                )
        if os.name == "posix":
            with contextlib.suppress(OSError):
                mode = stat.S_IMODE(secrets_file.stat().st_mode)
                if mode & 0o077:
                    warns.append(
                        f".parbaked.json permissions ({oct(mode)}) are accessible to "
                        "group/others; chmod 600 recommended"
                    )

    if fails:
        return DoctorCheck(
            name="secrets",
            status="fail",
            message="; ".join(fails + warns) + ".",
            detail={"issues": fails + warns},
        )
    if warns:
        return DoctorCheck(
            name="secrets",
            status="warn",
            message="; ".join(warns) + ".",
            detail={"issues": warns},
        )
    return DoctorCheck(
        name="secrets",
        status="pass",
        message="Secrets configuration looks healthy.",
    )


def _check_migrations(config: ParbakedConfig, project_root: Path) -> DoctorCheck:
    db_path = _resolve_sqlite_path(config.database_url, project_root)
    if config.database_url.startswith("sqlite") and db_path is None:
        return DoctorCheck(
            name="migrations",
            status="pass",
            message="In-memory SQLite database — skipping migrations check.",
        )
    if db_path is not None and not db_path.exists():
        return DoctorCheck(
            name="migrations",
            status="warn",
            message="No database yet; migrations have not run.",
        )

    latest = LATEST_VERSION() if callable(LATEST_VERSION) else LATEST_VERSION
    try:
        engine = _create_doctor_engine(config, db_path)
        try:
            inspector = sa_inspect(engine)
            if not inspector.has_table("_parbaked_schema_version"):
                return DoctorCheck(
                    name="migrations",
                    status="warn",
                    message=(
                        "Migration table missing; run `parbaked admin migrate` or `parbaked dev`."
                    ),
                    detail={"latest": latest},
                )
            with Session(engine) as session:
                current = current_version(session)
        finally:
            engine.dispose()
    except MigrationStateCorrupt as exc:
        return DoctorCheck(
            name="migrations",
            status="fail",
            message=f"Migration state is corrupt: {exc}",
        )
    except Exception as exc:
        return DoctorCheck(
            name="migrations",
            status="fail",
            message=f"Failed to check migrations: {exc}",
        )

    if current < latest:
        return DoctorCheck(
            name="migrations",
            status="fail",
            message=(
                f"Pending migrations: applied {current} / latest {latest}. "
                "Run `parbaked admin migrate`."
            ),
            detail={"current": current, "latest": latest},
        )
    return DoctorCheck(
        name="migrations",
        status="pass",
        message=f"Migrations up to date (version {current}/{latest}).",
        detail={"current": current, "latest": latest},
    )


def _check_email(config: ParbakedConfig) -> DoctorCheck:
    status = get_email_status(config)
    detail: dict[str, Any] = {
        "mode": status.mode,
        "transport": status.transport,
        "sandbox_sender": status.sandbox_sender,
    }
    if status.mode == "resend" and status.sandbox_sender:
        return DoctorCheck(
            name="email",
            status="warn",
            message=(
                "Email uses Resend sandbox sender (onboarding@resend.dev); "
                "only delivers to the account owner."
            ),
            detail=detail,
        )
    if config.env == "production" and status.mode not in {"resend", "smtp"}:
        return DoctorCheck(
            name="email",
            status="warn",
            message=f"Production email mode '{status.mode}' is not Resend or SMTP.",
            detail=detail,
        )
    return DoctorCheck(
        name="email",
        status="pass",
        message=f"Email configured ({status.transport}).",
        detail=detail,
    )


def _check_fly_readiness(project_root: Path) -> DoctorCheck:
    deploy_json = project_root / ".parbaked" / "deploy.json"
    root_fly_toml = (project_root / "fly.toml").exists()
    fly_toml_exists = root_fly_toml or (project_root / ".parbaked" / "build" / "fly.toml").exists()
    fly_app_name: str | None = None
    if deploy_json.exists():
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(deploy_json.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw = data.get("fly_app_name")
                if isinstance(raw, str) and raw.strip():
                    fly_app_name = raw.strip()

    if fly_app_name or root_fly_toml:
        label = f" ({fly_app_name})" if fly_app_name else " (custom fly.toml)"
        return DoctorCheck(
            name="fly_readiness",
            status="pass",
            message=f"Fly.io deploy configured{label}.",
            detail={"fly_app_name": fly_app_name, "fly_toml": fly_toml_exists},
        )
    return DoctorCheck(
        name="fly_readiness",
        status="pass",
        message="Not yet onboarded to Fly.io (local dev only).",
        detail={"fly_app_name": None, "fly_toml": False},
    )


def run_doctor(config: ParbakedConfig, project_root: Path | None = None) -> DoctorReport:
    """Run all preflight health checks and return a :class:`DoctorReport`."""
    root = (project_root or Path.cwd()).resolve()
    checks = [
        _check_sqlite_integrity(config, root),
        _check_schema_drift(config, root),
        _check_disk_headroom(config, root),
        _check_secrets(config, root),
        _check_migrations(config, root),
        _check_email(config),
        _check_fly_readiness(root),
    ]
    return DoctorReport(checks=checks)
