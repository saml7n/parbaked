from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from io import StringIO
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, create_engine
from typer.testing import CliRunner

from parbaked._time import as_utc
from parbaked.app import Parbaked
from parbaked.auth import _tokens_core, service
from parbaked.auth.jwt import create_jwt, decode_jwt
from parbaked.auth.models import User, UserStatus
from parbaked.auth.passwords import hash_password
from parbaked.auth.tokens import create_admin_session_token, create_password_reset_token
from parbaked.cli.main import app as cli_app
from parbaked.config import ParbakedConfig
from parbaked.email import ConsoleEmail
from parbaked.exceptions import ParbakedConfigError
from parbaked.migrations import LATEST_VERSION, apply_migrations
from parbaked.migrations._013_lockout_and_pwd_iat import up

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")

EMAIL = "member@example.com"
PASSWORD = "Moonlit-Cactus-48"
INVALID = {"detail": "Invalid credentials"}


@pytest.fixture
def app_setup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        "[auth]\nlogin_failure_threshold = 2\nlogin_lockout_duration_minutes = 3\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'parbaked.db'}")
    app = FastAPI()
    mail = ConsoleEmail(buffer=StringIO())
    pb = Parbaked(
        app,
        config=ParbakedConfig(
            app_url="http://testserver",
            admin_email="admin@example.com",
            jwt_secret="test-session-secret-with-at-least-32-bytes",
            magic_link_login_enabled=True,
            ratelimit_login="100/minute",
        ),
        secrets_file=tmp_path / ".parbaked.json",
        admin_password="test-admin-password",
        email=mail,
        banner=False,
    )
    return TestClient(app), pb, mail


@pytest.fixture
def member(app_setup):
    _, pb, _ = app_setup
    with Session(pb.engine) as session:
        user = User(
            email=EMAIL,
            name="Member",
            password_hash=hash_password(PASSWORD),
            status=UserStatus.active,
            email_verified_at=datetime.now(UTC),
        )
        user_id = user.id
        session.add(user)
        session.commit()
    return user_id


def _login(client, password=PASSWORD, email=EMAIL):
    return client.post("/auth/login", json={"email": email, "password": password})


def _me(client, token):
    return client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})


def _lock_state(pb, user_id):
    with Session(pb.engine) as session:
        user = session.get(User, user_id)
        return user.failed_login_attempts, user.locked_until


def test_auth_config_defaults_and_env_override(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = ParbakedConfig()
    assert (config.login_failure_threshold, config.login_lockout_duration_minutes) == (5, 15)
    toml = tmp_path / "parbaked.toml"
    toml.write_text(
        "[auth]\nlogin_failure_threshold = 3\nlogin_lockout_duration_minutes = 7\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PARBAKED_LOGIN_FAILURE_THRESHOLD", "4")
    config = ParbakedConfig()
    assert (config.login_failure_threshold, config.login_lockout_duration_minutes) == (4, 7)
    toml.write_text("[auth]\nlogin_failure_threshold_typo = 2\n", encoding="utf-8")
    with pytest.raises(ParbakedConfigError, match=r"\[auth\]"):
        ParbakedConfig()


def test_lockout_is_per_account_opaque_and_does_not_extend(app_setup, member, monkeypatch):
    client, pb, mail = app_setup
    now = datetime.now(UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(service, "datetime", Clock)
    missing = _login(client, email="missing@example.com")
    first = _login(client, "Incorrect-Password-2")
    assert (
        (first.status_code, first.json()) == (missing.status_code, missing.json()) == (401, INVALID)
    )
    assert _lock_state(pb, member) == (1, None)
    assert mail.sent == []
    assert _login(client).status_code == 200
    assert _lock_state(pb, member) == (0, None)

    assert _login(client, "Incorrect-Password-2").status_code == 401
    assert _login(client, "Incorrect-Password-2", email=EMAIL.upper()).status_code == 401
    count, locked_until = _lock_state(pb, member)
    assert count == 2
    assert as_utc(locked_until) == now + timedelta(minutes=3)
    assert len(mail.sent) == 1
    assert mail.sent[0].to == EMAIL
    assert "account was locked" in mail.sent[0].subject
    assert "3 minutes" in mail.sent[0].body

    now += timedelta(minutes=1)
    for password in (PASSWORD, "Incorrect-Password-2"):
        denied = _login(client, password)
        assert (denied.status_code, denied.json()) == (401, INVALID)
    assert _lock_state(pb, member) == (count, locked_until)
    assert len(mail.sent) == 1

    now += timedelta(minutes=2)
    assert _login(client).status_code == 200
    assert _lock_state(pb, member) == (0, None)


@pytest.mark.parametrize("threshold", [0, 1])
def test_failed_login_works_without_sqlite_update_returning(app_setup, member, threshold):
    client, pb, mail = app_setup
    pb.config.login_failure_threshold = threshold

    @event.listens_for(pb.engine, "before_cursor_execute")
    def reject_update_returning(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE"):
            assert "RETURNING" not in statement.upper()

    failed = _login(client, "Incorrect-Password-2")
    assert (failed.status_code, failed.json()) == (401, INVALID)
    attempts, deadline = _lock_state(pb, member)
    assert attempts == 1
    assert (deadline is not None) == bool(threshold)
    assert len(mail.sent) == threshold


@pytest.mark.parametrize("password", [PASSWORD, "Incorrect-Password-2"])
def test_login_honors_restored_lockout_deadline(app_setup, member, monkeypatch, password):
    client, pb, mail = app_setup
    now = datetime(2025, 5, 12, 12, tzinfo=UTC)
    deadline = now + timedelta(minutes=1)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(service, "datetime", Clock)
    with pb.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE users SET failed_login_attempts = 2, locked_until = :deadline "
                "WHERE email = :email"
            ),
            {"deadline": deadline.isoformat(), "email": EMAIL},
        )

    denied = _login(client, password)
    assert (denied.status_code, denied.json()) == (401, INVALID)
    assert _lock_state(pb, member) == (2, deadline)
    assert mail.sent == []

    now = deadline
    response = _login(client, password)
    if password == PASSWORD:
        assert response.status_code == 200
        assert _lock_state(pb, member) == (0, None)
        assert mail.sent == []
    else:
        assert (response.status_code, response.json()) == (401, INVALID)
        count, relocked_until = _lock_state(pb, member)
        assert count == 3
        assert as_utc(relocked_until) == now + timedelta(minutes=3)
        assert len(mail.sent) == 1


@pytest.mark.parametrize("path", ["/auth/login", "/auth/login/"])
def test_login_failure_runs_custom_http_exception_handler(app_setup, member, path):
    client, pb, mail = app_setup
    pb.config.login_failure_threshold = 1
    seen = []

    @client.app.exception_handler(HTTPException)
    async def custom_handler(request: Request, exc: HTTPException):
        seen.append((request.url.path, exc.detail, len(mail.sent)))
        return JSONResponse({"custom_detail": exc.detail}, status_code=exc.status_code)

    failed = client.post(path, json={"email": EMAIL, "password": "Incorrect-Password-2"})
    assert (failed.status_code, failed.json()) == (401, {"custom_detail": "Invalid credentials"})
    assert seen == [(path, "Invalid credentials", 0)]
    assert len(mail.sent) == 1


def test_lockout_duration_has_a_safe_upper_bound():
    assert ParbakedConfig(
        login_lockout_duration_minutes=525_600
    ).login_lockout_duration_minutes == (525_600)
    with pytest.raises(ValidationError, match="login_lockout_duration_minutes"):
        ParbakedConfig(login_lockout_duration_minutes=10**18)


def test_disabled_lockout_does_not_compute_a_deadline(app_setup, member, monkeypatch):
    client, pb, mail = app_setup
    pb.config.login_failure_threshold = 0

    def unexpected_timedelta(*args, **kwargs):
        pytest.fail("Lockout is disabled, so no deadline should be computed")

    monkeypatch.setattr(service, "timedelta", unexpected_timedelta)
    failed = _login(client, "Incorrect-Password-2")
    assert (failed.status_code, failed.json()) == (401, INVALID)
    assert _lock_state(pb, member) == (1, None)
    assert mail.sent == []


def test_unverified_member_locks_without_email(app_setup, member):
    client, pb, mail = app_setup
    with Session(pb.engine) as session:
        session.get(User, member).email_verified_at = None
        session.commit()
    for _ in range(2):
        assert _login(client, "Incorrect-Password-2").status_code == 401
    attempts, deadline = _lock_state(pb, member)
    assert attempts == 2 and deadline is not None
    assert mail.sent == []


@pytest.mark.parametrize("as_json", [False, True])
def test_operator_can_unlock(app_setup, member, as_json):
    client, pb, _ = app_setup
    for _ in range(2):
        assert _login(client, "Incorrect-Password-2").status_code == 401
    assert _login(client).status_code == 401
    args = ["users", "unlock", f" {EMAIL.upper()} "]
    result = CliRunner().invoke(cli_app, args + (["--json"] if as_json else []))
    assert result.exit_code == 0, result.output
    if as_json:
        assert json.loads(result.stdout) == {"ok": True, "email": EMAIL}
    else:
        assert f"Unlocked {EMAIL}" in result.stdout
    assert _lock_state(pb, member) == (0, None)
    assert _login(client).status_code == 200


@pytest.mark.parametrize("action", ["unlock", "revoke-sessions"])
def test_operator_commands_reject_missing_user(app_setup, action):
    result = CliRunner().invoke(cli_app, ["users", action, EMAIL, "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stderr) == {"ok": False, "error": f"no user with email {EMAIL!r}"}


def test_invite_and_magic_link_mint_password_generation(app_setup):
    client, pb, mail = app_setup
    admin = create_admin_session_token(pb.config, ttl_hours=1)
    invite = client.post(
        "/admin/api/users/invite",
        json={"email": EMAIL},
        headers={"Authorization": f"Bearer {admin}"},
    )
    assert invite.status_code == 200
    joined = client.post(
        invite.json()["invite_url"],
        json={"email": EMAIL, "password": PASSWORD, "name": "New"},
    )
    assert joined.status_code == 201
    assert client.post("/auth/magic-link/request", json={"email": EMAIL}).status_code == 200
    link = re.search(r"/auth/magic-link/(\S+)", mail.sent[-1].body).group(1)
    magic = client.post("/auth/magic-link/verify", json={"token": link})
    assert magic.status_code == 200
    for response in (joined, magic, _login(client)):
        token = response.json()["access_token"]
        claims = decode_jwt(token, pb.config)
        with Session(pb.engine) as session:
            user = session.get(User, UUID(claims["sub"]))
            assert claims["pwd_iat"] == int(as_utc(user.password_changed_at).timestamp())
        assert _me(client, token).status_code == 200


def test_password_reset_revokes_old_generation_in_same_second(app_setup, member, monkeypatch):
    client, pb, _ = app_setup
    issued_before = datetime.now(UTC).replace(microsecond=100_000)
    now = issued_before

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(_tokens_core, "datetime", Clock)
    monkeypatch.setattr(service, "datetime", Clock)
    legacy = create_jwt(member, pb.config)
    with Session(pb.engine) as session:
        user = session.get(User, member)
        user.password_changed_at = now
        reset = create_password_reset_token(member, user.password_hash, pb.config)
        session.commit()
    old = _login(client).json()["access_token"]
    assert _me(client, old).status_code == _me(client, legacy).status_code == 200
    claims = decode_jwt(old, pb.config)
    assert claims["pwd_iat"] == int(now.timestamp())
    assert claims["iat"] == issued_before.timestamp()
    now = issued_before.replace(microsecond=200_000)
    new_password = "Sunlit-Thistle-79"
    assert (
        client.post(
            f"/auth/reset/{reset}", data={"password": new_password, "confirm": new_password}
        ).status_code
        == 200
    )
    assert _me(client, old).status_code == _me(client, legacy).status_code == 401
    # Test pwd_iat independently of the legacy revoked_at check.
    with Session(pb.engine) as session:
        user = session.get(User, member)
        assert int(as_utc(user.password_changed_at).timestamp()) == claims["pwd_iat"] + 1
        user.revoked_at = None
        session.commit()
    assert _me(client, old).status_code == 401
    assert _login(client).status_code == 401
    now = issued_before.replace(microsecond=300_000)
    fresh = _login(client, new_password).json()["access_token"]
    assert decode_jwt(fresh, pb.config)["pwd_iat"] == claims["pwd_iat"] + 1
    assert _me(client, fresh).status_code == 200


def test_password_reset_unlocks_account(app_setup, member):
    client, pb, _ = app_setup
    for _ in range(2):
        assert _login(client, "Incorrect-Password-2").status_code == 401
    assert _login(client).status_code == 401
    with Session(pb.engine) as session:
        user = session.get(User, member)
        reset = create_password_reset_token(member, user.password_hash, pb.config)

    new_password = "Sunlit-Thistle-79"
    response = client.post(
        f"/auth/reset/{reset}", data={"password": new_password, "confirm": new_password}
    )
    assert response.status_code == 200
    assert _lock_state(pb, member) == (0, None)
    assert _login(client, new_password).status_code == 200


def test_password_reset_clears_lockout_committed_after_user_load(app_setup, member, monkeypatch):
    client, pb, _ = app_setup
    with Session(pb.engine) as session:
        user = session.get(User, member)
        reset = create_password_reset_token(member, user.password_hash, pb.config)

    def hash_after_lockout(password):
        for _ in range(2):
            assert _login(client, "Incorrect-Password-2").status_code == 401
        attempts, deadline = _lock_state(pb, member)
        assert attempts == 2 and deadline is not None
        return hash_password(password)

    monkeypatch.setattr(service, "hash_password", hash_after_lockout)
    new_password = "Sunlit-Thistle-79"
    response = client.post(
        f"/auth/reset/{reset}", data={"password": new_password, "confirm": new_password}
    )
    assert response.status_code == 200
    assert _lock_state(pb, member) == (0, None)
    assert _login(client, new_password).status_code == 200


@pytest.mark.parametrize("as_json", [False, True])
def test_operator_revokes_sessions_without_changing_password(app_setup, member, as_json):
    client, pb, _ = app_setup
    legacy = create_jwt(member, pb.config)
    old = _login(client).json()["access_token"]
    args = ["users", "revoke-sessions", EMAIL]
    result = CliRunner().invoke(cli_app, args + (["--json"] if as_json else []))
    assert result.exit_code == 0, result.output
    if as_json:
        assert json.loads(result.stdout) == {"ok": True, "email": EMAIL}
    else:
        assert f"Revoked sessions for {EMAIL}" in result.stdout
    assert _me(client, legacy).status_code == _me(client, old).status_code == 401
    fresh = _login(client).json()["access_token"]
    assert _me(client, fresh).status_code == 200
    assert decode_jwt(fresh, pb.config)["pwd_iat"] > decode_jwt(old, pb.config)["pwd_iat"]


def test_migration_013_enforces_not_null_and_backfills(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'v12.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, created_at DATETIME)"))
        conn.execute(text("INSERT INTO users VALUES (1, '2024-03-12 04:00:00'), (2, NULL)"))
        conn.execute(
            text("CREATE TABLE _parbaked_schema_version (id INTEGER PRIMARY KEY, version INTEGER)")
        )
        conn.execute(text("INSERT INTO _parbaked_schema_version VALUES (1, 12)"))
    result = apply_migrations(engine)
    assert (result.from_version, result.to_version, result.applied) == (
        12,
        LATEST_VERSION(),
        LATEST_VERSION() - 12,
    )
    with engine.begin() as conn:
        cols_after_apply = {row[1] for row in conn.execute(text("PRAGMA table_info(users)")).all()}
        assert {"failed_login_attempts", "locked_until", "password_changed_at"} <= cols_after_apply
        up(conn)
        rows = conn.execute(
            text(
                "SELECT failed_login_attempts, locked_until, password_changed_at FROM users "
                "ORDER BY id"
            )
        ).all()
        assert rows[0] == (0, None, "2024-03-12 04:00:00")
        assert rows[1][:2] == (0, None)
        assert datetime.fromisoformat(rows[1][2]).year > 1970
        with pytest.raises(IntegrityError):
            conn.execute(text("UPDATE users SET password_changed_at = NULL WHERE id = 1"))
    assert apply_migrations(engine).applied == 0


def test_upgraded_database_stamps_raw_inserts(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'upgraded.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, created_at DATETIME)"))
        up(conn)
        before = conn.execute(text("SELECT CURRENT_TIMESTAMP")).scalar_one()
        conn.execute(text("INSERT INTO users (id) VALUES (1)"))
        conn.execute(
            text("INSERT INTO users (id, password_changed_at) VALUES (2, '2024-03-12 04:00:00')")
        )
        timestamps = conn.execute(
            text("SELECT password_changed_at, CURRENT_TIMESTAMP FROM users ORDER BY id")
        ).all()
        assert before <= timestamps[0][0] <= timestamps[0][1]
        assert timestamps[1][0] == "2024-03-12 04:00:00"
        with pytest.raises(IntegrityError):
            conn.execute(text("INSERT INTO users (id, password_changed_at) VALUES (3, NULL)"))
