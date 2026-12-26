"""Shared fixtures: in-memory SQLite, a fresh FastAPI app per test, a ConsoleEmail buffer."""

from __future__ import annotations

import os
from collections.abc import Iterator
from io import StringIO

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine
from sqlmodel.pool import StaticPool

from parbaked import ParbakedConfig
from parbaked.auth import build_auth_router
from parbaked.auth.validators import install_validation_error_handler
from parbaked.content_type_guard import ContentTypeGuardMiddleware
from parbaked.email import ConsoleEmail
from parbaked.ratelimit import install_rate_limiting

_HERMETIC_ENV_PREFIXES = ("parbaked_", "resend_")


def clear_parbaked_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear all PARBAKED_* and RESEND_* env vars (case-insensitively) and ensure UTF-8."""
    for key in list(os.environ):
        if key.casefold().startswith(_HERMETIC_ENV_PREFIXES):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PYTHONUTF8", "1")
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")


@pytest.fixture(autouse=True)
def hermetic_parbaked_env() -> Iterator[None]:
    """Isolate tests from ambient PARBAKED_* / RESEND_* env vars and non-UTF-8 locales."""
    with pytest.MonkeyPatch.context() as mp:
        clear_parbaked_env(mp)
        yield


@pytest.fixture
def config() -> ParbakedConfig:
    return ParbakedConfig(
        app_name="Test",
        app_url="http://testserver",
        admin_email="admin@example.com",
        jwt_secret="test-jwt-secret-at-least-32-bytes-long",
        approval_token_secret="test-approval-secret-at-least-32-bytes-long",
        # Loosen rate limits for most tests; the dedicated rate-limit test
        # overrides this.
        ratelimit_signup="1000/minute",
        ratelimit_login="1000/minute",
        ratelimit_global="10000/minute",
    )


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


@pytest.fixture
def session_factory(engine):
    def get_session() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    return get_session


@pytest.fixture
def email_buffer() -> StringIO:
    return StringIO()


@pytest.fixture
def email(email_buffer: StringIO) -> ConsoleEmail:
    return ConsoleEmail(buffer=email_buffer)


@pytest.fixture
def app(config: ParbakedConfig, session_factory, email: ConsoleEmail) -> FastAPI:
    app = FastAPI()
    limiter = install_rate_limiting(app, config)
    # Mirror what ``Parbaked.install`` does in production so the test app
    # has the same defence against lone-surrogate inputs as the real one
    # (#414) AND the structural Content-Type 415 guard added in a32 for
    # the multipart-leak family (TESTER a31 #2B). Tests that exercise the
    # bare auth surface against form-encoded / multipart / text/plain
    # POSTs MUST see the 415-reject the production app issues.
    install_validation_error_handler(app)
    app.add_middleware(ContentTypeGuardMiddleware)
    app.include_router(build_auth_router(config, session_factory, email, limiter=limiter))
    return app


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def _no_scheduled_backup_thread(request: pytest.FixtureRequest) -> Iterator[None]:
    """Keep the boot-time backup thread (#704) from writing into the cwd of
    tests that boot an app against the default ./parbaked.db. Opt back in
    with ``@pytest.mark.backup_scheduler``.

    Uses a private ``MonkeyPatch`` rather than the shared ``monkeypatch``
    fixture: requesting it here would instantiate it before module-level
    ``unittest.mock.patch`` fixtures, so its teardown would re-apply their
    patched values after they had been restored."""
    if request.node.get_closest_marker("backup_scheduler"):
        yield
        return
    from parbaked.backup import BackupScheduler

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(BackupScheduler, "start", lambda self: None)
        yield


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "backup_scheduler: let BackupScheduler.start() run its thread (#704)"
    )
