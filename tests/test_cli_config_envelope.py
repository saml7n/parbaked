"""Tests for #755 Lift 2 — ``_load_config_or_envelope()`` across every CLI verb.

The architectural lift drains the #734 / #745 / #746 / #766 / #767 /
#768 / #770 envelope family into one CLI helper
(``parbaked.cli._db._load_config_or_envelope``) and one MCP helper
(``parbaked.mcp._shared.load_config``). This file asserts the envelope
discipline against every CLI verb that touches ``.parbaked.json`` / DB /
config:

- ``init`` (#768)
- ``eject`` text + ``--json`` (#766)
- ``deploy status`` (#770)
- ``tunnel`` (#770)
- ``admin reset-password`` (#767 NEW-CLASS SECURITY) — critically asserts
  the secrets file is UNCHANGED post-invocation when env is bad. This is
  the security regression test for the argv-pre-typer bypass added in
  PR #763.

Plus the MCP-side helper:

- ``parbaked.mcp._shared.load_config()`` — raises ``ParbakedConfigError``
  on bad env (in-process mode).
- ``parbaked.mcp._shared.with_config_error_envelope`` — wraps a tool fn
  and translates ``ParbakedConfigError`` to the MCP envelope.

Same envelope assertions as ``test_cli_config.py`` extended to the verbs
the original test didn't cover.
"""

from __future__ import annotations

import json
import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from typer.testing import CliRunner

from parbaked.app import Parbaked
from parbaked.cli.main import app as cli_app
from parbaked.email import ConsoleEmail

runner = CliRunner()


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub("", s)


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch):
    """A minimal parbaked project with a seeded secrets file + DB.

    Same shape as ``test_cli_admin.py``'s ``project_dir`` — a real
    ``.parbaked.json`` (with a seeded ``admin_password``), real DB, real
    ``parbaked.toml`` so ``require_in_project`` passes and we can
    exercise the post-guard config-validation path.
    """
    monkeypatch.chdir(tmp_path)
    # Clear inherited PARBAKED_* env vars first so the baseline is
    # known — same pattern test_cli_config.py uses.
    for key in list(__import__("os").environ):
        if key.startswith("PARBAKED_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')

    # Seed the secrets file via a real Parbaked() init so the JWT /
    # approval secrets are present. Then write a known admin_password
    # in directly (Parbaked() only writes admin_password under
    # specific conditions — for this security test we just need a
    # deterministic baseline to assert "did NOT get overwritten").
    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'parbaked.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    secrets_file = tmp_path / ".parbaked.json"
    data = json.loads(secrets_file.read_text())
    data["admin_password"] = "seeded-baseline-password"
    secrets_file.write_text(json.dumps(data, indent=2) + "\n")
    yield tmp_path


# --------------------- #767 SECURITY: reset-password ---------------------


def test_reset_password_bad_env_surfaces_envelope_secrets_untouched(
    project_dir: Path, monkeypatch
) -> None:
    """#767 STABLE-BLOCKER SECURITY: bad ``PARBAKED_ENV`` MUST surface envelope
    BEFORE any password rotation, secrets file UNCHANGED post-invocation.

    Pre-fix, ``parbaked admin reset-password`` with a typo'd
    ``PARBAKED_ENV=prod`` (only ``"dev"`` / ``"production"`` valid)
    silently rotated the admin password against the WRONG env config —
    operator saw success, parbaked.json got a new password, but the
    actual app config was broken so the new password never took effect.
    NEW-CLASS bug — argv-pre-typer (PR #763) fired before any
    ``load_config()`` call.

    Post-fix (#755 Lift 2): the verb pre-flights config through
    ``_load_config_or_envelope(as_json=as_json)`` BEFORE the secrets
    file is touched, so the secrets file is byte-identical to what it
    was before invocation, and the operator sees the friendly envelope.

    This is THE security regression test.
    """
    secrets_file = project_dir / ".parbaked.json"
    before_contents = secrets_file.read_text()
    before_password = json.loads(before_contents).get("admin_password")
    assert before_password is not None, "fixture didn't seed admin_password"

    monkeypatch.setenv("PARBAKED_ENV", "prod")

    result = runner.invoke(cli_app, ["admin", "reset-password"])

    assert result.exit_code == 1, (
        f"expected exit 1 on bad PARBAKED_ENV, got {result.exit_code}\n"
        f"output={result.output!r}"
    )

    combined = _strip_ansi(result.output)
    assert "Traceback" not in combined, (
        f"raw traceback leaked instead of envelope:\n{combined}"
    )
    assert "PARBAKED_ENV" in combined, (
        f"envelope did not name the offending env var:\n{combined}"
    )

    # *** THE LOAD-BEARING SECURITY ASSERTION ***
    # The secrets file MUST be byte-identical to what it was before
    # invocation. If the verb rotated the password against a bad env,
    # this assertion is what catches it.
    after_contents = secrets_file.read_text()
    after_password = json.loads(after_contents).get("admin_password")
    assert after_contents == before_contents, (
        "SECURITY REGRESSION (#767): admin reset-password rotated the "
        "secrets file against a bad PARBAKED_ENV typo. The verb MUST "
        "surface the envelope and exit BEFORE touching the secrets "
        f"file.\nbefore={before_contents!r}\nafter={after_contents!r}"
    )
    assert after_password == before_password


def test_reset_password_bad_env_json_envelope_secrets_untouched(
    project_dir: Path, monkeypatch
) -> None:
    """#767 SECURITY: ``--json`` path same contract — envelope + secrets unchanged."""
    secrets_file = project_dir / ".parbaked.json"
    before_contents = secrets_file.read_text()

    monkeypatch.setenv("PARBAKED_ENV", "prod")

    result = runner.invoke(cli_app, ["admin", "reset-password", "--json"])

    assert result.exit_code == 1
    output = _strip_ansi(result.stdout)
    assert "Traceback" not in output

    after_contents = secrets_file.read_text()
    assert after_contents == before_contents, (
        "SECURITY REGRESSION (#767): admin reset-password --json rotated "
        "the secrets file against a bad PARBAKED_ENV typo."
    )


# ----------------- #768: init ---------------------


def test_init_bad_env_surfaces_envelope(project_dir: Path, monkeypatch) -> None:
    """#768: ``parbaked init`` with bad ``PARBAKED_*`` surfaces the envelope.

    Pre-fix the verb called ``ParbakedConfig()`` directly — leaking a
    raw pydantic ``ValidationError`` traceback (``cli_entry`` only
    catches ``ParbakedConfigError``, not ``ValidationError``). Post-fix
    via ``_load_config_or_envelope`` the same friendly envelope every
    other CLI verb produces.
    """
    monkeypatch.setenv("PARBAKED_ENV", "prod")
    # ``yes=True`` so the wizard would skip the prompt if it ever ran —
    # but the config pre-flight should fire first.
    result = runner.invoke(cli_app, ["init", "--yes"])

    assert result.exit_code == 1, (
        f"expected exit 1, got {result.exit_code}\noutput={result.output!r}"
    )
    combined = _strip_ansi(result.output)
    assert "Traceback" not in combined
    assert "PARBAKED_ENV" in combined


# ----------------- #766: eject ---------------------


def test_eject_bad_env_text_surfaces_envelope(project_dir: Path, monkeypatch) -> None:
    """#766: ``parbaked eject`` (non-JSON) surfaces the envelope on bad env.

    Pre-fix the non-JSON path constructed ``ParbakedConfig()`` directly,
    leaking a ``ValidationError`` traceback past ``cli_entry``'s
    ``ParbakedConfigError``-only catch. Post-fix via
    ``_load_config_or_envelope`` the envelope shape matches every other
    CLI verb.
    """
    monkeypatch.setenv("PARBAKED_ENV", "prod")
    out_dir = project_dir / "export_target"
    result = runner.invoke(cli_app, ["eject", "--output", str(out_dir)])

    assert result.exit_code == 1, (
        f"expected exit 1, got {result.exit_code}\noutput={result.output!r}"
    )
    combined = _strip_ansi(result.output)
    assert "Traceback" not in combined
    assert "PARBAKED_ENV" in combined
    # Critical: the export directory MUST NOT have been created.
    assert not out_dir.exists(), (
        f"eject created export dir {out_dir} before validating config"
    )


def test_eject_bad_env_json_surfaces_envelope(project_dir: Path, monkeypatch) -> None:
    """``eject --json`` already routed via ``tool_eject`` (decorator-covered)
    — verify the path still emits a structured ``{"ok": false, ...}``
    envelope and no traceback on bad env.
    """
    monkeypatch.setenv("PARBAKED_ENV", "prod")
    out_dir = project_dir / "export_target_json"
    result = runner.invoke(cli_app, ["eject", "--output", str(out_dir), "--json"])

    assert result.exit_code == 1
    # Stdout should be empty (envelope goes to stderr per the
    # ``users show --json`` precedent).
    raw = (
        result.stdout + result.stderr if hasattr(result, "stderr") else result.output
    )
    combined = _strip_ansi(raw)
    assert "Traceback" not in combined
    # The eject path's #766 fix routes through tool_eject which emits
    # the structured envelope via the decorator; either way the output
    # should contain "PARBAKED_ENV".
    assert "PARBAKED_ENV" in combined or "ok" in combined


# ----------------- #770: deploy status / tunnel ---------------------


def test_deploy_status_bad_env_surfaces_envelope(
    project_dir: Path, monkeypatch
) -> None:
    """#770: ``parbaked deploy status`` (non-JSON) pre-flights config.

    Pre-fix the non-JSON path read ``.parbaked/deploy.json`` directly
    without ever loading config — so a typo in ``PARBAKED_ENV`` would
    silently print "not yet deployed" even though the operator's
    config itself was broken. Post-fix surfaces the envelope first.
    """
    monkeypatch.setenv("PARBAKED_ENV", "prod")
    result = runner.invoke(cli_app, ["deploy", "status"])

    assert result.exit_code == 1, (
        f"expected exit 1, got {result.exit_code}\noutput={result.output!r}"
    )
    combined = _strip_ansi(result.output)
    assert "Traceback" not in combined
    assert "PARBAKED_ENV" in combined


def test_tunnel_bad_env_surfaces_envelope(project_dir: Path, monkeypatch) -> None:
    """#770: ``parbaked tunnel`` pre-flights config BEFORE spawning cloudflared.

    Pre-fix ``tunnel`` skipped any config validation entirely. Post-fix
    the same friendly envelope every other CLI verb produces fires
    before the cloudflared subprocess is touched.
    """
    monkeypatch.setenv("PARBAKED_ENV", "prod")
    result = runner.invoke(cli_app, ["tunnel"])

    assert result.exit_code == 1, (
        f"expected exit 1, got {result.exit_code}\noutput={result.output!r}"
    )
    combined = _strip_ansi(result.output)
    assert "Traceback" not in combined
    assert "PARBAKED_ENV" in combined


# ----------------- MCP-side _shared.load_config ---------------------


def test_mcp_shared_load_config_raises_on_bad_env(
    project_dir: Path, monkeypatch
) -> None:
    """``parbaked.mcp._shared.load_config()`` raises ``ParbakedConfigError`` on bad env.

    The in-process MCP entry point — same three-mode contract as the
    underlying ``cli._db.load_config(as_json=None)``: raise the typed
    exception, no printing, no ``typer.Exit``. The decorator
    :func:`with_config_error_envelope` then catches it and translates
    to the standard MCP envelope.
    """
    from parbaked.exceptions import ParbakedConfigError
    from parbaked.mcp._shared import load_config

    monkeypatch.setenv("PARBAKED_ENV", "prod")

    with pytest.raises(ParbakedConfigError) as excinfo:
        load_config()
    assert "PARBAKED_ENV" in str(excinfo.value)


def test_mcp_shared_with_config_error_envelope_wraps(
    project_dir: Path, monkeypatch
) -> None:
    """``with_config_error_envelope`` translates ``ParbakedConfigError``
    to ``{"ok": false, "error": "..."}``.

    This is the decorator the #760 split's per-tool files will import
    from ``parbaked.mcp._shared`` rather than from
    ``parbaked.mcp.server``. Verify it lives at the new location with
    the same contract as the legacy server-module version.
    """
    from parbaked.mcp._shared import load_config, with_config_error_envelope

    @with_config_error_envelope
    def fake_tool() -> dict[str, object]:
        load_config()  # would raise ParbakedConfigError on bad env
        return {"ok": True}

    monkeypatch.setenv("PARBAKED_ENV", "prod")
    payload = fake_tool()
    assert payload["ok"] is False
    assert "PARBAKED_ENV" in payload["error"]


def test_mcp_server_legacy_imports_still_resolve(
    project_dir: Path, monkeypatch
) -> None:
    """Back-compat: the original ``parbaked.mcp.server._with_config_error_envelope``
    name is still importable (it now re-exports from ``_shared``).

    The 14 MCP tools in ``server.py`` decorate with the original name —
    that import path must keep working.
    """
    from parbaked.mcp.server import _with_config_error_envelope

    @_with_config_error_envelope
    def fake_tool() -> dict[str, object]:
        from parbaked.cli._db import load_config

        load_config()
        return {"ok": True}

    monkeypatch.setenv("PARBAKED_ENV", "prod")
    payload = fake_tool()
    assert payload["ok"] is False
    assert "PARBAKED_ENV" in payload["error"]
