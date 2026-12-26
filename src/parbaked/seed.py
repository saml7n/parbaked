"""Idempotent fixtures for a Parbaked project's local SQLite database."""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from importlib.machinery import SourceFileLoader
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import Any, TypeVar
from unicodedata import normalize
from urllib.parse import unquote

from sqlalchemy import func
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import make_url
from sqlmodel import Session, SQLModel, select

from parbaked.auth.models import SchemaVersion, User, UserStatus
from parbaked.auth.passwords import hash_password
from parbaked.config import ParbakedConfig

T = TypeVar("T", bound=SQLModel)
_SEED_MODULE = "parbaked_consumer_seed"
_WORKER_IMPORT = "from parbaked._seed_worker import run_request"


class SeedError(RuntimeError):
    """A seed script could not be loaded or run."""


def ensure_user(
    session: Session,
    email: str,
    *,
    name: str = "",
    password: str = "password123",
    status: str = "active",
    verified: bool = True,
) -> tuple[User, bool]:
    """Find or create a fixture user by email without changing existing users."""
    email = normalize("NFC", email.strip()).lower()
    user = session.exec(select(User).where(func.lower(User.email) == email)).one_or_none()
    if user is not None:
        return user, False
    resolved_status = UserStatus(status)
    password_hash = hash_password(password)
    now = datetime.now(UTC)
    user = User(
        email=email,
        name=name,
        password_hash=password_hash,
        status=resolved_status,
        created_at=now,
        email_verified_at=now if verified else None,
        approved_at=now if resolved_status == UserStatus.active else None,
    )
    session.add(user)
    session.flush()
    return user, True


def get_or_create(
    session: Session, model: type[T], *, defaults: dict[str, Any] | None = None, **lookup: Any
) -> tuple[T, bool]:
    """Find a row by its lookup fields, or create it with the supplied defaults."""
    instance = session.exec(select(model).filter_by(**lookup)).one_or_none()
    if instance is not None:
        return instance, False
    instance = model(**{**(defaults or {}), **lookup})
    session.add(instance)
    session.flush()
    return instance, True


def _import_seed(target: Path) -> ModuleType:
    sys.modules.pop(_SEED_MODULE, None)
    try:
        spec = importlib.util.spec_from_file_location(_SEED_MODULE, target)
        if spec is None or not isinstance(spec.loader, SourceFileLoader):
            raise ImportError(f"Expected a Python source file at {target}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[_SEED_MODULE] = module
        exec(compile(target.read_bytes(), str(target), "exec"), module.__dict__)
    except (Exception, SystemExit) as exc:
        raise SeedError(f"Failed to import seed file {target}: {exc}") from exc
    return module


def _seed_python(root: Path) -> tuple[list[str], str, bool]:
    venv = root / ".venv"
    interpreter = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    package_parent = str(Path(__file__).resolve().parents[1])
    bootstrap = "import sys; sys.path.insert(0, sys.argv[1]); "
    if interpreter.is_file() and os.access(interpreter, os.X_OK):
        for prefix in ("", bootstrap):
            command = [str(interpreter), "-P", "-c"]
            try:
                probe = subprocess.run(
                    [*command, prefix + _WORKER_IMPORT, package_parent],
                    cwd=root,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            except OSError:
                break
            if probe.returncode == 0:
                return command, prefix, False
    return [sys.executable, "-P", "-c"], bootstrap, True


def run_seed(
    project_root: Path,
    *,
    config: ParbakedConfig,
    seed_file: Path | None = None,
    force: bool = False,
    suppress_output: bool = False,
    inherit_stdin: bool = True,
) -> dict[str, Any]:
    """Run a project's seed hook in a fresh interpreter."""
    if config.env == "production" and not force:
        raise SeedError(
            "Refusing to run seed in production (PARBAKED_ENV=production). "
            "Pass --force to override."
        )

    path = project_root / (seed_file if seed_file is not None else "seed.py")
    try:
        root = project_root.resolve()
        target = path.resolve(strict=True)
        if not target.is_file():
            raise FileNotFoundError
    except (FileNotFoundError, NotADirectoryError):
        raise SeedError(
            f"No seed file at {path.absolute()}. Define `def seed(session): ...` in seed.py."
        ) from None
    except (OSError, RuntimeError) as exc:
        raise SeedError(f"Invalid seed path: {exc}") from exc

    try:
        command, prefix, use_launcher = _seed_python(root)
        with TemporaryDirectory(prefix="parbaked-seed-") as directory:
            request_path = Path(directory) / "request.json"
            result_path = Path(directory) / "result.json"
            request_path.write_text(
                json.dumps(
                    {
                        "target": str(target),
                        "database": config.database_url,
                        "auto_migrate": config.auto_migrate,
                        "use_launcher": use_launcher,
                        "result_path": str(result_path),
                    }
                ),
                encoding="utf-8",
            )
            process = subprocess.run(
                [
                    *command,
                    prefix
                    + _WORKER_IMPORT
                    + "; import sys; raise SystemExit(run_request(sys.argv[2]))",
                    str(Path(__file__).resolve().parents[1]),
                    str(request_path),
                ],
                cwd=root,
                stdin=None if inherit_stdin else subprocess.DEVNULL,
                stdout=subprocess.DEVNULL if suppress_output else None,
                stderr=subprocess.DEVNULL if suppress_output else None,
                check=False,
            )
            if not result_path.is_file():
                raise SeedError(f"Seed worker exited without a result (exit {process.returncode}).")
            response = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SeedError(f"Seed worker failed: {exc}") from exc

    if not response["ok"]:
        raise SeedError(response["error"])
    if process.returncode != 0:
        raise SeedError(f"Seed worker failed (exit {process.returncode}).")
    return response["payload"]


def _run_seed_in_process(
    project_root: Path, *, database: str, auto_migrate: bool, target: Path
) -> dict[str, Any]:
    from parbaked.app import _install_sqlite_fk_pragma, _resolve_relative_sqlite_url
    from parbaked.cli._db import create_project_engine, hold_restore_lock
    from parbaked.migrations import LATEST_VERSION, apply_migrations, current_version
    from parbaked.runtime import _autoload_consumer_models

    try:
        database_url = _resolve_relative_sqlite_url(database, project_root)
        url = make_url(database_url)
        if url.get_backend_name() == "sqlite" and (
            url.database in (None, "", ":memory:")
            or "memory" in url.normalized_query.get("mode", ())
            or (
                url.database is not None
                and url.database.startswith("file:")
                and unquote(url.database[5:]) in ("", ":memory:")
            )
        ):
            raise SeedError(
                "parbaked seed requires a persistent SQLite database file. "
                "In-memory fixtures are discarded when the command exits."
            )
        _autoload_consumer_models(project_root)
        seed = getattr(_import_seed(target), "seed", None)
        if (
            not callable(seed)
            or inspect.iscoroutinefunction(seed)
            or inspect.isasyncgenfunction(seed)
            or inspect.isgeneratorfunction(seed)
        ):
            raise SeedError(f"{target} must define a synchronous seed(session) or seed() function.")
        signature = inspect.signature(seed)
        takes_session = any(
            parameter.kind
            in (
                parameter.POSITIONAL_ONLY,
                parameter.POSITIONAL_OR_KEYWORD,
                parameter.VAR_POSITIONAL,
            )
            for parameter in signature.parameters.values()
        )
        try:
            signature.bind(*((None,) if takes_session else ()))
        except TypeError as exc:
            raise SeedError(f"{target} must define seed(session) or seed(): {exc}") from exc

        engine = create_project_engine(database_url)
        try:
            _install_sqlite_fk_pragma(engine)
            with hold_restore_lock(engine):
                if auto_migrate:
                    apply_migrations(engine)
                else:
                    version = 0
                    if sa_inspect(engine).has_table(SchemaVersion.__tablename__):
                        with Session(engine) as session:
                            version = current_version(session)
                    if version < LATEST_VERSION():
                        raise SeedError(
                            "Pending database migrations exist and PARBAKED_AUTO_MIGRATE=false. "
                            "Run `parbaked admin migrate` before seeding."
                        )
                    SQLModel.metadata.create_all(engine)
                with engine.begin() as connection:
                    # SQLite's legacy transaction mode does not BEGIN before SAVEPOINT.
                    if (
                        connection.dialect.name == "sqlite"
                        and not connection.connection.driver_connection.in_transaction
                    ):
                        connection.exec_driver_sql("BEGIN")
                    with Session(connection, join_transaction_mode="create_savepoint") as session:
                        result = seed(session) if takes_session else seed()
                        if inspect.isawaitable(result):
                            if inspect.iscoroutine(result):
                                result.close()
                            raise SeedError("The seed hook must run synchronously.")
                        try:
                            result = json.loads(json.dumps(result, allow_nan=False))
                        except (TypeError, ValueError):
                            result = str(result)
                        session.commit()
        finally:
            engine.dispose()
    except SeedError:
        raise
    except (Exception, SystemExit) as exc:
        raise SeedError(f"Seed failed: {exc}") from exc

    return {"seed_file": str(target), "database": database, "result": result}
