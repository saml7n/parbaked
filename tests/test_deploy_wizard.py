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
from subprocess import CompletedProcess
from typing import BinaryIO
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
    # #490: ``run_wizard`` now prompts via ``typer.confirm`` before
    # ``_step_deploy``. Default it to True for every test in this file
    # so the pre-existing happy-path / failure-mode coverage doesn't
    # have to thread ``yes=True`` through every call. The dedicated
    # confirmation tests below override this fixture inline (per-test
    # ``monkeypatch.setattr(typer, "confirm", ...)``) to exercise the
    # decline / accept branches explicitly.
    monkeypatch.setattr(
        "parbaked.cli.deploy_wizard.typer.confirm",
        lambda *a, **kw: True,
    )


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


def test_939_save_state_diagnostic_when_parbaked_is_a_file(
    tmp_path: Path,
) -> None:
    """#939: ``.parbaked`` exists as a regular file → ``_save_state``
    surfaces a friendly ``ParbakedConfigError`` naming the conflict
    path, not a raw ``FileExistsError`` from pathlib.

    Pre-fix the deep ``FileExistsError`` traceback leaked past the CLI
    + MCP error envelopes — the user had no signal as to which path
    was the conflict.
    """
    from parbaked.exceptions import ParbakedConfigError

    # Plant a regular file where ``.parbaked/`` is supposed to be.
    (tmp_path / ".parbaked").write_text("oops, not a directory")

    with pytest.raises(ParbakedConfigError) as excinfo:
        deploy_wizard._save_state({"fly_app_name": "myapp"})
    msg = str(excinfo.value)
    assert ".parbaked" in msg, msg
    assert "regular file" in msg, msg
    # The original raw FileExistsError must be chained, not lost —
    # downstream callers that want the original cause can still get it.
    assert isinstance(excinfo.value.__cause__, FileExistsError)


def test_939_save_state_diagnostic_when_deploy_json_is_a_dir(
    tmp_path: Path,
) -> None:
    """#939 symmetric: ``.parbaked/deploy.json`` exists as a directory
    → ``_save_state`` surfaces a friendly ``ParbakedConfigError``
    rather than the raw ``IsADirectoryError`` from
    ``Path.write_text``."""
    from parbaked.exceptions import ParbakedConfigError

    # Plant the collision: ``.parbaked/`` as a directory (fine) BUT
    # ``deploy.json`` as a sub-directory inside it (broken).
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").mkdir()

    with pytest.raises(ParbakedConfigError) as excinfo:
        deploy_wizard._save_state({"fly_app_name": "myapp"})
    msg = str(excinfo.value)
    assert "deploy.json" in msg, msg
    assert "directory" in msg, msg
    assert isinstance(excinfo.value.__cause__, IsADirectoryError)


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
        (0, "App: myapp", ""),  # _fly_app_exists: status
        (0, "", ""),  # _step_push_secrets: fly secrets import
    ]
    monkeypatch.setattr(deploy_wizard.subprocess, "run", _fake_run_factory(seq))

    with patch("parbaked.cli.ops.deploy") as mock_deploy:
        mock_deploy.return_value = None
        deploy_wizard.run_wizard("myapp", open_browser=False)

    state = json.loads(deploy_wizard.STATE_FILE.read_text())
    assert state["fly_app_name"] == "myapp"
    assert "first_deploy_at" in state


@pytest.mark.parametrize(
    ("dotenv", "failed_import"),
    [(True, 1), (True, 2), (False, 1)],
    ids=["dotenv", "top-up", "generated"],
)
@pytest.mark.parametrize("interrupted", [False, True], ids=["failure", "ctrl-c"])
def test_wizard_stops_on_secrets_import_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dotenv: bool,
    failed_import: int,
    interrupted: bool,
) -> None:
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    if dotenv:
        (tmp_path / ".env").write_text("PARBAKED_ADMIN_EMAIL=admin@example.com\n")

    imports = []

    def fake_run(cmd: list[str], **kwargs: object) -> CompletedProcess[str]:
        if cmd[:3] == ["fly", "secrets", "import"]:
            assert json.loads(deploy_wizard.STATE_FILE.read_text()) == {"fly_app_name": "myapp"}
            imports.append(cmd)
            if len(imports) == failed_import:
                if interrupted:
                    raise KeyboardInterrupt
                return CompletedProcess(cmd, 42, "", "")
        return CompletedProcess(cmd, 0, "user@example.com", "")

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)

    with (
        patch("parbaked.cli.ops.deploy") as mock_deploy,
        pytest.raises(typer.Exit) as exc,
    ):
        deploy_wizard.run_wizard("myapp", yes=True)

    assert exc.value.exit_code == (130 if interrupted else 1)
    assert len(imports) == failed_import
    mock_deploy.assert_not_called()
    assert json.loads(deploy_wizard.STATE_FILE.read_text()) == {"fly_app_name": "myapp"}
    assert not (tmp_path / ".parbaked.json").exists()
    diagnostic = capsys.readouterr().err
    assert "fly secrets import" in diagnostic
    assert "parbaked init" in diagnostic
    assert "parbaked deploy" not in diagnostic


def test_repeat_init_preserves_deploy_state_on_secrets_import_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    state = {
        "fly_app_name": "myapp-abcde",
        "first_deploy_at": "2026-06-08T12:00:00+00:00",
    }
    deploy_wizard._save_state(state)

    def fake_run(cmd: list[str], **kwargs: object) -> CompletedProcess[str]:
        if cmd[:3] == ["fly", "secrets", "import"]:
            assert cmd == ["fly", "secrets", "import", "--app", state["fly_app_name"]]
            assert deploy_wizard.load_state() == state
            return CompletedProcess(cmd, 42, "", "")
        return CompletedProcess(cmd, 0, "user@example.com", "")

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)

    with patch("parbaked.cli.ops.deploy") as mock_deploy:
        result = runner.invoke(cli_app, ["init", "--yes"])

    assert result.exit_code == 1, result.output
    assert "fly secrets import" in result.output
    mock_deploy.assert_not_called()
    assert deploy_wizard.load_state() == state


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
        (0, "", ""),  # secrets import (stdin)
    ]
    monkeypatch.setattr(deploy_wizard.subprocess, "run", _fake_run_factory(seq))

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


def test_wizard_keeps_app_name_after_deploy_failure(tmp_path: Path, monkeypatch) -> None:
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
    monkeypatch.setattr(deploy_wizard.subprocess, "run", _fake_run_factory(seq))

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


# -------------------- #9: persist fly_app_name immediately after create --------------------


def test_wizard_persists_app_name_when_killed_during_push_secrets(
    tmp_path: Path, monkeypatch
) -> None:
    """#9 CRITICAL regression — paid-orphan footgun.

    Pre-fix: ``_save_state({"fly_app_name": ...})`` ran only after
    ``_step_push_secrets`` completed. If the operator Ctrl-C'd or
    otherwise lost the process between ``fly apps create`` succeeding
    and the state-write — e.g. mid-``fly secrets import`` — the state
    file was empty. A re-run then called ``pick_fly_app_name`` →
    no cached name → rolled a fresh suffix → claimed a SECOND fly
    app. The first was orphaned: the operator pays for two fly apps,
    and ``parbaked destroy`` only sees the second.

    Post-fix: ``_save_state`` runs IMMEDIATELY after
    ``_step_launch`` succeeds, BEFORE ``_step_push_secrets``. A kill
    mid-secrets-push leaves the fly_app_name persisted on disk so the
    retry picks it up.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "notepad"\n')

    # Sequence (consumed during _step_login + _step_launch):
    #   fly auth whoami → 0 (logged in)
    #   fly status --app notepad-7k2p9 → 1 (doesn't exist yet)
    #   fly apps create → 0 (claim succeeds — this is the irreversible,
    #   paid step we must persist before).
    seq = [
        (0, "user@example.com", ""),  # _logged_in
        (1, "", "no such app"),  # _fly_app_exists: not yet
        (0, "", ""),  # fly apps create
    ]
    monkeypatch.setattr(deploy_wizard.subprocess, "run", _fake_run_factory(seq))

    # Simulate the operator hitting Ctrl-C mid-``fly secrets import``.
    # ``_step_push_secrets`` itself is the kill point — its internal
    # ``_push_secrets_via_stdin`` swallows KeyboardInterrupt and
    # converts to rc=130, so to model a true process-kill we patch the
    # step function as a whole and have it raise unconditionally.
    def fake_push_secrets_killed(app_name):
        raise KeyboardInterrupt

    monkeypatch.setattr(deploy_wizard, "_step_push_secrets", fake_push_secrets_killed)

    with patch("parbaked.cli.ops.deploy"), pytest.raises(KeyboardInterrupt):
        deploy_wizard.run_wizard("notepad-7k2p9", open_browser=False)

    # The CRITICAL invariant: the fly_app_name MUST be persisted on
    # disk so a retry doesn't roll a fresh suffix and orphan the app
    # we just paid to create.
    state = json.loads(deploy_wizard.STATE_FILE.read_text())
    assert state["fly_app_name"] == "notepad-7k2p9", (
        "fly_app_name was not persisted before the kill — a retry would "
        "roll a fresh random suffix and claim a SECOND paid fly app, "
        "orphaning the first one (see #9)."
    )
    # The deploy never completed — no first_deploy_at.
    assert "first_deploy_at" not in state


def test_wizard_reentry_reuses_persisted_app_name_after_mid_run_kill(
    tmp_path: Path, monkeypatch
) -> None:
    """#9 re-entry behaviour.

    Pin: after the wizard is killed mid-secrets-push (state file
    contains only ``fly_app_name``), re-running ``parbaked init`` /
    ``parbaked new --deploy`` re-uses the persisted name rather than
    rolling a fresh suffix.

    ``pick_fly_app_name`` is the canonical re-entry path — it's what
    both ``cmd_init`` and ``cmd_new`` call to derive the wizard's
    ``app_name`` argument. This test exercises that function directly
    (the integration paths are pinned by
    ``test_init_reuses_cached_app_name_from_state`` and friends).
    """
    monkeypatch.chdir(tmp_path)
    # Simulate the "killed mid-secrets-push" state: only fly_app_name
    # is cached, no first_deploy_at yet.
    deploy_wizard._save_state({"fly_app_name": "notepad-7k2p9"})

    # Calling ``pick_fly_app_name`` with the same base must return
    # the cached name — NOT roll a fresh random suffix.
    for _ in range(10):
        # Repeat to catch any non-deterministic re-roll path.
        assert deploy_wizard.pick_fly_app_name("notepad") == "notepad-7k2p9", (
            "pick_fly_app_name rolled a fresh suffix despite cached "
            "fly_app_name — retry would claim a second paid fly app"
        )

    # And ``already_onboarded()`` must report True so callers know
    # not to invoke the wizard from scratch.
    assert deploy_wizard.already_onboarded() is True


def test_wizard_persists_app_name_before_push_secrets_runs(tmp_path: Path, monkeypatch) -> None:
    """#9 ordering pin: ``_save_state({"fly_app_name": ...})`` must
    fire BEFORE ``_step_push_secrets`` begins. A future refactor that
    quietly reorders these (e.g. for "atomicity" reasons) would
    re-open the kill-window. Pin the ordering by observing the
    on-disk state file from inside the secrets-push subprocess
    handler — if ``_step_push_secrets`` sees the cached name, the
    save happened first.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "notepad"\n')

    seen_state_at_secrets_push: dict = {}

    seq = [
        (0, "user@example.com", ""),  # _logged_in
        (0, "App: notepad-7k2p9", ""),  # _fly_app_exists: already
    ]
    iterator = iter(seq)

    def fake_run(cmd, *args, **kwargs):
        # Fly secrets import is the first call after _step_launch
        # completes — by the time we see it, the wizard must already
        # have persisted fly_app_name.
        if cmd[:3] == ["fly", "secrets", "import"]:
            try:
                seen_state_at_secrets_push.update(deploy_wizard.load_state())
            except Exception:  # noqa: BLE001 — test diagnostic only
                seen_state_at_secrets_push["error"] = "load_state raised"

        try:
            rc, out, err = next(iterator)
        except StopIteration:
            rc, out, err = 0, "", ""

        # Drain stdin so the tempfile cleanup runs cleanly.
        stdin = kwargs.get("stdin")
        if stdin is not None and hasattr(stdin, "read"):
            stdin.read()

        class _R:
            returncode = rc
            stdout = out
            stderr = err

        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)

    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("notepad-7k2p9", open_browser=False)

    assert seen_state_at_secrets_push.get("fly_app_name") == "notepad-7k2p9", (
        f"fly_app_name was NOT persisted before _step_push_secrets "
        f"ran — kill-window re-opened (see #9). State at secrets-push: "
        f"{seen_state_at_secrets_push!r}"
    )


# -------------------- #490: pre-deploy confirmation prompt --------------------


def test_wizard_aborts_cleanly_when_user_declines_deploy(tmp_path: Path, monkeypatch) -> None:
    """Pre-#490, ``parbaked init`` on an already-authed flyctl session
    ran end-to-end with no confirmation — creating a paid fly app +
    volume + live deploy before the operator could abort.

    Post-#490, ``run_wizard`` prompts y/N (default N) before
    ``_step_deploy`` and exits cleanly (status 0) on decline. The fly
    subprocess for the actual deploy must NOT fire, and
    ``first_deploy_at`` must not be cached (so the next ``parbaked
    deploy`` knows the deploy hasn't actually happened yet).
    ``fly_app_name`` is still cached so the resume path
    (``parbaked deploy``) lands on the already-claimed app.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    seq = [
        (0, "user@example.com", ""),  # _logged_in
        (0, "App: myapp", ""),  # _fly_app_exists
        (0, "", ""),  # secrets import (stdin)
    ]
    monkeypatch.setattr(deploy_wizard.subprocess, "run", _fake_run_factory(seq))

    # Decline the deploy prompt — overrides the autouse fixture's
    # confirm=True default.
    monkeypatch.setattr(
        "parbaked.cli.deploy_wizard.typer.confirm",
        lambda *a, **kw: False,
    )

    deploy_called = {"fired": False}

    def fake_deploy():
        deploy_called["fired"] = True

    with patch("parbaked.cli.ops.deploy", side_effect=fake_deploy):
        # Clean exit (status 0) on decline — matches typer.Exit(0).
        with pytest.raises(typer.Exit) as ei:
            deploy_wizard.run_wizard("myapp", open_browser=False)
        assert ei.value.exit_code == 0

    # The actual deploy subprocess must not have run.
    assert deploy_called["fired"] is False, "decline should suppress the fly deploy subprocess"

    state = json.loads(deploy_wizard.STATE_FILE.read_text())
    # ``fly_app_name`` IS cached so ``parbaked deploy`` (the resume
    # path) lands on the already-claimed app — see the run_wizard
    # docstring's discussion of the persist-before-prompt ordering.
    assert state["fly_app_name"] == "myapp"
    # ``first_deploy_at`` is NOT cached — the deploy didn't run.
    assert "first_deploy_at" not in state


def test_wizard_proceeds_when_user_accepts_deploy(tmp_path: Path, monkeypatch) -> None:
    """Confirmation = y → deploy runs as before #490. Mirrors the
    pre-existing happy path test but pins explicitly that the prompt
    branch exists and accepts True."""
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    seq = [
        (0, "user@example.com", ""),
        (0, "App: myapp", ""),
        (0, "", ""),
    ]
    monkeypatch.setattr(deploy_wizard.subprocess, "run", _fake_run_factory(seq))

    confirm_called = {"count": 0}

    def fake_confirm(*args, **kwargs):
        confirm_called["count"] += 1
        # Test runner only — default kwarg should be False (issue's
        # contract: "default N"). Pin it here so a future refactor
        # can't silently flip the default to True.
        assert kwargs.get("default") is False
        return True

    monkeypatch.setattr("parbaked.cli.deploy_wizard.typer.confirm", fake_confirm)

    deploy_called = {"fired": False}

    def fake_deploy():
        deploy_called["fired"] = True

    with patch("parbaked.cli.ops.deploy", side_effect=fake_deploy):
        deploy_wizard.run_wizard("myapp", open_browser=False)

    assert confirm_called["count"] == 1
    assert deploy_called["fired"] is True
    state = json.loads(deploy_wizard.STATE_FILE.read_text())
    assert "first_deploy_at" in state


def test_wizard_yes_flag_skips_confirmation_prompt(tmp_path: Path, monkeypatch) -> None:
    """``--yes`` (passed as ``yes=True``) is the non-interactive
    escape hatch (#490). CI / agent automations that have explicit
    consent on a different surface pass it; the prompt is bypassed
    and the deploy runs unattended.

    The prompt itself must not be invoked at all — a CI run that
    pipes from /dev/null would block forever on a stdin read if the
    flag merely defaulted to "yes" instead of skipping the prompt.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    seq = [
        (0, "user@example.com", ""),
        (0, "App: myapp", ""),
        (0, "", ""),
    ]
    monkeypatch.setattr(deploy_wizard.subprocess, "run", _fake_run_factory(seq))

    confirm_called = {"count": 0}

    def fake_confirm(*args, **kwargs):
        confirm_called["count"] += 1
        return True

    monkeypatch.setattr("parbaked.cli.deploy_wizard.typer.confirm", fake_confirm)

    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp", open_browser=False, yes=True)

    # The whole point of ``--yes`` is to never read from stdin.
    assert confirm_called["count"] == 0, "--yes must skip the prompt entirely, not just answer True"


def test_wizard_prints_app_name_and_url_before_prompt(tmp_path: Path, monkeypatch, capsys) -> None:
    """The issue (#490) calls out that the operator who hits Ctrl-C
    late should at least see what they're aborting. Pin: the resulting
    fly app name + URL are visible BEFORE the prompt fires, so a
    decline isn't blind.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    seq = [
        (0, "user@example.com", ""),
        (0, "App: notepad-7k2p9", ""),
        (0, "", ""),
    ]
    monkeypatch.setattr(deploy_wizard.subprocess, "run", _fake_run_factory(seq))

    # Capture what the user saw before the prompt by hooking confirm:
    # the prompt is the boundary, so anything that's been printed by
    # the time confirm runs is what the operator's seen on screen.
    seen_before_prompt = {"output": ""}

    def fake_confirm(*args, **kwargs):
        # capsys captures stderr too, which is where rich's console
        # writes by default in CI / test runs.
        captured = capsys.readouterr()
        seen_before_prompt["output"] = captured.out + captured.err
        return False

    monkeypatch.setattr("parbaked.cli.deploy_wizard.typer.confirm", fake_confirm)

    with (
        patch("parbaked.cli.ops.deploy"),
        pytest.raises(typer.Exit),
    ):
        deploy_wizard.run_wizard("notepad-7k2p9", open_browser=False)

    # The Panel printed before the prompt names the app and the URL.
    assert "notepad-7k2p9" in seen_before_prompt["output"], (
        f"app name should be visible before prompt; saw {seen_before_prompt['output']!r}"
    )
    assert "fly.dev" in seen_before_prompt["output"], (
        f"fly URL should be visible before prompt; saw {seen_before_prompt['output']!r}"
    )


# -------------------- #932: pre-create confirmation prompt --------------------


def test_wizard_aborts_cleanly_when_user_declines_create(tmp_path: Path, monkeypatch) -> None:
    """#932 CRITICAL — billable-orphan footgun.

    Pre-fix: ``run_wizard`` ran ``fly apps create`` + ``fly secrets
    import`` end-to-end on an already-authed flyctl session BEFORE
    the existing deploy-confirm prompt fired. By the time the
    operator saw ``Deploy to fly.io now? [y/N]`` a paid-tier billable
    fly app had been created + secrets pushed. Pressing "n" left an
    orphan fly app on the user's account.

    Post-fix: a y/N (default N) confirmation fires BEFORE
    ``fly apps create``. Decline exits cleanly (status 0) with NO
    flyctl side-effect — no orphan app, no secrets pushed, no state
    cached.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    # Track every fly subprocess invocation. After decline we must
    # see ONLY the read-only probes (``fly auth whoami``, ``fly
    # status``) — no ``fly apps create``, no ``fly secrets import``,
    # no ``fly deploy``.
    fly_cmds: list = []

    def fake_run(cmd, *args, **kwargs):
        fly_cmds.append(list(cmd))
        rc = 0
        if cmd[:2] == ["fly", "status"]:
            # App does NOT yet exist → trigger the create branch.
            rc = 1

        class _R:
            returncode = rc
            stdout = "user@example.com"
            stderr = ""

        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)

    # Decline at the FIRST prompt — the create-confirm. The autouse
    # fixture sets ``typer.confirm`` to always-True; override here.
    monkeypatch.setattr(
        "parbaked.cli.deploy_wizard.typer.confirm",
        lambda *a, **kw: False,
    )

    deploy_called = {"fired": False}

    def fake_deploy():
        deploy_called["fired"] = True

    with patch("parbaked.cli.ops.deploy", side_effect=fake_deploy):
        with pytest.raises(typer.Exit) as ei:
            deploy_wizard.run_wizard("myapp", open_browser=False)
        assert ei.value.exit_code == 0, (
            "decline at the create-confirm should exit cleanly (status 0), "
            f"got exit_code={ei.value.exit_code}"
        )

    # No billable side-effect: no ``fly apps create``, no ``fly
    # secrets import``, no ``fly deploy``. Only the read-only probes
    # are allowed.
    assert not any(c[:3] == ["fly", "apps", "create"] for c in fly_cmds), (
        f"create-confirm decline must NOT run `fly apps create`. fly_cmds={fly_cmds}"
    )
    assert not any(c[:3] == ["fly", "secrets", "import"] for c in fly_cmds), (
        f"create-confirm decline must NOT push secrets. fly_cmds={fly_cmds}"
    )
    assert not any(c[:2] == ["fly", "deploy"] for c in fly_cmds), (
        f"create-confirm decline must NOT run `fly deploy`. fly_cmds={fly_cmds}"
    )
    assert deploy_called["fired"] is False, (
        "decline at the create-confirm must suppress the fly deploy step"
    )

    # No state cached — the fly app name was never claimed, so a
    # re-run can pick a fresh suffix without orphaning anything.
    assert not deploy_wizard.STATE_FILE.exists(), (
        "create-confirm decline must NOT cache fly_app_name (nothing was claimed)"
    )


def test_wizard_proceeds_when_user_accepts_create(tmp_path: Path, monkeypatch) -> None:
    """Confirmation = y at the create-prompt → wizard continues
    through ``fly apps create``, ``fly secrets import``, and the
    existing deploy-confirm. Mirrors the existing happy-path test
    but pins explicitly that BOTH prompts fire and that the create
    prompt defaults to N (the issue's UX contract)."""
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    seq = [
        (0, "user@example.com", ""),  # _logged_in: whoami
        (1, "", "no such app"),  # _fly_app_exists: not yet
        (0, "", ""),  # fly apps create
        (0, "", ""),  # fly secrets import (stdin)
    ]
    monkeypatch.setattr(deploy_wizard.subprocess, "run", _fake_run_factory(seq))

    confirm_prompts: list[str] = []

    def fake_confirm(prompt, *args, **kwargs):
        confirm_prompts.append(prompt)
        # Both prompts default to False (the [y/N] UX contract).
        assert kwargs.get("default") is False, (
            f"prompt {prompt!r} default must be False (N), got {kwargs.get('default')!r}"
        )
        return True

    monkeypatch.setattr("parbaked.cli.deploy_wizard.typer.confirm", fake_confirm)

    deploy_called = {"fired": False}

    def fake_deploy():
        deploy_called["fired"] = True

    with patch("parbaked.cli.ops.deploy", side_effect=fake_deploy):
        deploy_wizard.run_wizard("myapp", open_browser=False)

    # Both prompts fired, in order: create first, deploy second.
    assert len(confirm_prompts) == 2, (
        f"expected 2 prompts (create then deploy), got: {confirm_prompts}"
    )
    assert "Create fly app" in confirm_prompts[0], (
        f"first prompt should be the create-confirm, got: {confirm_prompts[0]!r}"
    )
    assert "Deploy to fly.io" in confirm_prompts[1], (
        f"second prompt should be the deploy-confirm, got: {confirm_prompts[1]!r}"
    )
    assert deploy_called["fired"] is True
    state = json.loads(deploy_wizard.STATE_FILE.read_text())
    assert state["fly_app_name"] == "myapp"
    assert "first_deploy_at" in state


def test_wizard_yes_flag_skips_create_confirmation_too(tmp_path: Path, monkeypatch) -> None:
    """``--yes`` (passed as ``yes=True``) skips BOTH the create-
    confirm (#932) and the deploy-confirm (#490). CI / agent
    automations that have explicit consent on a different surface
    rely on this — a non-interactive run that pipes from /dev/null
    would block forever on a stdin read if either prompt merely
    defaulted to "yes" instead of being skipped entirely.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    seq = [
        (0, "user@example.com", ""),  # _logged_in: whoami
        (1, "", "no such app"),  # _fly_app_exists: not yet
        (0, "", ""),  # fly apps create
        (0, "", ""),  # fly secrets import (stdin)
    ]
    monkeypatch.setattr(deploy_wizard.subprocess, "run", _fake_run_factory(seq))

    confirm_called = {"count": 0}

    def fake_confirm(*args, **kwargs):
        confirm_called["count"] += 1
        return True

    monkeypatch.setattr("parbaked.cli.deploy_wizard.typer.confirm", fake_confirm)

    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp", open_browser=False, yes=True)

    # Neither prompt should have driven stdin.
    assert confirm_called["count"] == 0, (
        "--yes must skip BOTH the create-confirm and the deploy-confirm; "
        f"saw {confirm_called['count']} prompt invocation(s)"
    )


def test_wizard_skips_create_prompt_when_app_already_exists(tmp_path: Path, monkeypatch) -> None:
    """Re-entry path: when ``_step_launch`` short-circuits (the fly
    app is already claimed from a previous run), no billable side-
    effect fires, so the create-confirm must NOT prompt. Otherwise
    every retry after a kill-mid-deploy would re-ask a question
    whose answer has already been acted on.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    seq = [
        (0, "user@example.com", ""),  # _logged_in: whoami
        (0, "App: myapp", ""),  # _fly_app_exists: already claimed
        (0, "", ""),  # fly secrets import (stdin)
    ]
    monkeypatch.setattr(deploy_wizard.subprocess, "run", _fake_run_factory(seq))

    confirm_prompts: list[str] = []

    def fake_confirm(prompt, *args, **kwargs):
        confirm_prompts.append(prompt)
        return True

    monkeypatch.setattr("parbaked.cli.deploy_wizard.typer.confirm", fake_confirm)

    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp", open_browser=False)

    # Only the deploy-confirm should have fired — no create-confirm
    # when there's nothing to create.
    assert len(confirm_prompts) == 1, (
        f"expected only 1 prompt (deploy-confirm) on the re-entry path, got: {confirm_prompts}"
    )
    assert "Deploy to fly.io" in confirm_prompts[0], (
        f"sole prompt should be the deploy-confirm, got: {confirm_prompts[0]!r}"
    )


def test_wizard_signs_up_when_not_logged_in(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    seq = [
        (1, "", "not logged in"),  # whoami fails
        (0, "", ""),  # fly auth signup
        (0, "user@example.com", ""),  # whoami after signup → success
        (1, "", "no such app"),  # status fails → app doesn't exist
        (0, "", ""),  # fly apps create
        (0, "", ""),  # fly secrets import (stdin)
    ]
    monkeypatch.setattr(deploy_wizard.subprocess, "run", _fake_run_factory(seq))

    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    assert deploy_wizard.already_onboarded() is True


def test_wizard_claims_app_via_fly_apps_create_not_launch(tmp_path: Path, monkeypatch) -> None:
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


@pytest.mark.parametrize(
    "dotenv", ["", "# PARBAKED_ADMIN_EMAIL=admin@example.com\n\n"], ids=["empty", "comment-only"]
)
def test_wizard_skips_dotenv_with_no_assignments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dotenv: str
) -> None:
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    monkeypatch.setattr(deploy_wizard.secrets, "token_urlsafe", lambda _: "test-secret")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    (tmp_path / ".env").write_text(dotenv)
    payloads = []

    def fake_run(
        cmd: list[str], *, stdin: BinaryIO | None = None, **kwargs: object
    ) -> CompletedProcess[str]:
        if cmd[:3] == ["fly", "secrets", "import"]:
            assert stdin is not None
            payload = stdin.read().decode()
            payloads.append(payload)
            if payload == dotenv:
                return CompletedProcess(cmd, 1, "", "no secrets to import")
        return CompletedProcess(cmd, 0, "user@example.com", "")

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)

    with patch("parbaked.cli.ops.deploy") as mock_deploy:
        deploy_wizard.run_wizard("myapp", yes=True)

    (top_up,) = payloads
    assert set(top_up.splitlines()) == {
        "PARBAKED_JWT_SECRET=test-secret",
        "PARBAKED_APPROVAL_TOKEN_SECRET=test-secret",
        "PARBAKED_ADMIN_PASSWORD=test-secret",
    }
    mock_deploy.assert_called_once_with()


def test_wizard_pushes_generated_secrets_when_no_env(tmp_path: Path, monkeypatch) -> None:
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
        f"expected `fly secrets import` to run when no .env present; got: {[c[:4] for c in calls]}"
    )
    # And `fly secrets set` must NOT be called — that's the argv-leak path.
    assert not any(c[:3] == ["fly", "secrets", "set"] for c in calls), (
        f"`fly secrets set` exposes values via /proc/<pid>/cmdline (#135); "
        f"calls: {[c[:4] for c in calls]}"
    )

    # The stdin payload carries the KEY=VALUE pairs.
    assert stdin_payloads, "expected stdin payload to be passed to fly secrets import"
    payload = b"".join(p if isinstance(p, bytes) else p.encode() for p in stdin_payloads).decode()
    assert "PARBAKED_JWT_SECRET=" in payload
    assert "PARBAKED_APPROVAL_TOKEN_SECRET=" in payload
    assert "PARBAKED_ADMIN_PASSWORD=" in payload

    # No fly subprocess call may have any secret VALUE in its argv —
    # the only acceptable token containing `PARBAKED_*_SECRET=` is the
    # bare env-name with NOTHING after the `=` (which never happens
    # here anyway; we'd just see no token at all).
    leak_keys = ("PARBAKED_JWT_SECRET", "PARBAKED_APPROVAL_TOKEN_SECRET", "PARBAKED_ADMIN_PASSWORD")
    for cmd in calls:
        for tok in cmd:
            for k in leak_keys:
                if tok.startswith(f"{k}="):
                    assert tok == f"{k}=", (
                        f"secret value leaked into argv via `{cmd[:3]}`: "
                        f"`{tok}` — values must travel over stdin, not argv"
                    )


def test_wizard_skips_admin_password_in_email_mode(tmp_path: Path, monkeypatch) -> None:
    """#130 acceptance: in email mode the magic link to ``admin_email``
    is the credential — the shared admin password is never read at
    login. The wizard must not push ``PARBAKED_ADMIN_PASSWORD`` to fly
    secrets in that case; pushing a value the app ignores just clutters
    the secrets list and lies to anyone diagnosing later.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    # Email mode: parbaked.toml carries admin_email.
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\nadmin_email = "ops@example.com"\n')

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
    assert secret_cmds, f"expected `fly secrets import` to run; got: {[c[:4] for c in calls]}"
    assert stdin_payloads, "fly secrets import should have received KEY=VALUE on stdin"
    pushed = stdin_payloads[0]
    if isinstance(pushed, bytes):
        pushed = pushed.decode()
    # Only the secrets the running app actually verifies.
    assert "PARBAKED_JWT_SECRET=" in pushed
    assert "PARBAKED_APPROVAL_TOKEN_SECRET=" in pushed
    # Admin password is dead weight in email mode — not pushed.
    assert "PARBAKED_ADMIN_PASSWORD" not in pushed


def test_wizard_reuses_parbaked_json_secrets_when_present(tmp_path: Path, monkeypatch) -> None:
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
    (tmp_path / ".parbaked.json").write_text(
        _json.dumps(
            {
                "jwt_secret": "dev-jwt-from-local",
                "approval_token_secret": "dev-approval-from-local",
                "admin_password": "dev-admin-from-local",
            }
        )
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

    secret_cmds = [c for c in calls if c[:3] == ["fly", "secrets", "import"]]
    assert secret_cmds, f"expected `fly secrets import` to run; got: {[c[:4] for c in calls]}"
    assert stdin_payloads
    payload = b"".join(p if isinstance(p, bytes) else p.encode() for p in stdin_payloads).decode()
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


# -------------------- #236: .env top-up --------------------


def test_wizard_pushes_missing_parbaked_secrets_when_env_has_only_admin_email(
    tmp_path: Path, monkeypatch
) -> None:
    """#236 CRITICAL regression.

    Before the fix: a ``.env`` containing just ``PARBAKED_ADMIN_EMAIL``
    short-circuited ``_step_push_secrets`` after pushing the email, and
    the three required secrets (``JWT_SECRET``, ``APPROVAL_TOKEN_SECRET``,
    ``ADMIN_PASSWORD``) were never set. ``PARBAKED_ENV=production`` is in
    the generated fly.toml, so the first boot raised:

        RuntimeError: parbaked refuses to start in production with
        auto-generated secrets.

    After the fix: the wizard parses the .env, identifies which
    parbaked-required keys are missing, and pushes them in a *second*
    ``fly secrets import`` call (stdin, never argv — #135). No mutation
    of the user's .env on disk.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    # Exact repro from the bug report: ``echo "PARBAKED_ADMIN_EMAIL=..." > .env``.
    # ``admin_email`` ends up in config (pydantic-settings reads .env by
    # default) so the mode-gate selects email-mode → password isn't
    # required. But JWT + approval-token secrets ARE — and pre-fix they
    # were silently skipped, which is exactly the boot failure in #236.
    (tmp_path / ".env").write_text("PARBAKED_ADMIN_EMAIL=admin@x.com\n")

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

    # Exactly TWO secrets imports: one for .env, one for the top-up.
    secret_cmds = [c for c in calls if c[:3] == ["fly", "secrets", "import"]]
    assert len(secret_cmds) == 2, (
        f"expected two `fly secrets import` calls (one for .env, one for "
        f"missing parbaked-required secrets); got {len(secret_cmds)}: "
        f"{secret_cmds}"
    )
    # The second push carries the parbaked-required secrets on stdin.
    assert len(stdin_payloads) == 2
    top_up = stdin_payloads[1]
    if isinstance(top_up, bytes):
        top_up = top_up.decode()
    assert "PARBAKED_JWT_SECRET=" in top_up, (
        f"top-up payload missing JWT secret; payload was:\n{top_up}"
    )
    assert "PARBAKED_APPROVAL_TOKEN_SECRET=" in top_up
    # Email mode (admin_email is in config via .env) → no admin_password.
    assert "PARBAKED_ADMIN_PASSWORD" not in top_up
    # The user's admin email was pushed via the first call, not the top-up.
    assert "PARBAKED_ADMIN_EMAIL" not in top_up
    # And `fly secrets set` must never appear (#135 argv-leak path).
    assert not any(c[:3] == ["fly", "secrets", "set"] for c in calls)


def test_wizard_pushes_admin_password_in_top_up_when_no_admin_email(
    tmp_path: Path, monkeypatch
) -> None:
    """Password-mode variant of the #236 top-up: when the project has
    no ``admin_email`` configured anywhere, ``PARBAKED_ADMIN_PASSWORD``
    is also required and the top-up must include it.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    # Some other PARBAKED_* var, but crucially NOT admin_email anywhere.
    (tmp_path / ".env").write_text("PARBAKED_APP_URL=https://myapp.fly.dev\n")

    stdin_payloads = []

    def fake_run(cmd, *args, **kwargs):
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

    assert len(stdin_payloads) == 2
    top_up = stdin_payloads[1]
    if isinstance(top_up, bytes):
        top_up = top_up.decode()
    assert "PARBAKED_JWT_SECRET=" in top_up
    assert "PARBAKED_APPROVAL_TOKEN_SECRET=" in top_up
    # Password mode (no admin_email in config) → admin_password IS required.
    assert "PARBAKED_ADMIN_PASSWORD=" in top_up


def test_wizard_top_up_skips_admin_password_in_email_mode(tmp_path: Path, monkeypatch) -> None:
    """#236 + #130 interplay: email-mode projects only need JWT and
    approval-token secrets topped up; the admin password is dead weight
    when ``admin_email`` is configured.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    # Email mode: admin_email present in parbaked.toml.
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\nadmin_email = "ops@example.com"\n')
    (tmp_path / ".env").write_text("PARBAKED_ADMIN_EMAIL=ops@example.com\n")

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
    assert len(secret_cmds) == 2, secret_cmds
    top_up = stdin_payloads[1]
    if isinstance(top_up, bytes):
        top_up = top_up.decode()
    assert "PARBAKED_JWT_SECRET=" in top_up
    assert "PARBAKED_APPROVAL_TOKEN_SECRET=" in top_up
    # Email mode: don't push the password.
    assert "PARBAKED_ADMIN_PASSWORD" not in top_up


def test_wizard_doesnt_double_push_when_env_already_has_required_secrets(
    tmp_path: Path, monkeypatch
) -> None:
    """If the .env already carries the parbaked-required secrets there's
    nothing to top up. The wizard should make exactly ONE
    ``fly secrets import`` call.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    (tmp_path / ".env").write_text(
        "PARBAKED_JWT_SECRET=jwt-from-env\n"
        "PARBAKED_APPROVAL_TOKEN_SECRET=approval-from-env\n"
        "PARBAKED_ADMIN_PASSWORD=password-from-env\n"
        "PARBAKED_ADMIN_EMAIL=admin@x.com\n"
    )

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

    secret_cmds = [c for c in calls if c[:3] == ["fly", "secrets", "import"]]
    assert len(secret_cmds) == 1, (
        f"all required secrets already in .env — expected a single "
        f"`fly secrets import`; got {len(secret_cmds)}: {secret_cmds}"
    )


def test_wizard_top_up_pulls_from_parbaked_json_when_env_partial(
    tmp_path: Path, monkeypatch
) -> None:
    """Top-up should reuse values from ``.parbaked.json`` (the
    auto-generated dev secrets from local ``parbaked dev`` runs) so
    prod boots with the same secrets the user has been using locally —
    matches the no-.env behaviour pinned by
    ``test_wizard_reuses_parbaked_json_secrets_when_present``.
    """
    import json as _json

    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    # Use a non-mode-influencing key so we exercise password-mode top-up
    # (admin_password also pulled from .parbaked.json).
    (tmp_path / ".env").write_text("PARBAKED_APP_URL=https://myapp.fly.dev\n")
    (tmp_path / ".parbaked.json").write_text(
        _json.dumps(
            {
                "jwt_secret": "dev-jwt-from-local",
                "approval_token_secret": "dev-approval-from-local",
                "admin_password": "dev-admin-from-local",
            }
        )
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

    assert len(stdin_payloads) == 2
    top_up = stdin_payloads[1]
    if isinstance(top_up, bytes):
        top_up = top_up.decode()
    assert "PARBAKED_JWT_SECRET=dev-jwt-from-local" in top_up
    assert "PARBAKED_APPROVAL_TOKEN_SECRET=dev-approval-from-local" in top_up
    assert "PARBAKED_ADMIN_PASSWORD=dev-admin-from-local" in top_up
    # And values never leak into argv.
    for cmd in calls:
        for tok in cmd:
            assert "dev-jwt-from-local" not in tok
            assert "dev-approval-from-local" not in tok
            assert "dev-admin-from-local" not in tok


def test_wizard_does_not_mutate_dotenv_on_disk(tmp_path: Path, monkeypatch) -> None:
    """The top-up writes to fly secrets only — never edits the user's
    ``.env``. A wizard that quietly added generated secrets to .env
    would risk those values being committed to a public repo.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    env_path = tmp_path / ".env"
    original = "PARBAKED_ADMIN_EMAIL=admin@x.com\n"
    env_path.write_text(original)

    def fake_run(cmd, *args, **kwargs):
        # Drain any stdin so the temp file gets cleaned up cleanly.
        stdin = kwargs.get("stdin")
        if stdin is not None and hasattr(stdin, "read"):
            stdin.read()

        class _R:
            returncode = 0
            stdout = "user@example.com"
            stderr = ""

        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)

    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    assert env_path.read_text() == original, (
        ".env on disk was modified by the wizard — must remain "
        "untouched so users don't accidentally commit generated secrets"
    )


def test_parse_env_keys_handles_comments_blanks_and_exports() -> None:
    """``_parse_env_keys`` is deliberately lenient — pins the dialect
    we accept so the missing-key calculation doesn't false-positive on
    common .env quirks.
    """
    payload = (
        "# a comment\n"
        "\n"
        "PARBAKED_JWT_SECRET=value\n"
        "  PARBAKED_ADMIN_EMAIL  =  ops@x.com  \n"
        "export PARBAKED_APPROVAL_TOKEN_SECRET=v2\n"
        "INVALID_NO_EQUALS\n"
        "=stray-leading-equals\n"
    )
    keys = deploy_wizard._parse_env_keys(payload)
    assert "PARBAKED_JWT_SECRET" in keys
    assert "PARBAKED_ADMIN_EMAIL" in keys
    assert "PARBAKED_APPROVAL_TOKEN_SECRET" in keys
    assert "INVALID_NO_EQUALS" not in keys


# -------------------- parbaked new --deploy --------------------


def test_new_with_deploy_runs_wizard(tmp_path: Path, monkeypatch) -> None:
    """``--deploy`` triggers the wizard after scaffolding completes."""
    called = {}

    def fake_run_wizard(app_name, *, open_browser=False, yes=False):
        called["app_name"] = app_name
        called["cwd"] = Path.cwd().name
        called["open_browser"] = open_browser

    monkeypatch.setattr("parbaked.cli.deploy_wizard.run_wizard", fake_run_wizard)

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


def test_new_with_deploy_skip_onboarding_does_not_run_wizard(tmp_path: Path, monkeypatch) -> None:
    """``--deploy --skip-onboarding`` scaffolds only — no wizard."""
    monkeypatch.setattr(
        "parbaked.cli.deploy_wizard.run_wizard",
        lambda *a, **kw: pytest.fail("wizard should not have run"),
    )
    result = runner.invoke(
        cli_app,
        [
            "new",
            "myapp",
            "--parent",
            str(tmp_path),
            "--deploy",
            "--skip-onboarding",
        ],
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "myapp" / "parbaked.toml").exists()


def test_new_without_deploy_does_not_run_wizard(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "parbaked.cli.deploy_wizard.run_wizard",
        lambda *a, **kw: pytest.fail("wizard should not have run"),
    )
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path)])
    assert result.exit_code == 0, result.output


def test_skip_onboarding_without_deploy_is_rejected(tmp_path: Path, monkeypatch) -> None:
    """``--skip-onboarding`` without ``--deploy`` used to silently no-op —
    the flag only suppresses the deploy wizard, which doesn't run without
    ``--deploy`` anyway (#178/3). Validate up front instead so the user
    learns about the mistake immediately.
    """
    monkeypatch.setattr(
        "parbaked.cli.deploy_wizard.run_wizard",
        lambda *a, **kw: pytest.fail("wizard should not have run"),
    )
    result = runner.invoke(
        cli_app,
        ["new", "myapp", "--parent", str(tmp_path), "--skip-onboarding"],
    )
    assert result.exit_code != 0
    # rich/typer wraps the error across lines + injects colour escapes — strip
    # both before checking so the assertion isn't brittle to terminal width or
    # rich-version output style. Replace newlines/escapes with spaces, then
    # collapse runs of whitespace.
    import re

    stripped = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    flattened = re.sub(r"\s+", " ", stripped)
    assert "--skip-onboarding requires --deploy" in flattened
    # Scaffold must not have been created when the args are rejected.
    assert not (tmp_path / "myapp").exists()


# -------------------- parbaked init --------------------


def test_init_runs_wizard_with_suffixed_app_name(tmp_path: Path, monkeypatch) -> None:
    """First ``parbaked init`` derives a ``<sanitised-base>-<5char>`` fly
    app name from ``app_name``. The 5-char suffix is parbaked's
    opinionated answer to fly's global app-name namespace — common
    project names are nearly always taken globally."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    called = {}

    def fake_run_wizard(app_name, *, open_browser=False, yes=False):
        called["app_name"] = app_name

    monkeypatch.setattr("parbaked.cli.deploy_wizard.run_wizard", fake_run_wizard)
    result = runner.invoke(cli_app, ["init"])
    assert result.exit_code == 0, result.output
    assert called["app_name"].startswith("myapp-")
    # 5-char suffix from [a-z0-9].
    suffix = called["app_name"][len("myapp-") :]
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

    def fake_run_wizard(app_name, *, open_browser=False, yes=False):
        called["app_name"] = app_name

    monkeypatch.setattr("parbaked.cli.deploy_wizard.run_wizard", fake_run_wizard)
    result = runner.invoke(cli_app, ["init"])
    assert result.exit_code == 0, result.output
    assert called["app_name"] == "myapp-abcde"


def test_init_errors_without_parbaked_toml(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_app, ["init"])
    assert result.exit_code == 1
    assert "parbaked.toml" in result.output


# -------------------- #284: persist generated secrets locally --------------------


def _strip_ansi_flatten(text: str) -> str:
    """Strip ANSI escapes and collapse runs of whitespace.

    Python 3.11 + rich/typer line-wraps stdout at the captured terminal
    width — the same trick used in
    ``test_skip_onboarding_without_deploy_is_rejected`` keeps assertions
    insensitive to wrap position and colour escapes.
    """
    import re as _re

    no_ansi = _re.sub(r"\x1b\[[0-9;]*m", "", text)
    return _re.sub(r"\s+", " ", no_ansi)


def test_wizard_persists_generated_secrets_to_parbaked_json(tmp_path: Path, monkeypatch) -> None:
    """#284: After the wizard generates+pushes secrets, ``.parbaked.json``
    must exist locally so the operator can read the admin password
    without ``fly ssh``-ing into the live machine. Pre-fix, the wizard
    pushed to fly but left the local box empty-handed.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    stdin_payloads = []

    def fake_run(cmd, *args, **kwargs):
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

    pj = tmp_path / ".parbaked.json"
    assert pj.exists(), (
        "`.parbaked.json` was not written after the wizard generated "
        "and pushed secrets — operator has no way to recover the admin "
        "password without `fly ssh`. See #284."
    )
    stored = json.loads(pj.read_text())
    for key in ("jwt_secret", "approval_token_secret", "admin_password"):
        assert key in stored, f"`.parbaked.json` missing {key!r} after wizard run; stored: {stored}"
        assert stored[key], f"{key} persisted as empty value"

    # Cross-check: the values written to .parbaked.json match the
    # values pushed to fly secrets over stdin. Drift between the two
    # means the operator reads a password that doesn't authenticate.
    pushed = b"".join(p if isinstance(p, bytes) else p.encode() for p in stdin_payloads).decode()
    assert f"PARBAKED_ADMIN_PASSWORD={stored['admin_password']}" in pushed, (
        "admin password persisted to .parbaked.json doesn't match the "
        "value pushed to fly secrets — operator would type the wrong "
        "password into /auth/admin"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits only")
def test_wizard_persisted_secrets_file_is_chmod_600(tmp_path: Path, monkeypatch) -> None:
    """`.parbaked.json` holds production credentials. chmod 600 keeps
    other users on the same box (CI runners, shared dev machines) out.
    Mirrors what ``ParbakedApp._save_secrets`` does for the dev-mode
    file. Windows has no POSIX mode bits — that path emits a warning
    instead (#194), tested separately.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    def fake_run(cmd, *args, **kwargs):
        stdin = kwargs.get("stdin")
        if stdin is not None and hasattr(stdin, "read"):
            stdin.read()

        class _R:
            returncode = 0
            stdout = "user@example.com"
            stderr = ""

        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)
    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    pj = tmp_path / ".parbaked.json"
    mode = pj.stat().st_mode & 0o777
    assert mode == 0o600, (
        f".parbaked.json mode is {oct(mode)} — must be 0o600 so other "
        "users on the box can't read the admin password"
    )


def test_wizard_prints_admin_password_after_persisting(tmp_path: Path, monkeypatch, capsys) -> None:
    """#284 acceptance: the post-push banner echoes the freshly-generated
    admin password so the operator sees it without opening
    ``.parbaked.json``. The printed value must match the one stored on
    disk and the one pushed to fly.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')

    def fake_run(cmd, *args, **kwargs):
        stdin = kwargs.get("stdin")
        if stdin is not None and hasattr(stdin, "read"):
            stdin.read()

        class _R:
            returncode = 0
            stdout = "user@example.com"
            stderr = ""

        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)
    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    pj = tmp_path / ".parbaked.json"
    stored = json.loads(pj.read_text())
    admin_password = stored["admin_password"]

    # rich/typer wraps lines + injects colour escapes — strip both
    # before checking so the assertion isn't brittle to terminal width
    # or rich-version output style (CI gotcha from #178).
    flattened = _strip_ansi_flatten(capsys.readouterr().out)
    assert "Admin password:" in flattened, (
        f"expected the wizard to echo the generated admin password; stdout was:\n{flattened}"
    )
    assert admin_password in flattened, (
        f"the printed admin password should match the value in "
        f".parbaked.json ({admin_password!r}); stdout was:\n{flattened}"
    )


def test_wizard_does_not_overwrite_existing_parbaked_json(tmp_path: Path, monkeypatch) -> None:
    """Idempotency: running the wizard twice (or against a project that's
    already been ``parbaked dev``-ed locally) must NOT mint fresh
    secrets. The second run reads ``.parbaked.json`` and pushes those
    values to fly — same behaviour as the existing
    ``test_wizard_reuses_parbaked_json_secrets_when_present`` test, but
    explicitly asserts the on-disk values survive untouched (no
    re-roll of the admin password between runs).
    """
    import json as _json

    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    original = {
        "jwt_secret": "preexisting-jwt",
        "approval_token_secret": "preexisting-approval",
        "admin_password": "preexisting-admin",
    }
    pj = tmp_path / ".parbaked.json"
    pj.write_text(_json.dumps(original))

    def fake_run(cmd, *args, **kwargs):
        stdin = kwargs.get("stdin")
        if stdin is not None and hasattr(stdin, "read"):
            stdin.read()

        class _R:
            returncode = 0
            stdout = "user@example.com"
            stderr = ""

        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)
    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    after = json.loads(pj.read_text())
    assert after == original, (
        f"`.parbaked.json` was mutated by a wizard run that should "
        f"have been read-only; before={original} after={after}"
    )


def test_wizard_does_not_mirror_env_values_into_parbaked_json(tmp_path: Path, monkeypatch) -> None:
    """When secrets come from ``.env``, the wizard must NOT mirror them
    into ``.parbaked.json``. The user already has the values in
    ``.env``; duplicating them into a second on-disk file makes secret
    rotation a two-step affair and risks an out-of-sync mirror.

    Pre-fix (well, the cautious-fix variant being avoided here): a
    naive "write everything to .parbaked.json" implementation would
    mirror every required secret regardless of source — this test
    pins the contract that only freshly-generated values are
    persisted.
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    (tmp_path / ".env").write_text(
        "PARBAKED_JWT_SECRET=jwt-from-env\n"
        "PARBAKED_APPROVAL_TOKEN_SECRET=approval-from-env\n"
        "PARBAKED_ADMIN_PASSWORD=password-from-env\n"
    )

    def fake_run(cmd, *args, **kwargs):
        stdin = kwargs.get("stdin")
        if stdin is not None and hasattr(stdin, "read"):
            stdin.read()

        class _R:
            returncode = 0
            stdout = "user@example.com"
            stderr = ""

        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)
    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    # No top-up needed → no freshly-generated values → no
    # .parbaked.json write. The user's .env stays authoritative.
    pj = tmp_path / ".parbaked.json"
    assert not pj.exists(), (
        "wizard mirrored .env values into .parbaked.json — duplicates "
        "secrets across two on-disk locations and breaks rotation"
    )


def test_wizard_persists_only_topped_up_secrets_when_env_partial(
    tmp_path: Path, monkeypatch
) -> None:
    """Hybrid case: ``.env`` provides some required secrets, the wizard
    generates the rest. ``.parbaked.json`` ends up holding ONLY the
    generated values — the user's .env-supplied ones stay in .env
    (single source of truth for those).
    """
    monkeypatch.setattr(deploy_wizard.shutil, "which", lambda _: "/x/fly")
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    (tmp_path / ".env").write_text("PARBAKED_JWT_SECRET=jwt-from-env\n")

    def fake_run(cmd, *args, **kwargs):
        stdin = kwargs.get("stdin")
        if stdin is not None and hasattr(stdin, "read"):
            stdin.read()

        class _R:
            returncode = 0
            stdout = "user@example.com"
            stderr = ""

        return _R()

    monkeypatch.setattr(deploy_wizard.subprocess, "run", fake_run)
    with patch("parbaked.cli.ops.deploy"):
        deploy_wizard.run_wizard("myapp")

    pj = tmp_path / ".parbaked.json"
    assert pj.exists()
    stored = json.loads(pj.read_text())
    # Generated values written to .parbaked.json.
    assert "approval_token_secret" in stored
    assert "admin_password" in stored
    # .env-supplied JWT must NOT be mirrored — the user's .env is the
    # source of truth for that one.
    assert "jwt_secret" not in stored, (
        f"jwt_secret came from .env and must not be mirrored into .parbaked.json; stored={stored}"
    )
