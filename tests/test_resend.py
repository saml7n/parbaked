"""Tests for ResendEmail + the `parbaked email` CLI.

HTTP calls are mocked. Real-API smoke tests live in the manual integration
script that runs before tagging a release.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from parbaked.app import ParbakedConfig
from parbaked.cli.main import app as cli_app
from parbaked.email import HTTPEmailError, ResendEmail
from parbaked.email.base import EmailMessage

runner = CliRunner()


def _cfg(**over) -> ParbakedConfig:
    defaults = {
        "admin_email": "a@example.com",
        "jwt_secret": "x" * 32,
        "approval_token_secret": "x" * 32,
        "resend_key": "re_test_secret",
    }
    defaults.update(over)
    return ParbakedConfig(**defaults)


_MSG = EmailMessage(to="user@example.com", subject="Hi", body="hello there")


# -------------------- ResendEmail class --------------------


def test_resend_requires_api_key() -> None:
    with pytest.raises(ValueError, match="PARBAKED_RESEND_KEY"):
        ResendEmail(_cfg(resend_key=""))


def test_resend_posts_correct_payload() -> None:
    with patch("parbaked.email.resend.post_json") as mock_post:
        mock_post.return_value = b'{"id":"abc"}'
        ResendEmail(_cfg()).send(_MSG)
    args, kwargs = mock_post.call_args
    assert args[0] == "https://api.resend.com/emails"
    assert args[1] == {
        # Display name added in #224 so inboxes don't flag the From: as spammy.
        "from": "My App <onboarding@resend.dev>",
        "to": ["user@example.com"],
        "subject": "Hi",
        "text": "hello there",
    }
    assert kwargs["headers"] == {"Authorization": "Bearer re_test_secret"}


def test_resend_uses_custom_mail_from_when_set() -> None:
    with patch("parbaked.email.resend.post_json") as mock_post:
        mock_post.return_value = b""
        ResendEmail(_cfg(mail_from="hello@mydomain.com")).send(_MSG)
    assert mock_post.call_args.args[1]["from"] == "My App <hello@mydomain.com>"


def test_resend_bubbles_http_errors() -> None:
    with (
        patch(
            "parbaked.email.resend.post_json",
            side_effect=HTTPEmailError("422 domain not verified"),
        ),
        pytest.raises(HTTPEmailError),
    ):
        ResendEmail(_cfg()).send(_MSG)


def test_parbaked_auto_picks_resend_when_key_set(tmp_path: Path) -> None:
    from fastapi import FastAPI

    from parbaked.app import Parbaked

    app = FastAPI()
    pb = Parbaked(
        app,
        config=_cfg(),
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        secrets_file=tmp_path / ".parbaked.json",
        banner=False,
    )
    assert isinstance(pb.email, ResendEmail)


def test_parbaked_picks_console_when_no_key(tmp_path: Path) -> None:
    from fastapi import FastAPI

    from parbaked.app import Parbaked
    from parbaked.email import ConsoleEmail

    app = FastAPI()
    pb = Parbaked(
        app,
        config=_cfg(resend_key=""),
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        secrets_file=tmp_path / ".parbaked.json",
        banner=False,
    )
    assert isinstance(pb.email, ConsoleEmail)


def test_resend_active_logs_info_line(tmp_path: Path, caplog) -> None:
    """When PARBAKED_RESEND_KEY is set, parbaked must emit a one-shot
    INFO line so operators can ``grep`` for it to confirm the switch
    took effect (#225).

    The boot banner shows this too, but the banner is visual — a log
    line is what fly.io / Cloudflare / wherever-the-app-runs surfaces
    in their log UI when an operator's chasing down "did my key get
    picked up?".
    """
    import logging as _logging

    from fastapi import FastAPI

    from parbaked.app import Parbaked
    from parbaked.email import ResendEmail

    app = FastAPI()
    with caplog.at_level(_logging.INFO, logger="parbaked.email"):
        pb = Parbaked(
            app,
            config=_cfg(),  # resend_key set in fixture
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            secrets_file=tmp_path / ".parbaked.json",
            banner=False,
        )
    assert isinstance(pb.email, ResendEmail)

    matching = [
        rec for rec in caplog.records
        if rec.name == "parbaked.email"
        and "Resend transport active" in rec.getMessage()
    ]
    assert len(matching) == 1, [r.getMessage() for r in caplog.records]
    # The from-address makes the line actually useful for debugging —
    # otherwise an operator can't tell "is mail going from my custom
    # domain or the sandbox?".
    assert "onboarding@resend.dev" in matching[0].getMessage()


def test_resend_log_line_uses_custom_mail_from(tmp_path: Path, caplog) -> None:
    """When PARBAKED_MAIL_FROM is set the log line must echo the custom
    sender — otherwise an operator who's just configured a verified
    domain still sees "onboarding@resend.dev" in the logs and panics."""
    import logging as _logging

    from fastapi import FastAPI

    from parbaked.app import Parbaked

    app = FastAPI()
    with caplog.at_level(_logging.INFO, logger="parbaked.email"):
        Parbaked(
            app,
            config=_cfg(mail_from="hello@mydomain.com"),
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            secrets_file=tmp_path / ".parbaked.json",
            banner=False,
        )
    msgs = [r.getMessage() for r in caplog.records if r.name == "parbaked.email"]
    assert any("hello@mydomain.com" in m for m in msgs), msgs


def test_console_transport_does_not_log_resend_line(tmp_path: Path, caplog) -> None:
    """Belt-and-braces: the log line is gated on ResendEmail. A
    ConsoleEmail boot must NOT emit it — otherwise the line stops being
    a reliable signal that Resend is actually wired up."""
    import logging as _logging

    from fastapi import FastAPI

    from parbaked.app import Parbaked

    app = FastAPI()
    with caplog.at_level(_logging.INFO, logger="parbaked.email"):
        Parbaked(
            app,
            config=_cfg(resend_key=""),
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            secrets_file=tmp_path / ".parbaked.json",
            banner=False,
        )
    msgs = [r.getMessage() for r in caplog.records if r.name == "parbaked.email"]
    assert not any("Resend transport active" in m for m in msgs), msgs


# -------------------- `parbaked email setup` CLI --------------------


def test_email_setup_writes_env_with_explicit_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, ["email", "setup", "--key", "re_abc123"])
    assert result.exit_code == 0, result.output
    env = (tmp_path / ".env").read_text()
    assert "PARBAKED_RESEND_KEY=re_abc123" in env


def test_email_setup_writes_mail_from_when_provided(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        cli_app,
        ["email", "setup", "--key", "re_abc", "--from", "hello@mydomain.com"],
    )
    assert result.exit_code == 0
    env = (tmp_path / ".env").read_text()
    assert "PARBAKED_RESEND_KEY=re_abc" in env
    assert "PARBAKED_MAIL_FROM=hello@mydomain.com" in env


def test_email_setup_updates_existing_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "OTHER_VAR=stuff\nPARBAKED_RESEND_KEY=re_old\nSOMETHING_ELSE=more\n"
    )
    runner.invoke(cli_app, ["email", "setup", "--key", "re_new"])
    env = (tmp_path / ".env").read_text()
    assert "PARBAKED_RESEND_KEY=re_new" in env
    assert "PARBAKED_RESEND_KEY=re_old" not in env
    # Other env vars preserved
    assert "OTHER_VAR=stuff" in env
    assert "SOMETHING_ELSE=more" in env


def test_email_setup_rejects_non_resend_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, ["email", "setup", "--key", "SG.notresend"])
    assert result.exit_code == 1


# -------------------- `parbaked email test` CLI --------------------


def test_email_test_requires_key() -> None:
    result = runner.invoke(cli_app, ["email", "test", "you@example.com"])
    assert result.exit_code == 1
    assert "PARBAKED_RESEND_KEY" in result.output


def test_email_test_sends_via_resend(monkeypatch) -> None:
    with patch("parbaked.cli.email.post_json") as mock_post:
        mock_post.return_value = b'{"id":"abc"}'
        result = runner.invoke(
            cli_app,
            ["email", "test", "you@example.com", "--key", "re_xxx"],
        )
    assert result.exit_code == 0, result.output
    args, kwargs = mock_post.call_args
    assert args[0] == "https://api.resend.com/emails"
    assert args[1]["to"] == ["you@example.com"]
    assert kwargs["headers"] == {"Authorization": "Bearer re_xxx"}


def test_email_test_reports_resend_failures(monkeypatch) -> None:
    with patch(
        "parbaked.cli.email.post_json", side_effect=HTTPEmailError("401 invalid api key")
    ):
        result = runner.invoke(
            cli_app,
            ["email", "test", "you@example.com", "--key", "re_bad"],
        )
    assert result.exit_code == 1
    assert "Resend rejected" in result.output or "invalid api key" in result.output
