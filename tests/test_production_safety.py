"""Production-mode safety guards (#40, #195).

When ``PARBAKED_ENV=production`` the install path should:
- refuse to boot if any required secret was auto-generated this boot
- refuse to boot if any required secret was loaded from ``.parbaked.json``
  (#195 — persisted dev secrets defeat the rotation story)
- warn loudly when WEB_CONCURRENCY > 1 (parbaked is single-instance)
- warn when ``.parbaked.json`` exists (env-var-only is the prod hygiene)
- warn when ``app_url`` is plain http://

Dev mode (the default) should still auto-generate secrets and print the
banner with the admin password.
"""

from __future__ import annotations

import json
import logging
import sys
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail


def _prod_config(**overrides) -> ParbakedConfig:
    """Default prod config — *no-email mode* by design so the admin
    password trip-wire is active. Tests that need the email-mode
    semantics (#130) pass ``admin_email=`` explicitly.
    """
    defaults = {
        "env": "production",
        "app_url": "https://prod.example.com",
        "jwt_secret": "x" * 32,
        # #902: approval_token_secret in prod must be >=48 chars when set
        # explicitly. The fixture pins the new floor so prod-path tests
        # don't double as silent regressions of that guard.
        "approval_token_secret": "x" * 48,
    }
    return ParbakedConfig(**{**defaults, **overrides})


def _build(tmp_path: Path, config: ParbakedConfig, **kwargs) -> Parbaked:
    return Parbaked(
        FastAPI(),
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password=kwargs.pop("admin_password", "explicitadminpassword"),
        email=kwargs.pop("email", ConsoleEmail(buffer=StringIO())),
        banner=False,
        **kwargs,
    )


# -------------------- hard-fail: auto-generated secrets in prod --------------------


def test_prod_refuses_when_jwt_secret_auto_generated(tmp_path: Path) -> None:
    """The whole point of PARBAKED_ENV=production: refuse silent insecurity.

    Under #538 the empty ``jwt_secret`` is rejected at ``ParbakedConfig``
    construction (before any ``Parbaked()`` build) — strictly earlier and
    more actionable than the previous ``_enforce_production_safety``
    RuntimeError. The contract (refuse to boot with an empty / auto-
    generated jwt_secret in prod) is unchanged; only the exception path
    moved.
    """
    from parbaked.exceptions import ParbakedConfigError

    with pytest.raises(ParbakedConfigError) as exc:
        _prod_config(jwt_secret="")  # Missing → refused at config load
    msg = str(exc.value)
    assert "production" in msg.lower()
    assert "jwt_secret" in msg


def test_prod_refuses_when_approval_secret_auto_generated(tmp_path: Path) -> None:
    config = _prod_config(approval_token_secret="")
    with pytest.raises(RuntimeError) as exc:
        _build(tmp_path, config)
    assert "PARBAKED_APPROVAL_TOKEN_SECRET" in str(exc.value)


def test_prod_refuses_when_admin_password_auto_generated(tmp_path: Path) -> None:
    config = _prod_config()
    with pytest.raises(RuntimeError) as exc:
        _build(tmp_path, config, admin_password=None)
    assert "PARBAKED_ADMIN_PASSWORD" in str(exc.value)


def test_prod_lists_every_unset_secret_at_once(tmp_path: Path) -> None:
    """Operator should learn about all missing secrets in one boot.

    Under #538 the ``jwt_secret=""`` case fails at ``ParbakedConfig``
    construction (earlier, more actionable). With a valid ``jwt_secret``
    set, the remaining empty secrets still fall through to
    ``_enforce_production_safety`` and the multi-secret listing
    behaviour is preserved for the operator.
    """
    config = _prod_config(approval_token_secret="")
    with pytest.raises(RuntimeError) as exc:
        _build(tmp_path, config, admin_password=None)
    msg = str(exc.value)
    assert "PARBAKED_APPROVAL_TOKEN_SECRET" in msg
    assert "PARBAKED_ADMIN_PASSWORD" in msg


def test_prod_starts_when_all_secrets_explicit(tmp_path: Path) -> None:
    """Happy path — prod boot with all env-provided secrets succeeds."""
    config = _prod_config()
    instance = _build(tmp_path, config)
    assert instance is not None


# -------------------- hard-fail: persisted secrets in prod (#195) --------------------


def test_prod_refuses_when_jwt_secret_came_from_parbaked_json(tmp_path: Path) -> None:
    """#195: a persisted .parbaked.json from a prior `parbaked dev` run must
    not satisfy the prod-mode contract. Without this guard the auto-
    generation trip-wire never fires (the secret IS set, just from disk),
    so the container boots with dev-quality credentials.

    Under #538 ``jwt_secret`` itself can no longer be empty in
    ``ParbakedConfig(env="production")`` — that path is closed at config
    load. The disk-handoff defense remains relevant for the OTHER
    persisted secrets (``approval_token_secret``, ``admin_password``);
    this test pins the multi-secret listing for those.
    """
    secrets_file = tmp_path / ".parbaked.json"
    secrets_file.write_text(
        json.dumps(
            {
                "approval_token_secret": "dev-approval-secret-from-prior-bbbbbbb",
                "admin_password": "dev-admin-password-from-prior-boot-ccccc",
            }
        )
    )
    # Config has env=production with a valid env-supplied jwt_secret —
    # approval_token_secret + admin_password come from disk only.
    config = ParbakedConfig(
        env="production",
        app_url="https://prod.example.com",
        jwt_secret="x" * 32,
    )
    with pytest.raises(RuntimeError) as exc:
        Parbaked(
            FastAPI(),
            config=config,
            secrets_file=secrets_file,
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            admin_password=None,  # force disk lookup for admin_password too
            email=ConsoleEmail(buffer=StringIO()),
            banner=False,
        )
    msg = str(exc.value)
    # The error must call out the persisted-file path so operators know
    # how to remediate (rm .parbaked.json, set fly secrets).
    assert ".parbaked.json" in msg
    assert "production" in msg.lower()
    # Both remaining persisted secrets came from disk → both listed.
    assert "approval_token_secret" in msg
    assert "admin_password" in msg
    # Env var name hint so the fix is one paste away.
    assert "PARBAKED_APPROVAL_TOKEN_SECRET" in msg


def test_prod_refuses_when_only_one_secret_came_from_parbaked_json(
    tmp_path: Path,
) -> None:
    """Even a single persisted secret is a refusal — the contract is
    env-vars-only, not "mostly env vars".

    Under #538 ``jwt_secret`` is now mandatory at config load, so the
    disk-handoff path is exercised here against ``approval_token_secret``
    instead — same contract, same defense, just on the remaining secret
    that can still flow via .parbaked.json.
    """
    secrets_file = tmp_path / ".parbaked.json"
    secrets_file.write_text(
        json.dumps(
            {"approval_token_secret": "dev-approval-secret-from-prior-bbbbbbbb"}
        )
    )
    # jwt_secret + admin_password come from env / kwarg.
    config = ParbakedConfig(
        env="production",
        app_url="https://prod.example.com",
        jwt_secret="x" * 32,
    )
    with pytest.raises(RuntimeError) as exc:
        Parbaked(
            FastAPI(),
            config=config,
            secrets_file=secrets_file,
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            admin_password="explicitadminpassword",
            email=ConsoleEmail(buffer=StringIO()),
            banner=False,
        )
    msg = str(exc.value)
    assert ".parbaked.json" in msg
    assert "approval_token_secret" in msg


def test_prod_happy_path_env_vars_no_parbaked_json(tmp_path: Path) -> None:
    """#195 happy path A: env vars set, no .parbaked.json on disk — boots
    cleanly. This is the deployed-via-fly-secrets shape we want operators
    to land on.
    """
    secrets_file = tmp_path / ".parbaked.json"
    assert not secrets_file.exists()
    config = _prod_config()  # all three secrets set as if via env
    instance = _build(tmp_path, config)
    assert instance is not None
    # And the file was not created behind our back.
    assert not secrets_file.exists()


def test_dev_happy_path_no_env_no_file_auto_generates(tmp_path: Path) -> None:
    """#195 happy path B: env vars NOT set, no .parbaked.json, dev mode →
    auto-generate as before, no error.
    """
    secrets_file = tmp_path / ".parbaked.json"
    assert not secrets_file.exists()
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://localhost:8000",
    )
    instance = _build(tmp_path, config, admin_password=None)
    assert instance.config.jwt_secret  # auto-generated
    assert instance.config.approval_token_secret
    assert instance.admin_password
    # And the auto-generated values were persisted for the next boot.
    assert secrets_file.exists()


def test_prod_skips_persisted_admin_password_tripwire_in_email_mode(
    tmp_path: Path,
) -> None:
    """Same exemption as the auto-gen case (#130): in email mode the admin
    password is never read at sign-in, so a persisted one is harmless. Only
    the secrets the running app actually verifies should hard-fail.

    Needs a real (non-Console) transport because #194 added a separate
    production trip-wire that refuses to boot in email mode with a
    ``ConsoleEmail`` — magic links would go to stdout (fly logs) rather
    than the admin inbox. Use a no-op fake transport so the only
    trip-wire under test is the persisted-secret one.
    """
    from parbaked.email.base import EmailMessage, EmailTransport

    class _FakeTransport(EmailTransport):
        def send(self, message: EmailMessage) -> None:
            pass

    secrets_file = tmp_path / ".parbaked.json"
    secrets_file.write_text(
        json.dumps({"admin_password": "dev-admin-password-prior-boot-ccccc"})
    )
    config = _prod_config(admin_email="ops@example.com")
    instance = Parbaked(
        FastAPI(),
        config=config,
        secrets_file=secrets_file,
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password=None,  # forces disk lookup
        email=_FakeTransport(),
        banner=False,
    )
    assert instance is not None


# -------------------- soft-warn paths --------------------


def test_prod_warns_when_workers_gt_1(tmp_path: Path, caplog, monkeypatch) -> None:
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    config = _prod_config()
    with caplog.at_level(logging.CRITICAL, logger="parbaked"):
        _build(tmp_path, config)
    assert any("WEB_CONCURRENCY" in rec.message for rec in caplog.records)
    assert any("single instance" in rec.message for rec in caplog.records)


def test_prod_quiet_when_workers_eq_1(tmp_path: Path, caplog, monkeypatch) -> None:
    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    config = _prod_config()
    with caplog.at_level(logging.CRITICAL, logger="parbaked"):
        _build(tmp_path, config)
    assert not any("WEB_CONCURRENCY" in rec.message for rec in caplog.records)


def test_prod_warns_when_secrets_file_exists(tmp_path: Path, caplog) -> None:
    secrets_file = tmp_path / ".parbaked.json"
    secrets_file.write_text("{}")
    config = _prod_config()
    with caplog.at_level(logging.WARNING, logger="parbaked"):
        Parbaked(
            FastAPI(),
            config=config,
            secrets_file=secrets_file,
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            admin_password="explicitadminpassword",
            email=ConsoleEmail(buffer=StringIO()),
            banner=False,
        )
    assert any(".parbaked.json" in rec.message for rec in caplog.records)


def test_prod_warns_when_app_url_is_http(tmp_path: Path, caplog) -> None:
    config = _prod_config(app_url="http://insecure.example.com")
    with caplog.at_level(logging.WARNING, logger="parbaked"):
        _build(tmp_path, config)
    assert any(
        "http" in rec.message.lower() and "secure" in rec.message.lower()
        for rec in caplog.records
    )


# -------------------- dev mode unchanged --------------------


def test_dev_default_auto_generates_secrets(tmp_path: Path) -> None:
    """Dev mode (the default) must keep its auto-generate behaviour."""
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://localhost:8000",
        # All secrets unset on purpose — dev should auto-generate them
    )
    instance = _build(tmp_path, config, admin_password=None)
    assert instance.config.jwt_secret  # generated
    assert instance.config.approval_token_secret  # generated
    assert instance.admin_password  # generated


def test_dev_no_warnings_for_http_or_workers(
    tmp_path: Path, caplog, monkeypatch
) -> None:
    """Dev mode is silent about prod-only concerns."""
    monkeypatch.setenv("WEB_CONCURRENCY", "8")
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://localhost:8000",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    with caplog.at_level(logging.WARNING, logger="parbaked"):
        _build(tmp_path, config)
    assert not any("WEB_CONCURRENCY" in rec.message for rec in caplog.records)
    assert not any(
        "http" in rec.message.lower() and "secure" in rec.message.lower()
        for rec in caplog.records
    )


# -------------------- banner --------------------


def test_prod_banner_omits_admin_password(tmp_path: Path, capsys) -> None:
    config = _prod_config()
    Parbaked(
        FastAPI(),
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="topsecretprodpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=True,
    )
    out = capsys.readouterr().out
    assert "topsecretprodpass" not in out
    assert "production" in out  # banner labels the mode


def test_dev_banner_prints_admin_password(tmp_path: Path, capsys) -> None:
    """In no-email mode (Path A in #130) the banner prints the shared
    admin password so the operator can paste it into the login form.
    Email-mode banner is covered by its own test below.
    """
    config = ParbakedConfig(
        app_url="http://localhost:8000",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    Parbaked(
        FastAPI(),
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="devadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=True,
    )
    out = capsys.readouterr().out
    assert "devadminpass" in out
    assert "Admin pass:" in out


def test_dev_banner_prints_admin_email_in_email_mode(tmp_path: Path, capsys) -> None:
    """Email mode (Path B in #130): banner prints ``Admin email:`` (the
    address that gets the sign-in magic link) instead of the password,
    which is no longer read at login.
    """
    config = ParbakedConfig(
        admin_email="ops@example.com",
        app_url="http://localhost:8000",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    Parbaked(
        FastAPI(),
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="ignoredpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=True,
    )
    out = capsys.readouterr().out
    assert "Admin email:" in out
    assert "ops@example.com" in out
    # The password is dead weight in email mode — not printed.
    assert "ignoredpass" not in out
    assert "Admin pass:" not in out


def test_prod_skips_admin_password_tripwire_in_email_mode(tmp_path: Path) -> None:
    """In email mode the admin password is never read at sign-in (#130)
    — the magic-link to ``admin_email`` is the credential. An auto-
    generated value is fine; only the secrets the running app actually
    verifies should hard-fail the prod boot.
    """
    # admin_email in prod requires a real transport (#194), so pass a
    # stub one in — the focus of this test is the admin_password
    # trip-wire, not the transport one.
    from parbaked.email.base import EmailMessage

    class _DummyTransport:
        def send(self, message: EmailMessage) -> None:
            return None

    config = _prod_config(admin_email="ops@example.com")
    # admin_password=None → would be auto-generated. In no-email mode
    # the trip-wire fires; in email mode it should not.
    instance = _build(
        tmp_path, config, admin_password=None, email=_DummyTransport()
    )
    assert instance is not None


# -------------------- Windows ACL warning (#194) --------------------


def test_secrets_file_warns_on_windows(
    tmp_path: Path, caplog, monkeypatch
) -> None:
    """On Windows, ``os.chmod(0o600)`` is a no-op (NTFS doesn't honour
    POSIX bits) so the cached secrets are readable by every other user
    on the machine. We don't pull in a pywin32 ACL dependency for this —
    the env-var path already sidesteps the file. Emit a one-shot warning
    so the operator knows. (#194)
    """
    monkeypatch.setattr(sys, "platform", "win32")
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://localhost:8000",
        # All secrets unset → auto-generated → triggers _save_secrets
    )
    with caplog.at_level(logging.WARNING, logger="parbaked"):
        Parbaked(
            FastAPI(),
            config=config,
            secrets_file=tmp_path / ".parbaked.json",
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            admin_password=None,  # auto-generate → secrets file gets written
            email=ConsoleEmail(buffer=StringIO()),
            banner=False,
        )
    assert any(
        "Windows ACLs" in rec.message for rec in caplog.records
    ), f"expected Windows-ACL warning, got: {[r.message for r in caplog.records]}"


def test_secrets_file_no_windows_warning_on_posix(
    tmp_path: Path, caplog, monkeypatch
) -> None:
    """The warning is Windows-specific and should not fire on Linux/macOS,
    where ``os.chmod(0o600)`` actually restricts the file.
    """
    monkeypatch.setattr(sys, "platform", "linux")
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://localhost:8000",
    )
    with caplog.at_level(logging.WARNING, logger="parbaked"):
        Parbaked(
            FastAPI(),
            config=config,
            secrets_file=tmp_path / ".parbaked.json",
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            admin_password=None,
            email=ConsoleEmail(buffer=StringIO()),
            banner=False,
        )
    assert not any("Windows ACLs" in rec.message for rec in caplog.records)


# -------------------- prod admin_email without transport (#194) --------------------


def test_prod_refuses_admin_email_without_transport(tmp_path: Path) -> None:
    """If ``admin_email`` is set in production but no real transport is
    configured, the email path quietly falls back to ``ConsoleEmail`` and
    magic links get printed to stdout (i.e. fly logs) instead of delivered.
    Hard-fail so the operator can't ship that. (#194)
    """
    config = _prod_config(admin_email="ops@example.com")
    # No resend_key set → ConsoleEmail would be selected.
    with pytest.raises(RuntimeError) as exc:
        Parbaked(
            FastAPI(),
            config=config,
            secrets_file=tmp_path / ".parbaked.json",
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            admin_password="explicitadminpassword",
            banner=False,
            # No email= override → falls through to ConsoleEmail.
        )
    msg = str(exc.value)
    assert "admin_email" in msg or "ops@example.com" in msg
    assert "PARBAKED_RESEND_KEY" in msg
    assert "production" in msg.lower()


def test_prod_accepts_admin_email_with_resend_key(tmp_path: Path) -> None:
    """Happy path — ``admin_email`` plus a real transport boots fine."""
    config = _prod_config(
        admin_email="ops@example.com",
        resend_key="re_test_dummy_key",
    )
    instance = Parbaked(
        FastAPI(),
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="explicitadminpassword",
        banner=False,
    )
    assert instance is not None


def test_prod_accepts_admin_email_with_custom_transport(tmp_path: Path) -> None:
    """If the operator passes their own ``EmailTransport`` (e.g. SES,
    Postmark), the trip-wire shouldn't fire — we only refuse when the
    fallback ``ConsoleEmail`` was selected.
    """
    from parbaked.email.base import EmailMessage

    class _DummyTransport:
        def send(self, message: EmailMessage) -> None:
            return None

    config = _prod_config(admin_email="ops@example.com")
    instance = Parbaked(
        FastAPI(),
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="explicitadminpassword",
        email=_DummyTransport(),
        banner=False,
    )
    assert instance is not None


def test_dev_allows_admin_email_without_transport(tmp_path: Path) -> None:
    """Dev mode is unchanged — printing magic links to the terminal IS
    the dev workflow.
    """
    config = ParbakedConfig(
        admin_email="ops@example.com",
        app_url="http://localhost:8000",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    instance = _build(tmp_path, config)
    assert instance is not None
