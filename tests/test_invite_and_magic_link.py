from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from io import StringIO
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from sqlmodel import Session, create_engine, select
from typer.testing import CliRunner

from parbaked._log_filters import redact_token_paths
from parbaked.app import Parbaked
from parbaked.auth.models import InviteLink, User, UserStatus
from parbaked.auth.tokens import (
    InvalidInviteToken,
    InvalidMagicLinkToken,
    create_admin_session_token,
    create_invite_token,
    create_magic_link_token,
    verify_invite_token,
    verify_magic_link_token,
)
from parbaked.cli.main import app as cli_app
from parbaked.config import ParbakedConfig
from parbaked.email import ConsoleEmail
from parbaked.migrations import LATEST_VERSION, apply_migrations
from parbaked.migrations._012_invites_and_magic_link import up

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")

PASSWORD = "Moonlit-Cactus-48"
SIGNUP = {"email": "new@example.com", "name": "New User", "password": PASSWORD}


@pytest.fixture
def boot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n', encoding="utf-8")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'parbaked.db'}")

    def make(*, magic=False, root_path="", **kwargs):
        if magic:
            monkeypatch.setenv("PARBAKED_MAGIC_LINK_LOGIN_ENABLED", "true")
        app = FastAPI()
        mail = ConsoleEmail(buffer=StringIO())
        pb = Parbaked(
            app,
            config=ParbakedConfig(
                ratelimit_password_reset="100/minute",
                ratelimit_reset_token="100/minute",
                ratelimit_signup="100/minute",
            ),
            secrets_file=tmp_path / ".parbaked.json",
            admin_password="test-admin-pass",
            email=mail,
            banner=False,
            **kwargs,
        )
        return TestClient(app, root_path=root_path), pb, mail

    return make


def _admin(pb):
    token = create_admin_session_token(pb.config, ttl_hours=1)
    return {"Authorization": f"Bearer {token}"}


def _invite(client, pb, **body):
    response = client.post("/admin/api/users/invite", json=body, headers=_admin(pb))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json().keys() == {"ok", "jti", "invite_url", "email", "expires_at"}
    return response.json()["invite_url"]


def _activate(client, pb, email=SIGNUP["email"]):
    invite = _invite(client, pb, email=email)
    response = client.post(invite, json={**SIGNUP, "email": email})
    assert response.status_code == 201
    return response.json()


def _me(client, credential):
    return client.get("/auth/me", headers={"Authorization": f"Bearer {credential}"})


def _request_link(client, email=SIGNUP["email"]):
    return client.post("/auth/magic-link/request", json={"email": email})


def _mailed_url(mail):
    return re.search(r"http://testserver/auth/magic-link/\S+", mail.sent[-1].body).group()


def _verify_link(client, url):
    return client.post("/auth/magic-link/verify", json={"token": url.rsplit("/", 1)[-1]})


def test_cli_invite_signup_bypasses_approval_and_runs_hooks(boot):
    events = []
    client, pb, mail = boot(
        on_signup=lambda user: events.append(("signup", user.status)),
        on_approve=lambda user: events.append(("approve", user.status)),
    )
    runner = CliRunner()
    result = runner.invoke(
        cli_app, ["users", "invite", "NEW@example.com", "--expires-hours", "2", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["email"] == SIGNUP["email"]
    assert (
        timedelta(hours=1, minutes=59)
        < (datetime.fromisoformat(payload["expires_at"]) - datetime.now(UTC))
        <= timedelta(hours=2)
    )
    token = payload["invite_url"].rsplit("/", 1)[1]
    jti, _ = verify_invite_token(token, pb.config)
    assert payload["jti"] == jti
    created = client.post("/auth/signup", json={**SIGNUP, "invite_token": token})
    assert created.status_code == 201
    assert created.json()["token_type"] == "bearer"
    assert created.json()["status"] == "active"
    assert created.json()["email_sent"] is False
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    assert "email_sent" in schemas["InviteSignupResponse"]["required"]
    assert _me(client, created.json()["access_token"]).status_code == 200
    assert not mail.sent
    assert events == [("signup", UserStatus.active), ("approve", UserStatus.active)]
    with Session(pb.engine) as session:
        invite = session.get(InviteLink, jti)
        user = session.get(User, invite.used_by_user_id)
        assert invite.used_at and user.email_verified_at and user.approved_at
        assert user.created_at == user.email_verified_at == user.approved_at
    assert client.post("/auth/signup", json={**SIGNUP, "invite_token": token}).status_code == 400
    normal = client.post("/auth/signup", json={**SIGNUP, "email": "pending@example.com"})
    assert normal.status_code == 201
    assert normal.json()["status"] == "pending"
    assert set(normal.json()) == {"user_id", "status", "email_sent"}
    human = runner.invoke(cli_app, ["users", "invite"])
    assert human.exit_code == 0 and "http://testserver/auth/invite/" in human.stdout


@pytest.mark.parametrize("as_json", [False, True])
def test_cli_revoke_invite_invalidates_redemption(boot, as_json):
    client, _, _ = boot()
    runner = CliRunner()
    args = ["--json"] if as_json else []
    created = runner.invoke(cli_app, ["users", "invite", SIGNUP["email"], *args])
    assert created.exit_code == 0, created.output
    if as_json:
        payload = json.loads(created.stdout)
        jti, url = payload["jti"], payload["invite_url"]
    else:
        jti = re.search(r"Invite ID: ([a-f0-9]+)", created.output).group(1)
        url = re.search(r"http://testserver/auth/invite/\S+", created.stdout).group()
    assert client.get(url).status_code == 200

    revoked = runner.invoke(cli_app, ["users", "revoke-invite", jti, *args])
    assert revoked.exit_code == 0, revoked.output
    if as_json:
        assert json.loads(revoked.stdout) == {
            "ok": True,
            "jti": jti,
            "email": SIGNUP["email"],
            "revoked": True,
        }
    else:
        assert f"Invite {jti} revoked." in revoked.output
    assert client.post(url, json=SIGNUP).status_code == 400
    token = url.rsplit("/", 1)[-1]
    assert client.post("/auth/signup", json={**SIGNUP, "invite_token": token}).status_code == 400

    missing = runner.invoke(cli_app, ["users", "revoke-invite", jti, *args])
    assert missing.exit_code == 1
    assert "Invite not found." in missing.stderr


def test_admin_revoke_invite_invalidates_redemption_and_preserves_used_invites(boot):
    client, pb, _ = boot()
    headers = _admin(pb)
    create = client.post(
        "/admin/api/users/invite", headers=headers, json={"email": SIGNUP["email"]}
    )
    assert create.status_code == 200
    payload = create.json()
    jti, url = payload["jti"], payload["invite_url"]
    revoke_url = f"/admin/api/users/invite/{jti}"
    assert client.delete(revoke_url).status_code == 401
    assert client.get(url).status_code == 200

    revoked = client.delete(revoke_url, headers=headers)
    assert revoked.status_code == 200
    assert revoked.json() == {"ok": True, "jti": jti, "email": SIGNUP["email"], "revoked": True}
    assert client.post(url, json=SIGNUP).status_code == 400
    token = url.rsplit("/", 1)[-1]
    assert client.post("/auth/signup", json={**SIGNUP, "invite_token": token}).status_code == 400
    assert client.delete(revoke_url, headers=headers).status_code == 404

    used_url = _invite(client, pb, email=SIGNUP["email"])
    used_jti, _ = verify_invite_token(used_url.rsplit("/", 1)[-1], pb.config)
    assert client.post(used_url, json=SIGNUP).status_code == 201
    used = client.delete(f"/admin/api/users/invite/{used_jti}", headers=headers)
    assert used.status_code == 409
    assert used.json()["detail"] == "Invite has already been used."
    runner = CliRunner()
    refused = runner.invoke(cli_app, ["users", "revoke-invite", used_jti, "--json"])
    assert refused.exit_code == 1
    assert json.loads(refused.stderr)["error"] == "Invite has already been used."
    blank = runner.invoke(cli_app, ["users", "revoke-invite", " ", "--json"])
    assert blank.exit_code == 1
    assert json.loads(blank.stderr)["error"] == "Invite ID cannot be empty."
    with Session(pb.engine) as session:
        assert session.get(InviteLink, used_jti).used_at is not None


def test_invite_admin_auth_and_invalid_arguments(boot):
    client, pb, _ = boot()
    assert client.post("/admin/api/users/invite").status_code == 401
    for body in [{"email": "not-an-email"}, {"expires_hours": 721}, {"expires_hours": 0}]:
        assert (
            client.post("/admin/api/users/invite", json=body, headers=_admin(pb)).status_code == 422
        )
    runner = CliRunner()
    assert runner.invoke(cli_app, ["users", "invite", "bad-email", "--json"]).exit_code == 1
    assert runner.invoke(cli_app, ["users", "invite", "--expires-hours", "0"]).exit_code == 1
    with Session(pb.engine) as session:
        assert session.exec(select(InviteLink)).all() == []


def test_bound_invite_form_and_email_mismatch(boot):
    client, pb, _ = boot()
    url = _invite(client, pb, email=SIGNUP["email"])
    form = client.get(url)
    assert form.status_code == 200
    assert form.headers["referrer-policy"] == "no-referrer"
    assert SIGNUP["email"] in form.text and "readonly" in form.text
    assert client.post(url, data={**SIGNUP, "email": "other@example.com"}).status_code == 400
    assert client.post(url, data={**SIGNUP, "password": "short"}).status_code == 422
    done = client.post(url, data=SIGNUP)
    assert done.status_code == 201
    assert "Account created" in done.text
    assert "parbaked_token" in done.text
    assert done.headers["cache-control"] == "no-store"
    assert client.get(url).status_code == 400


@pytest.mark.parametrize("password", ["short", "雪" * 25])
def test_bound_invite_password_error_preserves_read_only_email(boot, password):
    client, pb, _ = boot()
    email = "用户@example.com"
    url = _invite(client, pb, email=email)
    retry = client.post(url, data={**SIGNUP, "email": email, "password": password})
    assert retry.status_code == 422
    assert f'value="{email}" autocomplete="email" required maxlength="254" readonly' in retry.text
    assert '<input type="text" inputmode="email" name="email"' in retry.text
    assert client.post(url, data={**SIGNUP, "email": email}).status_code == 201


def test_unbound_invite_existing_account_rejected_without_burning_link(boot):
    client, pb, _ = boot()
    _activate(client, pb)
    url = _invite(client, pb)
    assert client.post(url, json=SIGNUP).status_code == 400
    result = client.post(url, json={**SIGNUP, "email": "other@example.com"})
    assert result.status_code == 201
    assert result.json()["token_type"] == "bearer"
    assert result.json()["status"] == "active"
    assert _me(client, result.json()["access_token"]).json()["email"] == "other@example.com"
    assert client.post(url, json={**SIGNUP, "email": "another@example.com"}).status_code == 400


def test_invite_claims_require_matching_issuer_expiry_and_database_row(boot):
    client, pb, _ = boot()
    url = _invite(client, pb)
    token = url.rsplit("/", 1)[1]
    jti, _ = verify_invite_token(token, pb.config)
    other = pb.config.model_copy(update={"app_name": "other"})
    with pytest.raises(InvalidInviteToken):
        verify_invite_token(token, other)
    for invalid in (
        create_invite_token(jti, None, other),
        create_invite_token(jti, None, pb.config, expiry_hours=-1),
        create_invite_token("missing", None, pb.config),
        create_invite_token(jti, SIGNUP["email"], pb.config),
    ):
        assert client.post(f"/auth/invite/{invalid}", json=SIGNUP).status_code == 400
    with Session(pb.engine) as session:
        session.get(InviteLink, jti).expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    assert client.get(url).status_code == 400
    assert client.post(url, json=SIGNUP).status_code == 400


def test_magic_link_disabled_and_password_login_unchanged(boot):
    client, pb, mail = boot()
    _activate(client, pb)
    assert _request_link(client).status_code == 404
    assert client.post("/auth/magic-link/verify", json={}).status_code == 404
    assert client.get("/auth/magic-link/missing").status_code == 404
    assert client.post("/auth/magic-link/missing").status_code == 404
    login = client.post("/auth/login", json={"email": SIGNUP["email"], "password": PASSWORD})
    assert login.status_code == 200
    assert _me(client, login.json()["access_token"]).status_code == 200
    assert not mail.sent


def test_magic_link_anti_enumeration_console_delivery_and_single_use(boot, monkeypatch, caplog):
    monkeypatch.setenv("PARBAKED_EMAIL_SUBJECT_MAGIC_LINK", "Sign in to {app_name}, {user_name}")
    client, pb, mail = boot(magic=True)
    user = _activate(client, pb)
    with Session(pb.engine) as session:
        for state in (UserStatus.pending, UserStatus.rejected):
            session.add(
                User(
                    email=f"{state}@example.com", name="Other", password_hash="unused", status=state
                )
            )
        session.commit()

    for email in ("missing@example.com", "pending@example.com", "rejected@example.com"):
        response = _request_link(client, email)
        assert response.status_code == 200 and response.json() == {"status": "ok"}
    assert not mail.sent

    response = _request_link(client, SIGNUP["email"].upper())
    assert response.status_code == 200 and response.json() == {"status": "ok"}
    url = _mailed_url(mail)
    assert mail.sent[-1].to == SIGNUP["email"]
    assert mail.sent[-1].subject == "Sign in to testapp, New User"
    assert url in mail._buffer.getvalue()
    other = pb.config.model_copy(update={"app_name": "other"})
    with pytest.raises(InvalidMagicLinkToken):
        verify_magic_link_token(url.rsplit("/", 1)[1], other)
    with pytest.raises(InvalidInviteToken):
        verify_invite_token(url.rsplit("/", 1)[1], pb.config)
    with caplog.at_level("INFO", logger="parbaked.audit"):
        redeemed = _verify_link(client, url)
        assert _verify_link(client, url).status_code == 400
    assert redeemed.status_code == 200
    assert redeemed.headers["cache-control"] == "no-store"
    assert redeemed.json()["token_type"] == "bearer"
    assert _me(client, redeemed.json()["access_token"]).status_code == 200
    events = [record for record in caplog.records if record.message == "login.success"]
    assert len(events) == 1
    assert events[0].user_id == user["user_id"]
    assert events[0].email == SIGNUP["email"]
    assert events[0].success is True
    assert client.get(url).status_code == 400
    assert (
        client.post(
            "/auth/login", json={"email": SIGNUP["email"], "password": PASSWORD}
        ).status_code
        == 200
    )


@pytest.mark.parametrize("root_path", ["", "/prefix"])
def test_magic_link_get_does_not_burn_token_and_form_posts_to_current_url(boot, root_path):
    client, pb, mail = boot(magic=True, root_path=root_path)
    _activate(client, pb)
    _request_link(client)
    old = _mailed_url(mail)
    _request_link(client)
    assert _verify_link(client, old).status_code == 400
    prefetch = client.get(_mailed_url(mail), headers={"Accept": "application/json"})
    assert prefetch.status_code == 200
    assert prefetch.headers["content-type"].startswith("text/html")
    assert "data-token" not in prefetch.text
    assert _verify_link(client, _mailed_url(mail)).status_code == 200

    _request_link(client)
    token = _mailed_url(mail).rsplit("/", 1)[1]
    action = f"{root_path}/auth/magic-link/{token}"
    for _ in range(2):
        confirmation = client.get(action)
        assert confirmation.status_code == 200
        assert '<form method="post" class="card">' in confirmation.text
        assert "Confirm sign-in" in confirmation.text
        assert "data-token" not in confirmation.text
        assert confirmation.headers["cache-control"] == "no-store"
        assert confirmation.headers["referrer-policy"] == "no-referrer"
    html = client.post(action, headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert html.status_code == 200 and html.headers["content-type"].startswith("text/html")
    assert "Continue to app" in html.text
    assert f'data-destination="{root_path}/"' in html.text
    nonce = re.search(r"<script nonce=\"([^\"]+)\"", html.text).group(1)
    assert f"'nonce-{nonce}'" in html.headers["content-security-policy"]
    assert html.headers["referrer-policy"] == "no-referrer"
    credential = re.search(r'data-token="([^"]+)"', html.text).group(1)
    assert _me(client, credential).status_code == 200
    assert _verify_link(client, _mailed_url(mail)).status_code == 400
    assert client.post(action).status_code == 400


def test_magic_link_rejection_invalidates_links_even_after_reapproval(boot):
    client, pb, mail = boot(magic=True)
    created = _activate(client, pb)
    _request_link(client)
    url = _mailed_url(mail)
    assert (
        client.post(f"/admin/api/users/{SIGNUP['email']}/reject", headers=_admin(pb)).status_code
        == 200
    )
    assert _verify_link(client, url).status_code == 400
    assert (
        client.post(f"/admin/api/users/{SIGNUP['email']}/approve", headers=_admin(pb)).status_code
        == 200
    )
    assert _verify_link(client, url).status_code == 400
    with Session(pb.engine) as session:
        assert session.get(User, UUID(created["user_id"])).magic_link_nonce == ""


def test_magic_link_expiry_rejects_token_with_current_nonce(boot):
    client, pb, mail = boot(magic=True)
    _activate(client, pb)
    _request_link(client)
    user_id, nonce = verify_magic_link_token(_mailed_url(mail).rsplit("/", 1)[1], pb.config)
    expired_config = pb.config.model_copy(update={"magic_link_expiry_minutes": -1})
    expired = create_magic_link_token(user_id, nonce, expired_config)
    assert _verify_link(client, expired).status_code == 400
    assert _verify_link(client, _mailed_url(mail)).status_code == 200


@pytest.mark.parametrize("has_link", [False, True])
def test_email_change_rotates_magic_link_nonce(boot, has_link, monkeypatch):
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
    client, pb, mail = boot(magic=True)
    created = _activate(client, pb)
    user_id = UUID(created["user_id"])
    if has_link:
        assert _request_link(client).status_code == 200
        old_link = _mailed_url(mail)
    with Session(pb.engine) as session:
        old_nonce = session.get(User, user_id).magic_link_nonce
    assert bool(old_nonce) is has_link

    change = client.post(
        "/auth/me/email",
        json={"new_email": "changed@example.com"},
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert change.status_code == 202
    matches = re.findall(r"/auth/me/email/verify/[A-Za-z0-9._-]+", mail._buffer.getvalue())
    assert client.get(matches[-1]).status_code == 200
    with Session(pb.engine) as session:
        new_nonce = session.get(User, user_id).magic_link_nonce
    assert new_nonce and new_nonce != old_nonce
    if has_link:
        assert _verify_link(client, old_link).status_code == 400


def test_invite_accepts_idn_addresses_in_signup_normal_form(boot):
    client, pb, _ = boot()
    url = _invite(client, pb, email="new@xn--bcher-kva.com")
    assert client.post(url, json={**SIGNUP, "email": "new@bücher.com"}).status_code == 201


@pytest.mark.parametrize("prefix", ["invite", "magic-link"])
def test_auth_link_access_log_redacts_credentials(prefix):
    path = f"/auth/{prefix}/part1.part2.part3?source=email"
    assert redact_token_paths(path) == f"/auth/{prefix}/<redacted>?source=email"


@pytest.mark.parametrize("action", ["request", "verify"])
def test_magic_link_log_keeps_noncredential_routes(action):
    path = f"/auth/magic-link/{action}"
    assert redact_token_paths(path) == path


def test_migration_012_preserves_old_rows_and_is_idempotent(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'v11.db'}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE users (id VARCHAR PRIMARY KEY, email VARCHAR NOT NULL, "
                "created_at DATETIME)"
            )
        )
        conn.execute(text("INSERT INTO users (id, email) VALUES ('old', 'old@example.com')"))
        conn.execute(
            text("CREATE TABLE _parbaked_schema_version (id INTEGER PRIMARY KEY, version INTEGER)")
        )
        conn.execute(text("INSERT INTO _parbaked_schema_version VALUES (1, 11)"))
        up(conn)
        up(conn)
        assert conn.execute(text("SELECT email, magic_link_nonce FROM users")).one() == (
            "old@example.com",
            "",
        )
        assert "_parbaked_invites" in inspect(conn).get_table_names()
    result = apply_migrations(engine)
    assert (result.from_version, result.to_version, result.applied) == (
        11,
        LATEST_VERSION(),
        LATEST_VERSION() - 11,
    )
    assert apply_migrations(engine).applied == 0
