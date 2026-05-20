"""Tests for the frontend pre-flight that runs before ``fly deploy`` (#407).

Pre-#407 ``parbaked deploy`` only ran ``npm run build`` inside the fly
Docker stage — a TS error or a missing-bundle ``web/index.html``
reference surfaced 30-60s into the upload, after the docker context had
been shipped. The pre-flight runs the build LOCALLY first so failures
land in ~5s.

Test surface:

- broken build → exit non-zero, fly never invoked
- passing build → preflight runs, then fly is invoked
- no ``web/`` → preflight skipped, deploy proceeds as today
- ``--skip-frontend-preflight`` → bypass even when web/ exists
- dist/ newer than sources → idempotent short-circuit

All tests follow the ``tests/test_cli_ops.py`` patching pattern:
``patch("parbaked.cli.ops.subprocess.run", side_effect=...)`` for both
the npm call (preflight) and the fly call (deploy itself) — they share
the same ``subprocess`` import in ``ops.py``.
"""

from __future__ import annotations

import json
import time
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from parbaked.cli.main import app


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def _scaffold_onboarded_project(tmp_path, *, with_frontend: bool = True) -> None:
    """Write the minimal files ``parbaked deploy`` needs to reach the
    fly-invocation path: a ``parbaked.toml`` + the ``.parbaked/deploy.json``
    wizard cache that ``_require_onboarded`` checks.

    When ``with_frontend`` is True, also adds a ``[frontend]`` block
    pointing at ``web/`` so the preflight has something to act on.
    """
    toml_body = 'app_name = "demo"\n'
    if with_frontend:
        toml_body += "\n[frontend]\nsource_dir = \"web\"\n"
    (tmp_path / "parbaked.toml").write_text(toml_body)
    (tmp_path / ".parbaked").mkdir(exist_ok=True)
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        json.dumps({"fly_app_name": "demo-abcde"})
    )


def _make_web_dir(tmp_path, *, scripts: dict[str, str] | None = None) -> None:
    """Create a ``web/`` dir with a ``package.json`` declaring scripts.

    Defaults to a passing ``build`` script so the preflight green-paths
    in tests that don't care about the build outcome.
    """
    web = tmp_path / "web"
    web.mkdir(exist_ok=True)
    pkg = {"name": "demo-frontend", "scripts": scripts or {"build": "true"}}
    (web / "package.json").write_text(json.dumps(pkg))
    # An index.html so the source tree has something the runtime
    # would serve — not required for the preflight test but matches
    # the realistic project shape.
    (web / "index.html").write_text("<!doctype html><html></html>\n")


# -------------------------------------------------------------------- broken build


def test_deploy_preflight_broken_build_blocks_fly(runner, tmp_path, monkeypatch) -> None:
    """A failing ``npm run build`` exits non-zero with a friendly error
    and ``fly`` is never invoked — the whole point of the preflight is
    catching this before the 30-60s Docker upload (#407)."""
    monkeypatch.chdir(tmp_path)
    _scaffold_onboarded_project(tmp_path, with_frontend=True)
    _make_web_dir(tmp_path)

    captured: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        captured.append(list(cmd))

        class _R:
            # Build fails (rc 1) when it's the npm preflight; anything
            # else (the fly invocation, which must never happen)
            # would short-circuit to 0 — but we assert below that fly
            # never makes it into ``captured`` at all.
            returncode = 1 if list(cmd)[:2] == ["npm", "run"] else 0
            stdout = ""
            stderr = ""

        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/x/bin"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["deploy"])

    assert result.exit_code != 0, result.output
    # Friendly error pointing at the preflight, not a raw traceback.
    assert "frontend build failed" in result.output.lower()
    assert "Traceback" not in result.output
    # npm WAS invoked (the preflight ran)…
    npm_calls = [c for c in captured if c[:2] == ["npm", "run"]]
    assert len(npm_calls) == 1
    assert npm_calls[0] == ["npm", "run", "build"]
    # …and fly was NEVER invoked. That's the cost-savings the issue is
    # about — no docker context upload, no fly compute spent.
    fly_calls = [c for c in captured if c[:1] == ["fly"]]
    assert fly_calls == []


# -------------------------------------------------------------------- passing build


def test_deploy_preflight_passing_build_proceeds_to_fly(
    runner, tmp_path, monkeypatch
) -> None:
    """A passing build → preflight runs, fly deploy gets invoked after."""
    monkeypatch.chdir(tmp_path)
    _scaffold_onboarded_project(tmp_path, with_frontend=True)
    _make_web_dir(tmp_path)

    captured: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        captured.append(list(cmd))

        class _R:
            returncode = 0
            # ``ensure_volume`` parses stdout as JSON — give it an
            # empty list so the "no existing volume" path falls
            # through to create, and the create gets the 0 above.
            stdout = "[]"
            stderr = ""

        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/x/bin"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run), \
         patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["deploy"])

    assert result.exit_code == 0, result.output
    # Ordering: npm must have been called BEFORE fly deploy. The
    # preflight is meaningless if it lands after the docker upload.
    npm_idx = next(
        (i for i, c in enumerate(captured) if c[:2] == ["npm", "run"]),
        None,
    )
    fly_deploy_idx = next(
        (i for i, c in enumerate(captured) if c[:2] == ["fly", "deploy"]),
        None,
    )
    assert npm_idx is not None, f"npm never invoked; captured={captured}"
    assert fly_deploy_idx is not None, f"fly deploy never invoked; captured={captured}"
    assert npm_idx < fly_deploy_idx, (
        f"npm pre-flight must run BEFORE fly deploy; got order {captured}"
    )


# -------------------------------------------------------------------- no web/


def test_deploy_no_web_dir_skips_preflight(runner, tmp_path, monkeypatch) -> None:
    """Pure-backend project (no ``web/`` dir) → preflight skipped, deploy
    proceeds as today. The runtime's SPA fallback already gates on
    ``web/index.html``, so backend-only is a first-class shape."""
    monkeypatch.chdir(tmp_path)
    # NB: with_frontend=False — no [frontend] block in parbaked.toml.
    _scaffold_onboarded_project(tmp_path, with_frontend=False)
    # And no web/ dir on disk.
    assert not (tmp_path / "web").exists()

    captured: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        captured.append(list(cmd))

        class _R:
            returncode = 0
            stdout = "[]"
            stderr = ""

        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/x/bin"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run), \
         patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["deploy"])

    assert result.exit_code == 0, result.output
    # npm must NOT have been invoked — no frontend, no preflight.
    npm_calls = [c for c in captured if c[:1] == ["npm"]]
    assert npm_calls == []
    # fly deploy was invoked, same as the pre-#407 behaviour.
    fly_deploy_calls = [c for c in captured if c[:2] == ["fly", "deploy"]]
    assert len(fly_deploy_calls) == 1


def test_deploy_frontend_block_but_no_package_json_skips_preflight(
    runner, tmp_path, monkeypatch
) -> None:
    """``[frontend]`` block + ``web/`` dir but no ``package.json`` → static-
    only frontend (vanilla HTML). No Node build step to run; the runtime
    serves ``source_dir`` as-is. Preflight short-circuits."""
    monkeypatch.chdir(tmp_path)
    _scaffold_onboarded_project(tmp_path, with_frontend=True)
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html><html></html>\n")
    # No package.json — this is the "vanilla HTML" shape.

    captured: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        captured.append(list(cmd))

        class _R:
            returncode = 0
            stdout = "[]"
            stderr = ""

        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/x/bin"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run), \
         patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["deploy"])

    assert result.exit_code == 0, result.output
    npm_calls = [c for c in captured if c[:1] == ["npm"]]
    assert npm_calls == []
    fly_deploy_calls = [c for c in captured if c[:2] == ["fly", "deploy"]]
    assert len(fly_deploy_calls) == 1


# -------------------------------------------------------------------- bypass flag


def test_deploy_skip_frontend_preflight_bypasses_npm(
    runner, tmp_path, monkeypatch
) -> None:
    """``--skip-frontend-preflight`` MUST bypass the preflight even when
    a frontend is configured. Use case: you built ``web/dist`` on
    another machine (CI, separate build box) and just want the upload."""
    monkeypatch.chdir(tmp_path)
    _scaffold_onboarded_project(tmp_path, with_frontend=True)
    # Even with a passing build script in place, npm must NOT be invoked
    # when --skip-frontend-preflight is passed.
    _make_web_dir(tmp_path)

    captured: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        captured.append(list(cmd))

        class _R:
            returncode = 0
            stdout = "[]"
            stderr = ""

        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/x/bin"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run), \
         patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["deploy", "--skip-frontend-preflight"])

    assert result.exit_code == 0, result.output
    npm_calls = [c for c in captured if c[:1] == ["npm"]]
    assert npm_calls == [], (
        "--skip-frontend-preflight must bypass npm; "
        f"got captured={captured}"
    )
    fly_deploy_calls = [c for c in captured if c[:2] == ["fly", "deploy"]]
    assert len(fly_deploy_calls) == 1


# -------------------------------------------------------------------- idempotency


def test_deploy_preflight_skips_when_dist_newer_than_sources(
    runner, tmp_path, monkeypatch
) -> None:
    """Idempotency: if ``web/dist/`` is newer than every source file,
    the preflight short-circuits — the operator just ran the build and
    re-running adds ~5s of pointless overhead."""
    monkeypatch.chdir(tmp_path)
    _scaffold_onboarded_project(tmp_path, with_frontend=True)
    _make_web_dir(tmp_path)
    # Build a dist/ tree where the newest mtime is strictly later than
    # any source file. Use sleep with a small delta to make the
    # timestamp comparison robust across filesystem precision (HFS+,
    # ext4, APFS all give us at least 1s resolution).
    dist = tmp_path / "web" / "dist"
    dist.mkdir()
    # Sources first (older).
    (tmp_path / "web" / "index.html").write_text("<!doctype html>\n")
    (tmp_path / "web" / "package.json").write_text(
        json.dumps({"name": "demo-frontend", "scripts": {"build": "true"}})
    )
    time.sleep(1.1)
    # Then the dist output (newer).
    (dist / "index.html").write_text("<!doctype html>\n")
    (dist / "main.js").write_text("console.log('hi');\n")

    captured: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        captured.append(list(cmd))

        class _R:
            returncode = 0
            stdout = "[]"
            stderr = ""

        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/x/bin"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run), \
         patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["deploy"])

    assert result.exit_code == 0, result.output
    # npm must NOT have been called — the cache check short-circuited.
    npm_calls = [c for c in captured if c[:1] == ["npm"]]
    assert npm_calls == [], (
        "dist/ newer than sources → preflight must short-circuit; "
        f"got captured={captured}"
    )
    # fly deploy still ran.
    fly_deploy_calls = [c for c in captured if c[:2] == ["fly", "deploy"]]
    assert len(fly_deploy_calls) == 1


def test_deploy_preflight_runs_when_sources_newer_than_dist(
    runner, tmp_path, monkeypatch
) -> None:
    """Inverse of the idempotency case: if a source file is newer than
    the build output, the preflight MUST run — the dist is stale and
    the in-container build would have rebuilt it anyway."""
    monkeypatch.chdir(tmp_path)
    _scaffold_onboarded_project(tmp_path, with_frontend=True)
    web = tmp_path / "web"
    web.mkdir()
    dist = web / "dist"
    dist.mkdir()
    # Old dist first.
    (dist / "main.js").write_text("// old\n")
    (web / "package.json").write_text(
        json.dumps({"name": "demo-frontend", "scripts": {"build": "true"}})
    )
    time.sleep(1.1)
    # Then a NEWER source touch — the dist is now stale.
    (web / "index.html").write_text("<!doctype html><!-- edited -->\n")

    captured: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        captured.append(list(cmd))

        class _R:
            returncode = 0
            stdout = "[]"
            stderr = ""

        return _R()

    with patch("parbaked.cli.ops.shutil.which", return_value="/x/bin"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run), \
         patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=fake_run):
        result = runner.invoke(app, ["deploy"])

    assert result.exit_code == 0, result.output
    # Preflight MUST have run — the dist was stale.
    npm_calls = [c for c in captured if c[:1] == ["npm"]]
    assert len(npm_calls) == 1, (
        "stale dist must trigger preflight; "
        f"got captured={captured}"
    )
    assert npm_calls[0] == ["npm", "run", "build"]


# -------------------------------------------------------------------- help text


def test_deploy_help_documents_skip_flag(runner) -> None:
    """The new ``--skip-frontend-preflight`` flag must appear in
    ``parbaked deploy --help`` so the operator can discover it without
    reading source / changelog (#407)."""
    import re

    result = runner.invoke(app, ["deploy", "--help"])
    assert result.exit_code == 0
    # Typer + rich wrap option help across multiple lines AND inject
    # ANSI colour codes between option-name fragments (the long
    # ``--skip-frontend-preflight`` renders as ``--skip\x1b[...]-frontend-preflight``
    # so a naive substring match fails on coloured runners — verified
    # on CI 3.12). Strip ANSI escapes + collapse whitespace before the
    # substring search so the assertion is wrap-and-colour-agnostic.
    stripped = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", result.output)
    flat = " ".join(stripped.split())
    assert "--skip-frontend-preflight" in flat, flat
