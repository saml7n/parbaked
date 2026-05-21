"""Dashboard-only no-email mode (#74, v1.0).

When neither ``resend_key`` nor ``admin_email`` is configured, parbaked
runs in no-email mode:
- Signup skips verification (admin manually triages)
- forgot-password returns 202 with ``email_enabled=False``
- Banner shows ``Email: disabled (dashboard-only)``
- ``parbaked users issue-reset`` is how the admin hands out reset URLs
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail


def _make_app(tmp_path: Path, **overrides):
    """Build a Parbaked app with no email config by default."""
    config_kwargs = {
        "app_url": "http://testserver",
        "jwt_secret": "x" * 32,
        "approval_token_secret": "x" * 32,
        # Default: no resend_key, no admin_email → no-email mode.
        **overrides,
    }
    config = ParbakedConfig(**config_kwargs)
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app), pb


# -------------------- email_enabled property --------------------


def test_email_enabled_false_when_neither_set() -> None:
    cfg = ParbakedConfig()
    assert cfg.email_enabled is False


def test_email_enabled_true_when_resend_key_set() -> None:
    cfg = ParbakedConfig(resend_key="re_xxx")
    assert cfg.email_enabled is True


def test_email_enabled_true_when_admin_email_set() -> None:
    cfg = ParbakedConfig(admin_email="ops@example.com")
    assert cfg.email_enabled is True


# -------------------- signup --------------------


def test_signup_marks_user_verified_in_no_email_mode(tmp_path: Path) -> None:
    """No verify-link path exists, so admin's triage IS the bot filter —
    users must land in the pending queue immediately."""
    client, pb = _make_app(tmp_path)
    r = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "longenoughpassword"},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "pending"
    assert body["email_sent"] is False  # nothing went out

    from sqlmodel import Session, select

    from parbaked.auth.models import User
    with Session(pb.engine) as s:
        user = s.exec(select(User).where(User.email == "u@example.com")).first()
        assert user is not None
        assert user.email_verified_at is not None  # marked verified at signup


def test_signup_still_emails_when_admin_email_set(tmp_path: Path) -> None:
    """Single config flag flips parbaked back into the full email path."""
    buf = StringIO()
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
        admin_email="ops@example.com",
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    r = TestClient(app).post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "longenoughpassword"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["email_sent"] is True
    # The verify email landed in the console buffer
    assert "/auth/verify/" in buf.getvalue()


def test_duplicate_signup_in_no_email_mode_does_not_resend_verify(
    tmp_path: Path,
) -> None:
    """#314: the duplicate-pending verify-link resend (added so a user
    who forgot they'd signed up gets a working magic link) is gated on
    ``config.email_enabled``. In no-email mode there's no transport to
    send through — and #74's threat model (single-operator PoCs) doesn't
    have an enumeration vector worth defending against — so the
    duplicate branch must be a true no-op, never invoking the email
    callable. Regression-pin via a transport spy: the buffer is bounded
    by the absent ConsoleEmail console-print path, so we count
    ``BackgroundTasks.add_task`` calls instead, which is the more
    direct invariant.
    """
    from fastapi import BackgroundTasks

    client, _ = _make_app(tmp_path)
    payload = {
        "email": "noemail-dup@example.com",
        "name": "Dup",
        "password": "longenoughpassword",
    }
    first = client.post("/auth/signup", json=payload)
    assert first.status_code == 201
    assert first.json()["email_sent"] is False

    # Spy on BackgroundTasks.add_task for the duplicate request only.
    add_task_calls: list[object] = []
    real_add_task = BackgroundTasks.add_task

    def tracking_add_task(self, func, *args, **kwargs):
        add_task_calls.append(func)
        return real_add_task(self, func, *args, **kwargs)

    import pytest as _pytest

    monkeypatch = _pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(BackgroundTasks, "add_task", tracking_add_task)
        second = client.post("/auth/signup", json=payload)
    finally:
        monkeypatch.undo()
    assert second.status_code == 201
    assert second.json()["email_sent"] is False

    # No background dispatch fired — no-email mode means no resend.
    assert add_task_calls == [], (
        f"no-email mode duplicate signup queued a background send: "
        f"{add_task_calls}"
    )


def test_duplicate_signup_in_no_email_mode_matches_fresh_email_sent_flag(
    tmp_path: Path,
) -> None:
    """#179 (Devin BUG): in no-email mode a fresh signup returns
    ``email_sent=False`` but the duplicate-email branch used to hardcode
    ``True`` — directly enumerable. Both branches must mirror
    ``config.email_enabled`` so no-email-mode responses are indistinguishable
    between fresh-vs-existing accounts.
    """
    client, _ = _make_app(tmp_path)
    payload = {
        "email": "dup@example.com",
        "name": "Dup",
        "password": "longenoughpassword",
    }
    first = client.post("/auth/signup", json=payload)
    assert first.status_code == 201, first.text
    assert first.json()["email_sent"] is False

    second = client.post("/auth/signup", json=payload)
    assert second.status_code == 201, second.text
    assert second.json()["email_sent"] is False, (
        f"duplicate signup leaked no-email mode: {second.json()}"
    )


# -------------------- forgot-password --------------------


def test_forgot_password_returns_email_enabled_false_in_no_email_mode(
    tmp_path: Path,
) -> None:
    client, _ = _make_app(tmp_path)
    r = client.post("/auth/forgot-password", json={"email": "x@example.com"})
    assert r.status_code == 202
    body = r.json()
    assert body["email_enabled"] is False


def test_forgot_password_preserves_no_enumeration_in_no_email_mode(
    tmp_path: Path,
) -> None:
    """The 202 must come back whether the email is real or not, otherwise
    the response leaks who has accounts."""
    client, _ = _make_app(tmp_path)
    # Sign up one real user
    client.post(
        "/auth/signup",
        json={"email": "real@example.com", "name": "R", "password": "longenoughpassword"},
    )
    r_real = client.post("/auth/forgot-password", json={"email": "real@example.com"})
    r_fake = client.post("/auth/forgot-password", json={"email": "fake@example.com"})
    assert r_real.json() == r_fake.json(), "response leaks account existence"


def test_forgot_password_email_enabled_true_when_admin_email_set(tmp_path: Path) -> None:
    client, _ = _make_app(tmp_path, admin_email="ops@example.com")
    r = client.post("/auth/forgot-password", json={"email": "x@example.com"})
    assert r.status_code == 202
    assert r.json()["email_enabled"] is True


# -------------------- banner --------------------


def test_banner_says_disabled_in_no_email_mode(tmp_path: Path, capsys) -> None:
    """The boot banner must clearly show the no-email mode so the
    operator never assumes email is wired when it isn't."""
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=True,
    )
    captured = capsys.readouterr()
    assert "disabled" in captured.out
    assert "dashboard-only" in captured.out


# -------------------- users issue-reset CLI --------------------


def test_users_issue_reset_prints_a_usable_link(tmp_path: Path, monkeypatch) -> None:
    """``parbaked users issue-reset alice@example.com`` mints a reset
    token bound to alice's current password_hash and prints the URL."""
    import os

    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    # Stub ``parbaked.toml`` so the #498 project-context guard on
    # ``users issue-reset`` doesn't refuse the invocation.
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    # Seed a user via a fresh Parbaked instance.
    client, _ = _make_app(tmp_path)
    client.post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "Alice", "password": "longenoughpassword"},
    )
    # Point the CLI at the same DB
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")

    runner = CliRunner()
    result = runner.invoke(cli_app, ["users", "issue-reset", "alice@example.com"])
    assert result.exit_code == 0, result.output
    assert "/auth/reset/" in result.output
    assert "alice@example.com" in result.output


def test_users_issue_reset_errors_on_unknown_email(tmp_path: Path, monkeypatch) -> None:
    import os

    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    # #498 project-context guard now fires on ``users issue-reset``.
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    _make_app(tmp_path)  # creates DB
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)

    runner = CliRunner()
    result = runner.invoke(cli_app, ["users", "issue-reset", "nobody@example.com"])
    assert result.exit_code == 1
    assert "no user" in result.output


def test_users_issue_reset_prints_app_url_warning(
    tmp_path: Path, monkeypatch
) -> None:
    """Issue #182: when ``PARBAKED_APP_URL`` is unset in this process'
    environment, ``parbaked users issue-reset`` must warn loudly with
    the exact base URL it's about to bake into the link. The dev server
    sets ``PARBAKED_APP_URL`` on its own uvicorn child, so an admin who
    runs the CLI from a different shell sees the default
    ``http://localhost:8000`` and a 404'ing link unless this warning
    prompts them to set it themselves.
    """
    import os

    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    # #498 project-context guard now fires on ``users issue-reset``.
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    client, _ = _make_app(tmp_path)
    client.post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "Alice", "password": "longenoughpassword"},
    )

    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    # Critical: do NOT set PARBAKED_APP_URL — that's what triggers the warning.

    # CliRunner's default ``mix_stderr=True`` (Click 8.1.x) folds stderr into
    # ``result.output`` and raises ValueError on ``result.stderr``. Opt
    # into separated streams when supported, fall back to combined output
    # otherwise. Devin Review on PR #234.
    try:
        runner = CliRunner(mix_stderr=False)
    except TypeError:
        runner = CliRunner()
    result = runner.invoke(cli_app, ["users", "issue-reset", "alice@example.com"])
    combined = result.output + (getattr(result, "stderr", "") or "")
    assert result.exit_code == 0, combined

    # The link still prints to stdout.
    assert "/auth/reset/" in result.output

    # The warning references both the default URL and PARBAKED_APP_URL.
    assert "http://localhost:8000" in combined
    assert "PARBAKED_APP_URL" in combined
