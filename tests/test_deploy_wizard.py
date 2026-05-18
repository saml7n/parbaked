"""First-run fly.io onboarding wizard (#82, v1.1).

Stubs every subprocess call to flyctl so the wizard runs hermetically.
Pins the contract: missing flyctl → clean install hint + exit 1,
missing auth → opens signup, missing fly app → ``fly apps create``,
``.env`` present → ``fly secrets import``, state cached to
``.parbaked/deploy.json`` so subsequent runs short-circuit.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import typer
from typer.testing import CliRunner

from parbaked.cli import deploy_wizard
from parbaked.cli.main import app as cli_app

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)


# -------------------- install hints --------------------


def test_install_hint_picks_brew_on_mac(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert "brew install" in deploy_wizard._install_hint()


def test_install_hint_picks_winget_on_windows(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    assert "winget" in deploy_wizard._install_hint()


def test_install_hint_picks_curl_on_linux(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert "fly.io/install.sh" in deploy_wizard._install_hint()


# -------------------- state cache --------------------


def test_already_onboarded_false_by_default() -> None:
    assert deploy_wizard.already_onboarded() is False


def test_already_onboarded_true_after_save(tmp_path: Path) -> None:
    deploy_wizard._save_state({"fly_app_name": "myapp", "first_deploy_at": "x"})
    assert deploy_wizard.already_onboarded() is True


def test_already_onboarded_corrupt_state_returns_false(tmp_path: Path) -> None:
    deploy_wizard.STATE_DIR.mkdir()
    deploy_wizard.STATE_FILE.write_text("not json")
    assert deploy_wizard.already_onboarded() is False


# -------------------- flyctl missing --------------------


def test_missing_flyctl_prints_install_hint_and_exits(monkeypatch) -> None:
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: None)
    with pytest.raises(typer.Exit) as ei:
        deploy_wizard._step_install_flyctl()
    assert ei.value.exit_code == 1


# -------------------- run_wizard happy path --------------------


def _fake_run_factory(seq):
    """Return a fake ``subprocess.run`` that consumes from ``seq``.

    Each item is ``(rc, stdout, stderr)``. KeyError on exhaustion makes
    it loud rather than silently re-using the last value.
    """
    iterator = iter(seq)

    def fake_run(cmd, *args, **kwargs):
        rc, out, err = next(iterator)
        class _R:
            returncode = rc
            stdout = out
            stderr = err
        return _R()

    return fake_run


def test_wizard_happy_path_caches_state(tmp_path: Path, monkeypatch) -> None:
    """Everything green → wizard completes → ``.parbaked/deploy.json``
    has the fly_app_name + first_deploy_at timestamp."""
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    # subprocess calls in order:
    #   fly auth whoami → 0 (logged in already, skip signup)
    #   fly status --app myapp → 0 (already exists, skip claim)
    #   fly secrets import (stdin) → 0 (no .env → push generated secrets, #135)
    # Then deploy() runs in _step_deploy via the ops module; we stub it.
    seq = [
        (0, "user@example.com", ""),  # _logged_in: whoami
        (0, "App: myapp", ""),         # _fly_app_exists: status
        (0, "", ""),                   # _step_push_secrets: fly secrets import
    ]
    monkeypatch.setattr(
        deploy_wizard.subprocess, "run", _fake_run_factory(seq)
    )

    with patch("parbaked.cli.ops.deploy") as mock_deploy:
        mock_deploy.return_value = None
        deploy_wizard.run_wizard("myapp", open_browser=False)

    state = json.loads(deploy_wizard.STATE_FILE.read_text())
    assert state["fly_app_name"] == "myapp"
    assert "first_deploy_at" in state


def test_wizard_writes_state_before_deploy_step(tmp_path: Path, monkeypatch) -> None:
    """First wizard run: ``fly_app_name`` must be visible to
    ``deploy_gen.generate()`` during ``_step_deploy`` — otherwise the
    generated fly.toml gets ``app = <unsuffixed-config-name>`` and
    ``fly deploy`` targets the wrong app. Caught in PR #127 review.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "notepad"\n')

    seq = [
        (0, "user@example.com", ""),  # _logged_in
        (0, "App: notepad-7k2p9", ""),  # _fly_app_exists: already claimed
        (0, "", ""),                    # secrets import (stdin)
    ]
    monkeypatch.setattr(
        deploy_wizard.subprocess, "run", _fake_run_factory(seq)
    )

    seen_during_deploy: dict = {}

    def fake_deploy():
        # This runs during _step_deploy. Mimic deploy_gen's behaviour
        # and read the cached state — if the wizard wrote it BEFORE
        # calling us, we see the suffixed name.
        seen_during_deploy["state"] = deploy_wizard.load_state()

    with patch("parbaked.cli.ops.deploy", side_effect=fake_deploy):
        deploy_wizard.run_wizard("notepad-7k2p9", open_browser=False)

    assert seen_during_deploy["state"].get("fly_app_name") == "notepad-7k2p9", (
        f"deploy step saw stale state: {seen_during_deploy['state']}"
    )
    # And first_deploy_at is set AFTER deploy succeeds — not before.
    final = json.loads(deploy_wizard.STATE_FILE.read_text())
    assert final["fly_app_name"] == "notepad-7k2p9"
    assert "first_deploy_at" in final


def test_wizard_keeps_app_name_after_deploy_failure(
    tmp_path: Path, monkeypatch
) -> None:
    """If ``_step_deploy`` raises (network/fly outage), the wizard
    bubbles the error — but ``fly_app_name`` stays in state so a
    follow-up ``parbaked deploy`` can target the already-claimed app
    without re-running the full wizard."""
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "notepad"\n')

    seq = [
        (0, "user@example.com", ""),
        (0, "App: notepad-7k2p9", ""),
        (0, "", ""),
    ]
    monkeypatch.setattr(
        deploy_wizard.subprocess, "run", _fake_run_factory(seq)
    )

    def fake_failing_deploy():
        raise typer.Exit(1)

    with (
        patch("parbaked.cli.ops.deploy", side_effect=fake_failing_deploy),
        pytest.raises(typer.Exit),
    ):
        deploy_wizard.run_wizard("notepad-7k2p9", open_browser=False)

    state = json.loads(deploy_wizard.STATE_FILE.read_text())
    assert state["fly_app_name"] == "notepad-7k2p9"
    # No timestamp — the deploy didn't actually complete.
    assert "first_deploy_at" not in state


def test_wizard_signs_up_when_not_logged_in(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    seq = [
        (1, "", "not logged in"),       # whoami fails
        (0, "", ""),                     # fly auth signup
        (0, "user@example.com", ""),    # whoami after signup → success
        (1, "", "no such app"),          # status fails → app doesn't exist
        (0, "", ""),                     # fly apps create
        (0, "", ""),                     # fly secrets import (stdin)
    ]
    monkeypatch.setattr(
        deploy_wizard.subprocess, "run", _fake_run_factory(seq)
    )

    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    assert deploy_wizard.already_onboarded() is True


def test_wizard_claims_app_via_fly_apps_create_not_launch(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression for the real-fly e2e bug: ``fly launch`` writes a
    fresh ``fly.toml`` at project root, which then short-circuits the
    deploy generator (user_owns_deploy_files returns True). The wizard
    must use ``fly apps create`` so no filesystem side-effects land
    outside ``.parbaked/build/``."""
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        rc = 0
        if cmd[:2] == ["fly", "status"]:
            rc = 1  # app doesn't exist → trigger claim step
        class _R:
            returncode = rc
            stdout = "user@example.com"
            stderr = ""
        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)

    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    fly_cmds = [c for c in calls if c[:1] == ["fly"]]
    # The claim step must use `fly apps create`, NOT `fly launch`.
    assert any(c[:3] == ["fly", "apps", "create"] for c in fly_cmds), (
        f"expected `fly apps create` in fly_cmds, got: {fly_cmds}"
    )
    assert not any("launch" in c for c in fly_cmds), (
        f"`fly launch` writes fly.toml at root — that breaks the deploy "
        f"generator handoff. Saw: {fly_cmds}"
    )
    # And the wizard must NOT have written fly.toml at project root.
    assert not (tmp_path / "fly.toml").exists(), (
        "wizard wrote fly.toml at project root — that would short-circuit "
        "parbaked deploy's own generator"
    )


def test_wizard_pushes_env_when_present(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    (tmp_path / ".env").write_text("PARBAKED_JWT_SECRET=x\n")

    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        class _R:
            returncode = 0
            stdout = "user@example.com"
            stderr = ""
        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)

    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    secret_cmds = [c for c in calls if "secrets" in c]
    assert secret_cmds, "expected `fly secrets import` to run with .env present"
    cmd = secret_cmds[0]
    assert "import" in cmd
    assert "--app" in cmd and "myapp" in cmd


def test_wizard_pushes_generated_secrets_when_no_env(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression for the real-fly e2e bug: skipping secrets when no
    .env exists means production-safety (#40) kills the deploy on boot.
    The wizard must generate-and-push the three required secrets
    (jwt_secret, approval_token_secret, admin_password) inline.

    Also pins #135: the push must use ``fly secrets import`` over stdin,
    NOT ``fly secrets set`` with values on the command line — values on
    argv leak via /proc/<pid>/cmdline and ``ps``.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    calls = []
    stdin_payloads = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        stdin = kwargs.get("stdin")
        if stdin is not None and hasattr(stdin, "read"):
            stdin_payloads.append(stdin.read())
        class _R:
            returncode = 0
            stdout = "user@example.com"
            stderr = ""
        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)

    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    # The no-.env path must use `fly secrets import`, not `fly secrets set`.
    secret_cmds = [c for c in calls if c[:3] == ["fly", "secrets", "import"]]
    assert secret_cmds, (
        f"expected `fly secrets import` to run when no .env present; "
        f"got: {[c[:4] for c in calls]}"
    )
    # And `fly secrets set` must NOT be called — that's the argv-leak path.
    assert not any(c[:3] == ["fly", "secrets", "set"] for c in calls), (
        f"`fly secrets set` exposes values via /proc/<pid>/cmdline (#135); "
        f"calls: {[c[:4] for c in calls]}"
    )

    # The stdin payload carries the KEY=VALUE pairs.
    assert stdin_payloads, "expected stdin payload to be passed to fly secrets import"
    payload = b"".join(
        p if isinstance(p, bytes) else p.encode() for p in stdin_payloads
    ).decode()
    assert "PARBAKED_JWT_SECRET=" in payload
    assert "PARBAKED_APPROVAL_TOKEN_SECRET=" in payload
    assert "PARBAKED_ADMIN_PASSWORD=" in payload

    # No fly subprocess call may have any secret VALUE in its argv —
    # the only acceptable token containing `PARBAKED_*_SECRET=` is the
    # bare env-name with NOTHING after the `=` (which never happens
    # here anyway; we'd just see no token at all).
    leak_keys = ("PARBAKED_JWT_SECRET", "PARBAKED_APPROVAL_TOKEN_SECRET",
                 "PARBAKED_ADMIN_PASSWORD")
    for cmd in calls:
        for tok in cmd:
            for k in leak_keys:
                if tok.startswith(f"{k}="):
                    assert tok == f"{k}=", (
                        f"secret value leaked into argv via `{cmd[:3]}`: "
                        f"`{tok}` — values must travel over stdin, not argv"
                    )


def test_wizard_skips_admin_password_in_email_mode(
    tmp_path: Path, monkeypatch
) -> None:
    """#130 acceptance: in email mode the magic link to ``admin_email``
    is the credential — the shared admin password is never read at
    login. The wizard must not push ``PARBAKED_ADMIN_PASSWORD`` to fly
    secrets in that case; pushing a value the app ignores just clutters
    the secrets list and lies to anyone diagnosing later.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    # Email mode: parbaked.toml carries admin_email.
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "myapp"\nadmin_email = "ops@example.com"\n'
    )

    calls = []
    stdin_payloads = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        stdin = kwargs.get("stdin")
        if stdin is not None and hasattr(stdin, "read"):
            stdin_payloads.append(stdin.read())
        class _R:
            returncode = 0
            stdout = "user@example.com"
            stderr = ""
        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)
    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    # Secrets are pushed via ``fly secrets import`` (stdin), not ``set`` (argv) — #135.
    secret_cmds = [c for c in calls if c[:3] == ["fly", "secrets", "import"]]
    assert secret_cmds, (
        f"expected `fly secrets import` to run; got: {[c[:4] for c in calls]}"
    )
    assert stdin_payloads, "fly secrets import should have received KEY=VALUE on stdin"
    pushed = stdin_payloads[0]
    if isinstance(pushed, bytes):
        pushed = pushed.decode()
    # Only the secrets the running app actually verifies.
    assert "PARBAKED_JWT_SECRET=" in pushed
    assert "PARBAKED_APPROVAL_TOKEN_SECRET=" in pushed
    # Admin password is dead weight in email mode — not pushed.
    assert "PARBAKED_ADMIN_PASSWORD" not in pushed


def test_wizard_reuses_parbaked_json_secrets_when_present(
    tmp_path: Path, monkeypatch
) -> None:
    """If the user has been running `parbaked dev` locally,
    .parbaked.json holds the auto-generated dev secrets. The wizard
    should push THOSE so prod reuses the same values rather than
    minting fresh ones the user has no copy of.

    Values still travel over stdin (#135), so we read the payload from
    the captured stdin buffer rather than from argv.
    """
    import json as _json
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    (tmp_path / ".parbaked.json").write_text(_json.dumps({
        "jwt_secret": "dev-jwt-from-local",
        "approval_token_secret": "dev-approval-from-local",
        "admin_password": "dev-admin-from-local",
    }))

    calls = []
    stdin_payloads = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        stdin = kwargs.get("stdin")
        if stdin is not None and hasattr(stdin, "read"):
            stdin_payloads.append(stdin.read())
        class _R:
            returncode = 0
            stdout = "user@example.com"
            stderr = ""
        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)
    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    secret_cmds = [c for c in calls if c[:3] == ["fly", "secrets", "import"]]
    assert secret_cmds, (
        f"expected `fly secrets import` to run; got: {[c[:4] for c in calls]}"
    )
    assert stdin_payloads
    payload = b"".join(
        p if isinstance(p, bytes) else p.encode() for p in stdin_payloads
    ).decode()
    assert "PARBAKED_JWT_SECRET=dev-jwt-from-local" in payload
    assert "PARBAKED_APPROVAL_TOKEN_SECRET=dev-approval-from-local" in payload
    assert "PARBAKED_ADMIN_PASSWORD=dev-admin-from-local" in payload

    # And the dev-values must NOT appear anywhere on any argv (#135).
    for cmd in calls:
        for tok in cmd:
            assert "dev-jwt-from-local" not in tok, (
                f"secret value leaked into argv: `{tok}` in `{cmd[:3]}`"
            )
            assert "dev-approval-from-local" not in tok
            assert "dev-admin-from-local" not in tok


# -------------------- parbaked new --deploy --------------------


def test_new_with_deploy_runs_wizard(tmp_path: Path, monkeypatch) -> None:
    """``--deploy`` triggers the wizard after scaffolding completes."""
    called = {}

    def fake_run_wizard(app_name, *, open_browser=False):
        called["app_name"] = app_name
        called["cwd"] = Path.cwd().name
        called["open_browser"] = open_browser

    monkeypatch.setattr(
        "parbaked.cli.deploy_wizard.run_wizard", fake_run_wizard
    )

    result = runner.invoke(
        cli_app,
        ["new", "myapp", "--parent", str(tmp_path), "--deploy", "--no-install"],
    )
    assert result.exit_code == 0, result.output
    # Wizard receives ``<base>-<5char-suffix>`` so fly's global namespace
    # collisions on common names (myapp / notepad / todo / …) don't
    # trip the first deploy.
    assert called["app_name"].startswith("myapp-")
    assert len(called["app_name"]) == len("myapp-") + 5
    # Wizard ran from inside the new project dir so .parbaked/ lands there.
    assert called["cwd"] == "myapp"


def test_new_with_deploy_skip_onboarding_does_not_run_wizard(
    tmp_path: Path, monkeypatch
) -> None:
    """``--deploy --skip-onboarding`` scaffolds only — no wizard."""
    monkeypatch.setattr(
        "parbaked.cli.deploy_wizard.run_wizard",
        lambda *a, **kw: pytest.fail("wizard should not have run"),
    )
    result = runner.invoke(
        cli_app,
        [
            "new", "myapp",
            "--parent", str(tmp_path),
            "--deploy", "--skip-onboarding",
        ],
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "myapp" / "parbaked.toml").exists()


def test_new_without_deploy_does_not_run_wizard(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "parbaked.cli.deploy_wizard.run_wizard",
        lambda *a, **kw: pytest.fail("wizard should not have run"),
    )
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path)])
    assert result.exit_code == 0, result.output


# -------------------- parbaked init --------------------


def test_init_runs_wizard_with_suffixed_app_name(tmp_path: Path, monkeypatch) -> None:
    """First ``parbaked init`` derives a ``<sanitised-base>-<5char>`` fly
    app name from ``app_name``. The 5-char suffix is parbaked's
    opinionated answer to fly's global app-name namespace — common
    project names are nearly always taken globally."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    called = {}

    def fake_run_wizard(app_name, *, open_browser=False):
        called["app_name"] = app_name

    monkeypatch.setattr(
        "parbaked.cli.deploy_wizard.run_wizard", fake_run_wizard
    )
    result = runner.invoke(cli_app, ["init"])
    assert result.exit_code == 0, result.output
    assert called["app_name"].startswith("myapp-")
    # 5-char suffix from [a-z0-9].
    suffix = called["app_name"][len("myapp-"):]
    assert len(suffix) == 5
    assert suffix.isalnum() and suffix.islower()


def test_init_reuses_cached_app_name_from_state(tmp_path: Path, monkeypatch) -> None:
    """Second ``parbaked init`` (state file present) re-uses the
    previously chosen name — re-deploys hit the same fly app."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    state_dir = tmp_path / ".parbaked"
    state_dir.mkdir()
    (state_dir / "deploy.json").write_text(
        '{"fly_app_name": "myapp-abcde", "first_deploy_at": "x"}\n'
    )

    called = {}

    def fake_run_wizard(app_name, *, open_browser=False):
        called["app_name"] = app_name

    monkeypatch.setattr(
        "parbaked.cli.deploy_wizard.run_wizard", fake_run_wizard
    )
    result = runner.invoke(cli_app, ["init"])
    assert result.exit_code == 0, result.output
    assert called["app_name"] == "myapp-abcde"


def test_init_errors_without_parbaked_toml(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, ["init"])
    assert result.exit_code == 1
    assert "parbaked.toml" in result.output
