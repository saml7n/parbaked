"""Idempotent fixtures for a Parbaked project's local SQLite database."""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, redirect_stdout
from datetime import UTC, datetime
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, TypeVar
from urllib.parse import unquote

from sqlalchemy import func
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import make_url
from sqlmodel import Session, SQLModel, select

from parbaked._seed_imports import project_seed_imports
from parbaked.auth.models import SchemaVersion, User, UserStatus
from parbaked.auth.passwords import hash_password
from parbaked.config import ParbakedConfig

T = TypeVar("T", bound=SQLModel)
_SEED_MODULE = "parbaked_consumer_seed"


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
    email = email.strip().lower()
    user = session.exec(select(User).where(func.lower(User.email) == email)).one_or_none()
    if user is not None:
        return user, False
    resolved_status = UserStatus(status)
    now = datetime.now(UTC)
    user = User(
        email=email,
        name=name,
        password_hash=hash_password(password),
        status=resolved_status,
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


@contextmanager
def suppress_seed_stdout() -> Iterator[None]:
    """Keep Python and inherited child-process stdout out of machine output."""
    stdout = sys.stdout
    with Path(os.devnull).open("w", encoding="utf-8") as sink, redirect_stdout(sink):
        try:
            stdout.flush()
            stdout.fileno()
            saved_fd = os.dup(1)
        except (AttributeError, OSError, ValueError):
            yield
            return
        try:
            os.dup2(sink.fileno(), 1)
            yield
        finally:
            try:
                stdout.flush()
            finally:
                try:
                    os.dup2(saved_fd, 1)
                finally:
                    os.close(saved_fd)


def run_seed(
    project_root: Path,
    *,
    config: ParbakedConfig,
    seed_file: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Load and run a project's seed hook, owning its session transaction."""
    if config.env == "production" and not force:
        raise SeedError(
            "Refusing to run seed in production (PARBAKED_ENV=production). "
            "Pass --force to override."
        )

    from parbaked.app import _install_sqlite_fk_pragma, _resolve_relative_sqlite_url
    from parbaked.cli._db import create_project_engine, hold_restore_lock
    from parbaked.migrations import LATEST_VERSION, apply_migrations, current_version
    from parbaked.runtime import _autoload_consumer_models

    imports = ExitStack()
    try:
        project_root = project_root.resolve()
        database_url = _resolve_relative_sqlite_url(config.database_url, project_root)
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
        target = (project_root / (seed_file if seed_file is not None else "seed.py")).resolve()
        if not target.is_file():
            raise SeedError(
                f"No seed file at {target}. Define `def seed(session): ...` in seed.py."
            )
        imports.enter_context(project_seed_imports(project_root))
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
                if config.auto_migrate:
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
    finally:
        sys.modules.pop(_SEED_MODULE, None)
        imports.close()

    return {"seed_file": str(target), "database": config.database_url, "result": result}
