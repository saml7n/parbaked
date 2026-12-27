"""Regression tests for ``parbaked dev`` SIGTERM/SIGINT child teardown."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from parbaked.cli.ops import _terminate_and_reap

pytestmark = [
    pytest.mark.usefixtures("hermetic_parbaked_env"),
    pytest.mark.skipif(os.name == "nt", reason="POSIX SIGTERM/SIGINT process-group semantics"),
]


def _venv_script(name: str) -> Path:
    scripts_dir = Path(sys.executable).parent
    candidate = scripts_dir / name
    assert candidate.is_file(), f"Expected console script {name!r} in {scripts_dir}"
    return candidate


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _port_accepts_connection(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _wait_for_health(port: int, proc: subprocess.Popen[str], timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/health"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            pytest.fail(
                f"parbaked dev exited early ({proc.returncode}):\nstdout:\n{out}\nstderr:\n{err}"
            )
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.15)
    pytest.fail(f"Timed out waiting for {url} to become healthy")


def _minimal_project(tmp_path: Path, *, with_sse: bool = False) -> Path:
    (tmp_path / "parbaked.toml").write_text('app_name = "sigterm-test"\n', encoding="utf-8")
    routes_dir = tmp_path / "routes"
    routes_dir.mkdir(exist_ok=True)
    if with_sse:
        (routes_dir / "stream.py").write_text(
            "import asyncio\n"
            "from fastapi import APIRouter\n"
            "from fastapi.responses import StreamingResponse\n\n"
            "router = APIRouter()\n\n"
            "@router.get('/events')\n"
            "async def events():\n"
            "    async def gen():\n"
            "        yield 'data: ready\\n\\n'\n"
            "        while True:\n"
            "            await asyncio.sleep(1)\n"
            "            yield 'data: ping\\n\\n'\n"
            "    return StreamingResponse(gen(), media_type='text/event-stream')\n",
            encoding="utf-8",
        )
    return tmp_path


_POSIX_SIGNALS = [
    sig
    for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGHUP", None))
    if sig is not None
]


@pytest.mark.parametrize("sig", _POSIX_SIGNALS)
def test_dev_signal_terminates_and_reaps_child_server(tmp_path: Path, sig: int) -> None:
    """Sending SIGTERM, SIGINT, or SIGHUP to ``parbaked dev`` must stop its child uvicorn server."""
    project = _minimal_project(tmp_path)
    port = _free_port()
    script = _venv_script("parbaked")
    proc = subprocess.Popen(
        [str(script), "dev", "--no-reload", "--port", str(port)],
        cwd=project,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for_health(port, proc)
        proc.send_signal(sig)
        rc = proc.wait(timeout=12)
        assert rc == 0
        # Give the OS a brief moment to release the socket if needed, then verify no orphan listens.
        deadline = time.monotonic() + 3.0
        while _port_accepts_connection(port) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _port_accepts_connection(port), (
            f"Orphaned uvicorn still listening on port {port}"
        )
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_dev_sigterm_with_open_sse_stream_cleans_up_child(tmp_path: Path) -> None:
    """SIGTERM to ``parbaked dev`` with an open SSE stream must still terminate the child server."""
    project = _minimal_project(tmp_path, with_sse=True)
    port = _free_port()
    script = _venv_script("parbaked")
    proc = subprocess.Popen(
        [str(script), "dev", "--no-reload", "--port", str(port)],
        cwd=project,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    sse_ready = threading.Event()
    sse_stop = threading.Event()

    def _hold_sse() -> None:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/stream/events", timeout=15) as r:
                first_line = r.readline()
                if b"ready" in first_line:
                    sse_ready.set()
                while not sse_stop.is_set():
                    chunk = r.readline()
                    if not chunk:
                        break
        except OSError:
            pass

    sse_thread = threading.Thread(target=_hold_sse, daemon=True)
    try:
        _wait_for_health(port, proc)
        sse_thread.start()
        assert sse_ready.wait(timeout=5.0), "SSE stream did not emit initial event"

        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=15)
        assert rc == 0
        deadline = time.monotonic() + 3.0
        while _port_accepts_connection(port) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _port_accepts_connection(port), (
            f"Orphaned uvicorn still listening on port {port} after SIGTERM with open SSE stream"
        )
    finally:
        sse_stop.set()
        sse_thread.join(timeout=2)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="SIGHUP is POSIX-only")
def test_dev_reload_mode_sighup_stops_worker_server(tmp_path: Path) -> None:
    """SIGHUP on default reload-mode ``parbaked dev`` must also stop the uvicorn worker."""
    project = _minimal_project(tmp_path)
    port = _free_port()
    script = _venv_script("parbaked")
    proc = subprocess.Popen(
        [str(script), "dev", "--port", str(port)],
        cwd=project,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for_health(port, proc)
        proc.send_signal(signal.SIGHUP)
        rc = proc.wait(timeout=12)
        assert rc == 0
        deadline = time.monotonic() + 3.0
        while _port_accepts_connection(port) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _port_accepts_connection(port), (
            f"Orphaned reload-mode uvicorn worker still listening on port {port} after SIGHUP"
        )
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_terminate_and_reap_escalates_to_sigkill_on_stubborn_child() -> None:
    """``_terminate_and_reap`` must escalate to SIGKILL and reap a child ignoring SIGTERM."""
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
        ],
        start_new_session=True,
    )
    try:
        time.sleep(0.2)
        _terminate_and_reap(proc, sig=signal.SIGTERM, grace_timeout=0.3)
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
