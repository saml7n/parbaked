"""Tests for the cross-platform ops commands (parbaked dev / tunnel / deploy / logs / secrets).

These commands shell out — we patch ``shutil.which`` and ``subprocess.run`` to
keep tests hermetic. The focus is: correct argv built, friendly errors when a
binary is missing, ``--env-file`` plumbed through to ``fly secrets import``.
"""

from __future__ import annotations

import json
import re
import socket as _stdlib_socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from parbaked.cli.main import app

# Snapshot the real ``socket.socket`` class at module import time —
# BEFORE the autouse ``_port_always_free_by_default`` fixture patches
# it to a stub for the dev-port pre-flight tests. The #508 end-to-end
# tests below need to bind a real loopback listener to exercise the
# REAL ``parbaked._net.port_in_use`` probe end-to-end; the stub
# doesn't support ``bind`` / ``listen`` / ``__enter__``.
_REAL_SOCKET_CLS = _stdlib_socket.socket

# Typer/Rich injects ANSI styling that can split short tokens like "--port"
# (the two hyphens get coloured separately, putting an escape in the middle).
# Strip it before substring-asserting against help text.
_ANSI = re.compile(r"\x1b\[[0-9;]*[mK]")


def _plain(text: str) -> str:
    return _ANSI.sub("", text)


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture(autouse=True)
def _isolate_os_environ():
    """Snapshot ``os.environ`` and restore it after each test.

    ``parbaked dev`` now seeds ``os.environ`` from ``.env`` before
    exec-ing uvicorn (#408) so consumer routes that read
    ``os.environ`` at import time (the documented @webhook pattern)
    see ``.env`` values. Without this fixture, a test that writes
    ``WEBHOOK_SECRET=...`` to a tmp ``.env`` leaks that key into
    ``os.environ`` for every subsequent test — and the next test that
    happens to read ``os.environ`` sees stale tmp-fixture values.
    Snapshot the dict's items and replace them on teardown so each
    test sees the parent process's env, not the previous test's
    side-effects.

    Equivalent to ``monkeypatch.setenv`` cross-test cleanup, but
    monkeypatch only tracks values IT set — values inserted by the
    code under test go undetected. So we restore from a full snapshot.
    """
    import os as _os

    snapshot = dict(_os.environ)
    try:
        yield
    finally:
        # Replace in place rather than reassign — child code may hold
        # references to the actual ``os.environ`` ``os._Environ`` object.
        for key in list(_os.environ.keys()):
            if key not in snapshot:
                del _os.environ[key]
        for key, value in snapshot.items():
            if _os.environ.get(key) != value:
                _os.environ[key] = value


# -------------------- top-level wiring --------------------


def test_top_level_help_lists_new_commands(runner) -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    out = _plain(result.stdout)
    # ``secrets`` is now ``push-secrets`` (#150). Old alias is hidden.
    for cmd in ("dev", "tunnel", "deploy", "logs", "push-secrets"):
        assert cmd in out


def test_help_command_order(runner) -> None:
    """#150: top-level verbs render in user-journey order — ``new``
    first, then dev / init / logs / push-secrets / tunnel / destroy /
    eject / status, then mcp / version. Typer respects definition order
    for ``@app.command``-registered functions.

    Note: Typer always renders ``app.add_typer(...)`` subcommand groups
    AFTER plain commands (see typer.main.get_group_from_info — commands
    are added to the dict before sub-groups). So users / admin / email /
    deploy appear at the bottom of --help regardless of registration
    order. ``deploy`` grew a ``status`` subcommand mirroring the MCP
    ``tool_deploy_status`` (#318), so it's now a typer group too —
    ``parbaked deploy`` (no args) keeps running the deploy via
    ``invoke_without_command``. That's still the right UX — the
    journey-verb section is what the user scans first, and ``deploy``
    is still discoverable in the group section.

    We test the ordering relationships rather than an exact list so new
    additions in the middle don't bring this assertion down."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    out = _plain(result.stdout)

    def idx(cmd: str) -> int:
        # Find the command at the start of a help line (Typer's command
        # column is left-aligned after some whitespace). Looking for the
        # name surrounded by space avoids matching it inside descriptions.
        m = re.search(rf"^\s*\W?\s+{re.escape(cmd)}\b", out, re.MULTILINE)
        assert m is not None, f"`{cmd}` missing from --help output:\n{out}"
        return m.start()

    # Journey order — earlier in the list = earlier index. ``new`` MUST
    # be first; the other verbs must follow in the documented order.
    # ``deploy`` was a plain command in pre-#318 layouts, but adding
    # ``deploy status`` turned it into a typer group — typer always
    # renders groups after plain commands, so ``deploy`` now lives in
    # the bottom section alongside users / admin / email.
    expected = [
        "new",
        "dev",
        "init",
        "logs",
        "push-secrets",
        "tunnel",
        "destroy",
        "eject",
        "status",
        "mcp",
        "version",
        # Subcommand groups always come after plain commands in Typer's
        # output, but their relative order amongst themselves still
        # matches our registration: deploy (the converted-to-group
        # headline verb) lands first because it's wired in earlier than
        # users / admin / email.
        "deploy",
        "users",
        "admin",
        "email",
    ]
    positions = [idx(c) for c in expected]
    assert positions == sorted(positions), (
        f"Command order broken — got {expected} at positions {positions}.\nHelp output:\n{out}"
    )

    # ``secrets`` (the deprecated alias) MUST NOT appear in --help. It's
    # registered with hidden=True so users see the new name only.
    assert not re.search(r"^\s*\W?\s+secrets\b", out, re.MULTILINE), (
        "deprecated `secrets` alias should be hidden from --help"
    )


def test_dev_help_documents_flags(runner) -> None:
    result = runner.invoke(app, ["dev", "--help"])
    assert result.exit_code == 0
    out = _plain(result.stdout)
    assert "--port" in out
    assert "--host" in out
    # ``--app`` is intentionally absent post-#150 — the kernel runtime is
    # the only supported path. Devs needing custom ASGI plumbing use a
    # ``wsgi.py`` + their own server (documented in AGENTS.md "Advanced").
    assert "--app " not in out
    # CI on 3.11 narrows the rich render and line-wraps option names; flatten
    # whitespace before checking for ``--tunnel`` so the test passes whether
    # the option lands on one line or wraps onto the next (see #212).
    out_flat = " ".join(out.split())
    assert "--tunnel" in out_flat


def test_dev_app_flag_removed_exits_with_usage_error(runner, tmp_path, monkeypatch) -> None:
    """#150: ``parbaked dev --app foo`` must fail at argv parsing,
    not silently get accepted. The kernel-runtime path is unconditional now.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    result = runner.invoke(app, ["dev", "--app", "foo"])
    # Typer surfaces unknown options as exit-code 2 (usage error).
    assert result.exit_code != 0


# -------------------- dev --------------------


def test_dev_builds_uvicorn_argv(runner, tmp_path, monkeypatch) -> None:
    """The kernel-runtime path is the unconditional path post-#150."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}

    def fake_which(name: str) -> str | None:
        return "/usr/bin/uvicorn" if name == "uvicorn" else None

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", side_effect=fake_which),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev", "--port", "9000", "--host", "0.0.0.0"])
    assert result.exit_code == 0
    assert captured["cmd"][:5] == [
        "uvicorn",
        "parbaked.runtime:create_app",
        "--port",
        "9000",
        "--host",
    ]
    assert "0.0.0.0" in captured["cmd"]
    assert "--factory" in captured["cmd"]
    assert "--reload" in captured["cmd"]
    assert 0 < int(captured["cmd"][captured["cmd"].index("--timeout-graceful-shutdown") + 1]) <= 5


def test_dev_passes_no_proxy_headers_to_uvicorn(runner, tmp_path, monkeypatch) -> None:
    """#722: ``parbaked dev`` MUST pass ``--no-proxy-headers`` to uvicorn.

    Without the flag, uvicorn's ProxyHeadersMiddleware (default
    ``proxy_headers=True``, ``forwarded_allow_ips="127.0.0.1"``) rewrites
    ``request.client.host`` from ``X-Forwarded-For`` whenever the
    immediate peer is loopback — every ``parbaked dev`` session. parbaked
    then keys the rate-limit bucket on the spoofed value (``client_ip``'s
    ``trust_proxy_headers=False`` fallback uses ``request.client.host``,
    which has already been rewritten) and an attacker rotates XFF to get
    a fresh bucket per request — bypassing brute-force protection on
    /auth/login, /auth/signup, /auth/forgot-password, /auth/admin/login.

    parbaked owns the XFF-trust decision via ``trust_proxy_headers`` and
    ``_clientip.client_ip`` reads XFF itself when that's True, so uvicorn
    must never pre-mutate the request.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0
    assert "--no-proxy-headers" in captured["cmd"], (
        f"--no-proxy-headers missing from uvicorn argv: {captured['cmd']!r}"
    )
    # And the dangerous flag pair MUST NOT be present — passing both is
    # ambiguous (click takes the last; we want the safe one to win).
    assert "--proxy-headers" not in captured["cmd"], (
        f"both --proxy-headers and --no-proxy-headers present: {captured['cmd']!r}"
    )


def test_dev_disables_reload_when_no_reload_passed(runner, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev", "--no-reload"])
    assert result.exit_code == 0
    assert "--reload" not in captured["cmd"]


def test_dev_reload_includes_py_and_parbaked_toml(runner, tmp_path, monkeypatch) -> None:
    """#560: reload watcher MUST cover *.py and parbaked.toml so source/
    config edits trigger a restart."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0
    cmd = captured["cmd"]
    # Build (flag, value) pairs of every --reload-include occurrence.
    includes = [cmd[i + 1] for i, tok in enumerate(cmd[:-1]) if tok == "--reload-include"]
    assert "*.py" in includes
    assert "parbaked.toml" in includes


def test_dev_reload_excludes_log_and_artifact_files(runner, tmp_path, monkeypatch) -> None:
    """#560: writes to log files / sqlite journals / __pycache__ / the
    dev_port artifact MUST NOT hard-shut-down the reload watcher. The
    regression sweep touches ``hook_audit.log`` and ``.parbaked.json``
    during test runs, which used to kill ``parbaked dev`` mid-request."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0
    cmd = captured["cmd"]
    excludes = [cmd[i + 1] for i, tok in enumerate(cmd[:-1]) if tok == "--reload-exclude"]
    # Touching any of these inside a dev-served project MUST NOT trigger
    # a reload. The patterns match uvicorn's fnmatch-style filter.
    for pattern in (
        "*.log",
        "*.db",
        "*.db-journal",
        "*.db-wal",
        "*.db-shm",
        ".parbaked.json",
        ".parbaked/*",
        "__pycache__/*",
    ):
        assert pattern in excludes, (
            f"expected --reload-exclude {pattern!r} in argv, got excludes={excludes!r}"
        )


def test_dev_falls_back_to_uv_run_when_uvicorn_not_on_path(runner, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}

    def fake_which(name: str) -> str | None:
        # uvicorn missing, uv present
        return "/usr/bin/uv" if name == "uv" else None

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", side_effect=fake_which),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0
    assert captured["cmd"][:3] == ["uv", "run", "uvicorn"]


# -------------------- dev: port-in-use pre-flight (#315) --------------------
#
# Before exec-ing uvicorn, ``parbaked dev`` probes the bind port with
# ``socket.connect_ex``. If something's already listening, we surface a
# friendly message (with PID + process name when ``lsof`` is available)
# and exit 1 — never letting uvicorn boot just to dump a bare OSError
# traceback + a "coroutine ... was never awaited" warning.


def _fake_socket(connect_ex_returns: int) -> type:
    """Build a context-manager socket stub whose ``connect_ex`` returns a
    pinned value. ``0`` = listener present, non-zero = port free.

    ``bind`` mirrors the connect_ex result for #876: when the stub reports
    "listener present" (the port-in-use tests), ``bind`` raises
    ``OSError(EADDRINUSE)`` to match the real-socket behaviour the
    ``_port_bindable`` probe relies on; when the stub reports "port free",
    ``bind`` succeeds. This keeps the two-stage pre-flight (connect_ex +
    bind) self-consistent under the mock — without it ``_port_bindable``
    would either crash on AttributeError or report a different verdict
    than ``_port_in_use`` and the test would flap."""

    class _FakeSocket:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            pass

        def settimeout(self, _t) -> None:
            pass

        def connect_ex(self, _addr) -> int:
            return connect_ex_returns

        def setsockopt(self, *_args) -> None:
            pass

        def bind(self, _addr) -> None:
            if connect_ex_returns == 0:
                # Listener present in the connect probe → bind must
                # fail to match real-kernel behaviour for the #876
                # bind-tightening pre-flight.
                import errno as _errno

                raise OSError(_errno.EADDRINUSE, "Address already in use")

    return _FakeSocket


@pytest.fixture(autouse=True)
def _port_always_free_by_default():
    """Default the ``socket.socket`` used by ``_port_in_use`` to report
    "port free" so the happy-path test_dev_* tests don't trip the lsof code
    path when run on a developer machine that actually has the default bind
    port (8000) listening — e.g. a stale ``parbaked dev`` from a prior
    session. Tests that exercise the port-in-use friendly-error path patch
    ``socket.socket`` to ``_fake_socket(0)`` inside their own ``with`` block,
    which nests over this fixture's patch and wins for the test's scope.
    """
    with patch("parbaked.cli.ops.socket.socket", _fake_socket(1)):
        yield


def test_dev_exits_with_friendly_error_when_port_in_use(runner, tmp_path, monkeypatch) -> None:
    """Port already bound → exit 1 with a friendly message that names the
    holder (parsed from lsof) and suggests both ``kill`` and ``--port``."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)

    lsof_stdout = (
        "COMMAND  PID USER   FD   TYPE  DEVICE SIZE/OFF NODE NAME\n"
        "Python  4823  sam    3u  IPv4  0x123      0t0  TCP  *:8000 (LISTEN)\n"
    )

    def fake_lsof_run(cmd, *args, **kwargs):
        # Only the lsof probe should fire — uvicorn must never launch.
        assert cmd[0] == "lsof", f"unexpected subprocess: {cmd!r}"

        class _R:
            returncode = 0
            stdout = lsof_stdout
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.socket.socket", _fake_socket(0)),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_lsof_run),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 1, result.output
    assert "✗" in result.output
    assert "already in use" in result.output
    assert "4823" in result.output  # PID surfaced
    assert "Python" in result.output  # process name surfaced
    assert "kill 4823" in result.output
    assert "--port" in result.output
    # No Python traceback / "coroutine was never awaited" leak.
    assert "Traceback" not in result.output
    assert "never awaited" not in result.output


def test_dev_port_in_use_without_lsof_still_friendly(runner, tmp_path, monkeypatch) -> None:
    """Minimal Linux images / Windows boxes don't ship ``lsof``. When the
    subprocess call raises ``FileNotFoundError``, we MUST still surface a
    friendly message — just without the PID/process-name details."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)

    def fake_run(cmd, *args, **kwargs):
        assert cmd[0] == "lsof"
        raise FileNotFoundError("lsof not installed")

    with (
        patch("parbaked.cli.ops.socket.socket", _fake_socket(0)),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 1, result.output
    assert "✗" in result.output
    assert "already in use" in result.output
    # No PID claim made up when we can't actually identify the holder —
    # the message must degrade gracefully.
    assert "pid" not in result.output.lower()
    assert "kill " not in result.output
    assert "--port" in result.output
    assert "Traceback" not in result.output


# -------------------- #775: port-collision hint stays in valid range --------------------
#
# #775 polish: when ``parbaked dev --port 65535`` collides, the friendly
# hint used to suggest ``--port 65536`` — which is out-of-range and
# rejected by uvicorn AND by the #391 ``1-65535`` argv guard. The hint
# must always name a port the operator can actually pass.


def test_dev_port_collision_hint_caps_at_65535_with_lsof(runner, tmp_path, monkeypatch) -> None:
    """#775: ``--port 65535`` collision must NOT hint ``--port 65536``.
    With ``lsof`` available, the kill-and-retry hint is shown."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)

    lsof_stdout = (
        "COMMAND  PID USER   FD   TYPE  DEVICE SIZE/OFF NODE NAME\n"
        "Python  4823  sam    3u  IPv4  0x123      0t0  TCP  *:65535 (LISTEN)\n"
    )

    def fake_lsof_run(cmd, *args, **kwargs):
        assert cmd[0] == "lsof", f"unexpected subprocess: {cmd!r}"

        class _R:
            returncode = 0
            stdout = lsof_stdout
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.socket.socket", _fake_socket(0)),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_lsof_run),
    ):
        result = runner.invoke(app, ["dev", "--port", "65535"])
    assert result.exit_code == 1, result.output
    assert "already in use" in result.output
    # The fix: do NOT suggest 65536 (out of TCP range).
    assert "--port 65536" not in result.output, (
        "off-by-one regression: hint suggested out-of-range port 65536"
    )
    # And the suggested port must itself be inside the valid 1-65535 range.
    import re

    suggested = re.search(r"--port (\d+)", result.output)
    assert suggested is not None, f"no --port hint in: {result.output!r}"
    suggested_port = int(suggested.group(1))
    assert 1 <= suggested_port <= 65535, f"hint suggested out-of-range port {suggested_port}"


def test_dev_port_collision_hint_caps_at_65535_without_lsof(runner, tmp_path, monkeypatch) -> None:
    """#775 sibling: same off-by-one applies to the lsof-missing branch
    of the port-collision hint (the second ``port + 1`` site in
    ``ops.py``). Both branches must be capped."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)

    def fake_run(cmd, *args, **kwargs):
        assert cmd[0] == "lsof"
        raise FileNotFoundError("lsof not installed")

    with (
        patch("parbaked.cli.ops.socket.socket", _fake_socket(0)),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev", "--port", "65535"])
    assert result.exit_code == 1, result.output
    assert "already in use" in result.output
    assert "--port 65536" not in result.output, (
        "off-by-one regression: lsof-missing branch suggested 65536"
    )
    import re

    suggested = re.search(r"--port (\d+)", result.output)
    assert suggested is not None
    assert 1 <= int(suggested.group(1)) <= 65535


def test_dev_port_collision_hint_below_cap_still_increments(runner, tmp_path, monkeypatch) -> None:
    """#775 regression guard: the hint must STILL increment for ports
    below the cap. A fix that always suggested a fixed port would pass
    the off-by-one tests above but break the common ``--port 8000`` →
    ``--port 8001`` hint pattern operators rely on."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)

    def fake_run(cmd, *args, **kwargs):
        assert cmd[0] == "lsof"
        raise FileNotFoundError("lsof not installed")

    with (
        patch("parbaked.cli.ops.socket.socket", _fake_socket(0)),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev", "--port", "8000"])
    assert result.exit_code == 1, result.output
    assert "--port 8001" in result.output, (
        f"hint regression: expected --port 8001, got {result.output!r}"
    )


def test_dev_port_free_proceeds_to_uvicorn(runner, tmp_path, monkeypatch) -> None:
    """When ``connect_ex`` returns a non-zero errno (ECONNREFUSED — nothing
    listening), uvicorn must launch as before. The pre-flight check is a
    fast-path bypass, NOT a new permanent failure mode."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    # 61 == ECONNREFUSED on macOS, 111 on Linux — any non-zero is fine.
    captured: dict = {}

    def fake_which(name: str) -> str | None:
        # Pin uvicorn-only resolution so the test exercises the direct
        # ``uvicorn`` invocation path (not the ``uv run uvicorn`` wrapper).
        return "/x/uvicorn" if name == "uvicorn" else None

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.socket.socket", _fake_socket(61)),
        patch("parbaked.cli.ops.shutil.which", side_effect=fake_which),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0, result.output
    # uvicorn argv was built — pre-flight didn't short-circuit.
    assert captured["cmd"][:2] == ["uvicorn", "parbaked.runtime:create_app"]


# -------------------- dev: --port range validation (#391) --------------------
#
# ``socket.connect_ex`` raises ``OverflowError`` (not ``OSError``) for ports
# outside 0-65535, and the port-in-use pre-flight only caught ``OSError``
# pre-#391 — so ``parbaked dev --port 99999`` used to dump a raw Python
# traceback exposing internal source lines. We now gate the value at command
# entry: 1-65535 inclusive, anything else exits 1 with a clean message.


@pytest.mark.parametrize("bad_port", ["99999", "-5", "0"])
def test_dev_rejects_out_of_range_port(runner, tmp_path, monkeypatch, bad_port) -> None:
    """Out-of-range ports must exit non-zero with a clean message — never
    surface the ``OverflowError`` from ``socket.connect_ex``. Covers the
    issue #391 repro values plus 0 (valid int, not a valid bind port)."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run") as run_mock,
    ):
        result = runner.invoke(app, ["dev", "--port", bad_port])
    assert result.exit_code != 0
    # Message names the offending value AND the valid range, so the operator
    # can fix the typo without digging through docs.
    assert "port" in result.output.lower()
    assert bad_port in result.output
    assert "1-65535" in result.output
    # No raw Python traceback leak — that's the whole point of the fix.
    assert "Traceback" not in result.output
    assert "OverflowError" not in result.output
    # We must short-circuit BEFORE shelling out — uvicorn never runs.
    assert run_mock.call_count == 0


@pytest.mark.parametrize("boundary_port", ["1", "65535"])
def test_dev_accepts_boundary_ports(runner, tmp_path, monkeypatch, boundary_port) -> None:
    """The boundary values 1 and 65535 are inside the valid range — must
    proceed to uvicorn without complaint. Guards against off-by-one in the
    range check."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--port", boundary_port])
    assert result.exit_code == 0, result.output
    assert "--port" in captured["cmd"]
    assert boundary_port in captured["cmd"]


# -------------------- dev: PARBAKED_DEV_PORT / PARBAKED_DEV_HOST (#561) --------------------
#
# parbaked.toml.tpl advertises ``Every PARBAKED_* env var also works
# here as a toml key`` — but ``parbaked dev`` itself ignored the
# PARBAKED_DEV_PORT / PARBAKED_DEV_HOST knobs pre-#561 and only honoured
# the ``--port`` / ``--host`` CLI flags. Precedence: CLI > env > default.


def test_dev_uses_parbaked_dev_port_env_when_no_cli_flag(runner, tmp_path, monkeypatch) -> None:
    """``PARBAKED_DEV_PORT=9876 parbaked dev`` (no --port) → uvicorn on 9876."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DEV_PORT", "9876")
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0, result.output
    cmd = captured["cmd"]
    assert "--port" in cmd
    assert cmd[cmd.index("--port") + 1] == "9876"


def test_dev_cli_port_beats_parbaked_dev_port_env(runner, tmp_path, monkeypatch) -> None:
    """``PARBAKED_DEV_PORT=9876 parbaked dev --port 5000`` → uvicorn on 5000.
    CLI flag wins. Documented precedence: --port > env > default."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DEV_PORT", "9876")
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--port", "5000"])
    assert result.exit_code == 0, result.output
    cmd = captured["cmd"]
    assert "--port" in cmd
    assert cmd[cmd.index("--port") + 1] == "5000"


def test_dev_uses_parbaked_dev_host_env_when_no_cli_flag(runner, tmp_path, monkeypatch) -> None:
    """Symmetric host env fallback: PARBAKED_DEV_HOST → --host value."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DEV_HOST", "0.0.0.0")
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0, result.output
    cmd = captured["cmd"]
    assert cmd[cmd.index("--host") + 1] == "0.0.0.0"


def test_dev_rejects_non_integer_parbaked_dev_port(runner, tmp_path, monkeypatch) -> None:
    """A non-integer ``PARBAKED_DEV_PORT`` must exit non-zero with a
    clean message naming the offending value — never crash with a
    raw ``ValueError`` traceback."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DEV_PORT", "not-a-port")
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run") as run_mock,
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code != 0
    assert "not-a-port" in result.output
    assert "Traceback" not in result.output
    assert run_mock.call_count == 0


def test_dev_default_port_when_no_cli_and_no_env(runner, tmp_path, monkeypatch) -> None:
    """No ``--port``, no ``PARBAKED_DEV_PORT`` → falls back to 8000."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("PARBAKED_DEV_PORT", raising=False)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0, result.output
    cmd = captured["cmd"]
    assert cmd[cmd.index("--port") + 1] == "8000"


@pytest.fixture
def _tunnel_project(tmp_path, monkeypatch):
    """Seed a tmp parbaked.toml + chdir so the #488 in-project guard
    on ``parbaked tunnel`` is satisfied. Every tunnel test needs this
    now — pre-1.4.0a7 the command happily ran outside a project."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "testapp"\n')
    return tmp_path


@pytest.mark.parametrize("bad_port", ["99999", "-5", "0"])
def test_tunnel_rejects_out_of_range_port(runner, _tunnel_project, bad_port) -> None:
    """Same range validation on ``parbaked tunnel --port`` — issue #391
    out-of-scope note explicitly called out this command's identical
    ``connect_ex`` path. We gate before spawning cloudflared."""
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/cloudflared"),
        patch("parbaked.cli.ops.subprocess.Popen") as popen_mock,
    ):
        result = runner.invoke(app, ["tunnel", "--port", bad_port])
    assert result.exit_code != 0
    assert "port" in result.output.lower()
    assert bad_port in result.output
    assert "1-65535" in result.output
    assert "Traceback" not in result.output
    assert popen_mock.call_count == 0


# -------------------- dev: kernel-mode autodetect (#46) --------------------
#
# In v0.9, ``parbaked dev`` switches to the kernel runtime when the cwd
# has both ``parbaked.toml`` (config) AND ``routes/`` (the user has moved
# to convention-based routing). Otherwise it falls back to legacy
# ``main:app`` so v0.7/v0.8 projects keep working.


def test_dev_uses_kernel_runtime_when_signals_present(runner, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0
    assert "parbaked.runtime:create_app" in captured["cmd"]
    assert "--factory" in captured["cmd"]
    # parbaked.toml must be in reload-include so config edits trigger restarts
    assert "parbaked.toml" in captured["cmd"]


def test_dev_without_parbaked_toml_errors_with_scaffold_hint(runner, tmp_path, monkeypatch) -> None:
    """No `parbaked.toml` → not a parbaked project → exit 1 with the
    canonical outside-project envelope (#904). No silent fallback to
    ``main:app``; the kernel runtime is the only runtime.

    #904: pre-fix this site emitted ``"No parbaked.toml in this
    directory.\\n  Run `parbaked new <name>` to scaffold a project, or
    cd into one."`` while every other project-scoped verb (``status``,
    ``jobs``, ``users``, ``admin``, …) emitted ``"No parbaked.toml
    found. Run `parbaked <cmd>` at your project root."`` — same
    condition, asymmetric copy. Aligned to canonical via
    :func:`outside_project_error` so the wording matches the rest of
    the CLI.
    """
    monkeypatch.chdir(tmp_path)
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run") as run_mock,
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 1
    # Canonical outside-project envelope — byte-identical to what every
    # other project-scoped CLI verb emits via ``outside_project_error``.
    assert "No parbaked.toml found" in result.output
    assert "Run `parbaked dev` at your project root" in result.output
    # The pre-#904 asymmetric phrasing must be gone.
    assert "in this directory" not in result.output
    assert run_mock.call_count == 0  # never invoked uvicorn


# -------------------- dev: PARBAKED_APP_URL auto-sync --------------------
#
# `parbaked dev --port N` sets uvicorn's bind port. The boot banner and the
# magic-link emails come from ``config.app_url`` though — if we don't sync
# them, the user clicks a link from console output and lands on the wrong
# port. The fix injects ``PARBAKED_APP_URL=http://localhost:{port}`` into
# the subprocess env, but only when the user hasn't set ``app_url``
# themselves (env, .env, or parbaked.toml).


def _capture_run(captured: dict):
    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = env

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    return fake_run


def _kernel_project(tmp_path):
    """Create the two files `parbaked dev` needs to consider the cwd a project.

    Without these, `parbaked dev` errors with "no parbaked.toml" before it ever
    builds the uvicorn argv — and we'd be testing the wrong thing in the
    app_url-injection tests below. Idempotent: leaves an existing
    parbaked.toml alone so tests with their own config aren't clobbered.
    """
    toml = tmp_path / "parbaked.toml"
    if not toml.exists():
        toml.write_text('app_name = "demo"\n')
    (tmp_path / "routes").mkdir(exist_ok=True)


def _onboard(tmp_path, fly_app_name: str = "demo-abcde") -> None:
    """Seed ``.parbaked/deploy.json`` so ``already_onboarded()`` returns True.

    #193 added an onboarding-state precondition to ``logs`` /
    ``push-secrets`` / ``destroy`` (and tightened the existing one on
    ``deploy``). Tests that exercise the post-onboarding happy paths
    need to seed the state file so the precondition doesn't short-circuit.

    Also seeds ``parbaked.toml`` (#628) so the outside-project guard
    upstream of the onboarding check doesn't short-circuit either —
    onboarded-ness implies the directory IS a parbaked project, so
    every realistic onboarded-path test needs both files.
    """
    import json as _json

    toml = tmp_path / "parbaked.toml"
    if not toml.exists():
        toml.write_text('app_name = "demo"\n')
    (tmp_path / ".parbaked").mkdir(exist_ok=True)
    (tmp_path / ".parbaked" / "deploy.json").write_text(_json.dumps({"fly_app_name": fly_app_name}))


def test_dev_injects_app_url_with_default_port(runner, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("PARBAKED_APP_URL", raising=False)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0
    assert captured["env"]["PARBAKED_APP_URL"] == "http://localhost:8000"


def test_dev_injects_app_url_with_custom_port(runner, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("PARBAKED_APP_URL", raising=False)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--port", "8765"])
    assert result.exit_code == 0
    assert captured["env"]["PARBAKED_APP_URL"] == "http://localhost:8765"


def test_dev_normalises_lan_host_to_localhost(runner, tmp_path, monkeypatch) -> None:
    # --host 0.0.0.0 binds to all interfaces but the URL the user clicks
    # has to be localhost (or 127.0.0.1) — 0.0.0.0 isn't routable in a
    # browser. Make sure we substitute.
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("PARBAKED_APP_URL", raising=False)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--host", "0.0.0.0"])
    assert result.exit_code == 0
    assert captured["env"]["PARBAKED_APP_URL"] == "http://localhost:8000"


def test_dev_respects_existing_env_var(runner, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.setenv("PARBAKED_APP_URL", "https://prod.example.com")
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--port", "9000"])
    assert result.exit_code == 0
    # User's value passes through untouched.
    assert captured["env"]["PARBAKED_APP_URL"] == "https://prod.example.com"


def test_dev_respects_dotenv_with_export_prefix(runner, tmp_path, monkeypatch) -> None:
    # python-dotenv (which pydantic-settings uses) accepts an optional
    # ``export`` prefix on .env lines. Without stripping it our key match
    # would fail and we'd silently clobber the user's intended app_url
    # with the localhost-port default.
    #
    # Post-#408: parbaked dev now ALSO loads .env into os.environ before
    # exec so consumer @webhook decorators see the values at import time.
    # The export-prefix form must still work end-to-end — the value lands
    # in the uvicorn child env as the unprefixed .env value (no
    # ``export `` leak into the key, no localhost-default clobber).
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("PARBAKED_APP_URL", raising=False)
    (tmp_path / ".env").write_text("export PARBAKED_APP_URL=https://tunnel.trycloudflare.com\n")
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--port", "9000"])
    assert result.exit_code == 0
    # The .env value flows through to the uvicorn child via os.environ
    # — never clobbered by the localhost-port default.
    assert captured["env"]["PARBAKED_APP_URL"] == "https://tunnel.trycloudflare.com"


def test_dev_respects_dotenv_file(runner, tmp_path, monkeypatch) -> None:
    # Post-#408: parbaked dev now loads .env into os.environ before exec
    # so the uvicorn child sees every .env value (including ones consumer
    # routes read directly via ``os.environ[...]``). The PARBAKED_APP_URL
    # path in particular must NOT be clobbered by the localhost-port
    # default — the .env value wins.
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("PARBAKED_APP_URL", raising=False)
    monkeypatch.delenv("PARBAKED_OTHER", raising=False)
    (tmp_path / ".env").write_text(
        "# comment line\n"
        "PARBAKED_APP_URL=https://tunnel.trycloudflare.com\n"
        "PARBAKED_OTHER=ignored\n"
    )
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--port", "9000"])
    assert result.exit_code == 0
    # The .env value flows through to the uvicorn child via os.environ
    # — never clobbered by the localhost-port default.
    assert captured["env"]["PARBAKED_APP_URL"] == "https://tunnel.trycloudflare.com"
    # Non-PARBAKED_APP_URL keys propagate too — that's the #408 fix:
    # consumer @webhook decorators reading ``os.environ[...]`` at module
    # import time now see .env values.
    assert captured["env"]["PARBAKED_OTHER"] == "ignored"


def test_dev_respects_parbaked_toml(runner, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("PARBAKED_APP_URL", raising=False)
    (tmp_path / "parbaked.toml").write_text('app_name = "demo"\napp_url = "https://demo.fly.dev"\n')
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--port", "9000"])
    assert result.exit_code == 0
    assert "PARBAKED_APP_URL" not in captured["env"]


def test_dev_dotenv_without_app_url_does_not_block_injection(runner, tmp_path, monkeypatch) -> None:
    # A .env file that doesn't mention PARBAKED_APP_URL should NOT prevent
    # us injecting — the file-existence check must be key-specific.
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("PARBAKED_APP_URL", raising=False)
    (tmp_path / ".env").write_text("PARBAKED_RESEND_KEY=re_xxx\n")
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--port", "9000"])
    assert result.exit_code == 0
    assert captured["env"]["PARBAKED_APP_URL"] == "http://localhost:9000"


# -------------------- dev: .env → os.environ load (#408) --------------------
#
# ``parbaked dev`` loads ``.env`` into ``os.environ`` before exec-ing the
# uvicorn child so consumer route modules that read ``os.environ`` at
# module import time — the documented @webhook pattern reads
# ``os.environ[secret_env]`` at decoration time, ``sentry_sdk.init`` /
# third-party API key reads do the same — see the .env values. Pre-set
# env beats .env (matching pydantic-settings' precedence).


def test_dev_loads_dotenv_into_os_environ(runner, tmp_path, monkeypatch) -> None:
    """Bare ``KEY=VALUE`` in .env lands in ``os.environ`` before exec
    so consumer ``os.environ[KEY]`` reads at module-import time
    succeed. This is the #408 repro: ``@webhook(secret_env=...)`` was
    raising RuntimeError at boot even though the secret was in .env."""
    import os as _os

    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("PARBAKED_RESEND_WEBHOOK_SECRET", raising=False)
    (tmp_path / ".env").write_text("PARBAKED_RESEND_WEBHOOK_SECRET=test-secret-shhh\n")

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run({})),
    ):
        result = runner.invoke(app, ["dev"])

    assert result.exit_code == 0, result.output
    # Parent process os.environ has been seeded — covers the
    # module-import-time reads (consumer route file's @webhook
    # decorator does ``os.environ[secret_env]`` at import time when
    # uvicorn imports the routes/ tree).
    assert _os.environ["PARBAKED_RESEND_WEBHOOK_SECRET"] == "test-secret-shhh"


def test_dev_propagates_dotenv_to_uvicorn_child(runner, tmp_path, monkeypatch) -> None:
    """The seeded values must flow through to the uvicorn child env
    too — that's the actual delivery surface (``env = os.environ.copy()``
    inside dev() builds the child env from the seeded parent)."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    (tmp_path / ".env").write_text("WEBHOOK_SECRET=hunter2\nSTRIPE_SECRET_KEY=sk_test_xxx\n")

    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])

    assert result.exit_code == 0, result.output
    assert captured["env"]["WEBHOOK_SECRET"] == "hunter2"
    assert captured["env"]["STRIPE_SECRET_KEY"] == "sk_test_xxx"


def test_dev_dotenv_does_not_override_preset_env(runner, tmp_path, monkeypatch) -> None:
    """``env > .env`` precedence — an operator-set shell env var beats
    the .env value. Mirrors pydantic-settings' own precedence so the
    config-object view and the os.environ view never drift."""
    import os as _os

    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    # Operator set this in the shell — must win over .env.
    monkeypatch.setenv("WEBHOOK_SECRET", "fromenv")
    (tmp_path / ".env").write_text("WEBHOOK_SECRET=fromfile\n")

    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])

    assert result.exit_code == 0, result.output
    # Pre-set shell value untouched in both the parent and child.
    assert _os.environ["WEBHOOK_SECRET"] == "fromenv"
    assert captured["env"]["WEBHOOK_SECRET"] == "fromenv"


def test_dev_no_dotenv_file_is_a_noop(runner, tmp_path, monkeypatch) -> None:
    """No ``.env`` in cwd → dev must not crash and must not mutate
    os.environ. Plenty of parbaked projects don't have one yet —
    typical greenfield scaffold path."""
    import os as _os

    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    assert not (tmp_path / ".env").exists()
    snapshot = dict(_os.environ)

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run({})),
    ):
        result = runner.invoke(app, ["dev"])

    assert result.exit_code == 0, result.output
    # parbaked dev injects PARBAKED_APP_URL itself (the localhost
    # default) — that's a separate code path from the .env loader.
    # Filter it out before comparing.
    after = {k: v for k, v in _os.environ.items() if k != "PARBAKED_APP_URL"}
    before = {k: v for k, v in snapshot.items() if k != "PARBAKED_APP_URL"}
    assert after == before


def test_dev_dotenv_parses_comments_blank_lines_and_quotes(runner, tmp_path, monkeypatch) -> None:
    """The .env format permits comments (``#``), blank lines, and
    quoted values. Each must parse to the unquoted runtime value —
    ``KEY="hunter2"`` lands in os.environ as ``hunter2`` (not
    ``"hunter2"`` including the quotes)."""
    import os as _os

    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    for key in ("DOUBLE", "SINGLE", "BARE", "MIXED"):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / ".env").write_text(
        "# top-of-file comment\n"
        "\n"
        'DOUBLE="dq-value"\n'
        "SINGLE='sq-value'\n"
        "BARE=bare-value\n"
        "\n"
        "# midfile comment\n"
        "MIXED=  spaces-stripped  \n"
    )

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run({})),
    ):
        result = runner.invoke(app, ["dev"])

    assert result.exit_code == 0, result.output
    assert _os.environ["DOUBLE"] == "dq-value"
    assert _os.environ["SINGLE"] == "sq-value"
    assert _os.environ["BARE"] == "bare-value"
    assert _os.environ["MIXED"] == "spaces-stripped"


def test_dev_dotenv_export_prefix_strips(runner, tmp_path, monkeypatch) -> None:
    """``export KEY=VALUE`` (the bash-source-able form python-dotenv
    accepts) lands in os.environ under ``KEY``, not ``export KEY`` —
    same handling as ``_user_set_app_url`` for consistency."""
    import os as _os

    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("EXPORTED_SECRET", raising=False)
    (tmp_path / ".env").write_text("export EXPORTED_SECRET=value-here\n")

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run({})),
    ):
        result = runner.invoke(app, ["dev"])

    assert result.exit_code == 0, result.output
    assert _os.environ["EXPORTED_SECRET"] == "value-here"
    # The literal ``export EXPORTED_SECRET`` key must NOT exist —
    # would indicate the prefix-strip didn't fire.
    assert "export EXPORTED_SECRET" not in _os.environ


def test_dev_module_level_os_environ_read_in_route_does_not_crash(
    runner, tmp_path, monkeypatch
) -> None:
    """End-to-end #408 repro: a route file at module level reads
    ``os.environ["SECRET"]``. With the secret in .env, ``parbaked dev``
    must boot without the ``KeyError`` that broke the documented
    @webhook pattern pre-fix.

    We can't actually exec uvicorn (would block the test), but we can
    assert the SECRET lands in os.environ BEFORE the uvicorn argv
    builds — which is the same thing uvicorn's import of the routes/
    tree would observe in the child.
    """
    import os as _os

    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("PARBAKED_RESEND_WEBHOOK_SECRET", raising=False)

    # Same shape as the issue #408 reproducer.
    routes_dir = tmp_path / "routes" / "webhooks"
    routes_dir.mkdir(parents=True, exist_ok=True)
    (routes_dir / "resend.py").write_text(
        "import os\nSECRET = os.environ['PARBAKED_RESEND_WEBHOOK_SECRET']\n"
    )
    (tmp_path / ".env").write_text("PARBAKED_RESEND_WEBHOOK_SECRET=test-secret-shhh\n")

    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])

    assert result.exit_code == 0, result.output
    # Parent os.environ AND the child env both carry the secret —
    # so uvicorn's import of routes/webhooks/resend.py sees the value
    # at module-level decoration time, not after pydantic-settings
    # has wired the config object (which is too late).
    assert _os.environ["PARBAKED_RESEND_WEBHOOK_SECRET"] == "test-secret-shhh"
    assert captured["env"]["PARBAKED_RESEND_WEBHOOK_SECRET"] == "test-secret-shhh"


def test_dev_malformed_toml_surfaces_in_parent(runner, tmp_path, monkeypatch) -> None:
    # #745: a malformed ``parbaked.toml`` now surfaces in the PARENT
    # via the pre-flight ``open_engine`` call (which constructs
    # ``ParbakedConfig()`` and triggers the TOML parser). Pre-#745
    # this case was deferred to the uvicorn subprocess and the child
    # dumped a raw traceback on every reload cycle — same family as
    # the bad ``PARBAKED_*`` env var leak the rest of #745 closes.
    # Surface in the parent with a friendly ``Failed to parse
    # parbaked.toml: …`` line and ``uvicorn never spawned``.
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.delenv("PARBAKED_APP_URL", raising=False)
    (tmp_path / "parbaked.toml").write_text("this is = not valid toml = at all\n")
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code != 0, result.output
    # uvicorn never spawned — the bad TOML stopped the parent.
    assert "cmd" not in captured


# -------------------- tunnel --------------------
#
# #342: ``parbaked tunnel`` spawns cloudflared via ``subprocess.Popen``
# (NOT ``subprocess.run``) so we can attach a try/finally and tear the
# child down on Ctrl-C. Tests patch ``Popen`` and provide a fake handle
# whose ``wait`` either returns cleanly or raises KeyboardInterrupt.


class _FakeCloudflaredProc:
    """Stand-in for the ``Popen`` returned by ``subprocess.Popen``.

    ``wait`` defaults to a clean return-code-0 exit. Override per-test
    when you need a KeyboardInterrupt or a timeout simulation.
    """

    def __init__(
        self,
        *,
        wait_raises: BaseException | None = None,
        first_wait_timeout: bool = False,
    ) -> None:
        self._wait_raises = wait_raises
        self._first_wait_timeout = first_wait_timeout
        self._wait_calls = 0
        self.terminated = False
        self.killed = False
        self._returncode: int | None = None

    def wait(self, timeout: float | None = None) -> int:
        self._wait_calls += 1
        if self._wait_raises is not None and self._wait_calls == 1:
            raise self._wait_raises
        if self._first_wait_timeout and self._wait_calls == 1:
            # Simulate a child that ignored SIGTERM — the first wait
            # times out, prompting the caller to escalate to kill().
            import subprocess as _sp

            raise _sp.TimeoutExpired(cmd=["cloudflared"], timeout=timeout)
        self._returncode = 0
        return 0

    def poll(self) -> int | None:
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True
        self._returncode = -9


def test_tunnel_invokes_cloudflared_with_default_port(runner, _tunnel_project) -> None:
    captured: dict = {}

    def fake_popen(cmd, env=None, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = env
        return _FakeCloudflaredProc()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/cloudflared"),
        patch("parbaked.cli.ops.subprocess.Popen", side_effect=fake_popen),
    ):
        result = runner.invoke(app, ["tunnel"])
    assert result.exit_code == 0
    assert captured["cmd"] == ["cloudflared", "tunnel", "--url", "http://localhost:8000"]


def test_tunnel_honours_custom_port(runner, _tunnel_project) -> None:
    captured: dict = {}

    def fake_popen(cmd, env=None, **kwargs):
        captured["cmd"] = cmd
        return _FakeCloudflaredProc()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/cloudflared"),
        patch("parbaked.cli.ops.subprocess.Popen", side_effect=fake_popen),
    ):
        result = runner.invoke(app, ["tunnel", "--port", "4242"])
    assert result.exit_code == 0
    assert captured["cmd"][-1] == "http://localhost:4242"


def test_tunnel_errors_friendly_when_cloudflared_missing(runner, _tunnel_project) -> None:
    with patch("parbaked.cli.ops.shutil.which", return_value=None):
        result = runner.invoke(app, ["tunnel"])
    assert result.exit_code == 1
    assert "cloudflared not found" in result.output
    assert "Install cloudflared" in result.output
    assert "winget" in result.output  # Windows hint


def test_tunnel_sets_trust_proxy_headers_env(runner, _tunnel_project) -> None:
    """#134: cloudflared is a trusted proxy that strips inbound XFF.
    ``parbaked tunnel`` flips PARBAKED_TRUST_PROXY_HEADERS=true on the
    subprocess and surfaces a reminder to the operator to do the same
    for their ``parbaked dev`` process. Without this, the audit log
    would record cloudflared's edge IP and (post-#131) every tunnelled
    request would share one rate-limit bucket."""
    captured: dict = {}

    def fake_popen(cmd, env=None, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = env
        return _FakeCloudflaredProc()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/cloudflared"),
        patch("parbaked.cli.ops.subprocess.Popen", side_effect=fake_popen),
    ):
        result = runner.invoke(app, ["tunnel"])
    assert result.exit_code == 0
    assert captured["env"] is not None
    assert captured["env"].get("PARBAKED_TRUST_PROXY_HEADERS") == "true"
    # The reminder must reach the operator — they need to set the env var
    # on their separately-running parbaked dev process.
    assert "PARBAKED_TRUST_PROXY_HEADERS" in result.output


# -------------------- tunnel: signal propagation (#342) --------------------
#
# Before #342, ``parbaked tunnel`` spawned cloudflared via ``subprocess.run``,
# which on Ctrl-C left the child running as an orphan in some shells / OSes.
# Each Ctrl-C-then-retry cycle leaked another ``*.trycloudflare.com`` URL
# pointing at localhost — a resource and security leak. The fix wraps the
# child Popen in a try/finally that ``proc.terminate()`` on KeyboardInterrupt
# and escalates to ``proc.kill()`` if the child ignores SIGTERM after 5s.


def test_tunnel_terminates_cloudflared_on_ctrl_c(runner, _tunnel_project) -> None:
    """Ctrl-C while ``parbaked tunnel`` is running must SIGTERM the
    cloudflared child — no orphan left behind (#342)."""
    proc = _FakeCloudflaredProc(wait_raises=KeyboardInterrupt())

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/cloudflared"),
        patch("parbaked.cli.ops.subprocess.Popen", return_value=proc),
    ):
        result = runner.invoke(app, ["tunnel"])

    # User-initiated stop is a clean exit.
    assert result.exit_code == 0, result.output
    assert proc.terminated, "cloudflared should have been terminated on Ctrl-C"
    assert not proc.killed, "SIGKILL should only fire after SIGTERM times out"


def test_tunnel_kills_cloudflared_if_terminate_times_out(runner, _tunnel_project) -> None:
    """If cloudflared ignores SIGTERM (timeout=5s), escalate to SIGKILL.
    Without this, a hung child still leaks the trycloudflare URL."""
    import subprocess as _sp

    # Hand-rolled fake: wait call 1 raises KeyboardInterrupt (the Ctrl-C),
    # wait call 2 (the post-terminate grace wait) raises TimeoutExpired
    # (cloudflared ignored SIGTERM), wait call 3 (after SIGKILL) returns
    # cleanly. Tracks terminate/kill so we can assert escalation order.
    class _StubbornProc:
        def __init__(self) -> None:
            self.terminated = False
            self.killed = False
            self._wait_calls = 0
            self._returncode: int | None = None

        def wait(self, timeout: float | None = None) -> int:
            self._wait_calls += 1
            if self._wait_calls == 1:
                raise KeyboardInterrupt()
            if self._wait_calls == 2:
                raise _sp.TimeoutExpired(cmd=["cloudflared"], timeout=timeout)
            self._returncode = -9
            return -9

        def poll(self) -> int | None:
            return self._returncode

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.killed = True

    proc = _StubbornProc()
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/cloudflared"),
        patch("parbaked.cli.ops.subprocess.Popen", return_value=proc),
    ):
        result = runner.invoke(app, ["tunnel"])

    assert result.exit_code == 0, result.output
    assert proc.terminated, "SIGTERM must have been attempted first"
    assert proc.killed, "must escalate to SIGKILL when child ignores SIGTERM"


# -------------------- dev --tunnel (#212) --------------------
#
# ``parbaked dev --tunnel`` bundles cloudflared + uvicorn into one command:
# spawn cloudflared, capture its trycloudflare.com URL, set PARBAKED_APP_URL
# + PARBAKED_TRUST_PROXY_HEADERS for the uvicorn child, run uvicorn in the
# foreground, tear down cloudflared on uvicorn exit. We patch the helper
# directly rather than spawning real cloudflared — the helper's URL-capture
# logic is exercised separately.


def test_dev_tunnel_wires_app_url_and_trust_proxy(runner, tmp_path, monkeypatch) -> None:
    """``--tunnel`` must set PARBAKED_APP_URL to the captured tunnel URL
    AND PARBAKED_TRUST_PROXY_HEADERS=true. Otherwise the boot banner /
    magic-link emails still point at localhost and the audit log records
    cloudflared's edge IP — the operator gains zero from the bundling."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}

    class _FakeProc:
        def terminate(self) -> None:
            captured["terminated"] = True

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_start(port: int):
        captured["cloudflared_port"] = port
        return _FakeProc(), "https://example-tunnel.trycloudflare.com"

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = env

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/cloudflared"),
        patch("parbaked.cli.ops._start_cloudflared", side_effect=fake_start),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev", "--tunnel"])
    assert result.exit_code == 0, result.output
    assert captured["env"]["PARBAKED_APP_URL"] == "https://example-tunnel.trycloudflare.com"
    assert captured["env"]["PARBAKED_TRUST_PROXY_HEADERS"] == "true"
    # cloudflared got the same port the dev server is bound to (default 8000).
    assert captured["cloudflared_port"] == 8000
    # cloudflared was torn down after uvicorn exited.
    assert captured["terminated"] is True


def test_dev_tunnel_uses_custom_port(runner, tmp_path, monkeypatch) -> None:
    """``--tunnel --port 9000``: cloudflared forwards to 9000, not the
    default 8000. Otherwise the tunnel terminates at nothing."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}

    class _FakeProc:
        def terminate(self) -> None:
            pass

        def wait(self, timeout=None) -> int:
            return 0

    def fake_start(port: int):
        captured["cloudflared_port"] = port
        return _FakeProc(), "https://x.trycloudflare.com"

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/cloudflared"),
        patch("parbaked.cli.ops._start_cloudflared", side_effect=fake_start),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev", "--tunnel", "--port", "9000"])
    assert result.exit_code == 0, result.output
    assert captured["cloudflared_port"] == 9000


def test_dev_tunnel_errors_when_cloudflared_missing(runner, tmp_path, monkeypatch) -> None:
    """``--tunnel`` needs cloudflared. Surface the same friendly install
    hint as ``parbaked tunnel`` — don't drop the operator into a cryptic
    'command not found' from a half-spawned subprocess."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    with patch("parbaked.cli.ops.shutil.which", return_value=None):
        result = runner.invoke(app, ["dev", "--tunnel"])
    assert result.exit_code == 1
    assert "cloudflared" in result.output
    assert "Install cloudflared" in result.output


def test_dev_without_tunnel_skips_cloudflared(runner, tmp_path, monkeypatch) -> None:
    """Sanity: without ``--tunnel``, ``parbaked dev`` MUST NOT touch
    cloudflared (otherwise we'd break every offline / no-network dev)."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    cloudflared_called = {"n": 0}

    def fake_start(port: int):
        cloudflared_called["n"] += 1
        raise AssertionError("cloudflared started without --tunnel")

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/uvicorn"),
        patch("parbaked.cli.ops._start_cloudflared", side_effect=fake_start),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0
    assert cloudflared_called["n"] == 0


def test_start_cloudflared_captures_url_from_stderr() -> None:
    """The URL regex must match the kind of line cloudflared actually
    prints — they wrap the URL in a box-drawing panel with surrounding
    whitespace. Pin the parse rather than re-discovering it the next
    time cloudflared tweaks its renderer."""
    from parbaked.cli.ops import _TRYCLOUDFLARE_URL_RE

    # A representative cloudflared startup line (the URL is inside an
    # ASCII-art box). Anchor on the scheme so the box decoration doesn't
    # break the match.
    line = "|  https://annoying-mango-1234.trycloudflare.com                            |"
    match = _TRYCLOUDFLARE_URL_RE.search(line)
    assert match is not None
    assert match.group(0) == "https://annoying-mango-1234.trycloudflare.com"

    # Negative: an unrelated https URL must NOT match (otherwise we'd
    # capture any link cloudflared logs at boot — e.g. its own GitHub
    # release URL — and point PARBAKED_APP_URL at the wrong host).
    other = "Checking for updates at https://github.com/cloudflare/cloudflared"
    assert _TRYCLOUDFLARE_URL_RE.search(other) is None


def test_dev_tunnel_tears_down_cloudflared_on_uvicorn_failure(
    runner, tmp_path, monkeypatch
) -> None:
    """uvicorn crashing must still tear down cloudflared — otherwise
    ``parbaked dev --tunnel; <error>; <retry>`` leaves an orphaned
    cloudflared sucking up the tunnel name."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {"terminated": False}

    class _FakeProc:
        def terminate(self) -> None:
            captured["terminated"] = True

        def wait(self, timeout=None) -> int:
            return 0

    def fake_start(port: int):
        return _FakeProc(), "https://x.trycloudflare.com"

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        class _R:
            returncode = 7  # uvicorn died
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/cloudflared"),
        patch("parbaked.cli.ops._start_cloudflared", side_effect=fake_start),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev", "--tunnel"])
    assert result.exit_code == 7
    assert captured["terminated"] is True


# -------------------- dev: --quiet / --verbose propagation (#387) --------------------
#
# v1.3.1a2 (#384) shipped global ``--quiet/-q`` and ``--verbose/-v`` flags
# that flipped a module-level verbosity sentinel honoured by the parbaked
# CLI's own ``info()`` helpers. But the long-running ``parbaked dev``
# command spawns uvicorn as a child process that re-imports parbaked from
# scratch — the sentinel didn't survive the boundary, so the boot banner,
# uvicorn's INFO log stream, and the ``parbaked.runtime`` logger all kept
# printing. These tests pin the propagation: ``--quiet`` adds
# ``--log-level warning`` to the uvicorn argv and exports
# ``PARBAKED_VERBOSITY=quiet`` into the child env so the runtime can
# suppress the banner; ``--verbose`` is symmetric.


def test_dev_quiet_passes_log_level_warning_to_uvicorn(runner, tmp_path, monkeypatch) -> None:
    """``parbaked --quiet dev``: uvicorn argv must include
    ``--log-level warning`` so the child's INFO chatter
    (``Uvicorn running on …``, reloader logs, access log) is suppressed.
    Also: ``PARBAKED_VERBOSITY=quiet`` must reach the child env so the
    runtime can skip its own boot banner.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["--quiet", "dev", "--port", "8786"])
    assert result.exit_code == 0, result.output
    # Tokens accepted in either ``--log-level warning`` (two-token) or a
    # ``--log-level=warning`` (one-token) form; uvicorn accepts both. Our
    # implementation uses the two-token form for argv hygiene.
    assert "--log-level" in captured["cmd"]
    idx = captured["cmd"].index("--log-level")
    assert captured["cmd"][idx + 1] == "warning"
    # Env propagation so the uvicorn child can suppress the banner.
    assert captured["env"]["PARBAKED_VERBOSITY"] == "quiet"
    # Banner suppression check: under --quiet, the parbaked CLI must not
    # have printed any banner box-drawing of its own. The boot banner is
    # printed by the uvicorn child (which we mocked), but if a future
    # refactor moved that into the CLI process we'd want the assertion
    # here to catch it.
    assert "╔" not in result.output


def test_dev_verbose_passes_log_level_debug_to_uvicorn(runner, tmp_path, monkeypatch) -> None:
    """``parbaked --verbose dev``: uvicorn argv must include
    ``--log-level debug`` so the operator sees the full firehose.
    ``PARBAKED_VERBOSITY=verbose`` must reach the child env so the
    runtime can bump the ``parbaked.runtime`` logger to DEBUG. The
    banner still prints under --verbose (more output, not less)."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["--verbose", "dev"])
    assert result.exit_code == 0, result.output
    assert "--log-level" in captured["cmd"]
    idx = captured["cmd"].index("--log-level")
    assert captured["cmd"][idx + 1] == "debug"
    assert captured["env"]["PARBAKED_VERBOSITY"] == "verbose"


def test_dev_default_verbosity_preserves_pre_387_uvicorn_argv(
    runner, tmp_path, monkeypatch
) -> None:
    """``parbaked dev`` (no flag): no ``--log-level`` token in the uvicorn
    argv, and ``PARBAKED_VERBOSITY`` env var unset. The default-behaviour
    contract must not regress for existing scripts / tutorials."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0, result.output
    assert "--log-level" not in captured["cmd"]
    # Either unset, or pass-through from the parent (test runner) — the
    # contract is "we don't inject one ourselves when verbosity is normal".
    assert captured["env"].get("PARBAKED_VERBOSITY") is None


def test_quiet_and_verbose_mutually_exclusive_on_dev(runner, tmp_path, monkeypatch) -> None:
    """Pre-existing #384 contract: ``parbaked -q -v dev`` is a usage error
    (typer exit code 2). Re-asserted on the ``dev`` path because that's
    where the propagation lives and a regression here would be the most
    user-visible."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    result = runner.invoke(app, ["--quiet", "--verbose", "dev"])
    assert result.exit_code != 0


# -------------------- logs / tunnel: --quiet wrapper-output suppression (#387) -------


def test_quiet_logs_suppresses_wrapper_info_output(runner, tmp_path, monkeypatch) -> None:
    """``parbaked --quiet logs``: no parbaked-CLI wrapper INFO output in
    stdout (the actual ``fly logs`` content is the user's intended output
    and passes through the inherited stdio of the subprocess, but the
    parbaked process itself must stay quiet under --quiet)."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    _onboard(tmp_path)
    captured: dict = {}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/local/bin/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["--quiet", "logs"])
    assert result.exit_code == 0, result.output
    # fly logs argv built — pre-flight didn't short-circuit.
    assert captured["cmd"][:2] == ["fly", "logs"]
    # No banner-box characters in our wrapper output.
    assert "╔" not in result.output


def test_quiet_tunnel_suppresses_wrapper_info_tips(runner, _tunnel_project) -> None:
    """``parbaked --quiet tunnel`` must suppress the three wrapper
    ``info()`` tip lines parbaked prints before exec'ing cloudflared.
    The cloudflared subprocess output is the user's intended payload
    (it ships the trycloudflare.com URL); we only quieten our own
    chatter so a CI / process-manager log doesn't get spammed with the
    parbaked tips on every restart."""
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/bin/cloudflared"),
        patch("parbaked.cli.ops.subprocess.Popen", return_value=_FakeCloudflaredProc()),
    ):
        result = runner.invoke(app, ["--quiet", "tunnel"])
    assert result.exit_code == 0, result.output
    # The wrapper "Tunnel starting" / "Tip:" lines must be absent. The
    # PARBAKED_TRUST_PROXY_HEADERS reminder is one of the suppressed tips,
    # so we can use it as a sentinel: if it shows up, info() suppression
    # didn't reach the tunnel command.
    assert "Tunnel starting" not in result.output
    assert "Tip:" not in result.output


# -------------------- deploy --------------------


def test_deploy_invokes_fly_deploy(runner, tmp_path, monkeypatch) -> None:
    """Legacy path (v0.7-style project with a checked-in Dockerfile): deploy
    is a thin pass-through to ``fly deploy``. The v1.0 generate-into-build-dir
    path lives in ``test_deploy_gen.py``."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\n")
    captured: dict = {}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/usr/local/bin/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["deploy"])
    assert result.exit_code == 0
    assert captured["cmd"] == ["fly", "deploy"]


def test_deploy_errors_when_fly_missing(runner) -> None:
    with patch("parbaked.cli.ops.shutil.which", return_value=None):
        result = runner.invoke(app, ["deploy"])
    assert result.exit_code == 1
    assert "fly not found" in result.output
    assert "fly.io/docs/flyctl/install" in result.output


# -------------------- #769: deploy --json envelope contract --------------------
#
# #769 sibling sweep: ``parbaked deploy`` (bare) missed the #538 ``--json``
# contract. Pre-flight gate failures (missing flyctl, no parbaked.toml,
# not onboarded, bad config) now emit the standard ``{"ok": false,
# "error": "..."}`` envelope on stderr + exit 1, matching every other
# ``--json`` verb. The final ``{"ok": true|false, "exit_code": N,
# "fly_app_name": "..."}`` envelope on stdout lets agents branch on the
# fly subprocess outcome without parsing fly's live text.


def _split_runner_for_deploy() -> CliRunner:
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        return CliRunner()


def test_deploy_json_envelope_when_fly_missing(tmp_path, monkeypatch) -> None:
    """#769: ``parbaked deploy --json`` with no flyctl on PATH emits the
    standard ``{"ok": false, "error": "..."}`` envelope on stderr +
    exit 1. Pre-fix, the verb hit ``_require()`` which rendered the
    human banner and bypassed the envelope contract."""
    import json as _json

    monkeypatch.chdir(tmp_path)
    split = _split_runner_for_deploy()
    with patch("parbaked.cli.ops.shutil.which", return_value=None):
        result = split.invoke(app, ["deploy", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout.strip() == "", (
        f"stdout must stay empty under --json on failure; got {result.stdout!r}"
    )
    payload = _json.loads(result.stderr)
    assert payload["ok"] is False
    assert "fly" in payload["error"].lower()


def test_deploy_json_envelope_without_parbaked_toml(tmp_path, monkeypatch) -> None:
    """#769: outside a parbaked project under ``--json`` emits the
    envelope, never the rich-formatted error line."""
    import json as _json

    monkeypatch.chdir(tmp_path)
    split = _split_runner_for_deploy()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"):
        result = split.invoke(app, ["deploy", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    assert result.stdout.strip() == "", (
        f"stdout must stay empty under --json on failure; got {result.stdout!r}"
    )
    payload = _json.loads(result.stderr)
    assert payload["ok"] is False
    assert "parbaked.toml" in payload["error"] or "parbaked new" in payload["error"]


def test_deploy_json_envelope_without_init(tmp_path, monkeypatch) -> None:
    """#769: scaffolded but not-onboarded project under ``--json``
    emits the envelope pointing at ``parbaked init``."""
    import json as _json

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    split = _split_runner_for_deploy()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"):
        result = split.invoke(app, ["deploy", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr)
    payload = _json.loads(result.stderr)
    assert payload["ok"] is False
    assert "parbaked init" in payload["error"]


def test_deploy_json_trailing_envelope_on_success(tmp_path, monkeypatch) -> None:
    """#769: on a successful fly subprocess, ``parbaked deploy --json``
    emits a trailing ``{"ok": true, "exit_code": 0, "fly_app_name":
    "..."}`` envelope on stdout. Agents branch on this rather than
    parsing fly's streaming output."""
    import json as _json

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        '{"fly_app_name": "myapp-abcde", "first_deploy_at": "2026-05-18T00:00:00+00:00"}\n'
    )

    def fake_run(cmd, *args, **kwargs):
        class _R:
            returncode = 0
            stdout = "[]"
            stderr = ""

        return _R()

    split = _split_runner_for_deploy()
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=fake_run),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = split.invoke(app, ["deploy", "--json"])
    assert result.exit_code == 0, (result.stdout, result.stderr)
    # The trailing envelope must be the LAST line of stdout (after any
    # captured fly output above it, though tests don't generate any here).
    stdout_lines = [line for line in result.stdout.strip().splitlines() if line.strip()]
    assert stdout_lines, f"no stdout output to parse; stderr was {result.stderr!r}"
    payload = _json.loads(stdout_lines[-1])
    assert payload["ok"] is True
    assert payload["exit_code"] == 0
    assert payload.get("fly_app_name") == "myapp-abcde"


def test_deploy_json_trailing_envelope_propagates_fly_exit_code(tmp_path, monkeypatch) -> None:
    """#769: when fly itself exits non-zero, the trailing envelope is
    ``{"ok": false, "exit_code": N, "error": "..."}`` and the verb exits
    with the same code as fly — agents can detect deploy failures
    structurally."""
    import json as _json

    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        '{"fly_app_name": "myapp-abcde", "first_deploy_at": "2026-05-18T00:00:00+00:00"}\n'
    )

    fly_call_count = {"n": 0}

    def fake_run(cmd, *args, **kwargs):
        class _R:
            returncode = 0
            stdout = "[]"
            stderr = ""

        # The actual ``fly deploy`` call gets a non-zero RC; the volume-
        # probe shell-outs that ``deploy_gen`` makes return 0.
        if cmd[:2] == ["fly", "deploy"]:
            fly_call_count["n"] += 1
            _R.returncode = 7
        return _R()

    split = _split_runner_for_deploy()
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=fake_run),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = split.invoke(app, ["deploy", "--json"])
    assert fly_call_count["n"] == 1
    assert result.exit_code == 7, (result.stdout, result.stderr)
    stdout_lines = [line for line in result.stdout.strip().splitlines() if line.strip()]
    assert stdout_lines
    payload = _json.loads(stdout_lines[-1])
    assert payload["ok"] is False
    assert payload["exit_code"] == 7
    assert "error" in payload


@pytest.mark.parametrize(
    ("generated", "flags", "deploy_rc", "npm_rc"),
    [(True, ["--json"], 0, 0), (False, ["--json"], 7, 0), (True, [], 0, 0), (True, [], 0, 2)],
)
def test_deploy_subprocess_output_respects_json_and_quiet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    generated: bool,
    flags: list[str],
    deploy_rc: int,
    npm_rc: int,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("shutil.which", lambda name: name)
    if generated:
        _onboard(tmp_path)
        (tmp_path / "parbaked.toml").write_text(
            'app_name = "myapp"\n[frontend]\nsource_dir = "web"\n'
        )
        (tmp_path / "web").mkdir()
        (tmp_path / "web" / "package.json").write_text("{}")
    else:
        (tmp_path / "Dockerfile").touch()

    real_run = subprocess.run
    calls: list[list[str]] = []

    def stub_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(cmd)
        if cmd[:3] == ["fly", "volumes", "list"]:
            script = 'print("[]")'
        else:
            rc = npm_rc if cmd[0] == "npm" else deploy_rc if cmd[:2] == ["fly", "deploy"] else 0
            script = (
                f"print({'stub stdout: ' + ' '.join(cmd[:3])!r}); "
                f"import sys; print('stub stderr', file=sys.stderr); sys.exit({rc})"
            )
        return real_run([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(subprocess, "run", stub_run)
    argv = ["deploy", *flags] if flags else ["--quiet", "deploy"]
    result = CliRunner().invoke(app, argv)
    child = capfd.readouterr()
    assert result.exit_code == (1 if npm_rc else deploy_rc), result.output
    assert child.out == ""
    assert "stub stderr" in child.err
    if npm_rc:
        assert calls == [["npm", "run", "build"]]
        assert result.stdout == ""
        assert "stub stdout: npm run build" in result.stderr
        assert "Frontend build failed locally (npm run build exited 2)" in result.stderr
        return

    assert any(call[:2] == ["fly", "deploy"] for call in calls)
    if generated:
        assert ["npm", "run", "build"] in calls
        assert any(call[:3] == ["fly", "volumes", "create"] for call in calls)
    if flags:
        payload = json.loads(result.stdout)
        assert (payload["ok"], payload["exit_code"]) == (deploy_rc == 0, deploy_rc)
        assert "stub stdout: fly deploy" in child.err
        if generated:
            assert "stub stdout: npm run build" in child.err
            assert "stub stdout: fly volumes create" in child.err
    else:
        assert result.stdout == ""
        assert "stub stdout" not in child.err


# -------------------- deploy: requires `parbaked init` first (#153) --------------------
#
# Persona-bounce: a scaffolded but not-yet-onboarded project that hits
# ``parbaked deploy`` directly used to fall through to ``fly deploy`` with
# the raw ``app_name`` from ``parbaked.toml``. fly then errored with
# "Error: We could not find app 'myapp'" — no mention of parbaked at all,
# so the user concluded ``parbaked deploy`` was broken and bounced. The
# precondition surfaces ``parbaked init`` as the right next action.


def test_deploy_errors_without_init(runner, tmp_path, monkeypatch) -> None:
    """Scaffolded project (parbaked.toml present) but no `parbaked init`
    yet → friendly error pointing at ``parbaked init`` instead of falling
    through to a cryptic fly error."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    fly_called: dict = {"count": 0}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        if cmd[:1] == ["fly"]:
            fly_called["count"] += 1

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["deploy"])
    assert result.exit_code == 1
    # The error message must point at the right next command — the whole
    # point of the precondition is replacing fly's "could not find app"
    # with something that mentions parbaked.
    assert "parbaked init" in result.output
    assert "first" in result.output
    # And we must NOT have invoked fly — the precondition has to fire
    # *before* deploy_gen.generate / fly deploy.
    assert fly_called["count"] == 0


def test_deploy_works_after_init(runner, tmp_path, monkeypatch) -> None:
    """After `parbaked init` has cached `fly_app_name` in
    ``.parbaked/deploy.json``, ``parbaked deploy`` proceeds normally and
    invokes ``fly deploy``."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        '{"fly_app_name": "myapp-abcde", "first_deploy_at": "2026-05-18T00:00:00+00:00"}\n'
    )
    captured: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        captured.append(list(cmd))

        class _R:
            returncode = 0
            stdout = "[]"
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=fake_run),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["deploy"])
    assert result.exit_code == 0, result.output
    deploy_cmds = [c for c in captured if c[:2] == ["fly", "deploy"]]
    assert len(deploy_cmds) == 1


def test_deploy_works_with_user_owned_files(runner, tmp_path, monkeypatch) -> None:
    """Escape hatch: hand-written project-root Dockerfile + fly.toml means
    parbaked defers to fly entirely and the onboarding precondition is
    bypassed — those projects manage fly themselves."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "myapp"\n')
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\n")
    (tmp_path / "fly.toml").write_text('app = "myapp"\n')
    captured: list[list[str]] = []

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured.append(list(cmd))

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["deploy"])
    assert result.exit_code == 0, result.output
    assert captured == [["fly", "deploy"]]
    # Precondition must not have fired — its error includes this phrase.
    assert "parbaked init" not in result.output


# -------------------- deploy: friendly errors for parbaked.toml issues (#193) --------------------
#
# Both ``ParbakedConfig()`` (unknown keys) and ``generate()``
# (``frontend.source_dir`` outside project root, #121) raise ``ValueError``
# with a friendly message body. Without the catch in ``ops.deploy()``,
# typer / Python prints the raw traceback and the friendly text gets
# buried under stack frames. Pin: the user sees a typer-style "✗" error
# and no Python traceback.


def test_deploy_friendly_error_when_frontend_source_dir_escapes_root(
    runner, tmp_path, monkeypatch
) -> None:
    """``frontend.source_dir = "../foo"`` is a monorepo layout that
    ``parbaked.cli.deploy_gen._validate_frontend_inside_project_root``
    rejects with a ValueError (#121). ``ops.deploy()`` must catch that
    and surface it as a typer-style error — not a Python traceback (#193).

    Mocks the wizard's onboarding state so the precondition passes,
    so the test exercises the ``generate()`` validation path."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "demo"\n\n[frontend]\nsource_dir = "../web"\n'
    )
    _onboard(tmp_path, fly_app_name="demo-xyzab")
    fly_called: dict = {"count": 0}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        if cmd[:1] == ["fly"]:
            fly_called["count"] += 1

        class _R:
            returncode = 0
            stdout = "[]"
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=fake_run),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["deploy"])

    assert result.exit_code == 1
    # Friendly typer-style error — the ✗ prefix is the project's house style.
    assert "✗" in result.output
    # The message body from the config-load validator (#603) makes it to
    # stderr (CliRunner mixes). Pre-#603 this fired in ``generate()`` and
    # said "outside the project root"; post-#603 it fires at
    # ``FrontendConfig`` construction with a ``..``-segment message. The
    # shape ("✗ + source_dir + reason") is preserved.
    assert "source_dir" in result.output
    assert ".." in result.output
    # And critically: no Python traceback. The whole point of the wrap is
    # to keep the friendly message above the fold rather than buried.
    assert "Traceback" not in result.output
    assert "raise ValueError" not in result.output
    # Must NOT have shelled out to ``fly deploy`` — the validation fires
    # at config-load (#603), well before any fly invocation.
    assert fly_called["count"] == 0


def test_deploy_friendly_error_on_malformed_parbaked_toml(runner, tmp_path, monkeypatch) -> None:
    """#221 Devin: ``ParbakedConfig()`` constructs from
    ``parbaked.toml`` via pydantic-settings' toml source, which calls
    ``tomllib.load`` — a syntax error raises ``tomllib.TOMLDecodeError``,
    a ``ValueError`` subclass. The catch clause must include
    ``ValueError`` (not just ``ParbakedError``) so the user sees the
    friendly ``✗ ...`` line instead of a raw traceback.
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text("this is = not = valid toml = at all\n")
    _onboard(tmp_path, fly_app_name="demo-xyzab")

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        class _R:
            returncode = 0
            stdout = "[]"
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["deploy"])

    assert result.exit_code == 1
    assert "✗" in result.output
    assert "Traceback" not in result.output, (
        f"malformed parbaked.toml leaked a traceback (Devin regression): {result.output!r}"
    )


# -------------------- logs --------------------


def test_logs_invokes_fly_logs(runner, tmp_path, monkeypatch) -> None:
    """#339: ``fly logs`` MUST be invoked with ``-a <fly_app_name>``.
    Without it, flyctl looks for ``fly.toml`` in cwd to derive the app
    name — and parbaked's generated fly.toml lives at
    ``.parbaked/build/fly.toml``, not project root, so flyctl errors with
    "Error: the config for your app is missing an app name."""
    monkeypatch.chdir(tmp_path)
    _onboard(tmp_path, fly_app_name="demo-vqa28")
    captured: dict = {}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["logs"])
    assert result.exit_code == 0
    assert captured["cmd"] == ["fly", "logs", "-a", "demo-vqa28"]


def test_logs_errors_without_onboarding(runner, tmp_path, monkeypatch) -> None:
    """#193: before ``parbaked init`` there's no fly app — ``parbaked logs``
    must point at ``parbaked init`` instead of falling through to fly's
    cryptic "no app specified" error. And it must NOT shell out to fly."""
    monkeypatch.chdir(tmp_path)
    # #628: the not-onboarded path is downstream of the parbaked.toml
    # check, so seed the file or the canonical "No parbaked.toml" branch
    # short-circuits before we hit the onboarding pointer.
    (tmp_path / "parbaked.toml").write_text('app_name = "demo"\n')
    fly_called: dict = {"count": 0}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        if cmd[:1] == ["fly"]:
            fly_called["count"] += 1

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["logs"])
    assert result.exit_code == 1
    assert "parbaked init" in result.output
    assert "first" in result.output
    assert fly_called["count"] == 0


def test_logs_errors_outside_project_with_canonical_text(runner, tmp_path, monkeypatch) -> None:
    """#628: ``parbaked logs`` outside a project must emit the canonical
    ``No parbaked.toml found. Run `parbaked logs` at your project root.``
    instead of the downstream "not onboarded to fly" pointer, matching
    every other project-scoped command's outside-project envelope."""
    monkeypatch.chdir(tmp_path)
    fly_called: dict = {"count": 0}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        if cmd[:1] == ["fly"]:
            fly_called["count"] += 1

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["logs"])
    assert result.exit_code == 1
    assert "No parbaked.toml found" in result.output
    assert "parbaked logs" in result.output
    assert "onboarded to fly" not in result.output
    assert fly_called["count"] == 0


# -------------------- push-secrets (#150 rename of `secrets`) --------------------


def test_push_secrets_errors_when_env_file_missing(runner, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _onboard(tmp_path)
    nope = tmp_path / "no.env"
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"):
        result = runner.invoke(app, ["push-secrets", "--env-file", str(nope)])
    assert result.exit_code == 1
    assert "not found" in result.output


def test_push_secrets_pipes_env_file_to_fly_secrets_import(runner, tmp_path, monkeypatch) -> None:
    """#340: ``fly secrets import`` MUST be invoked with ``-a
    <fly_app_name>``. Same root cause as #339 — flyctl can't auto-derive
    the app from cwd because parbaked's fly.toml lives at
    ``.parbaked/build/fly.toml``, not project root."""
    monkeypatch.chdir(tmp_path)
    _onboard(tmp_path, fly_app_name="demo-vqa28")
    env = tmp_path / ".env"
    env.write_text("PARBAKED_RESEND_KEY=re_xxx\nPARBAKED_ADMIN_PASSWORD=secret\n")
    captured: dict = {}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd
        captured["stdin_bytes"] = stdin.read() if stdin else None

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["push-secrets", "--env-file", str(env)])
    assert result.exit_code == 0
    assert captured["cmd"] == ["fly", "secrets", "import", "-a", "demo-vqa28"]
    assert b"PARBAKED_RESEND_KEY=re_xxx" in captured["stdin_bytes"]
    assert b"PARBAKED_ADMIN_PASSWORD=secret" in captured["stdin_bytes"]


def test_push_secrets_errors_when_fly_missing(runner, tmp_path: Path, monkeypatch) -> None:
    # #628: the outside-project guard now runs before the fly binary
    # check, so cd into a project root with parbaked.toml to exercise
    # the fly-missing path the test is named for.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "demo"\n')
    env = tmp_path / ".env"
    env.write_text("X=1\n")
    with patch("parbaked.cli.ops.shutil.which", return_value=None):
        result = runner.invoke(app, ["push-secrets", "--env-file", str(env)])
    assert result.exit_code == 1
    assert "fly not found" in result.output


def test_push_secrets_errors_without_onboarding(runner, tmp_path, monkeypatch) -> None:
    """#193: before ``parbaked init`` there's no fly app to push secrets
    to — point at the right next command instead of letting fly error
    with "no app specified". Must NOT shell out to fly."""
    monkeypatch.chdir(tmp_path)
    # #628: the not-onboarded path is downstream of the parbaked.toml
    # check, so seed the file or the canonical "No parbaked.toml" branch
    # short-circuits before we hit the onboarding pointer.
    (tmp_path / "parbaked.toml").write_text('app_name = "demo"\n')
    env = tmp_path / ".env"
    env.write_text("PARBAKED_RESEND_KEY=re_xxx\n")
    fly_called: dict = {"count": 0}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        if cmd[:1] == ["fly"]:
            fly_called["count"] += 1

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["push-secrets", "--env-file", str(env)])
    assert result.exit_code == 1
    assert "parbaked init" in result.output
    assert fly_called["count"] == 0


def test_push_secrets_errors_outside_project_with_canonical_text(
    runner, tmp_path, monkeypatch
) -> None:
    """#628: ``parbaked push-secrets`` outside a project must emit the
    canonical ``No parbaked.toml found. Run `parbaked push-secrets` at
    your project root.`` instead of the downstream "not onboarded to
    fly" pointer, matching every other project-scoped command's
    outside-project envelope."""
    monkeypatch.chdir(tmp_path)
    env = tmp_path / ".env"
    env.write_text("PARBAKED_RESEND_KEY=re_xxx\n")
    fly_called: dict = {"count": 0}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        if cmd[:1] == ["fly"]:
            fly_called["count"] += 1

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["push-secrets", "--env-file", str(env)])
    assert result.exit_code == 1
    assert "No parbaked.toml found" in result.output
    assert "parbaked push-secrets" in result.output
    assert "onboarded to fly" not in result.output
    assert fly_called["count"] == 0


def test_destroy_errors_outside_project_with_canonical_text(runner, tmp_path, monkeypatch) -> None:
    """#677: ``parbaked destroy`` (no ``--app``) outside a project must
    emit the canonical ``No parbaked.toml found. Run `parbaked destroy`
    at your project root.`` instead of the downstream "not onboarded to
    fly" pointer, matching every other project-scoped command's
    outside-project envelope. Same family as #628 (logs / push-secrets).
    """
    monkeypatch.chdir(tmp_path)
    fly_called: dict = {"count": 0}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        if cmd[:1] == ["fly"]:
            fly_called["count"] += 1

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["destroy"])
    assert result.exit_code == 1
    assert "No parbaked.toml found" in result.output
    assert "parbaked destroy" in result.output
    assert "onboarded to fly" not in result.output
    assert fly_called["count"] == 0


def test_push_secrets_help_lists_command(runner) -> None:
    """The new verb-first command must be discoverable via ``--help``."""
    result = runner.invoke(app, ["push-secrets", "--help"])
    assert result.exit_code == 0
    out = _plain(result.stdout)
    assert "--env-file" in out


def test_secrets_alias_still_works_with_deprecation_notice(
    runner, tmp_path: Path, monkeypatch
) -> None:
    """#150: ``parbaked secrets`` is kept as a hidden alias that prints
    a deprecation notice on stderr and forwards to push-secrets, so any
    tutorial / script using the old name keeps working for one release.
    """
    monkeypatch.chdir(tmp_path)
    _onboard(tmp_path)
    env = tmp_path / ".env"
    env.write_text("PARBAKED_RESEND_KEY=re_xxx\n")
    captured: dict = {}

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    # CliRunner mixes stdout + stderr by default; pass mix_stderr=False
    # so we can assert the deprecation notice is on stderr specifically.
    runner_init_argnames = CliRunner.__init__.__code__.co_varnames
    if "mix_stderr" in runner_init_argnames:
        sep_runner = CliRunner(mix_stderr=False)
    else:
        sep_runner = CliRunner()
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = sep_runner.invoke(app, ["secrets", "--env-file", str(env)])

    # The forward worked (exit 0, fly secrets import got invoked with -a)
    assert result.exit_code == 0, result.output
    assert captured["cmd"][:3] == ["fly", "secrets", "import"]
    assert "-a" in captured["cmd"]

    # The deprecation notice reached the operator. We check both stderr
    # (preferred path) and the combined output (fallback for runners
    # that always mix streams) so the test stays robust across Typer
    # / Click versions.
    err = getattr(result, "stderr", "") or ""
    combined = err + result.output
    assert "deprecated" in combined.lower()
    assert "push-secrets" in combined


# -------------------- status (#150) --------------------


def test_status_command_summarises_project(runner, tmp_path, monkeypatch) -> None:
    """#150: ``parbaked status`` is the one-screen project summary.
    Covers parbaked version + app_name + app_url + env + database URL,
    email mode, deploy state, migration status, and local secrets
    (names only, never values)."""
    import json

    monkeypatch.chdir(tmp_path)
    # Clean env so the test doesn't depend on the shell.
    import os as _os

    for k in list(_os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "ops@example.com")
    monkeypatch.setenv("PARBAKED_APP_URL", "http://localhost:8000")

    # Minimal project layout
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "demo"\napp_url = "http://localhost:8000"\n'
    )
    (tmp_path / ".parbaked.json").write_text(
        json.dumps(
            {
                "jwt_secret": "S3CRET-NOT-PRINTED",
                "approval_token_secret": "S3CRET-NOT-PRINTED-EITHER",
                "admin_password": "S3CRET-NOT-PRINTED-EITHER-EITHER",
            }
        )
    )
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        json.dumps(
            {
                "fly_app_name": "demo-abc12",
                "first_deploy_at": "2025-01-01T00:00:00Z",
            }
        )
    )

    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0, result.output
    out = _plain(result.output)

    # Key fields surface
    assert "parbaked" in out
    assert "demo" in out
    assert "http://localhost:8000" in out
    # Email mode (console because admin_email set but no resend_key)
    assert "console" in out.lower() or "ops@example.com" in out
    # Deploy state
    assert "demo-abc12" in out
    assert "fly.dev" in out
    # Secrets names appear, values DO NOT
    assert "jwt_secret" in out
    assert "approval_token_secret" in out
    assert "admin_password" in out
    assert "S3CRET-NOT-PRINTED" not in out


def test_status_command_errors_outside_project(runner, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 1
    assert "parbaked.toml" in result.output


# -------------------- _validate_app_name (#155) --------------------


@pytest.mark.parametrize(
    "bad",
    [
        "with space",  # breaks fly + Dockerfile + shell tooling
        "-leadinghyphen",  # parsed as a flag by cd / git / fly
        "Has-Dash",  # uppercase letters disallowed
        "Has.Dot",  # dot disallowed (model names + Docker tags)
        "trailing-",  # trailing hyphen disallowed
        "1starts-with-num",  # must start with a letter
        "x",  # too short — regex requires len >= 2
        "",  # empty
        "../escape",  # path traversal
        "name/slash",  # path separator
    ],
)
def test_validate_app_name_rejects_bad_names(bad: str) -> None:
    import typer as _typer

    from parbaked.cli.main import _validate_app_name

    with pytest.raises(_typer.BadParameter):
        _validate_app_name(bad)


@pytest.mark.parametrize(
    "good",
    ["app", "myapp", "my-app", "abc123", "abc-123-def", "ab"],
)
def test_validate_app_name_accepts_good_names(good: str) -> None:
    from parbaked.cli.main import _validate_app_name

    # Should not raise
    _validate_app_name(good)


def test_validate_app_name_used_by_mcp_scaffold_path(tmp_path, monkeypatch) -> None:
    """#155: MCP ``tool_scaffold`` must reject the same bad names that
    the CLI rejects — otherwise an agent can scaffold a project with a
    name that breaks fly / Docker downstream."""
    monkeypatch.chdir(tmp_path)
    from parbaked.mcp import server as mcp

    result = mcp.tool_scaffold("Has-Dash", parent=str(tmp_path))
    assert result["ok"] is False
    assert "lowercase" in result["error"].lower() or "hyphen" in result["error"].lower()

    result = mcp.tool_scaffold("-leadinghyphen", parent=str(tmp_path))
    assert result["ok"] is False


# -------------------- _read_dev_port / _write_dev_port (#508) --------------------
#
# Port-liveness replaces the pre-#508 pid-liveness check on
# ``.parbaked/dev_port``. The recorded pid used to be the outer
# ``parbaked dev`` typer command's, which exits and re-parents
# uvicorn to launchd under ``parbaked dev &`` / nohup / supervisord /
# docker entrypoints — so the pid was dead by the time a sibling
# shell read the file. ``_read_dev_port`` now trusts the recorded
# port iff something is listening on it (via
# ``parbaked._net.port_in_use``).
#
# These tests exercise the helpers directly so regressions of the
# specific #508 mechanism surface without dragging the whole CLI
# invocation harness in.


def _patch_port_in_use(monkeypatch, alive_port: int | None) -> None:
    """Make ``parbaked.cli.ops._port_in_use`` report ``alive_port`` as
    listening (and every other port as free).

    Avoids actually binding a real socket — race-free, lock-down-CI
    friendly, doesn't leak FDs if the test dies mid-bind. The patch
    target is the import-site alias in ``parbaked.cli.ops`` (NOT the
    underlying ``parbaked._net.port_in_use``) so the test pins exactly
    the call ``_read_dev_port`` makes.
    """

    def _fake(host: str, port: int) -> bool:
        return alive_port is not None and port == alive_port

    monkeypatch.setattr("parbaked.cli.ops._port_in_use", _fake)


def test_write_dev_port_uses_single_line_format(tmp_path, monkeypatch) -> None:
    """``_write_dev_port`` writes only the port (single line) — pid is
    not recorded under the #508 contract. The pid recorded by the
    pre-#508 implementation was load-bearing for a pid-liveness check
    that turned out to mis-fire on backgrounded / supervised layouts;
    we no longer need it and shouldn't write it.
    """
    from parbaked.cli.ops import _write_dev_port

    monkeypatch.chdir(tmp_path)
    path = _write_dev_port(8907)
    assert path is not None
    contents = path.read_text()
    lines = [ln for ln in contents.splitlines() if ln.strip()]
    assert lines == ["8907"], (
        f"#508 contract: dev_port file is single-line port only, got {contents!r}"
    )


def test_read_dev_port_returns_port_when_listening(tmp_path, monkeypatch) -> None:
    """File present + something listening on the recorded port →
    ``_read_dev_port`` returns the port. This is the happy path the
    #491 fix was meant to cover and which the a7 implementation
    broke under any layout where the recorded pid died early.
    """
    from parbaked.cli.ops import _read_dev_port, _write_dev_port

    monkeypatch.chdir(tmp_path)
    _write_dev_port(8907)
    _patch_port_in_use(monkeypatch, alive_port=8907)

    assert _read_dev_port() == 8907


def test_read_dev_port_returns_none_when_port_closed(tmp_path, monkeypatch) -> None:
    """File present but nothing listening on the recorded port →
    ``_read_dev_port`` returns ``None``. The dev server is gone
    (SIGKILL'd, crashed reload) and the file is stale — caller should
    fall back to ``config.app_url``.
    """
    from parbaked.cli.ops import _read_dev_port, _write_dev_port

    monkeypatch.chdir(tmp_path)
    _write_dev_port(8907)
    _patch_port_in_use(monkeypatch, alive_port=None)

    assert _read_dev_port() is None


def test_read_dev_port_returns_none_when_file_absent(tmp_path, monkeypatch) -> None:
    """No file → ``None``. Pre-#333 / no-dev-running fallback.
    Asserted explicitly so a future refactor that adds I/O before the
    ``.exists()`` check (e.g. a logging call that touches the file)
    can't silently break the cheap happy-path-for-most-CLI-shells.
    """
    from parbaked.cli.ops import _read_dev_port

    monkeypatch.chdir(tmp_path)
    assert not (tmp_path / ".parbaked" / "dev_port").exists()
    assert _read_dev_port() is None


def test_read_dev_port_handles_legacy_two_line_file(tmp_path, monkeypatch) -> None:
    """Back-compat (#508): the a7 file format was
    ``<pid>\\n<port>\\n``. An operator who started ``parbaked dev``
    on the a7 wheel and upgrades the CLI WITHOUT restarting still has
    a two-line file on disk. ``_read_dev_port`` must read the port
    from the SECOND line (the first line was the now-discarded pid)
    and apply the port-liveness probe to it.

    Without this back-compat, the upgrade silently regresses
    port detection for any dev session that survives a CLI upgrade
    — which IS the common dev-loop path (operator gets the
    "1.4.0a8 available" notice mid-session and runs
    ``uv tool upgrade parbaked``).
    """
    from parbaked.cli.ops import _DEV_PORT_FILE, _read_dev_port

    monkeypatch.chdir(tmp_path)
    _DEV_PORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    # Two-line a7 shape: pid on line 1, port on line 2. The pid value
    # is intentionally garbage (a definitely-dead pid) to prove we're
    # not looking at it.
    _DEV_PORT_FILE.write_text(f"{2**31 - 1}\n8907\n")
    _patch_port_in_use(monkeypatch, alive_port=8907)

    assert _read_dev_port() == 8907, (
        "back-compat: a7 two-line file must yield the line-2 port "
        "when something is listening on it (#508)"
    )


def test_read_dev_port_handles_legacy_two_line_file_when_port_closed(tmp_path, monkeypatch) -> None:
    """Back-compat + port-liveness composition: a two-line a7 file
    with no listener on the recorded port falls back to ``None`` the
    same way a single-line file would.
    """
    from parbaked.cli.ops import _DEV_PORT_FILE, _read_dev_port

    monkeypatch.chdir(tmp_path)
    _DEV_PORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    _DEV_PORT_FILE.write_text(f"{2**31 - 1}\n8907\n")
    _patch_port_in_use(monkeypatch, alive_port=None)

    assert _read_dev_port() is None


def test_read_dev_port_ignores_malformed_file(tmp_path, monkeypatch) -> None:
    """Garbage content (non-numeric, out-of-range port) returns
    ``None`` rather than raising. The CLI is the last surface
    between the operator and "your tool crashed" — a hand-edited or
    truncated file shouldn't take it down.
    """
    from parbaked.cli.ops import _DEV_PORT_FILE, _read_dev_port

    monkeypatch.chdir(tmp_path)
    _DEV_PORT_FILE.parent.mkdir(parents=True, exist_ok=True)

    for bad in ("", "not-a-port\n", "0\n", "65536\n", "abc\n123\n"):
        _DEV_PORT_FILE.write_text(bad)
        _patch_port_in_use(monkeypatch, alive_port=None)
        assert _read_dev_port() is None, f"malformed dev_port content {bad!r} should yield None"


def test_resolved_localhost_base_url_uses_dev_port_when_listening(tmp_path, monkeypatch) -> None:
    """``resolved_localhost_base_url`` substitutes the dev port into
    the localhost URL when ``.parbaked/dev_port`` records a port that
    is currently listening. Pin to the #508 contract — pid is not
    consulted.
    """
    import os as _os

    from parbaked.cli.ops import _write_dev_port, resolved_localhost_base_url

    monkeypatch.chdir(tmp_path)
    # Strip inherited env so the explicit-user-set branch doesn't
    # short-circuit ahead of dev_port detection.
    for k in list(_os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)

    _write_dev_port(8907)
    _patch_port_in_use(monkeypatch, alive_port=8907)

    from parbaked.config import ParbakedConfig

    config = ParbakedConfig()
    assert resolved_localhost_base_url(config) == "http://localhost:8907"


def test_resolved_localhost_base_url_falls_back_when_dev_port_dead(tmp_path, monkeypatch) -> None:
    """File present but nothing listening → fall back to
    ``config.app_url``. This is the symmetric "stale file" case the
    a7 fix tried to handle via pid-liveness and got wrong; pinning
    it here so a future regression of the same shape surfaces fast.
    """
    import os as _os

    from parbaked.cli.ops import _write_dev_port, resolved_localhost_base_url

    monkeypatch.chdir(tmp_path)
    for k in list(_os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)

    _write_dev_port(8907)
    _patch_port_in_use(monkeypatch, alive_port=None)

    from parbaked.config import ParbakedConfig

    config = ParbakedConfig()
    # Default ``config.app_url`` is the localhost:8000 fallback.
    assert resolved_localhost_base_url(config) == "http://localhost:8000"


def test_resolved_localhost_base_url_explicit_app_url_wins(tmp_path, monkeypatch) -> None:
    """Precedence rule 1: explicit ``PARBAKED_APP_URL`` always wins,
    even when a live dev port is detectable. The operator has been
    explicit, never override.
    """
    import os as _os

    from parbaked.cli.ops import _write_dev_port, resolved_localhost_base_url

    monkeypatch.chdir(tmp_path)
    for k in list(_os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APP_URL", "https://prod.example.com")

    _write_dev_port(8907)
    _patch_port_in_use(monkeypatch, alive_port=8907)

    from parbaked.config import ParbakedConfig

    config = ParbakedConfig()
    assert resolved_localhost_base_url(config) == "https://prod.example.com"


@pytest.fixture
def _real_socket(monkeypatch):
    """Restore the real ``socket.socket`` for tests that need to bind a
    live loopback listener.

    The module-scope ``_port_always_free_by_default`` fixture patches
    ``parbaked.cli.ops.socket.socket`` to a stub returning
    ``connect_ex == 1`` (port free), which keeps the dev pre-flight
    happy under hermetic conditions. Patching ``parbaked.cli.ops.
    socket.socket`` actually replaces the GLOBAL ``socket.socket``
    class (the alias in ``parbaked.cli.ops`` IS the same module
    object as the stdlib ``socket``) — so any test that wants to
    instantiate a real TCP socket would otherwise get the stub.

    Restore the real class (snapshotted at module-import time, before
    any fixture ran) so the test can bind a real listener. The
    autouse fixture's ``with patch(...)`` re-establishes its own
    override on teardown, so nothing leaks across tests.
    """
    monkeypatch.setattr("parbaked.cli.ops.socket.socket", _REAL_SOCKET_CLS)
    yield _REAL_SOCKET_CLS


def test_read_dev_port_uses_real_port_in_use_against_bound_socket(
    tmp_path, monkeypatch, _real_socket
) -> None:
    """End-to-end pin (#508 reproducer, mechanically scripted):
    write a dev_port file, bind a real loopback socket on the
    recorded port, and assert ``_read_dev_port`` returns the port
    via the REAL ``parbaked._net.port_in_use`` probe (NOT the
    monkeypatched fake the other tests use).

    Pre-#508, this test's equivalent would have FAILED — the file
    needed an `os.getpid()` line and the read side used
    ``os.kill(pid, 0)``. Now there's no pid, only a port; the live
    socket is the only thing keeping the entry trusted.

    Bound on port 0 → kernel picks a free port; we recover the
    actual port via ``getsockname`` and write that to the file. No
    race with concurrent tests (each gets a kernel-assigned port).
    """
    from parbaked.cli.ops import _read_dev_port, _write_dev_port

    monkeypatch.chdir(tmp_path)
    sock = _real_socket()
    try:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]

        _write_dev_port(port)
        # No port_in_use monkeypatch — we want the real probe to find
        # the live listener. This is what catches the pid-liveness
        # regression: under the old code the file held a pid that
        # may or may not have been alive depending on test-process
        # state; the new code only cares whether the port is bound.
        assert _read_dev_port() == port
    finally:
        sock.close()


def test_read_dev_port_uses_real_port_in_use_against_unbound_port(
    tmp_path, monkeypatch, _real_socket
) -> None:
    """Symmetric end-to-end pin: bind a socket to grab a free port,
    close it, then write THAT port to dev_port. The real
    ``port_in_use`` probe should return False against the now-closed
    port, and ``_read_dev_port`` should return ``None``.

    Using a kernel-assigned-then-closed port keeps the test race-
    free across parallel pytest workers — we don't pick a magic
    number and hope no other test grabs it.
    """
    from parbaked.cli.ops import _read_dev_port, _write_dev_port

    monkeypatch.chdir(tmp_path)
    sock = _real_socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    _write_dev_port(port)
    # Real probe, real closed port → real None. (Tiny race: if some
    # other process happens to grab this exact port between
    # ``sock.close()`` and ``_read_dev_port``, the test flakes to
    # the wrong assertion. In practice the kernel doesn't recycle
    # ephemeral ports that quickly under TIME_WAIT, and the test is
    # short enough that the window is microseconds.)
    assert _read_dev_port() is None
