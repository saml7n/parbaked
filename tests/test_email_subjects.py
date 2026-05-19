"""``[email.subjects]`` config-driven subject overrides (#144).

The full ``Templates(callable=...)`` override stays as the power-user
path for HTML changes. Subject-line tweaks become a 1-line toml change:

    [email.subjects]
    user_verify = "Verify your account at {app_name}"

These tests pin:
- toml → ``EmailSubjects.user_verify`` flows through to the verify
  email's actual ``Subject:`` header.
- defaults are unchanged for users who set no overrides
  (backwards-compat for v1.2 / older).
- ``PARBAKED_EMAIL_SUBJECTS_*`` env vars win over toml
  (standard pydantic-settings layering, but worth pinning).
- Unknown ``{placeholder}`` tokens render verbatim instead of
  crashing the send (typo in toml shouldn't break prod email).
"""

from __future__ import annotations

import os
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.email import ConsoleEmail
from parbaked.email.templates import (
    render_admin_approval_request,
    render_admin_signin,
    render_password_reset_email,
    render_user_approved,
    render_user_rejected,
    render_user_verify_email,
)


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path: Path, monkeypatch):
    """Each test gets a clean cwd so the loader doesn't pick up a sibling
    project's parbaked.toml. Also clear PARBAKED_* env vars so the env
    layer starts empty unless the test sets it explicitly."""
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)


def _write_toml(tmp_path: Path, body: str) -> None:
    (tmp_path / "parbaked.toml").write_text(body)


def _user(**over) -> User:
    from uuid import uuid4
    defaults = {
        "id": uuid4(),
        "email": "alice@example.com",
        "name": "Alice",
        "password_hash": "hash",
        "status": UserStatus.pending,
    }
    defaults.update(over)
    return User(**defaults)


# -------------------- toml -> rendered subject (end-to-end) --------------------


def test_email_subjects_override_via_toml(tmp_path: Path) -> None:
    """Set ``[email.subjects].user_verify = "..."`` in parbaked.toml,
    build the app, hit /auth/signup, parse the captured verify email
    subject from ConsoleEmail's buffer — must match the override."""
    _write_toml(
        tmp_path,
        "\n".join([
            'app_name = "Acme"',
            'admin_email = "ops@example.com"',
            'app_url = "http://testserver"',
            'jwt_secret = "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"',
            'approval_token_secret = "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"',
            "",
            "[email.subjects]",
            'user_verify = "Verify at {app_name}"',
        ]),
    )

    config = ParbakedConfig()
    assert config.email.subjects.user_verify == "Verify at {app_name}"

    buf = StringIO()
    transport = ConsoleEmail(buffer=buf)
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'subjects.db'}",
        admin_password="testadmin",
        email=transport,
        banner=False,
    )
    client = TestClient(app)
    r = client.post(
        "/auth/signup",
        json={"email": "alice@example.com", "name": "Alice", "password": "longenoughpassword"},
    )
    assert r.status_code == 201, r.text

    # Find the verify email by recipient — first message in the flow.
    verify_msgs = [m for m in transport.sent if m.to == "alice@example.com"]
    assert verify_msgs, "Verify email never sent"
    assert verify_msgs[0].subject == "Verify at Acme"


def test_email_subjects_default_unchanged_when_no_override() -> None:
    """No ``[email.subjects]`` block + no env var → every renderer falls
    back to the hard-coded ``f"[{app_name}] …"`` strings that v1.2 and
    older shipped. Backwards-compat guard."""
    cfg = ParbakedConfig(
        admin_email="admin@example.com",
        app_name="TestApp",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    # No env, no toml, no kwargs → subjects sub-config exists but every
    # field is None.
    assert cfg.email.subjects.user_verify is None
    assert cfg.email.subjects.user_approved is None
    assert cfg.email.subjects.user_rejected is None
    assert cfg.email.subjects.admin_approval_request is None
    assert cfg.email.subjects.password_reset is None
    assert cfg.email.subjects.admin_signin is None

    user = _user()
    assert (
        render_user_verify_email(user, "https://x/v", cfg).subject
        == "[TestApp] Confirm your email"
    )
    assert (
        render_user_approved(user, "https://x/login", cfg).subject
        == "[TestApp] You're in"
    )
    assert render_user_rejected(user, cfg).subject == "[TestApp] About your signup"
    assert (
        render_admin_approval_request(user, "https://x/a", "https://x/r", cfg).subject
        == "[TestApp] New signup: Alice (alice@example.com)"
    )
    assert (
        render_password_reset_email(user, "https://x/reset", cfg).subject
        == "[TestApp] Reset your password"
    )
    # admin_signin is admin_email-gated; set it before rendering.
    cfg_signin = ParbakedConfig(
        app_name="TestApp",
        admin_email="admin@example.com",
    )
    assert (
        render_admin_signin("https://x/signin", cfg_signin).subject
        == "[TestApp] Sign in to admin"
    )


# -------------------- env var > toml --------------------


def test_env_var_overrides_toml_for_subjects(tmp_path: Path, monkeypatch) -> None:
    """``PARBAKED_EMAIL_SUBJECTS_USER_VERIFY`` wins over toml. Standard
    pydantic-settings layering — env > .env > toml — but worth pinning
    explicitly so a future delimiter tweak can't silently invert the
    precedence."""
    _write_toml(
        tmp_path,
        "\n".join([
            'app_name = "Acme"',
            "",
            "[email.subjects]",
            'user_verify = "FromToml"',
        ]),
    )
    monkeypatch.setenv("PARBAKED_EMAIL_SUBJECTS_USER_VERIFY", "FromEnv")
    cfg = ParbakedConfig()
    assert cfg.email.subjects.user_verify == "FromEnv"

    user = _user()
    assert render_user_verify_email(user, "https://x/v", cfg).subject == "FromEnv"


def test_env_var_for_subject_with_underscore_field(tmp_path: Path, monkeypatch) -> None:
    """``user_verify`` has an underscore in its field name — pin that the
    env-var parser doesn't choke on it. ``admin_approval_request`` has
    two underscores, exercise that one too."""
    monkeypatch.setenv("PARBAKED_EMAIL_SUBJECTS_USER_APPROVED", "ApprovedFromEnv")
    monkeypatch.setenv(
        "PARBAKED_EMAIL_SUBJECTS_ADMIN_APPROVAL_REQUEST", "NewSignup {user_name}"
    )
    cfg = ParbakedConfig(admin_email="admin@example.com", app_name="X")
    assert cfg.email.subjects.user_approved == "ApprovedFromEnv"
    assert cfg.email.subjects.admin_approval_request == "NewSignup {user_name}"

    user = _user(name="Bob")
    assert (
        render_admin_approval_request(user, "https://x/a", "https://x/r", cfg).subject
        == "NewSignup Bob"
    )


# -------------------- unknown placeholders don't crash --------------------


def test_subject_unknown_placeholder_left_intact() -> None:
    """A typo in toml like ``user_verify = "Hi {weird}"`` must render
    verbatim — don't crash the entire email send because the operator
    fat-fingered a placeholder name."""
    cfg = ParbakedConfig(
        admin_email="admin@example.com",
        app_name="TestApp",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    cfg.email.subjects.user_verify = "Hi {weird}"
    msg = render_user_verify_email(_user(), "https://x/v", cfg)
    # Unknown placeholder rendered as the literal text — neither raised
    # KeyError nor silently dropped.
    assert msg.subject == "Hi {weird}"


def test_subject_known_placeholders_substituted() -> None:
    """``{app_name}`` and ``{user_name}`` placeholders are filled when the
    template uses them."""
    cfg = ParbakedConfig(
        admin_email="admin@example.com",
        app_name="Acme",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    cfg.email.subjects.user_verify = "Welcome {user_name} to {app_name}"
    msg = render_user_verify_email(_user(name="Alice"), "https://x/v", cfg)
    assert msg.subject == "Welcome Alice to Acme"


def test_admin_approval_request_supports_user_email_placeholder() -> None:
    """The admin-approval template exposes ``{user_email}`` — it's the one
    template where the recipient is the admin, not the user, so the
    operator wants the signup's email in the subject for triage."""
    cfg = ParbakedConfig(
        admin_email="admin@example.com",
        app_name="Acme",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    cfg.email.subjects.admin_approval_request = (
        "[{app_name}] {user_name} <{user_email}>"
    )
    msg = render_admin_approval_request(
        _user(name="Alice", email="alice@example.com"),
        "https://x/a",
        "https://x/r",
        cfg,
    )
    assert msg.subject == "[Acme] Alice <alice@example.com>"


# -------------------- defaults stay None when block is empty --------------------


def test_empty_email_subjects_block_keeps_defaults(tmp_path: Path) -> None:
    """A ``[email.subjects]`` block with no fields set is the same as no
    block at all — every renderer falls back."""
    _write_toml(tmp_path, "[email.subjects]\n")
    cfg = ParbakedConfig(admin_email="admin@example.com", app_name="TestApp")
    assert cfg.email.subjects.user_verify is None
    msg = render_user_verify_email(_user(), "https://x/v", cfg)
    assert msg.subject == "[TestApp] Confirm your email"


# -------------------- #203: typo'd EmailSubjects keys are rejected --------------------


def test_unknown_email_subjects_key_in_toml_raises(tmp_path: Path) -> None:
    """A typo like ``verify`` (instead of ``user_verify``) in
    ``[email.subjects]`` must fail config load loudly rather than be
    silently dropped — closes #203. Before this fix, ``EmailSubjects``
    inherited ``extra="ignore"`` from the parent model and the override
    just vanished with no log line."""
    _write_toml(
        tmp_path,
        "\n".join([
            'app_name = "Acme"',
            "",
            "[email.subjects]",
            'verify = "My custom subject"',
        ]),
    )
    with pytest.raises(Exception) as exc_info:
        ParbakedConfig()
    # The offending key name must appear in the error so the operator
    # knows which line to fix.
    assert "verify" in str(exc_info.value)


def test_correct_email_subjects_key_in_toml_loads(tmp_path: Path) -> None:
    """Sanity-check the strict-extras switch didn't break the happy path:
    the canonical ``user_verify`` key still flows through."""
    _write_toml(
        tmp_path,
        "\n".join([
            'app_name = "Acme"',
            "",
            "[email.subjects]",
            'user_verify = "My custom subject"',
        ]),
    )
    cfg = ParbakedConfig()
    assert cfg.email.subjects.user_verify == "My custom subject"


def test_empty_email_subjects_block_still_loads(tmp_path: Path) -> None:
    """An empty ``[email.subjects]`` block (header only, no keys) must
    still load — strict-extras only rejects unknown keys, not the
    absence of known ones. Defaults stay ``None`` across the board."""
    _write_toml(tmp_path, "[email.subjects]\n")
    cfg = ParbakedConfig()
    assert cfg.email.subjects.user_verify is None
    assert cfg.email.subjects.user_approved is None
    assert cfg.email.subjects.user_rejected is None
    assert cfg.email.subjects.admin_approval_request is None
    assert cfg.email.subjects.password_reset is None
    assert cfg.email.subjects.admin_signin is None


# -------------------- #212: unknown placeholders warn at boot --------------------


def test_unknown_placeholder_in_subject_warns(tmp_path: Path, caplog) -> None:
    """A typo'd placeholder (``{user_emial}`` instead of ``{user_name}``)
    must fire a WARNING at config-load. ``_SafePlaceholders`` still
    renders the literal placeholder verbatim — that's a forward-compat
    feature — but boot-time logging gives the operator a chance to
    notice the typo before users start receiving broken-looking
    emails. #212."""
    _write_toml(
        tmp_path,
        "\n".join([
            'app_name = "Acme"',
            "",
            "[email.subjects]",
            'user_verify = "Verify {user_emial}"',
        ]),
    )
    with caplog.at_level("WARNING", logger="parbaked.config"):
        ParbakedConfig()
    # Warning must name the field, the offending placeholder, and the
    # valid alternatives so the fix is one glance away.
    msgs = [r.getMessage() for r in caplog.records]
    assert any("user_verify" in m and "user_emial" in m for m in msgs), msgs


def test_known_placeholder_in_wrong_template_warns(tmp_path: Path, caplog) -> None:
    """``{user_email}`` is exposed by ``admin_approval_request`` only —
    using it in ``user_verify`` is technically a typo (the renderer
    won't substitute it). #212 catches this at boot."""
    _write_toml(
        tmp_path,
        "\n".join([
            'app_name = "Acme"',
            "",
            "[email.subjects]",
            'user_verify = "Verify {user_email}"',
        ]),
    )
    with caplog.at_level("WARNING", logger="parbaked.config"):
        ParbakedConfig()
    msgs = [r.getMessage() for r in caplog.records]
    assert any("user_verify" in m and "user_email" in m for m in msgs), msgs


def test_valid_placeholders_do_not_warn(tmp_path: Path, caplog) -> None:
    """Sanity check: a subject that uses only the documented placeholders
    must not trigger the warning. Otherwise the signal is useless."""
    _write_toml(
        tmp_path,
        "\n".join([
            'app_name = "Acme"',
            "",
            "[email.subjects]",
            'user_verify = "Welcome {user_name} to {app_name}"',
            'admin_approval_request = "[{app_name}] {user_name} <{user_email}>"',
        ]),
    )
    with caplog.at_level("WARNING", logger="parbaked.config"):
        ParbakedConfig()
    assert not [r for r in caplog.records if "placeholder" in r.getMessage()]


def test_unknown_email_subjects_env_var_raises(tmp_path: Path, monkeypatch) -> None:
    """The same DX problem at the env-var layer (#203 bonus): a typo'd
    ``PARBAKED_EMAIL_SUBJECTS_VRIFY`` must also fail loudly — pydantic-
    settings rebuilds the nested dict from the env namespace and feeds it
    through the same ``EmailSubjects`` validator, so ``extra="forbid"``
    carries through automatically. Pin that behaviour."""
    monkeypatch.setenv("PARBAKED_EMAIL_SUBJECTS_VRIFY", "My custom subject")
    with pytest.raises(Exception) as exc_info:
        ParbakedConfig()
    assert "vrify" in str(exc_info.value).lower()
