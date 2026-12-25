"""Tests for ``parbaked dev`` bind-in-use detection (#876).

Closes a32 Phase 2D's observation: two concurrent ``parbaked dev``
invocations both pass the connect-style pre-flight probe (#315), both
proceed to spawn uvicorn, and the loser's uvicorn child either dumps a
raw ``[Errno 48] Address already in use`` Python traceback (breaking
the no-raw-traceback contract — see #538 / #745 / #850 family) or
silently becomes a no-op proxying to the winner's listener.

Two complementary fix mechanisms (both exercised here):

1. **Pre-flight bind-check tightening** — ``_port_bindable`` does a
   real ``bind()`` + immediate close, so the kernel arbitrates the
   race instead of the application. Two concurrent
   ``_port_bindable`` calls cannot both succeed.
2. **Boot-time fail-loud** — ``_run_uvicorn_with_bind_check`` captures
   uvicorn's stderr, detects ``[Errno 48]`` / ``Address already in
   use`` / ``error while attempting to bind`` markers (matching
   macOS / Linux / Windows kernel text + uvicorn's own framing), and
   surfaces the parbaked friendly envelope WITHOUT the raw traceback.
   Covers the microsecond-wide window between our bind close and
   uvicorn's bind open.

Two race-simulation tests cover the parallel-invocation shape:

- ``test_concurrent_dev_invocations_loser_surfaces_envelope`` runs
  two sequential ``parbaked dev`` calls with a mocked socket whose
  second bind raises EADDRINUSE — deterministic reproduction of the
  observable a32 Phase 2D outcome from the loser's perspective.
- ``test_kernel_bind_arbitration_against_real_socket`` holds a real
  loopback port via the actual OS, then invokes ``parbaked dev``
  against it — the most faithful end-to-end exercise of the
  bind-arbitration mechanism the fix relies on (no socket mock).

Why not two real threads: typer's ``CliRunner`` mutates
``sys.stdout`` / ``sys.stderr`` globally via ``click.testing``, so
parallel invocations corrupt each other's captured output and the
test flakes. The deterministic-sequential and real-kernel variants
together cover the SAME code path (``_port_bindable → False →
_emit_port_in_use → typer.Exit(1)``) the threaded version would,
just without the framework's thread-unsafety.
"""

from __future__ import annotations

import errno
import os
import socket
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from parbaked.cli.main import app
from parbaked.cli.ops import _port_bindable

# ---------- helpers (mirror test_cli_dev.py / test_cli_ops.py shape) ----------


def _kernel_project(tmp_path: Path) -> None:
    """Seed the cwd so ``parbaked dev`` finds a project to boot."""
    toml = tmp_path / "parbaked.toml"
    if not toml.exists():
        toml.write_text('app_name = "demo"\n')
    (tmp_path / "routes").mkdir(exist_ok=True)


def _isolate_environ_keys(monkeypatch) -> None:
    """Clear inherited ``PARBAKED_*`` env vars so the test sees a clean
    baseline (matches the pattern in test_cli_dev.py)."""
    import os as _os

    for key in list(_os.environ):
        if key.startswith("PARBAKED_"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


# ---------- socket-mock helpers ----------
#
# Two stubs cover the matrix of (connect probe, bind probe) outcomes
# the #876 fix needs to exercise:
#
# - ``_FakeSocketFree``: connect=free, bind=succeeds. Happy-path
#   regression — port is genuinely free, dev should boot uvicorn.
# - ``_FakeSocketBindFails``: connect=free, bind=raises EADDRINUSE.
#   The CONCURRENT-DEV RACE shape: the connect probe says "no
#   listener" (because the other dev hasn't bound yet) but the bind
#   probe loses to the kernel arbitration. Pre-#876 this was a no-op
#   in the source — connect_ex was the only gate; the loser
#   proceeded to spawn uvicorn and crashed. Post-#876, the bind
#   probe catches it.
# - ``_FakeSocketAlreadyListening``: connect=listening, bind=raises.
#   The "stale dev server already up" case — the existing #315
#   pre-flight already caught this; this stub is the regression-
#   pin that the existing path still works.


class _FakeSocketFree:
    """Port free under BOTH probes. Happy path — pre-flight passes,
    uvicorn boots."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        pass

    def settimeout(self, _t) -> None:
        pass

    def connect_ex(self, _addr) -> int:
        return 1  # non-zero = port free

    def setsockopt(self, *_args) -> None:
        pass

    def bind(self, _addr) -> None:
        return None  # succeed — port is bindable


class _FakeSocketBindFails:
    """Connect probe says "free", bind probe loses to kernel arbitration.

    The exact race shape a32 Phase 2D reported: two concurrent
    ``parbaked dev`` invocations both see no listener via ``connect_ex``
    (the winner hasn't yet bound), but only one can win the actual
    ``bind`` call. The loser's ``_port_bindable`` returns False → we
    surface the friendly envelope BEFORE the uvicorn child spawns."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        pass

    def settimeout(self, _t) -> None:
        pass

    def connect_ex(self, _addr) -> int:
        return 1  # non-zero = port free (race winner hasn't bound yet)

    def setsockopt(self, *_args) -> None:
        pass

    def bind(self, _addr) -> None:
        raise OSError(errno.EADDRINUSE, "Address already in use")


class _FakeSocketAlreadyListening:
    """Connect probe AND bind probe both say "in use".

    The classic #315 case — a stale dev server is already bound. The
    connect probe catches it first; we never reach the bind probe.
    Regression pin so the #315 path keeps working after the #876
    pre-flight tightening."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        pass

    def settimeout(self, _t) -> None:
        pass

    def connect_ex(self, _addr) -> int:
        return 0  # zero = listener present

    def setsockopt(self, *_args) -> None:
        pass

    def bind(self, _addr) -> None:
        raise OSError(errno.EADDRINUSE, "Address already in use")


def _capture_run(captured: dict):
    """Stub ``subprocess.run`` so uvicorn never actually exec's."""

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = env

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    return fake_run


# ---------- Mechanism (a): pre-flight bind-check tightening ----------


def test_dev_preflight_bind_check_catches_race_loser(runner, tmp_path, monkeypatch) -> None:
    """#876 mechanism (a): the bind probe catches the concurrent-dev
    race that the connect probe misses.

    The exact a32 Phase 2D shape — connect_ex reports "no listener"
    (because the race winner hasn't bound yet) but bind() raises
    EADDRINUSE because the kernel has already given the port to
    another process between our connect probe and our bind probe.
    Pre-#876, only connect_ex was checked → the loser proceeded to
    spawn uvicorn → traceback. Post-#876, the bind probe returns False
    and we surface the friendly envelope BEFORE uvicorn ever starts.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    _isolate_environ_keys(monkeypatch)

    captured: dict = {}
    with (
        patch("parbaked.cli.ops.socket.socket", _FakeSocketBindFails),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch(
            "parbaked.cli.ops.subprocess.run",
            side_effect=_capture_run(captured),
        ),
    ):
        result = runner.invoke(app, ["dev", "--port", "8765"])
    assert result.exit_code == 1, result.output
    # Friendly envelope shape — same as the #315 pre-flight branch.
    assert "Port 8765 is already in use" in result.output
    assert "--port 8766" in result.output  # +1 suggestion still holds
    # No raw traceback leaked.
    assert "Traceback" not in result.output
    assert "Errno 48" not in result.output
    # uvicorn must NOT spawn — the whole point of the pre-flight is to
    # catch the race BEFORE the child boots. Any subprocess.run call
    # we see is for lsof identifying the holder; the uvicorn argv must
    # never land in ``captured["cmd"]``.
    assert "cmd" not in captured or captured["cmd"][0] == "lsof", (
        f"uvicorn was spawned despite bind-check failure: cmd={captured.get('cmd')!r}"
    )


def test_dev_preflight_passes_when_bind_succeeds(runner, tmp_path, monkeypatch) -> None:
    """#876 happy path: when BOTH probes report free, uvicorn spawns
    normally. Without this regression-pin, an over-eager bind probe
    that always returned False would break ``parbaked dev`` outright.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    _isolate_environ_keys(monkeypatch)

    captured: dict = {}
    with (
        patch("parbaked.cli.ops.socket.socket", _FakeSocketFree),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch(
            "parbaked.cli.ops.subprocess.run",
            side_effect=_capture_run(captured),
        ),
    ):
        result = runner.invoke(app, ["dev", "--port", "8765"])
    assert result.exit_code == 0, result.output
    # uvicorn IS spawned with the expected argv.
    assert "cmd" in captured
    assert "uvicorn" in captured["cmd"]
    assert "parbaked.runtime:create_app" in captured["cmd"]


def test_dev_preflight_existing_315_path_still_works(runner, tmp_path, monkeypatch) -> None:
    """Regression pin: the existing #315 connect-probe-catches-stale-
    listener path is unchanged by the #876 bind-check tightening.

    Before the bind probe gets a chance, the connect probe already
    reports "in use" and short-circuits via ``or``. Same friendly
    envelope, same RC=1, same lsof-holder identification.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    _isolate_environ_keys(monkeypatch)

    lsof_stdout = (
        "COMMAND  PID USER   FD   TYPE  DEVICE SIZE/OFF NODE NAME\n"
        "Python  4823  sam    3u  IPv4  0x123      0t0  TCP  *:8765 (LISTEN)\n"
    )

    def fake_lsof_run(cmd, *args, **kwargs):
        # The only subprocess.run call should be lsof — uvicorn must
        # NOT spawn (pre-flight catches the stale listener).
        assert cmd[0] == "lsof", f"unexpected subprocess: {cmd!r}"

        class _R:
            returncode = 0
            stdout = lsof_stdout
            stderr = ""

        return _R()

    with (
        patch("parbaked.cli.ops.socket.socket", _FakeSocketAlreadyListening),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_lsof_run),
    ):
        result = runner.invoke(app, ["dev", "--port", "8765"])
    assert result.exit_code == 1, result.output
    assert "Port 8765 is already in use" in result.output
    assert "4823" in result.output  # PID from lsof
    assert "Python" in result.output  # process name from lsof
    assert "kill 4823" in result.output


# ---------- Mechanism (b): boot-time fail-loud catch ----------
#
# Even with the pre-flight bind tightening, a microscopic window exists
# between our ``bind()`` close and uvicorn's ``bind()`` open. The
# fail-loud catch in ``_run_uvicorn_with_bind_check`` covers it: it
# captures uvicorn's stderr, scans for ``Errno 48`` / ``Address
# already in use`` / ``error while attempting to bind`` markers, and
# surfaces the parbaked friendly envelope (suppressing the raw
# traceback) when matched.


def test_dev_bootflight_catches_uvicorn_bind_failure(runner, tmp_path, monkeypatch) -> None:
    """Mechanism (b): uvicorn's bind fails AFTER both pre-flight
    probes passed (race winner grabbed the port in the microsecond
    window). We translate uvicorn's stderr into the friendly
    envelope, suppressing the raw Python traceback.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    _isolate_environ_keys(monkeypatch)

    # Simulate uvicorn writing its bind-failure to stderr, then exiting
    # non-zero. This is the exact uvicorn 0.20+ failure shape:
    # ``ERROR: [Errno 48] error while attempting to bind on address
    # ('127.0.0.1', 8765): address already in use`` plus a multi-line
    # asyncio traceback our wrapper must suppress.
    uvicorn_stderr = (
        "INFO:     Will watch for changes in these directories: ['/x']\n"
        "INFO:     Uvicorn running on http://127.0.0.1:8765\n"
        "ERROR:    [Errno 48] error while attempting to bind on address "
        "('127.0.0.1', 8765): address already in use\n"
        "Traceback (most recent call last):\n"
        '  File "/x/uvicorn/server.py", line 60, in run\n'
        "    return asyncio.run(self.serve(sockets=sockets))\n"
        "  ...\n"
        "OSError: [Errno 48] Address already in use\n"
        "sys:1: RuntimeWarning: coroutine 'Server.serve' was never awaited\n"
    )

    def fake_uvicorn_run(cmd, *args, env=None, check=False, stderr=None, **kwargs):
        # First call we see is for uvicorn (since lsof fires later inside
        # _emit_port_in_use via the friendly envelope re-emit, and that's
        # also patched here — return the uvicorn-failure shape for ALL
        # calls so the test pins the path without colour from lsof noise).
        if cmd[0] == "lsof":

            class _Lsof:
                returncode = 0
                stdout = ""  # no holder identified — minimal-image branch
                stderr = ""

            return _Lsof()

        # #876 wrapper passes ``stderr=<temp file object>`` so the
        # tail thread can scan uvicorn's stderr in real time. Mimic
        # the child writing to that file so the wrapper's
        # bind-failure detection has bytes to scan.
        if stderr is not None and hasattr(stderr, "write"):
            stderr.write(uvicorn_stderr)
            stderr.flush()

        class _R:
            returncode = 3  # uvicorn's failure RC

        return _R()

    with (
        patch("parbaked.cli.ops.socket.socket", _FakeSocketFree),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch(
            "parbaked.cli.ops.subprocess.run",
            side_effect=fake_uvicorn_run,
        ),
    ):
        result = runner.invoke(app, ["dev", "--port", "8765"])
    # RC normalised to 1 (the friendly-envelope contract), NOT uvicorn's
    # raw 3.
    assert result.exit_code == 1, result.output
    # Friendly envelope present.
    assert "Port 8765 is already in use" in result.output
    assert "--port 8766" in result.output  # +1 suggestion
    # Raw traceback + asyncio noise must be suppressed — the whole point
    # of the boot-time fail-loud catch is to NOT leak these. Lines that
    # arrived BEFORE the bind-failure marker (banner / INFO startup
    # lines) DO stream through, but the kernel-errno line and
    # everything after it is suppressed.
    assert "Traceback" not in result.output
    assert "never awaited" not in result.output
    assert "[Errno 48]" not in result.output


def test_dev_bootflight_catches_linux_errno_98(runner, tmp_path, monkeypatch) -> None:
    """Cross-platform: Linux uses ``[Errno 98]`` (vs macOS' ``[Errno 48]``)
    for EADDRINUSE. The marker list must cover both — without this, the
    fix that works on the developer's Mac would silently regress on
    every Linux CI runner and production deploy.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    _isolate_environ_keys(monkeypatch)

    uvicorn_stderr_linux = (
        "ERROR:    [Errno 98] error while attempting to bind on address "
        "('127.0.0.1', 8765): address already in use\n"
        "Traceback (most recent call last):\n"
        "  ...\n"
        "OSError: [Errno 98] Address already in use\n"
    )

    def fake_run(cmd, *args, stderr=None, **kwargs):
        if cmd[0] == "lsof":

            class _Lsof:
                returncode = 0
                stdout = ""
                stderr = ""

            return _Lsof()

        # Write uvicorn's "linux" stderr into the temp file the
        # wrapper passes via ``stderr=`` so the tail thread sees it.
        if stderr is not None and hasattr(stderr, "write"):
            stderr.write(uvicorn_stderr_linux)
            stderr.flush()

        class _R:
            returncode = 1

        return _R()

    with (
        patch("parbaked.cli.ops.socket.socket", _FakeSocketFree),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev", "--port", "8765"])
    assert result.exit_code == 1, result.output
    assert "Port 8765 is already in use" in result.output
    assert "Traceback" not in result.output
    assert "Errno 98" not in result.output


def test_dev_bootflight_passes_through_non_bind_uvicorn_errors(
    runner, tmp_path, monkeypatch
) -> None:
    """Mechanism (b) must NOT swallow uvicorn errors that aren't bind
    failures. Without this, a config error / app-import error /
    handler crash would silently get rewritten as "port in use",
    breaking debuggability.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    _isolate_environ_keys(monkeypatch)

    # An app-import error: uvicorn surfaces a different traceback shape
    # WITHOUT any bind-failure markers. Our wrapper must let this through
    # untouched and pass the RC through.
    uvicorn_stderr_other = (
        "Traceback (most recent call last):\n"
        '  File "/x/parbaked/runtime.py", line 1, in <module>\n'
        "    import nonexistent_module\n"
        "ImportError: No module named 'nonexistent_module'\n"
    )

    def fake_run(cmd, *args, stderr=None, **kwargs):
        # Write the non-bind error to the temp file so the wrapper's
        # tail thread sees it (and crucially, does NOT detect any
        # bind-failure marker in the text).
        if stderr is not None and hasattr(stderr, "write"):
            stderr.write(uvicorn_stderr_other)
            stderr.flush()

        class _R:
            returncode = 1

        return _R()

    with (
        patch("parbaked.cli.ops.socket.socket", _FakeSocketFree),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev", "--port", "8765"])
    # RC passes through (uvicorn's 1, not normalised — the
    # bind-failure-only normalisation must NOT apply here).
    assert result.exit_code == 1, result.output
    # Stderr streamed to the operator (we'd lose visibility otherwise).
    assert "ImportError" in result.output
    # We MUST NOT have surfaced the port-in-use envelope — that would
    # be a misleading translation of an unrelated error.
    assert "already in use" not in result.output


# ---------- Race simulation: the original a32 Phase 2D scenario ----------


def test_concurrent_dev_invocations_loser_surfaces_envelope(runner, tmp_path, monkeypatch) -> None:
    """Race simulation: the second of two concurrent ``parbaked dev``
    invocations surfaces the friendly envelope rather than a raw
    traceback.

    The a32 Phase 2D scenario shape:

    1. Operator types ``parbaked dev --port 8765`` in terminal A.
       Connect-probe says "free", bind-probe succeeds, uvicorn binds.
    2. Operator types ``parbaked dev --port 8765`` in terminal B
       milliseconds later. Connect-probe ALSO says "free" because the
       check happens in the parent CLI before the test sees terminal
       A's listener show up. The bind-probe (#876 mechanism (a))
       races kernel-side with terminal A — terminal A already holds
       the port, so terminal B's bind raises EADDRINUSE.

    We deterministically simulate that race in a SINGLE thread by
    running two sequential ``parbaked dev`` invocations where the
    bind-probe state mimics "another process has taken the port"
    between the two calls. This is the kernel's observable behaviour
    from terminal B's perspective — same observable, same friendly
    envelope, same RC=1, no raw traceback.

    Why single-threaded rather than ``threading.Thread`` × 2: typer's
    ``CliRunner`` uses ``click.testing`` which monkeypatches
    ``sys.stdout`` / ``sys.stderr`` globally — two parallel
    invocations corrupt each other's captured output and the test
    flakes. The sequential simulation exercises the EXACT same code
    path (``_port_bindable → False → _emit_port_in_use → typer.Exit(1)``)
    that the parallel scenario hits in real life; the only difference
    is determinism. See the per-mechanism tests above for the
    isolated cases.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    _isolate_environ_keys(monkeypatch)

    # Phase 1: terminal A's invocation succeeds. Connect-probe sees
    # "free" (no listener bound yet on a fresh runner), bind-probe
    # succeeds (no other holder), uvicorn spawns.
    captured_a: dict = {}
    with (
        patch("parbaked.cli.ops.socket.socket", _FakeSocketFree),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch(
            "parbaked.cli.ops.subprocess.run",
            side_effect=_capture_run(captured_a),
        ),
    ):
        result_a = CliRunner().invoke(app, ["dev", "--port", "8765"])
    assert result_a.exit_code == 0, result_a.output
    assert "cmd" in captured_a, "terminal A: uvicorn should have spawned"

    # Phase 2: terminal B's invocation racing against A. Connect-probe
    # ALSO says "free" — this is the a32 Phase 2D signal that the
    # connect-only #315 pre-flight missed. But bind-probe now loses
    # to kernel arbitration (terminal A holds the port). The bind
    # probe returns False → ``_emit_port_in_use`` → typer.Exit(1).
    captured_b: dict = {}
    with (
        patch("parbaked.cli.ops.socket.socket", _FakeSocketBindFails),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch(
            "parbaked.cli.ops.subprocess.run",
            side_effect=_capture_run(captured_b),
        ),
    ):
        result_b = CliRunner().invoke(app, ["dev", "--port", "8765"])
    assert result_b.exit_code == 1, result_b.output
    # Friendly envelope: the loser's stderr/output carries the
    # parbaked message, NOT a Python traceback.
    assert "Port 8765 is already in use" in result_b.output, (
        f"loser missing friendly envelope:\n{result_b.output!r}"
    )
    assert "Traceback" not in result_b.output, (
        f"loser leaked Python traceback:\n{result_b.output!r}"
    )
    assert "Errno 48" not in result_b.output, f"loser leaked raw errno text:\n{result_b.output!r}"
    # uvicorn must NOT have spawned for terminal B — the whole point of
    # mechanism (a) is to catch the collision pre-spawn.
    assert "cmd" not in captured_b or captured_b["cmd"][0] == "lsof", (
        f"terminal B: uvicorn was spawned despite race-loser: cmd={captured_b.get('cmd')!r}"
    )


def test_kernel_bind_arbitration_against_real_socket(runner, tmp_path, monkeypatch) -> None:
    """Race simulation against a REAL OS bind lock — not a thread-based
    fake. We hold a real loopback socket on a high random port, then
    invoke ``parbaked dev --port <held-port>``. The pre-flight
    bind-probe goes through the actual kernel arbitration (no
    mocking) and sees EADDRINUSE, just like the second of two
    concurrent ``parbaked dev`` invocations would.

    This is the most faithful reproduction of the a32 Phase 2D shape
    short of spawning two real subprocesses: the kernel's bind
    arbitration is the ACTUAL mechanism the fix relies on. Tests
    that mock the socket entirely (the sibling tests above) verify
    the code path; this one verifies the real-kernel signal flows
    through correctly.

    Uses an ephemeral port (port=0 then read back) so we don't collide
    with any service the test runner might have on a fixed port —
    the OS picks one nothing else owns.
    """
    import socket as _socket

    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    _isolate_environ_keys(monkeypatch)

    # Grab an ephemeral port and HOLD it for the duration of the test —
    # mimics the "another process is bound here" half of the race.
    holder_sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    holder_sock.bind(("127.0.0.1", 0))
    holder_sock.listen(1)
    held_port = holder_sock.getsockname()[1]

    try:
        captured: dict = {}

        def fake_run(cmd, *args, **kwargs):
            # Only lsof should be invoked (for holder identification);
            # uvicorn must NEVER spawn — the pre-flight catches the
            # collision.
            captured.setdefault("calls", []).append(cmd)
            if cmd[0] == "lsof":

                class _Lsof:
                    returncode = 0
                    # Returns empty so we degrade to the no-PID
                    # friendly-envelope branch — keeps the assertion
                    # platform-independent (lsof formatting differs).
                    stdout = ""
                    stderr = ""

                return _Lsof()

            class _R:
                returncode = 0
                stdout = ""
                stderr = ""

            return _R()

        # Pass through socket.socket — we want the REAL kernel
        # arbitration here, not the FakeSocket mock. Only patch
        # ``subprocess.run`` (so uvicorn doesn't actually exec).
        with (
            patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
            patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
        ):
            result = CliRunner().invoke(app, ["dev", "--port", str(held_port)])

        assert result.exit_code == 1, result.output
        assert f"Port {held_port} is already in use" in result.output, (
            f"real-kernel race missed:\n{result.output!r}"
        )
        # No raw traceback — the whole point of the bind tightening.
        assert "Traceback" not in result.output
        assert "Errno 48" not in result.output
        # uvicorn MUST NOT have spawned (mechanism (a) caught it
        # pre-spawn). Only lsof calls allowed.
        uvicorn_calls = [c for c in captured.get("calls", []) if c[0] != "lsof"]
        assert not uvicorn_calls, (
            f"uvicorn was spawned despite real-kernel race-loser: calls={uvicorn_calls!r}"
        )
    finally:
        holder_sock.close()


# ---------- Belt-and-braces: the friendly envelope shape ----------


def test_dev_friendly_envelope_includes_kill_hint_when_lsof_finds_pid(
    runner, tmp_path, monkeypatch
) -> None:
    """The boot-time fail-loud path goes through ``_emit_port_in_use``,
    which uses ``lsof`` to identify the holder PID. When lsof finds
    one, the envelope includes ``kill <pid>`` and the holder name —
    same shape as the pre-flight #315 path so operators see one
    consistent message regardless of which probe caught the
    collision.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    _isolate_environ_keys(monkeypatch)

    lsof_stdout = (
        "COMMAND  PID USER   FD   TYPE  DEVICE SIZE/OFF NODE NAME\n"
        "Python  9999  sam    3u  IPv4  0x123      0t0  TCP  *:8765 (LISTEN)\n"
    )

    uvicorn_stderr = (
        "ERROR:    [Errno 48] error while attempting to bind on address "
        "('127.0.0.1', 8765): address already in use\n"
    )

    def fake_run(cmd, *args, stderr=None, **kwargs):
        if cmd[0] == "lsof":

            class _Lsof:
                returncode = 0
                stdout = lsof_stdout
                stderr = ""

            return _Lsof()

        # Write the bind-failure spew to the temp file the wrapper
        # passes via ``stderr=``.
        if stderr is not None and hasattr(stderr, "write"):
            stderr.write(uvicorn_stderr)
            stderr.flush()

        class _R:
            returncode = 1

        return _R()

    with (
        patch("parbaked.cli.ops.socket.socket", _FakeSocketFree),
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=fake_run),
    ):
        result = runner.invoke(app, ["dev", "--port", "8765"])
    assert result.exit_code == 1
    assert "Port 8765 is already in use by Python (pid 9999)" in result.output
    assert "kill 9999" in result.output
    assert "--port 8766" in result.output


# ---------- TIME_WAIT ----------


@pytest.mark.skipif(os.name != "posix", reason="SO_REUSEADDR is POSIX-only here")
def test_port_bindable_accepts_time_wait_port(hermetic_parbaked_env: None) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)) as client:
            conn, _ = server.accept()
            # Closing the server side first leaves the port in TIME_WAIT.
            conn.close()
            assert client.recv(1) == b""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as plain:
        with pytest.raises(OSError) as excinfo:
            plain.bind(("127.0.0.1", port))
        assert excinfo.value.errno == errno.EADDRINUSE
    assert _port_bindable("127.0.0.1", port) is True


def test_port_bindable_rejects_active_listener(hermetic_parbaked_env: None) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        assert _port_bindable("127.0.0.1", server.getsockname()[1]) is False
