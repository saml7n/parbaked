"""Signals delivered only to the dev runner must stop its listener."""

import contextlib
import http.client
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name != "posix", reason="POSIX PID signals and process groups")
@pytest.mark.parametrize(
    ("signum", "drain"),
    [("SIGINT", False), ("SIGTERM", False), ("SIGHUP", False), ("SIGTERM", True)],
)
def test_dev_runner_stops_uvicorn_reload_listener(tmp_path: Path, signum: str, drain: bool) -> None:
    app = "from fastapi import FastAPI\napp = FastAPI()\n"
    if drain:
        app += (
            "import asyncio\nfrom pathlib import Path\n"
            "@app.get('/slow')\n"
            "async def slow():\n"
            "    Path('request-started').touch()\n"
            "    await asyncio.sleep(6)\n"
            "    return {'finished': True}\n"
            "@app.on_event('shutdown')\n"
            "async def shutdown():\n"
            "    await asyncio.sleep(5)\n"
            "    Path('shutdown-finished').touch()\n"
        )
    (tmp_path / "sample.py").write_text(app)
    with socket.socket() as candidate:
        candidate.bind(("127.0.0.1", 0))
        port = candidate.getsockname()[1]

    server = (
        "import os, sys; from pathlib import Path; "
        "Path('uvicorn.pid').write_text(str(os.getpid())); "
        "os.execv(sys.executable, [sys.executable, '-m', 'uvicorn', *sys.argv[1:]])"
    )
    runner = (
        "import os, sys; from parbaked.cli.ops import _run_uvicorn_with_bind_check; "
        "sys.exit(_run_uvicorn_with_bind_check(sys.argv[2:], env=os.environ.copy(), "
        "port=int(sys.argv[1])))"
    )
    pid_file = tmp_path / "uvicorn.pid"
    log = tmp_path / "dev.log"
    with log.open("w") as output:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                runner,
                str(port),
                sys.executable,
                "-c",
                server,
                "sample:app",
                "--port",
                str(port),
                "--reload",
            ],
            cwd=tmp_path,
            env={"PATH": os.defpath},
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and proc.poll() is None:
                with contextlib.closing(
                    http.client.HTTPConnection("127.0.0.1", port, timeout=0.2)
                ) as conn:
                    try:
                        conn.request("GET", "/openapi.json")
                        if conn.getresponse().status == 200:
                            break
                    except OSError:
                        time.sleep(0.05)
            else:
                pytest.fail(f"Uvicorn did not start:\n{log.read_text()}")

            sig = getattr(signal, signum)
            if drain:
                with contextlib.closing(
                    http.client.HTTPConnection("127.0.0.1", port, timeout=12)
                ) as conn:
                    conn.request("GET", "/slow")
                    deadline = time.monotonic() + 5
                    while not (tmp_path / "request-started").exists():
                        assert time.monotonic() < deadline, log.read_text()
                        time.sleep(0.05)
                    proc.send_signal(sig)
                    response = conn.getresponse()
                    assert response.status == 200
                    assert response.read() == b'{"finished":true}'
            else:
                proc.send_signal(sig)
            assert proc.wait(timeout=20) == 0
            if drain:
                assert (tmp_path / "shutdown-finished").exists()
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid_file.read_text()), 0)
            with socket.socket() as probe:
                probe.settimeout(0.5)
                assert probe.connect_ex(("127.0.0.1", port)) != 0
        finally:
            if pid_file.exists():
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(int(pid_file.read_text()), signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
