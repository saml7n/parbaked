"""Regression tests for the ``parbaked-mcp`` console script alias (#962)."""

from __future__ import annotations

import importlib.metadata as importlib_metadata
import json
import os
import queue
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

import pytest

import parbaked
from parbaked.mcp import server as mcp_server

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = REPO_ROOT / "pyproject.toml"
README_MD = REPO_ROOT / "README.md"
AGENTS_MD = REPO_ROOT / "AGENTS.md"


def _venv_script(name: str) -> Path:
    """Locate a console script installed alongside the active Python executable."""
    # Do not call ``.resolve()`` on ``sys.executable``: in a venv the Python binary
    # is often a symlink to the base interpreter, whereas console scripts live next
    # to the symlink itself (e.g. ``.venv/bin/parbaked-mcp``).
    scripts_dir = Path(sys.executable).parent
    candidates = [scripts_dir / name]
    if sys.platform == "win32":
        candidates.insert(0, scripts_dir / f"{name}.exe")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    pytest.fail(f"Expected console script {name!r} in {scripts_dir}")


def _run_mcp_stdio_handshake(
    cmd: list[str],
    cwd: Path,
    *,
    env_overrides: dict[str, str] | None = None,
    client_name: str = "pytest",
) -> tuple[dict, dict]:
    """Run an MCP server over stdio, perform initialize + tools/list, and return both responses."""
    env = dict(os.environ)
    if env_overrides:
        env.update(env_overrides)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    stdout_lines: queue.Queue[str | None] = queue.Queue()
    stderr_chunks: list[str] = []

    def _drain_stdout() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            stdout_lines.put(line)
        stdout_lines.put(None)

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        stderr_chunks.append(proc.stderr.read())

    reader = threading.Thread(target=_drain_stdout, daemon=True)
    stderr_reader = threading.Thread(target=_drain_stderr, daemon=True)
    reader.start()
    stderr_reader.start()

    def _read_response(expected_id: int) -> dict:
        while True:
            try:
                line = stdout_lines.get(timeout=20)
            except queue.Empty:
                pytest.fail(f"Timed out waiting for JSON-RPC id={expected_id} from {cmd!r}")
            if line is None:
                pytest.fail(f"EOF on stdout before JSON-RPC id={expected_id} from {cmd!r}")
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError as exc:
                pytest.fail(
                    f"Non-JSON output leaked onto stdout from {cmd!r}: {stripped!r} ({exc})"
                )
            assert msg.get("jsonrpc") == "2.0", f"Unexpected non-JSON-RPC message: {msg!r}"
            if msg.get("id") == expected_id:
                return msg

    try:
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": client_name, "version": "0.0.0"},
            },
        }
        proc.stdin.write(json.dumps(init_req, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        init_resp = _read_response(1)

        initialized_notif = {
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        }
        tools_req = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {},
        }
        proc.stdin.write(json.dumps(initialized_notif) + "\n")
        proc.stdin.write(json.dumps(tools_req) + "\n")
        proc.stdin.flush()
        tools_resp = _read_response(2)

        proc.stdin.close()
        returncode = proc.wait(timeout=15)
        reader.join(timeout=2)
        stderr_reader.join(timeout=2)
        stderr_out = "".join(stderr_chunks)
        assert returncode == 0, f"Command {cmd!r} exited {returncode}.\nstderr:\n{stderr_out}"

        while True:
            try:
                trailing = stdout_lines.get_nowait()
            except queue.Empty:
                break
            if trailing is None:
                break
            stripped = trailing.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError as exc:
                pytest.fail(
                    f"Non-JSON output leaked onto stdout on shutdown from {cmd!r}: "
                    f"{stripped!r} ({exc})"
                )
            assert msg.get("jsonrpc") == "2.0", (
                f"Unexpected non-JSON-RPC message on shutdown: {msg!r}"
            )
        return init_resp, tools_resp
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        reader.join(timeout=2)
        stderr_reader.join(timeout=2)


def test_pyproject_declares_parbaked_mcp_console_script() -> None:
    """``pyproject.toml`` must expose ``parbaked-mcp`` while keeping ``parbaked`` intact."""
    scripts = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["scripts"]
    assert scripts["parbaked"] == "parbaked.cli.main:cli_entry"
    assert scripts["parbaked-mcp"] == "parbaked.mcp.server:run"


def test_installed_console_scripts_metadata_registers_parbaked_mcp() -> None:
    """Installed distribution metadata must expose ``parbaked-mcp`` resolving to ``run``."""
    eps = {
        ep.name: ep
        for ep in importlib_metadata.entry_points(group="console_scripts")
        if ep.name in {"parbaked", "parbaked-mcp"}
    }
    assert "parbaked" in eps
    assert eps["parbaked"].value == "parbaked.cli.main:cli_entry"
    assert "parbaked-mcp" in eps
    assert eps["parbaked-mcp"].value == "parbaked.mcp.server:run"
    assert eps["parbaked-mcp"].load() is mcp_server.run


def test_parbaked_mcp_stdio_handshake_in_empty_directory(tmp_path: Path) -> None:
    """``parbaked-mcp`` with no args must start the MCP stdio server cleanly in an empty dir."""
    script = _venv_script("parbaked-mcp")

    init_resp, tools_resp = _run_mcp_stdio_handshake([str(script)], cwd=tmp_path)

    assert "error" not in init_resp, init_resp
    server_info = init_resp["result"]["serverInfo"]
    assert server_info["name"] == "parbaked"
    assert server_info["version"] == parbaked.__version__

    assert "error" not in tools_resp, tools_resp
    tool_names = {tool["name"] for tool in tools_resp["result"]["tools"]}
    assert tool_names == set(mcp_server.TOOLS.keys())


def test_parbaked_mcp_stdio_handshake_under_ascii_io_encoding(tmp_path: Path) -> None:
    """``parbaked-mcp`` must reconfigure ASCII stdio to UTF-8 so Unicode tool descriptions work."""
    script = _venv_script("parbaked-mcp")
    overrides = {
        "PYTHONIOENCODING": "ascii",
        "PYTHONUTF8": "0",
    }
    if sys.platform != "win32":
        overrides["LC_ALL"] = "C"

    init_resp, tools_resp = _run_mcp_stdio_handshake(
        [str(script)], cwd=tmp_path, env_overrides=overrides, client_name="pytest-café"
    )

    assert "error" not in init_resp, init_resp
    assert init_resp["result"]["serverInfo"]["name"] == "parbaked"
    assert "error" not in tools_resp, tools_resp
    tool_names = {tool["name"] for tool in tools_resp["result"]["tools"]}
    assert tool_names == set(mcp_server.TOOLS.keys())


def test_parbaked_mcp_matches_parbaked_mcp_subcommand(tmp_path: Path) -> None:
    """``parbaked-mcp`` and ``parbaked mcp`` must advertise identical serverInfo and tools."""
    alias_script = _venv_script("parbaked-mcp")
    cli_script = _venv_script("parbaked")

    alias_init, alias_tools = _run_mcp_stdio_handshake([str(alias_script)], cwd=tmp_path)
    cli_init, cli_tools = _run_mcp_stdio_handshake([str(cli_script), "mcp"], cwd=tmp_path)

    assert alias_init["result"]["serverInfo"] == cli_init["result"]["serverInfo"]
    alias_names = {tool["name"] for tool in alias_tools["result"]["tools"]}
    cli_names = {tool["name"] for tool in cli_tools["result"]["tools"]}
    assert alias_names == cli_names == set(mcp_server.TOOLS.keys())


def test_docs_document_both_mcp_invocation_styles() -> None:
    """README.md and AGENTS.md must document both ``parbaked-mcp`` and ``parbaked mcp``."""
    readme = README_MD.read_text(encoding="utf-8")
    agents = AGENTS_MD.read_text(encoding="utf-8")

    assert "parbaked mcp" in readme
    assert "parbaked-mcp" in readme
    assert "parbaked mcp" in agents
    assert "parbaked-mcp" in agents


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_parbaked_mcp_help_flag_prints_usage_and_exits_zero(tmp_path: Path, flag: str) -> None:
    """``parbaked-mcp --help`` / ``-h`` must print usage and exit 0 like ``parbaked mcp``."""
    script = _venv_script("parbaked-mcp")
    result = subprocess.run(
        [str(script), flag],
        cwd=tmp_path,
        input="",
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0
    assert "parbaked-mcp" in result.stdout
    assert "usage:" in result.stdout.lower()


@pytest.mark.parametrize(
    "args",
    [["--bogus"], ["--version"], ["unexpected-arg"], ["--hel"], ["--bogus", "--help"]],
)
def test_parbaked_mcp_unknown_args_exit_two_matching_parbaked_mcp(
    tmp_path: Path, args: list[str]
) -> None:
    """``parbaked-mcp`` must reject unknown flags/args with exit code 2 like ``parbaked mcp``."""
    alias_script = _venv_script("parbaked-mcp")
    cli_script = _venv_script("parbaked")

    alias_res = subprocess.run(
        [str(alias_script), *args],
        cwd=tmp_path,
        input="",
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    cli_res = subprocess.run(
        [str(cli_script), "mcp", *args],
        cwd=tmp_path,
        input="",
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert alias_res.returncode == 2
    assert cli_res.returncode == 2
    assert alias_res.stderr.strip() != ""
    assert alias_res.stdout == ""
