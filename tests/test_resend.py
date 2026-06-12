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


def test_resend_logs_message_id_on_success(caplog) -> None:
    """Successful sends must emit an INFO log line carrying the Resend
    ``id`` so operators can correlate parbaked-logged signups with the
    Resend dashboard. Throwing the id away was the bug fixed in #343."""
    import logging as _logging

    with (
        caplog.at_level(_logging.INFO, logger="parbaked.email"),
        patch("parbaked.email.resend.post_json") as mock_post,
    ):
        mock_post.return_value = b'{"id":"test-msg-123"}'
        ResendEmail(_cfg()).send(_MSG)

    matching = [
        rec for rec in caplog.records
        if rec.name == "parbaked.email"
        and "email.sent" in rec.getMessage()
    ]
    assert len(matching) == 1, [r.getMessage() for r in caplog.records]
    msg = matching[0].getMessage()
    assert matching[0].levelname == "INFO"
    assert "test-msg-123" in msg
    assert "user@example.com" in msg
    # Secrets must never reach the log line — the API key lives in the
    # Authorization header, never in the message.
    assert "re_test_secret" not in msg


def test_resend_success_log_handles_missing_id_gracefully(caplog) -> None:
    """If Resend ever returns 2xx with no ``id`` (or unparseable body),
    we still emit the INFO line so the send is not invisible — the id
    field just falls back to a sentinel string."""
    import logging as _logging

    with (
        caplog.at_level(_logging.INFO, logger="parbaked.email"),
        patch("parbaked.email.resend.post_json") as mock_post,
    ):
        mock_post.return_value = b""
        ResendEmail(_cfg()).send(_MSG)

    matching = [
        rec for rec in caplog.records
        if rec.name == "parbaked.email"
        and "email.sent" in rec.getMessage()
    ]
    assert len(matching) == 1, [r.getMessage() for r in caplog.records]
    assert matching[0].levelname == "INFO"


def test_resend_logs_warning_with_error_body_on_failure(caplog) -> None:
    """4xx / 5xx responses must produce a WARNING log line that includes
    the upstream error body excerpt — operators triaging "why did the
    welcome email never go out?" need that string. The API key must NOT
    appear in the warning line."""
    import logging as _logging

    err = HTTPEmailError(
        "https://api.resend.com/emails returned 422: "
        '{"message":"domain not verified","statusCode":422}'
    )
    with (
        caplog.at_level(_logging.WARNING, logger="parbaked.email"),
        patch("parbaked.email.resend.post_json", side_effect=err),
        pytest.raises(HTTPEmailError),
    ):
        ResendEmail(_cfg()).send(_MSG)

    matching = [
        rec for rec in caplog.records
        if rec.name == "parbaked.email"
        and "email.send_failed" in rec.getMessage()
    ]
    assert len(matching) == 1, [r.getMessage() for r in caplog.records]
    msg = matching[0].getMessage()
    assert matching[0].levelname == "WARNING"
    assert "domain not verified" in msg
    assert "user@example.com" in msg
    # No secrets in logs — neither the API key nor the request body.
    assert "re_test_secret" not in msg
    assert "hello there" not in msg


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


@pytest.fixture
def _project_dir(tmp_path: Path, monkeypatch) -> Path:
    """tmp dir that satisfies the in-project guard added for #488 — the
    ``email setup`` / ``email test`` commands refuse to run outside a
    parbaked project (no ``parbaked.toml`` in cwd). Tests that exercise
    the setup/test happy paths need this seeded marker file."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')
    return tmp_path


def test_email_setup_writes_env_with_explicit_key(_project_dir: Path) -> None:
    result = runner.invoke(cli_app, ["email", "setup", "--key", "re_abc123"])
    assert result.exit_code == 0, result.output
    env = (_project_dir / ".env").read_text()
    assert "PARBAKED_RESEND_KEY=re_abc123" in env


def test_email_setup_writes_mail_from_when_provided(_project_dir: Path) -> None:
    result = runner.invoke(
        cli_app,
        ["email", "setup", "--key", "re_abc", "--from", "hello@mydomain.com"],
    )
    assert result.exit_code == 0
    env = (_project_dir / ".env").read_text()
    assert "PARBAKED_RESEND_KEY=re_abc" in env
    assert "PARBAKED_MAIL_FROM=hello@mydomain.com" in env


def test_email_setup_updates_existing_key(_project_dir: Path) -> None:
    (_project_dir / ".env").write_text(
        "OTHER_VAR=stuff\nPARBAKED_RESEND_KEY=re_old\nSOMETHING_ELSE=more\n"
    )
    runner.invoke(cli_app, ["email", "setup", "--key", "re_new"])
    env = (_project_dir / ".env").read_text()
    assert "PARBAKED_RESEND_KEY=re_new" in env
    assert "PARBAKED_RESEND_KEY=re_old" not in env
    # Other env vars preserved
    assert "OTHER_VAR=stuff" in env
    assert "SOMETHING_ELSE=more" in env


def test_email_setup_rejects_non_resend_key(_project_dir: Path) -> None:
    result = runner.invoke(cli_app, ["email", "setup", "--key", "SG.notresend"])
    assert result.exit_code == 1


# -------------------- `parbaked email test` CLI --------------------


def test_email_test_requires_key(_project_dir: Path) -> None:
    result = runner.invoke(cli_app, ["email", "test", "you@example.com"])
    assert result.exit_code == 1
    assert "PARBAKED_RESEND_KEY" in result.output


def test_email_test_sends_via_resend(_project_dir: Path) -> None:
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


def test_email_test_reports_resend_failures(_project_dir: Path) -> None:
    with patch(
        "parbaked.cli.email.post_json", side_effect=HTTPEmailError("401 invalid api key")
    ):
        result = runner.invoke(
            cli_app,
            ["email", "test", "you@example.com", "--key", "re_bad"],
        )
    assert result.exit_code == 1
    assert "Resend rejected" in result.output or "invalid api key" in result.output


def test_email_test_reads_resend_key_from_dotenv(_project_dir: Path, monkeypatch) -> None:
    """#901: ``parbaked email test`` honours ``PARBAKED_RESEND_KEY`` in
    ``.env`` without an explicit ``--key`` — same .env discovery chain
    ``parbaked dev`` / ``parbaked admin signin`` / ``parbaked users *``
    inherit via ``load_config()``. Pre-fix, only an explicit ``--key`` or
    a shell-exported ``PARBAKED_RESEND_KEY`` worked; ``.env`` was the
    asymmetric site (sibling-CLI gap vs every other config-touching verb).
    """
    # Belt-and-braces: ensure no shell-level value masks the .env read.
    monkeypatch.delenv("PARBAKED_RESEND_KEY", raising=False)
    monkeypatch.delenv("PARBAKED_MAIL_FROM", raising=False)
    (_project_dir / ".env").write_text(
        "PARBAKED_RESEND_KEY=re_from_dotenv\n"
        "PARBAKED_MAIL_FROM=hello@example.com\n"
    )

    with patch("parbaked.cli.email.post_json") as mock_post:
        mock_post.return_value = b'{"id":"abc"}'
        result = runner.invoke(cli_app, ["email", "test", "you@example.com"])

    assert result.exit_code == 0, result.output
    # Resend got called with the .env key + sender — not the typer
    # "missing key" branch and not the sandbox sender default.
    args, kwargs = mock_post.call_args
    assert kwargs["headers"] == {"Authorization": "Bearer re_from_dotenv"}
    assert args[1]["from"] == "hello@example.com"


def test_email_test_explicit_key_wins_over_dotenv(
    _project_dir: Path, monkeypatch
) -> None:
    """``--key`` explicitly passed beats whatever's in ``.env`` — same
    precedence pydantic-settings uses (CLI > env > .env). Pinned so a
    future refactor of the #901 backfill can't silently invert this."""
    monkeypatch.delenv("PARBAKED_RESEND_KEY", raising=False)
    (_project_dir / ".env").write_text("PARBAKED_RESEND_KEY=re_from_dotenv\n")

    with patch("parbaked.cli.email.post_json") as mock_post:
        mock_post.return_value = b'{"id":"abc"}'
        result = runner.invoke(
            cli_app,
            ["email", "test", "you@example.com", "--key", "re_explicit"],
        )

    assert result.exit_code == 0, result.output
    _args, kwargs = mock_post.call_args
    assert kwargs["headers"] == {"Authorization": "Bearer re_explicit"}


def test_email_test_aborts_on_bad_env(_project_dir: Path, monkeypatch) -> None:
    """#782: ``parbaked email test`` pre-flights ``_load_config_or_envelope``
    so a bad ``PARBAKED_*`` env var (here ``PARBAKED_ENV=prod`` — only
    ``"development"`` / ``"production"`` are valid) surfaces the friendly
    ``✗ PARBAKED_ENV='prod': ...`` envelope + exit 1 BEFORE we make any
    outbound Resend HTTP call. Last mole in the #755 Lift 2 sweep gap."""
    monkeypatch.setenv("PARBAKED_ENV", "prod")
    monkeypatch.setenv("PARBAKED_RESEND_KEY", "re_fake")
    with patch("parbaked.cli.email.post_json") as mock_post:
        result = runner.invoke(cli_app, ["email", "test", "foo@bar.com"])
    assert result.exit_code == 1, result.output
    # Friendly envelope shape: PARBAKED_ENV named.
    assert "PARBAKED_ENV" in result.output
    # No raw pydantic traceback leaked.
    assert "Traceback" not in result.output
    assert "ValidationError" not in result.output
    # Critically: no outbound Resend HTTP call was made.
    assert mock_post.call_count == 0, (
        f"Resend was called despite bad PARBAKED_ENV: {mock_post.call_args!r}"
    )


# -------------------- #769: email setup / test --json --------------------
#
# #769 sibling sweep: ``parbaked email setup`` and ``parbaked email test``
# missed the #538 ``--json`` contract — agent-driven workflows had to parse
# CLI text to drive them. Add ``--json`` mirroring ``admin reset-password
# --json`` (#749): structured envelope on stdout for success, envelope on
# stderr for failure, never leaking the Resend API key in either surface.


def _split_runner() -> CliRunner:
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        return CliRunner()


def test_email_setup_json_success_envelope(_project_dir: Path) -> None:
    """``parbaked email setup --key re_xxx --json`` exits 0 and emits
    ``{"ok": true, "env_file": "<absolute path>"}`` on stdout. The key
    value is NEVER included in the envelope — agents read it back from
    the ``.env`` path the envelope names (same contract as
    ``admin reset-password --json``)."""
    import json as _json

    result = runner.invoke(
        cli_app, ["email", "setup", "--key", "re_envelope_test", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = _json.loads(result.output.strip())
    assert payload["ok"] is True
    assert payload["env_file"].endswith(".env")
    # Resend key must never leak into the envelope.
    assert "re_envelope_test" not in result.output, (
        "API key value leaked into --json output — must only be on disk"
    )
    # And the key did land in .env on disk.
    env = (_project_dir / ".env").read_text()
    assert "PARBAKED_RESEND_KEY=re_envelope_test" in env


def test_email_setup_json_includes_mail_from(_project_dir: Path) -> None:
    """``--from`` value appears in the envelope (it's not a secret, just
    the public sender address — agents may want it for verification)."""
    import json as _json

    result = runner.invoke(
        cli_app,
        ["email", "setup", "--key", "re_abc", "--from", "noreply@my.dev", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = _json.loads(result.output.strip())
    assert payload["ok"] is True
    assert payload["mail_from"] == "noreply@my.dev"


def test_email_setup_json_rejects_non_resend_key(_project_dir: Path) -> None:
    """Invalid key under ``--json`` emits the standard error envelope on
    stderr with exit 1, stdout empty — matching every other ``--json``
    error contract."""
    import json as _json

    split = _split_runner()
    result = split.invoke(
        cli_app, ["email", "setup", "--key", "SG.notresend", "--json"]
    )
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout.strip() == "", (
        f"stdout must stay empty under --json on failure; got {result.stdout!r}"
    )
    payload = _json.loads(result.stderr)
    assert payload["ok"] is False
    assert "re_" in payload["error"]


def test_email_setup_json_without_key_refuses_prompt(_project_dir: Path) -> None:
    """Under ``--json``, omitting ``--key`` must NOT trigger the
    interactive prompt (agents have no stdin); emit the envelope so the
    caller passes ``--key`` explicitly."""
    import json as _json

    split = _split_runner()
    result = split.invoke(cli_app, ["email", "setup", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = _json.loads(result.stderr)
    assert payload["ok"] is False
    assert "--key" in payload["error"]


def test_email_test_json_success_envelope(_project_dir: Path) -> None:
    """``parbaked email test --json`` emits ``{"ok": true, "recipient":
    "...", "mail_from": "..."}`` on stdout when Resend accepts the send.
    Key value is NEVER in the envelope."""
    import json as _json

    with patch("parbaked.cli.email.post_json") as mock_post:
        mock_post.return_value = b'{"id":"abc"}'
        result = runner.invoke(
            cli_app,
            [
                "email", "test", "you@example.com",
                "--key", "re_envelope_check",
                "--json",
            ],
        )
    assert result.exit_code == 0, result.output
    payload = _json.loads(result.output.strip())
    assert payload["ok"] is True
    assert payload["recipient"] == "you@example.com"
    assert "mail_from" in payload
    assert "re_envelope_check" not in result.output, (
        "API key value must not appear in --json output"
    )


def test_email_test_json_error_envelope_on_resend_rejection(
    _project_dir: Path,
) -> None:
    """Resend rejection under ``--json`` emits the standard error
    envelope to stderr with exit 1, stdout empty."""
    import json as _json

    split = _split_runner()
    with patch(
        "parbaked.cli.email.post_json",
        side_effect=HTTPEmailError("401 invalid api key"),
    ):
        result = split.invoke(
            cli_app,
            [
                "email", "test", "you@example.com",
                "--key", "re_bad",
                "--json",
            ],
        )
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout.strip() == "", (
        f"stdout must stay empty under --json on failure; got {result.stdout!r}"
    )
    payload = _json.loads(result.stderr)
    assert payload["ok"] is False
    assert "invalid api key" in payload["error"] or "Resend" in payload["error"]


def test_email_test_json_missing_key_returns_envelope(_project_dir: Path) -> None:
    """No ``--key`` and no ``PARBAKED_RESEND_KEY`` env var under
    ``--json`` emits the envelope, not the human ``✗`` line."""
    import json as _json

    split = _split_runner()
    result = split.invoke(
        cli_app, ["email", "test", "you@example.com", "--json"]
    )
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = _json.loads(result.stderr)
    assert payload["ok"] is False
    assert "API key" in payload["error"] or "PARBAKED_RESEND_KEY" in payload["error"]


def test_1008_http_error_detail_collapses_to_single_line(monkeypatch) -> None:
    """#1008: a non-2xx upstream body containing newlines (an HTML 502
    from a gateway, say) must be collapsed to ONE physical line before
    it flows into the single-line WARN sinks (``email.send_failed`` in
    resend.py, ``Email send failed`` in auth/service.py).
    """
    import io
    import urllib.error
    import urllib.request

    from parbaked.email._http import HTTPEmailError, post_json

    def _raise_502(req, timeout):  # noqa: ARG001 — urlopen signature
        raise urllib.error.HTTPError(
            url="https://api.resend.com/emails",
            code=502,
            msg="Bad Gateway",
            hdrs=None,
            fp=io.BytesIO(b"<html>\n<body>\r\n502 Bad Gateway\n</body>\n</html>"),
        )

    monkeypatch.setattr(urllib.request, "urlopen", _raise_502)
    try:
        post_json("https://api.resend.com/emails", {}, headers={})
    except HTTPEmailError as exc:
        msg = str(exc)
        assert "\n" not in msg and "\r" not in msg, repr(msg)
        assert "502 Bad Gateway" in msg, msg
    else:
        raise AssertionError("expected HTTPEmailError")
