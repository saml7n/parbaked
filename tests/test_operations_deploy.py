"""Direct unit tests for :mod:`parbaked.operations.deploy` (#228).

The CLI ``parbaked deploy`` command and the MCP ``tool_deploy`` tool
both wrap :func:`generate_deploy_files` + :func:`run_deploy`. Pre-#228
the MCP tool shelled out to the CLI binary
(``subprocess.run(["parbaked", "deploy"])``) — these tests pin the
shared Python entry points so the two surfaces can't drift again.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from parbaked.config import ParbakedConfig
from parbaked.operations import deploy as deploy_op


def _kernel_project(tmp_path: Path) -> None:
    """Drop a minimal parbaked project under ``tmp_path``."""
    (tmp_path / "parbaked.toml").write_text('app_name = "demo"\n')
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        '{"fly_app_name": "demo-abcde",'
        ' "first_deploy_at": "2026-05-18T00:00:00+00:00"}\n'
    )


def test_generate_deploy_files_writes_dockerfile_and_fly_toml(
    tmp_path: Path, monkeypatch
) -> None:
    """The core artifact-rendering path: a Dockerfile + fly.toml land in
    ``.parbaked/build/`` driven by ``parbaked.toml``."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    # ensure_volume shells out to ``fly volumes`` — stub it so we don't
    # depend on flyctl being on PATH inside the test environment.
    monkeypatch.setattr(
        "parbaked.operations.deploy.ensure_volume", lambda _config: True
    )
    config = ParbakedConfig()

    files = deploy_op.generate_deploy_files(config)

    assert files.dockerfile.exists()
    assert files.fly_toml.exists()
    assert files.dockerfile.name == "Dockerfile"
    assert files.fly_toml.name == "fly.toml"
    # ``volume_ready`` reflects the ``ensure_volume`` return value so
    # callers can render a "✓ volume ready" banner conditionally.
    assert files.volume_ready is True


def test_generate_deploy_files_writes_dockerignore_at_cwd(
    tmp_path: Path, monkeypatch
) -> None:
    """``.dockerignore`` MUST land at the build-context root (CWD), NOT
    inside ``.parbaked/build/`` — Docker reads it from the context root.
    Lifted from #248's regression."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.setattr(
        "parbaked.operations.deploy.ensure_volume", lambda _config: True
    )
    config = ParbakedConfig()

    files = deploy_op.generate_deploy_files(config)

    assert files.dockerignore == Path(".dockerignore")
    assert files.dockerignore_updated is True
    assert (tmp_path / ".dockerignore").exists()
    # Must NOT have been written inside the build dir.
    assert not (tmp_path / ".parbaked" / "build" / ".dockerignore").exists()


def test_generate_deploy_files_overwrites_stale_dockerignore(
    tmp_path: Path, monkeypatch
) -> None:
    """#888: pre-#248-era projects carry a ``.dockerignore`` missing
    the ``.venv/`` line. ``parbaked deploy`` MUST regenerate it on
    every deploy (same contract as Dockerfile + fly.toml) so the
    upgrade path doesn't silently boot-loop the container.

    Headline regression test: a stale ``.dockerignore`` shaped like
    fairshare's pre-v1.4 file gets fixed in place.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    # Pre-#248-era file: no ``.venv/`` line — exactly the fairshare
    # upgrade-path footgun.
    (tmp_path / ".dockerignore").write_text(
        "__pycache__/\n*.pyc\n.git/\nserver/.venv/\n"
    )
    monkeypatch.setattr(
        "parbaked.operations.deploy.ensure_volume", lambda _config: True
    )
    config = ParbakedConfig()

    files = deploy_op.generate_deploy_files(config)

    assert files.dockerignore_updated is True, (
        "stale .dockerignore must be regenerated — leaving it in place "
        "is the #888 prod regression"
    )
    body = (tmp_path / ".dockerignore").read_text()
    assert ".venv/" in body, (
        "regenerated .dockerignore MUST include .venv/ — without it the "
        "host's .venv/ COPYs into the container and clobbers the freshly-"
        "built Linux .venv/bin/uvicorn (#888 root cause)"
    )
    # And the stale "server/.venv/" pattern is gone — the new template
    # supersedes whatever was there.
    assert "server/.venv/" not in body


def test_generate_deploy_files_dockerignore_idempotent_when_current(
    tmp_path: Path, monkeypatch
) -> None:
    """#888: a second ``parbaked deploy`` against a project that already
    has the managed ``.dockerignore`` is a no-op for that file — no
    mtime churn, no rewrite, no spurious ``git status`` diff. Devs
    run ``parbaked deploy`` multiple times per session and each call
    must not dirty the working tree.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.setattr(
        "parbaked.operations.deploy.ensure_volume", lambda _config: True
    )
    config = ParbakedConfig()

    # First deploy: writes the managed file.
    files_first = deploy_op.generate_deploy_files(config)
    assert files_first.dockerignore_updated is True

    import os
    mtime_after_first = os.stat(tmp_path / ".dockerignore").st_mtime

    # Second deploy: bytes already match → no write, idempotent.
    files_second = deploy_op.generate_deploy_files(config)
    assert files_second.dockerignore_updated is False, (
        "second deploy on an up-to-date .dockerignore must be a no-op"
    )
    assert os.stat(tmp_path / ".dockerignore").st_mtime == mtime_after_first, (
        "idempotent path must skip the write so the mtime doesn't change "
        "and `git status` stays quiet"
    )


def test_run_deploy_skips_dockerignore_when_user_owns_deploy_files(
    tmp_path: Path, monkeypatch
) -> None:
    """#888 escape hatch: an operator who wants to keep a hand-crafted
    ``.dockerignore`` keeps a hand-written ``Dockerfile`` (or
    ``fly.toml``) at project root too. ``user_owns_deploy_files()``
    short-circuits ``run_deploy`` before ``generate_deploy_files`` is
    ever called — so the user's ``.dockerignore`` stays untouched
    across deploys.

    This is the same eject-style escape ``Dockerfile`` + ``fly.toml``
    use today. Operators don't lose their customisations; they just
    take ownership of the whole build surface.
    """
    monkeypatch.chdir(tmp_path)
    # User-owned Dockerfile at project root: parbaked steps out of the way.
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\n")
    user_dockerignore = "# my hand-crafted ignore list\nfoo/\nbar/\n"
    (tmp_path / ".dockerignore").write_text(user_dockerignore)

    def fake_run(cmd, *args, **kwargs):
        class _R:
            returncode = 0
        return _R()

    monkeypatch.setattr(subprocess, "run", fake_run)

    # No frontend preflight needed; bare-Config short-circuit is fine.
    rc = deploy_op.run_deploy(
        ParbakedConfig.model_construct(),
        skip_frontend_preflight=True,
    )

    assert rc == 0
    # The user's .dockerignore is byte-for-byte preserved — parbaked
    # never touches the project root once the user owns the deploy
    # files.
    assert (tmp_path / ".dockerignore").read_text() == user_dockerignore, (
        "user-owned deploy projects (hand-written Dockerfile at root) "
        "must keep their own .dockerignore untouched — this is the "
        "#888 escape hatch"
    )


def test_generate_deploy_files_propagates_value_error(
    tmp_path: Path, monkeypatch
) -> None:
    """``frontend.source_dir = "../web"`` historically raised
    ``ValueError`` at the deploy-generation layer (#121). Post-#603 the
    config-load validator catches the ``..`` segment one layer earlier:
    ``ParbakedConfig()`` itself fails. The CLI/MCP surfaces still see a
    ``ValueError`` (Pydantic's ``ValidationError`` is a ``ValueError``
    subclass via ``ParbakedConfigError``'s chain) so their rendering
    logic still applies — the failure just surfaces sooner."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "demo"\n[frontend]\nsource_dir = "../web"\n'
    )

    with pytest.raises(ValueError):
        ParbakedConfig()


def test_run_deploy_invokes_fly_with_generated_paths(
    tmp_path: Path, monkeypatch
) -> None:
    """The whole point of the refactor (#228): :func:`run_deploy` calls
    ``fly deploy --config ... --dockerfile ...`` directly. No shell-out
    to the ``parbaked`` binary — that was the smell.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.setattr(
        "parbaked.operations.deploy.ensure_volume", lambda _config: True
    )
    captured: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        captured.append(list(cmd))

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    config = ParbakedConfig()

    rc = deploy_op.run_deploy(config)

    assert rc == 0
    assert len(captured) == 1
    cmd = captured[0]
    assert cmd[:2] == ["fly", "deploy"]
    assert "--config" in cmd
    assert "--dockerfile" in cmd
    # And critically: we are NOT shelling out to the parbaked binary.
    # That was the canary smell #228 closed (mcp/server.py:475).
    assert "parbaked" not in cmd


def test_run_deploy_returns_nonzero_exit_code(
    tmp_path: Path, monkeypatch
) -> None:
    """A non-zero return from ``fly deploy`` propagates as the operation's
    return value — :func:`run_deploy` doesn't raise. The surface decides
    how to render it (typer.Exit / MCP error dict)."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.setattr(
        "parbaked.operations.deploy.ensure_volume", lambda _config: True
    )

    def fake_run(cmd, *args, **kwargs):
        class _R:
            returncode = 17

        return _R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    config = ParbakedConfig()

    rc = deploy_op.run_deploy(config)
    assert rc == 17


def test_run_deploy_defers_to_user_owned_dockerfile_at_project_root(
    tmp_path: Path, monkeypatch
) -> None:
    """#228 Devin: if the user has a hand-written ``Dockerfile`` or
    ``fly.toml`` at the project root (v0.7 projects, post-eject setups),
    ``run_deploy`` MUST defer to them and call plain ``fly deploy`` —
    no ``--config`` / ``--dockerfile`` flags, no regenerated files.

    Pre-fix, the MCP path silently overwrote the user's deploy files
    while the CLI honoured them, since the CLI did the dispatch itself
    and the MCP shelled to the CLI binary. Centralising the dispatch in
    the operation closes the drift.
    """
    monkeypatch.chdir(tmp_path)
    # User-owned Dockerfile + fly.toml at project root — no parbaked.toml needed.
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\n")
    (tmp_path / "fly.toml").write_text('app = "myapp"\n')

    captured: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        captured.append(list(cmd))

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    # Don't construct ParbakedConfig — we never reach generate_deploy_files
    # on the user-owned path. A bare object suffices to exercise the dispatch.
    rc = deploy_op.run_deploy(ParbakedConfig.model_construct())

    assert rc == 0
    assert captured == [["fly", "deploy"]], (
        f"run_deploy must call plain `fly deploy` when the user owns "
        f"the deploy files at project root — saw: {captured}"
    )
    # And critically: no .parbaked/build/ generated under user-owned mode.
    assert not (tmp_path / ".parbaked" / "build").exists()
