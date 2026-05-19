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

    assert files.dockerignore_written == Path(".dockerignore")
    assert (tmp_path / ".dockerignore").exists()
    # Must NOT have been written inside the build dir.
    assert not (tmp_path / ".parbaked" / "build" / ".dockerignore").exists()


def test_generate_deploy_files_leaves_user_dockerignore_alone(
    tmp_path: Path, monkeypatch
) -> None:
    """If the user has hand-written a ``.dockerignore``, we don't
    clobber it — ``dockerignore_written`` is ``None`` so the surface
    can suppress its "Generated .dockerignore" banner."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    (tmp_path / ".dockerignore").write_text("# user-owned\n")
    original = (tmp_path / ".dockerignore").read_text()
    monkeypatch.setattr(
        "parbaked.operations.deploy.ensure_volume", lambda _config: True
    )
    config = ParbakedConfig()

    files = deploy_op.generate_deploy_files(config)

    assert files.dockerignore_written is None
    assert (tmp_path / ".dockerignore").read_text() == original


def test_generate_deploy_files_propagates_value_error(
    tmp_path: Path, monkeypatch
) -> None:
    """``frontend.source_dir`` outside the project root raises
    ``ValueError`` (#121); the operation must let it propagate so the
    surface (CLI / MCP) can decide how to render it."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "demo"\n[frontend]\nsource_dir = "../web"\n'
    )
    config = ParbakedConfig()

    with pytest.raises(ValueError, match="outside the project root"):
        deploy_op.generate_deploy_files(config)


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
