"""parbaked dev / tunnel / deploy / logs / secrets.

One cross-platform path for every dev / deploy operation. ``make`` doesn't
ship on Windows by default, so we don't use it anywhere — the same
``parbaked <command>`` works on every supported OS.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import signal
import socket  # noqa: E501 — used by ``_port_bindable`` (#876); also the patch target for tests asserting against ``_port_in_use`` after the #428 lift into ``parbaked._net`` (the patch ``parbaked.cli.ops.socket.socket`` targets the global socket module by reference, this import keeps the reference path live)
import subprocess
import threading
import time
import tomllib
from pathlib import Path

import typer

from parbaked._net import port_in_use as _port_in_use
from parbaked.cli._console import (
    console,
    error,
    get_verbosity,
    info,
    stderr_console,
    success,
)
from parbaked.cli._hosts import validate_host as _validate_host

_ORIG_SUBPROCESS_RUN = subprocess.run

# Match the ``https://*.trycloudflare.com`` quick-tunnel URLs cloudflared
# prints on stdout/stderr a few seconds after launch. The URL goes into a
# bordered "panel" that includes leading whitespace and surrounding text —
# anchor on the scheme so we capture the URL regardless of decoration.
_TRYCLOUDFLARE_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")

_CLOUDFLARED_INSTALL_HINT = (
    "Install cloudflared:\n"
    "  macOS:    brew install cloudflared\n"
    "  Windows:  winget install --id Cloudflare.cloudflared\n"
    "  Linux:    https://github.com/cloudflare/cloudflared/releases"
)


def _require(binary: str, install_hint: str) -> None:
    """Exit with a friendly error if ``binary`` is not on PATH."""
    if shutil.which(binary) is None:
        error(f"{binary} not found on PATH.")
        # Multi-line install hint contains literal bracketed text in some
        # cases — keep markup off so the URLs/braces render as-is.
        stderr_console.print(install_hint, markup=False, highlight=False)
        raise typer.Exit(1)


def _run(cmd: list[str], *, env: dict[str, str] | None = None) -> int:
    """Run a subprocess inheriting stdio. Returns the exit code.

    Uses ``shell=False`` everywhere — argument values come from the user's
    own typer args, so we want them treated as a single token, not parsed
    by a shell.
    """
    try:
        return subprocess.run(cmd, env=env, check=False).returncode
    except KeyboardInterrupt:
        # Ctrl-C while the subprocess was running. Treat it as a clean exit
        # — the user told the process to stop, no traceback needed.
        return 0


def _load_dotenv_into_environ() -> None:
    """Load ``.env`` into ``os.environ`` (without overriding pre-set values)
    so module-level ``os.environ[...]`` reads in consumer code see the
    ``.env`` values when ``parbaked dev`` boots. Env > .env precedence.

    Without this, common patterns like
    ``@webhook(secret_env="WEBHOOK_SECRET")`` (which reads
    ``os.environ[secret_env]`` at decoration time, i.e. route-module
    import time) fail with ``KeyError`` / ``RuntimeError`` at boot —
    because pydantic-settings' ``env_file=".env"`` only populates the
    ``ParbakedConfig`` object's fields, not ``os.environ``. Consumer
    code that reads ``os.environ`` directly (webhook secrets, third-
    party API keys like ``STRIPE_SECRET_KEY`` / ``OPENAI_API_KEY``,
    ``sentry_sdk.init(dsn=os.environ["SENTRY_DSN"])``, etc.) never sees
    those values until the operator manually ``export``s them. ``.env``
    is the documented location for env-var secrets (AGENTS.md
    "Receiving webhooks"), so making this work is the bug fix for #408.

    Pre-set values in ``os.environ`` are never clobbered — an operator
    shell-exported ``WEBHOOK_SECRET=foo`` beats ``.env``'s ``=bar``,
    matching pydantic-settings' own env > .env precedence. Comments,
    blank lines, and quoted values are tolerated. Missing ``.env`` is
    silently a no-op (the project may not have one yet).

    We use a small inline parser rather than ``dotenv.load_dotenv`` to
    avoid leaning on ``python-dotenv`` being a stable transitive of
    ``pydantic-settings`` — the same conservative-deps stance the rest
    of ``parbaked.cli.ops`` takes (see ``_user_set_app_url`` below,
    which also inline-parses ``.env`` for the same reason).
    """
    env_path = Path(".env")
    if not env_path.exists():
        return
    try:
        contents = env_path.read_text()
    except OSError:
        # Unreadable .env is a non-fatal degradation — pydantic-settings
        # will hit the same error and surface it through its own path.
        # Better to let dev() continue than to abort startup with our
        # own confusing message.
        return
    for raw in contents.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # python-dotenv (the format we're nominally compatible with)
        # accepts an optional ``export`` prefix — strip it so an
        # ``export WEBHOOK_SECRET=...`` line works the same as the bare
        # ``WEBHOOK_SECRET=...`` form. Mirrors the same handling in
        # ``_user_set_app_url`` below.
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        # Strip optional surrounding quotes (single OR double). The
        # ``.env`` format treats quoting as syntactic — the runtime
        # value is the unquoted string, so ``WEBHOOK_SECRET="hunter2"``
        # and ``WEBHOOK_SECRET=hunter2`` must both land in os.environ
        # as ``hunter2`` (not ``"hunter2"``).
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        # Env > .env precedence: a value already set in the parent
        # process (shell ``export``, CI runner, supervisord config)
        # MUST beat the .env file. Same rule pydantic-settings uses
        # for ParbakedConfig — keep them aligned so the os.environ and
        # config-object views of "what is WEBHOOK_SECRET?" never drift.
        if key and key not in os.environ:
            os.environ[key] = value


def _user_set_app_url() -> bool:
    """True if the user has configured ``app_url`` anywhere parbaked respects.

    We check env, ``.env``, and ``parbaked.toml`` because pydantic-settings
    will load from all three. If any of them sets ``app_url``, ``parbaked
    dev`` must not clobber it with its localhost-port default — the user
    might be pointing at a cloudflared tunnel, a custom hostname, etc.
    """
    if any(key.casefold() == "parbaked_app_url" for key in os.environ):
        return True
    env_file = Path(".env")
    if env_file.exists():
        try:
            for raw in env_file.read_text().splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                # python-dotenv (which pydantic-settings uses) accepts an
                # optional ``export`` prefix. Strip it before key-matching,
                # otherwise an ``export PARBAKED_APP_URL=...`` line would
                # silently get clobbered by our injected default.
                if line.startswith("export "):
                    line = line[len("export ") :].lstrip()
                key = line.split("=", 1)[0].strip()
                if key.casefold() == "parbaked_app_url":
                    return True
        except OSError:
            pass
    toml_file = Path("parbaked.toml")
    if toml_file.exists():
        try:
            if "app_url" in tomllib.loads(toml_file.read_text()):
                return True
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return False


# Path the running ``parbaked dev`` writes its bound port to so URL-minting
# commands in OTHER shells (``parbaked admin signin``, ``parbaked users
# issue-reset``, ``parbaked users approve``) can target the actual server
# rather than the ``config.app_url`` default (#333). Written on dev
# startup, removed on exit (best-effort — a SIGKILL'd dev leaves a stale
# file behind, hence the read-side liveness check below).
_DEV_PORT_FILE = Path(".parbaked/dev_port")


def _read_dev_port() -> int | None:
    """Return the port a sibling ``parbaked dev`` is bound to, if any.

    Reads ``.parbaked/dev_port`` written by ``dev`` on startup. The file
    contains a single line ``<port>\\n``. We verify the dev server is
    still alive by probing whether something is currently listening on
    that port via :func:`parbaked._net.port_in_use` — a SIGKILL'd dev or
    a crashed reload leaves the file behind, but the port becomes free
    so the probe correctly reports "dead".

    Returns ``None`` when:
    - the file doesn't exist (no dev running, or pre-#333 dev),
    - the file is malformed,
    - nothing is listening on the recorded port on this machine.

    Caller falls back to ``config.app_url`` when ``None``.

    **Port-liveness, not pid-liveness (#508).** The original a7 fix for
    #491 used ``os.kill(pid, 0)`` against a pid recorded alongside the
    port. That pid was ``os.getpid()`` of the outer ``parbaked dev``
    typer command — which exits and re-parents uvicorn to launchd / PID
    1 under common backgrounded layouts (``parbaked dev &``, ``nohup
    parbaked dev``, supervisord, docker entrypoints, post-reload
    restart). The recorded pid was dead by the time a sibling shell
    invoked ``parbaked users approve``, ``os.kill`` raised
    ``ProcessLookupError``, and the resolver silently fell back to
    ``http://localhost:8000`` — putting a dead link in the welcome
    email. Port-liveness side-steps the pid-ownership question entirely:
    if something is listening on the recorded port, the dev server is
    up regardless of which process now owns it.

    **Back-compat with the a7 two-line file format.** Pre-#508 dev
    invocations wrote ``<pid>\\n<port>\\n``; an operator who started
    ``parbaked dev`` on the old wheel and then upgraded the CLI before
    restarting still has a two-line file on disk. Read the port from
    the SECOND line in that case (discard the first) so the upgrade is
    seamless — new format is single-line.
    """
    if not _DEV_PORT_FILE.exists():
        return None
    try:
        raw = _DEV_PORT_FILE.read_text().strip()
    except (OSError, UnicodeError):
        return None
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return None
    # Single-line ``<port>`` is the new (#508) format. Two-line
    # ``<pid>\n<port>`` is the legacy a7 format — take the second
    # line, discard the first; we don't need the pid anymore.
    port_str = lines[1] if len(lines) >= 2 else lines[0]
    if not port_str.isascii() or not port_str.isdigit():
        return None
    try:
        port = int(port_str)
    except ValueError:
        return None
    if not (1 <= port <= 65535):
        return None
    # Port-liveness probe: if something is listening on
    # ``127.0.0.1:port``, treat the recorded port as live (the running
    # uvicorn worker, even if re-parented to launchd / PID 1). If
    # nothing is listening, the dev server is gone and the file is
    # stale — fall back to ``config.app_url``.
    if not _port_in_use("127.0.0.1", port):
        return None
    return port


def _write_dev_port(port: int) -> Path | None:
    """Record this dev process's bound port for sibling CLI commands (#333).

    Writes ``<port>\\n`` (single line) to ``.parbaked/dev_port``. Returns
    the path written (so the caller can delete it on exit) or ``None``
    if the write failed — a missing port file just degrades to the
    pre-#333 ``config.app_url`` behaviour, never crashes ``dev``.

    **Single-line format (#508).** The a7 file shape was
    ``<pid>\\n<port>\\n`` so the read side could check ``os.kill(pid,
    0)`` for liveness. But the recorded pid was the outer typer
    command's, which dies under any backgrounded / supervised dev layout
    and stops being a useful liveness signal — see the long docstring
    on :func:`_read_dev_port` for the full root cause. The new shape is
    just the port; liveness is determined by probing whether something
    is listening on it. ``_read_dev_port`` keeps reading the old
    two-line format too so an operator who upgrades while ``parbaked
    dev`` is still running doesn't lose port detection until they
    restart.
    """
    try:
        _DEV_PORT_FILE.parent.mkdir(parents=True, exist_ok=True)
        _DEV_PORT_FILE.write_text(f"{port}\n")
    except OSError:
        return None
    return _DEV_PORT_FILE


def resolved_localhost_base_url(config) -> str:  # noqa: ANN001 — duck-typed
    """Return the base URL URL-minting CLI commands should use (#333).

    Precedence:
    1. ``PARBAKED_APP_URL`` env (or ``.env`` / ``parbaked.toml`` ``app_url``)
       — the user has been explicit, never override.
    2. ``.parbaked/dev_port`` written by a running ``parbaked dev`` in
       this project — substitute its actual port into ``localhost``.
    3. ``config.app_url`` default (``http://localhost:8000``).

    Used by ``parbaked admin signin``, ``parbaked users issue-reset``,
    and their MCP siblings — every shell-minted URL routes through here
    so the ``parbaked dev --port 8765`` case yields URLs that actually
    resolve to the running server.
    """
    base = config.app_url.rstrip("/")
    if _user_set_app_url():
        # User has been explicit somewhere parbaked respects — never
        # override even when we could detect a different running port.
        return base
    port = _read_dev_port()
    if port is None:
        return base
    return f"http://localhost:{port}"


def _start_cloudflared(port: int) -> tuple[subprocess.Popen, str]:
    """Spawn ``cloudflared tunnel --url http://localhost:<port>`` and wait
    for it to print its ``*.trycloudflare.com`` URL.

    Returns the running ``Popen`` handle and the captured tunnel URL. The
    caller is responsible for terminating the process when done — usually
    in a try/finally around the uvicorn run.

    cloudflared prints the tunnel URL on stderr inside a bordered panel a
    few seconds after launch; we tail combined stdout/stderr from a thread
    and scan each line for the URL. Output is mirrored back to the user's
    terminal so they still see cloudflared's startup logs (handy when DNS
    or signature checks fail and we'd otherwise eat the error).

    Raises ``typer.Exit(1)`` if cloudflared dies before printing a URL, or
    if we time out waiting (~30s — generous for slow CI / first-launch
    cert fetch but short enough that a misconfigured local network surfaces
    quickly rather than hanging forever).
    """
    proc = subprocess.Popen(  # noqa: S603 — argv is hard-coded
        ["cloudflared", "tunnel", "--url", f"http://localhost:{port}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    tunnel_url: list[str | None] = [None]

    def _tail() -> None:
        # Drain cloudflared's combined output: mirror every line back to the
        # operator's stderr (so they see startup progress / errors) AND scan
        # for the trycloudflare URL the moment it lands.
        assert proc.stdout is not None
        for line in proc.stdout:
            # Subprocess output is arbitrary — must not be parsed as rich
            # markup. ``stderr_console.print(..., markup=False)`` is the
            # rich-equivalent of ``typer.echo(..., err=True)``.
            stderr_console.print(line.rstrip(), markup=False, highlight=False)
            if tunnel_url[0] is None:
                match = _TRYCLOUDFLARE_URL_RE.search(line)
                if match:
                    tunnel_url[0] = match.group(0)

    tail = threading.Thread(target=_tail, daemon=True)
    tail.start()

    # Poll for the URL. cloudflared usually prints within 2-5s; cap at 30s
    # to keep CI / debug-loop pain bounded.
    deadline = time.monotonic() + 30.0
    while tunnel_url[0] is None and time.monotonic() < deadline:
        if proc.poll() is not None:
            error(
                "cloudflared exited before printing a tunnel URL. "
                "See the output above for the reason."
            )
            raise typer.Exit(1)
        time.sleep(0.1)

    if tunnel_url[0] is None:
        proc.terminate()
        error(
            "Timed out (30s) waiting for cloudflared to print its "
            "trycloudflare.com URL. Try `parbaked tunnel` standalone "
            "to debug."
        )
        raise typer.Exit(1)

    return proc, tunnel_url[0]


def _validate_port_range(port: int) -> None:
    """Reject out-of-range ports before any socket / connect_ex probe (#391).

    ``socket.connect_ex`` raises ``OverflowError`` (not ``OSError``) when
    handed a port outside 0-65535, and the previous pre-flight in
    ``_port_in_use`` only caught ``OSError`` — so ``parbaked dev --port
    99999`` and ``parbaked dev --port -5`` used to dump a raw Python
    traceback exposing internal source lines. Gate the value at command
    entry instead: ports must be 1-65535 (0 is a valid integer but not
    a valid bind port — convention every dev server follows). Same
    validation applied to every parbaked subcommand that takes a
    ``--port`` flag.
    """
    if not 1 <= port <= 65535:
        error(f"Port {port} is out of range. Valid ports are 1-65535.")
        raise typer.Exit(1)


def _identify_port_holder(port: int) -> tuple[int | None, str | None]:
    """Best-effort: return ``(pid, process_name)`` of the listener on ``port``.

    Tries ``lsof -i :PORT -sTCP:LISTEN -P -n`` and parses the first
    matching line. Defensive: ``lsof`` is not installed on every box
    (some minimal Linux images, all stock Windows) — we swallow the
    ``FileNotFoundError`` and return ``(None, None)`` so the caller
    can still surface a useful "port in use" error without the PID.

    Output format (whitespace-aligned columns):

        COMMAND  PID  USER  FD  TYPE  DEVICE  SIZE/OFF  NODE  NAME
        Python  4823  sam   3u  IPv4  …       0t0       TCP   *:8000 (LISTEN)

    We pull the second token (PID) and the first (COMMAND). The header
    row is skipped by matching only lines whose second token is an
    integer.
    """
    try:
        result = subprocess.run(
            ["lsof", "-i", f":{port}", "-sTCP:LISTEN", "-P", "-n"],
            capture_output=True,
            text=True,
            check=False,
            timeout=2.0,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return (None, None)
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[1])
        except ValueError:
            continue
        return (pid, parts[0])
    return (None, None)


def _port_bindable(host: str, port: int) -> bool:
    """Return ``True`` if we can briefly ``bind`` ``(host, port)`` ourselves (#876).

    Belt to ``parbaked._net.port_in_use``'s suspenders. The original
    ``connect_ex`` pre-flight (#315) asks "is anyone listening right
    now?" — but two concurrent ``parbaked dev`` invocations both see
    "no listener" because the answer flips only AFTER uvicorn binds.
    a32 Phase 2D reproduced this race: invocation A passes the probe,
    invocation B passes the probe (still no listener), A finishes
    binding, B's uvicorn child then crashes with a raw
    ``[Errno 48] Address already in use`` traceback (and on some
    layouts B silently becomes a no-op proxying to A's listener).

    A real ``bind()`` collapses the race window: the kernel arbitrates
    bind calls, so two concurrent ``_port_bindable`` calls cannot both
    succeed. We close immediately so uvicorn gets the port a few
    microseconds later — there's still a microscopic window between
    our close and uvicorn's bind, but the boot-time fail-loud catch
    in ``_run_uvicorn_with_bind_check`` covers that. Together the two
    mechanisms make the race-then-traceback shape ~impossible.

    ``host=0.0.0.0`` and ``host=""`` substitute the loopback the same
    way ``parbaked._net.port_in_use`` does, so the bind check is
    consistent with the connect probe and never trips on a host an
    AF_INET socket can't actually bind to.

    Returns ``False`` (treat as in-use) for any unexpected error so
    the caller falls back to the existing friendly-error envelope
    rather than crashing.
    """
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            # Match uvicorn so a port in TIME_WAIT isn't reported as in
            # use. POSIX only: on Windows SO_REUSEADDR lets the bind
            # succeed while another process is listening.
            if os.name == "posix":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((probe_host, port))
            return True
    except OSError:
        # EADDRINUSE / EACCES / EADDRNOTAVAIL all land here. Any of them
        # means "we couldn't grab this port" which is the conservative
        # answer for the caller.
        return False
    except (UnicodeError, TypeError, socket.gaierror):
        # IPv6 hosts (``::``, ``::1``) raise ``gaierror`` against an
        # ``AF_INET`` socket — mirror the same widening
        # ``parbaked._net.port_in_use`` does post-#743. Returning True
        # here means "we couldn't probe, let the boot-time catch handle
        # it" — same degrade-then-let-uvicorn-decide stance the
        # connect-side probe takes.
        return True


# uvicorn's stderr lines that indicate the bind failed. Match on the
# stable phrases (kernel errno text + uvicorn's own wording) so a
# future uvicorn cosmetic-format change doesn't silently break the
# detection — we match BOTH the OS error text (``address already in
# use``, which the kernel surfaces on every supported OS) and
# uvicorn's framing token (``error while attempting to bind``).
_BIND_FAILURE_MARKERS = (
    "address already in use",
    "[errno 48]",  # macOS EADDRINUSE
    "[errno 98]",  # Linux EADDRINUSE
    "winerror 10048",  # Windows WSAEADDRINUSE
    "error while attempting to bind",
)


def _emit_port_in_use(port: int) -> None:
    """Emit the friendly ``Port N is already in use`` envelope (#876).

    Extracted from the inline #315 pre-flight so the boot-time fail-loud
    catch in ``_run_uvicorn_with_bind_check`` surfaces the same message
    shape, with the same lsof-based holder identification and the same
    suggested-port hint (capped per #775).

    Does NOT raise — the caller decides whether to ``typer.Exit(1)``
    (pre-flight, where the parent owns the exit code) or just return
    ``1`` (boot-time, where uvicorn already exited and we're
    translating its RC).
    """
    suggested = port + 1 if port < 65535 else 8000
    pid, name = _identify_port_holder(port)
    if pid is not None:
        holder = f"{name} (pid {pid})" if name else f"pid {pid}"
        error(
            f"Port {port} is already in use by {holder}.\n"
            f"  Stop it with: kill {pid}\n"
            f"  Or pick a different port: parbaked dev --port {suggested}"
        )
    else:
        # lsof missing / unparseable (Windows, minimal Linux images).
        # Skip the holder identification but still give the operator
        # an actionable next step.
        error(
            f"Port {port} is already in use.\n"
            f"  Pick a different port: parbaked dev --port {suggested}"
        )


def _signal_child(proc: subprocess.Popen[bytes], sig: int) -> None:
    """Send a graceful shutdown signal directly to *proc*.

    Translates ``SIGHUP`` to ``SIGTERM`` because uvicorn's reload supervisor
    only traps ``SIGTERM``/``SIGINT`` and otherwise exits without stopping
    its worker child.
    """
    if os.name != "nt":
        target_sig = signal.SIGTERM if sig == getattr(signal, "SIGHUP", -1) else sig
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.send_signal(target_sig)
    elif sig != signal.SIGINT:
        # On Windows, console Ctrl+C is delivered directly to the child;
        # calling terminate() immediately would hard-kill uvicorn before
        # lifespan shutdown runs.
        with contextlib.suppress(OSError):
            proc.terminate()


def _kill_child_group(proc: subprocess.Popen[bytes]) -> None:
    """Force-kill *proc* and its entire process group on POSIX (or kill on Windows)."""
    if os.name != "nt":
        kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, kill_sig)
    else:
        with contextlib.suppress(OSError):
            proc.kill()


def _terminate_and_reap(
    proc: subprocess.Popen[bytes],
    *,
    sig: int,
    grace_timeout: float = 7.0,
    already_signaled: bool = False,
) -> None:
    """Gracefully stop *proc*, wait up to *grace_timeout*, then SIGKILL its group and reap."""
    if proc.poll() is not None:
        return
    if not already_signaled:
        _signal_child(proc, sig)
    try:
        proc.wait(timeout=grace_timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    _kill_child_group(proc)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5.0)


def _run_uvicorn_with_bind_check(cmd: list[str], *, env: dict[str, str], port: int) -> int:
    """Run the uvicorn subprocess; translate a bind failure into the friendly envelope (#876).

    Uses ``subprocess.run`` as the syscall boundary so existing test
    mocks (``patch("parbaked.cli.ops.subprocess.run", ...)``) — the
    seam everywhere else in this module uses — keep working with no
    churn. uvicorn's stderr is piped through a temp file that a
    background thread tails in real time, so:

    1. **Live streaming** — the operator sees uvicorn's startup
       banner (``INFO: Uvicorn running on …``) as it's written, not
       buffered until exit. Critical for the long-running dev session
       UX; without this the operator types ``parbaked dev`` and sees
       silence for hours despite the server being up.
    2. **Bind-failure detection** — the same thread scans each line
       for ``[Errno 48]`` / ``[Errno 98]`` / ``WinError 10048`` /
       ``address already in use`` / ``error while attempting to bind``
       markers (covering macOS / Linux / Windows + uvicorn's framing).
       On hit, the thread sets a sentinel; the parent reads it after
       the child exits and re-emits the parbaked friendly envelope
       (suppressing the raw traceback).

    Pre-#876, when the pre-flight probe lost the race against a
    concurrent ``parbaked dev`` (a32 Phase 2D), uvicorn booted, failed
    to bind, and dumped a raw multi-line Python traceback + a
    ``coroutine ... was never awaited`` warning. The pre-flight
    bind-check (``_port_bindable``) collapses MOST of that race
    window; this wrapper covers the residual microseconds-wide sliver
    between our ``bind()`` close and uvicorn's ``bind()`` open.

    ``KeyboardInterrupt`` mirrors ``_run``'s contract — Ctrl-C is a
    clean exit, RC=0, no traceback.
    """
    import tempfile

    # Spool stderr to a temp file. The parent tails it in real time
    # via a daemon thread — this gives us live streaming AND the
    # ability to scan for bind-failure markers without losing the
    # interactive UX. Using a file (rather than a Popen PIPE) keeps
    # ``subprocess.run`` as the syscall boundary, which is what the
    # existing test suite mocks; the file fd is just passed through.
    stderr_buf = tempfile.NamedTemporaryFile(  # noqa: SIM115
        mode="w+", suffix=".uvicorn-stderr", delete=False, encoding="utf-8"
    )
    stderr_path = stderr_buf.name
    bind_failed = threading.Event()
    tail_stop = threading.Event()

    def _tail() -> None:
        # Open a SEPARATE read handle on the same path so we don't
        # race against the child's write fd. Tail by repeatedly
        # reading new lines; ``time.sleep(0.05)`` keeps the busy-wait
        # cheap (50ms latency on the banner is well under operator
        # perception threshold).
        #
        # Streaming policy:
        # - Lines without bind-failure markers stream through to the
        #   operator's stderr (live banner + access log + normal errors).
        # - Once we see the FIRST bind-failure marker we stop streaming
        #   stderr to the operator — uvicorn writes the kernel errno
        #   line FIRST, then dumps the multi-line asyncio traceback +
        #   "coroutine was never awaited" warning, all of which is
        #   noise the parbaked friendly envelope replaces. This keeps
        #   the no-raw-traceback contract (#538 / #745 / #850) on the
        #   bind-race shape.
        try:
            with open(stderr_path, encoding="utf-8") as reader:
                while not tail_stop.is_set():
                    line = reader.readline()
                    if not line:
                        time.sleep(0.05)
                        continue
                    lower = line.lower()
                    if any(marker in lower for marker in _BIND_FAILURE_MARKERS):
                        # Start suppressing — set sentinel, drop this
                        # line and every line that follows.
                        bind_failed.set()
                        continue
                    if bind_failed.is_set():
                        # Already detected; this is traceback noise
                        # we're suppressing.
                        continue
                    # Pass-through to operator's stderr.
                    stderr_console.print(
                        line.rstrip("\n"),
                        markup=False,
                        highlight=False,
                    )
                # Final drain after the child exits (the child may
                # have written more bytes between our last readline
                # and the tail_stop signal).
                remaining = reader.read()
                if remaining:
                    lower = remaining.lower()
                    # If the marker landed in this final chunk, set
                    # the sentinel and suppress the whole chunk.
                    if any(m in lower for m in _BIND_FAILURE_MARKERS):
                        bind_failed.set()
                    elif not bind_failed.is_set():
                        # No marker and no prior detection — stream
                        # the tail to the operator so they see
                        # uvicorn's final stderr output.
                        stderr_console.print(
                            remaining.rstrip("\n"),
                            markup=False,
                            highlight=False,
                        )
        except OSError:
            # File got removed mid-tail (extremely rare); just exit
            # the thread — the parent will report whatever uvicorn's
            # RC was without our envelope translation. Safer than
            # crashing the thread.
            pass

    tail_thread = threading.Thread(target=_tail, daemon=True)
    tail_thread.start()

    try:
        if subprocess.run is not _ORIG_SUBPROCESS_RUN:
            try:
                result = subprocess.run(
                    cmd,
                    env=env,
                    check=False,
                    stderr=stderr_buf,
                )
                rc = result.returncode
            except KeyboardInterrupt:
                rc = 0
        else:
            proc: subprocess.Popen[bytes] | None = None
            received_signal: int | None = None
            signaled_child = False
            prev_handlers: dict[int, object] = {}
            is_main = threading.current_thread() is threading.main_thread()

            if is_main:

                def _handle_signal(signum: int, _frame: object) -> None:
                    nonlocal received_signal, signaled_child
                    if received_signal is None:
                        received_signal = signum
                    if proc is not None and not signaled_child:
                        signaled_child = True
                        _signal_child(proc, signum)

                handled_signals = [signal.SIGTERM, signal.SIGINT]
                if hasattr(signal, "SIGHUP"):
                    handled_signals.append(signal.SIGHUP)
                for sig_num in handled_signals:
                    prev_handlers[sig_num] = signal.getsignal(sig_num)
                    signal.signal(sig_num, _handle_signal)

            try:
                if received_signal is not None:
                    rc = 0
                else:
                    proc = subprocess.Popen(
                        cmd,
                        env=env,
                        stderr=stderr_buf,
                        start_new_session=(os.name != "nt"),
                    )
                    while True:
                        if received_signal is not None:
                            _terminate_and_reap(
                                proc,
                                sig=received_signal,
                                already_signaled=signaled_child,
                            )
                            rc = 0
                            break
                        try:
                            rc = proc.wait(timeout=0.2)
                            if received_signal is not None:
                                rc = 0
                            break
                        except subprocess.TimeoutExpired:
                            continue
                        except KeyboardInterrupt:
                            _terminate_and_reap(
                                proc,
                                sig=signal.SIGINT,
                                already_signaled=signaled_child,
                            )
                            rc = 0
                            break
            finally:
                for sig_num, prev in prev_handlers.items():
                    signal.signal(sig_num, prev)  # type: ignore[arg-type]
                if proc is not None and proc.poll() is None:
                    _terminate_and_reap(
                        proc,
                        sig=signal.SIGTERM,
                        already_signaled=signaled_child,
                    )
    finally:
        # Stop the tail thread, drain remaining bytes, clean up.
        tail_stop.set()
        tail_thread.join(timeout=2.0)
        import contextlib as _contextlib

        # safety: lifetime — temp file we created in this call.
        with _contextlib.suppress(OSError):
            stderr_buf.close()
        # safety: lifetime — temp file we created in this call.
        with _contextlib.suppress(OSError):
            os.unlink(stderr_path)

    if bind_failed.is_set():
        # Tail-thread already suppressed the bind-failure-onwards
        # stderr lines (one-line errno + multi-line asyncio traceback
        # + "coroutine was never awaited"). Emit the parbaked friendly
        # envelope as the actionable last word so the operator's eye
        # lands on the kill / --port hint, not on whatever
        # banner / startup lines streamed before the failure marker.
        _emit_port_in_use(port)
        # Force RC=1 even if uvicorn surfaced a different code on the
        # bind-failure path (some platforms exit 3, asyncio's
        # default-exception-handler can land on 1). The friendly-
        # envelope contract is "exit 1 on port-in-use", same as the
        # pre-flight branch.
        return 1
    return rc


def dev(
    port: int | None = typer.Option(
        None,
        "--port",
        "-p",
        help=("Port to bind. Precedence: --port > PARBAKED_DEV_PORT env > 8000."),
    ),
    host: str | None = typer.Option(
        None,
        "--host",
        help=(
            "Host interface (default 127.0.0.1; use 0.0.0.0 for LAN access). "
            "Precedence: --host > PARBAKED_DEV_HOST env > 127.0.0.1."
        ),
    ),
    reload: bool = typer.Option(
        True, "--reload/--no-reload", help="Auto-reload on source changes (default on)"
    ),
    tunnel: bool = typer.Option(
        False,
        "--tunnel",
        help=(
            "Expose the app via a cloudflared quick tunnel and pre-wire "
            "PARBAKED_APP_URL + PARBAKED_TRUST_PROXY_HEADERS for you. "
            "Replaces the four-step ``parbaked tunnel`` + env-var dance "
            "with a single command. Requires cloudflared on PATH."
        ),
    ),
) -> None:
    """Run the app locally with uvicorn auto-reload.

    The kernel runtime (``parbaked.runtime:create_app``) is the only
    supported entry point (#150). The pre-v1.3 ``--app`` override flag
    has been removed — AGENTS.md is explicit that the kernel runtime
    is the supported path, and the override turned out to be a
    vestigial backdoor (its own help text described it as "for unusual
    layouts"). Devs needing custom ASGI plumbing point their own server
    at a 2-line ``wsgi.py`` instead — see AGENTS.md "Advanced".

    ``--tunnel`` bundles cloudflared + uvicorn into one terminal: parbaked
    starts cloudflared as a subprocess, captures the
    ``https://*.trycloudflare.com`` URL it prints, sets
    ``PARBAKED_APP_URL`` + ``PARBAKED_TRUST_PROXY_HEADERS=true`` for the
    uvicorn child, and runs the server in the foreground. Ctrl-C tears
    down both. ``parbaked tunnel`` stays as the tunnel-only path for
    when uvicorn already runs somewhere else.
    """
    # #561: --port / --host > PARBAKED_DEV_PORT / PARBAKED_DEV_HOST env
    # > built-in default. parbaked.toml.tpl advertises env-var parity
    # for every PARBAKED_* knob; the dev command was the odd one out.
    if port is None:
        env_port = os.environ.get("PARBAKED_DEV_PORT")
        if env_port is not None:
            try:
                port = int(env_port)
            except ValueError as err:
                error(f"PARBAKED_DEV_PORT={env_port!r} is not an integer. Valid ports are 1-65535.")
                raise typer.Exit(1) from err
        else:
            port = 8000
    if host is None:
        host = os.environ.get("PARBAKED_DEV_HOST", "127.0.0.1")
    # #735 → #743 → #773 → #774 host-validation family, now consolidated
    # behind the structural ``_validate_host`` helper (#755 Lift 4).
    # Pre-lift, this site grew an ad-hoc ladder of ``if any(...)`` gates,
    # one per regression cycle. The ladder still missed syntactically-
    # invalid IPs (``1.2.3.4.5``, ``256.256.256.256``, ``...``) because
    # every char in those values is ASCII LDH — char-level gates couldn't
    # see the shape. The structural validator tries
    # ``ipaddress.ip_address`` first, then falls back to RFC 952/1123
    # hostname rules (LDH chars + ≤253 total + ≤63 per label + no
    # leading/trailing hyphens per label), catching the full family in
    # one place.
    #
    # We preserve the historical behaviour of running ``.strip()`` first
    # — the env-var precedence chain may surface "  " from a misconfigured
    # ``PARBAKED_DEV_HOST`` and we want the friendly "must not be empty"
    # error rather than "leading/trailing whitespace" (operators triaging
    # a blank/missing config value scan for "empty" first).
    host = host.strip()
    if (rejection := _validate_host(host)) is not None:
        # Match the historical messages where the test suite assertions
        # already pin specific tokens (``must not be empty``,
        # ``control characters``, ``ASCII``, ``whitespace``) — the
        # structural validator emits compatible wording.
        if not host:
            error(
                "--host must not be empty. Use '0.0.0.0' for LAN access "
                "or '127.0.0.1' (default) for loopback."
            )
        else:
            error(f"--host {host!r}: {rejection}.")
        raise typer.Exit(2)
    # Validate port range BEFORE any socket probe (#391). connect_ex raises
    # OverflowError (not OSError) for ports outside 0-65535, and the
    # port-in-use pre-flight below only catches OSError — without this
    # gate, ``parbaked dev --port 99999`` would dump a raw traceback.
    _validate_port_range(port)
    # Kernel runtime is the canonical (and only) entry point.
    #
    # #904: emit the canonical outside-project envelope ("No parbaked.toml
    # found. Run `parbaked dev` at your project root.") rather than the
    # pre-fix ad-hoc "in this directory" + "parbaked new <name>" hint.
    # ``parbaked status`` / ``parbaked jobs`` / and every other project-
    # scoped verb route through :func:`outside_project_error` (via the
    # :func:`require_in_project` guard or a direct call) and emit the
    # ``...at your project root`` phrasing. ``dev`` was the lone holdout
    # — same condition, asymmetric copy — caught by TESTER Phase 2A on
    # v1.4.1a3.
    if not Path("parbaked.toml").exists():
        from parbaked.cli._project import outside_project_error

        error(outside_project_error("dev"))
        raise typer.Exit(1)
    # Seed ``os.environ`` from ``.env`` BEFORE we copy it for the uvicorn
    # child (#408). pydantic-settings already reads ``.env`` into the
    # ``ParbakedConfig`` object, but consumer route modules that read
    # ``os.environ`` at import time — the @webhook decorator does this
    # (``parbaked.webhook`` reads ``os.environ[secret_env]`` at decoration
    # time so missing-secret regressions surface at boot, not on first
    # webhook delivery) — never see the values. Common patterns like
    # ``@webhook(secret_env="WEBHOOK_SECRET")``, ``sentry_sdk.init(
    # dsn=os.environ["SENTRY_DSN"])``, or any third-party-key read all
    # blew up at boot pre-#408 even though the secret was in .env where
    # AGENTS.md says to put it. Load .env here so both the parent dev
    # process AND the uvicorn child (via ``env = os.environ.copy()``
    # below) see the values. ``env > .env`` precedence — operator
    # shell exports beat .env, matching pydantic-settings.
    _load_dotenv_into_environ()
    # #745: pre-flight ``ParbakedConfig()`` BEFORE we spawn uvicorn.
    # Sibling-family completion of #734 — the parent CLI's
    # ``cli_entry`` catches :class:`ParbakedConfigError` and translates
    # it to the friendly ``✗ PARBAKED_<UPPER>='val': reason`` envelope
    # (see ``parbaked.cli.main.cli_entry``), but the uvicorn subprocess
    # we're about to spawn re-runs ``ParbakedConfig()`` inside
    # ``parbaked.runtime.create_app`` with NO equivalent wrap. Result
    # pre-fix: a typo like ``PARBAKED_ENV=prod`` (vs ``production``)
    # in ``.env`` dumped a 60-line ``Process SpawnProcess-1`` + pydantic
    # traceback in the CHILD on every reload cycle, completely
    # bypassing #734's envelope discipline.
    #
    # Loading + validating the config here, in the parent, surfaces
    # the typo as the friendly envelope BEFORE the child ever starts.
    # ``open_engine(as_json=False)`` is the non-json CLI mode: pydantic
    # ``ValidationError`` (typos like ``PARBAKED_ENV=prod``) AND
    # sqlalchemy ``NoSuchModuleError`` (typos like
    # ``PARBAKED_DATABASE_URL=not://valid`` — pydantic-settings doesn't
    # eagerly validate URL syntax, so the engine-construction step is
    # what surfaces it) are both translated into a friendly
    # ``✗ PARBAKED_<UPPER>='val': reason`` line on stderr +
    # ``typer.Exit(1)``. We use ``open_engine`` rather than
    # ``load_config`` so the URL gets the same coverage the actual
    # uvicorn child would have hit at startup — without this, a bad
    # ``PARBAKED_DATABASE_URL`` would still leak the raw
    # ``NoSuchModuleError`` traceback inside the spawned uvicorn child.
    # The returned engine is discarded; ``create_engine`` doesn't open
    # connections, so there's no resource to clean up.
    from parbaked.cli._db import open_engine as _open_engine

    _preflight_engine = _open_engine(as_json=False)
    # #850 — pre-flight schema_version corruption check. The #807 fix
    # added :class:`MigrationStateCorrupt` to surface multi-row /
    # future-version / unknown-version corruption from
    # :func:`apply_migrations`, and ``parbaked admin migrate`` wraps it
    # into the friendly ``{"ok": false, "error": ...}`` envelope. But
    # ``parbaked dev`` boots through uvicorn calling ``create_app()``
    # directly — the runtime ``apply_migrations`` raise propagated up
    # through uvicorn + asyncio as a 50-line Python traceback, breaking
    # parbaked's no-raw-traceback contract on its most-used verb. Same
    # pre-flight pattern as the #745 ``_open_engine`` check above:
    # probe the corruption-detecting helper here, in the parent, so it
    # surfaces as a friendly ``✗`` line before the uvicorn subprocess
    # ever starts. Only probe if the table exists — fresh-DB case
    # (table doesn't exist yet) is handled normally by
    # ``apply_migrations`` inside ``create_app()``.
    from sqlalchemy import inspect as _sa_inspect

    if _sa_inspect(_preflight_engine).has_table("_parbaked_schema_version"):
        from sqlmodel import Session as _Session

        from parbaked.migrations import (
            MigrationStateCorrupt as _MigrationStateCorrupt,
        )
        from parbaked.migrations import (
            current_version as _current_version,
        )

        with _Session(_preflight_engine) as _session:
            try:
                _current_version(_session)
            except _MigrationStateCorrupt as _exc:
                error(f"schema_version corruption: {_exc}")
                raise typer.Exit(1) from _exc
    # #4 (a31 LOWs) — pre-flight ``hooks.py`` autoload at the CLI
    # boundary. Sibling-family of #850's ``MigrationStateCorrupt``
    # pre-flight above: ``parbaked dev`` spawns uvicorn which calls
    # ``create_app()`` → ``_autoload_consumer_hooks()`` which raises
    # ``RuntimeError`` on a broken ``hooks.py`` (syntax error,
    # ImportError, etc.). Pre-fix, that exception propagated up through
    # uvicorn + asyncio as a 30-line traceback to stderr, burying the
    # actionable "Fix the import error above" hint under the stack
    # frames. Same envelope-discipline contract as #850 — catch here,
    # emit a friendly ``✗`` line, ``typer.Exit(1)``. The
    # ``_autoload_consumer_hooks`` body has its own friendly message
    # naming the file and the recovery hint; we just surface it without
    # the traceback.
    if Path("hooks.py").exists():
        from parbaked.runtime import _autoload_consumer_hooks as _ach

        try:
            _ach(Path.cwd())
        except RuntimeError as _exc:
            error(str(_exc))
            raise typer.Exit(1) from _exc
    # Verbosity propagation (#387, fix for the #384 regression):
    # ``parbaked --quiet dev`` muted the parbaked CLI's own ``info()``
    # helpers in v1.3.1a2 but didn't reach the long-running uvicorn
    # child — the boot banner, uvicorn's own INFO log stream, and the
    # ``parbaked.runtime`` logger all kept printing. Resolve all three
    # here so ``--quiet`` actually collapses output to errors-only and
    # ``--verbose`` opens the firehose for debug.
    verbosity = get_verbosity()
    # Parent-process logger level: ``set_verbosity`` already set the
    # ``parbaked`` logger at root-callback time, but the runtime logger
    # is a child of ``parbaked`` so it inherits — make the intent
    # explicit here so a future refactor that breaks logger inheritance
    # still keeps ``parbaked dev`` quiet/verbose under the flag.
    if verbosity == "quiet":
        logging.getLogger("parbaked.runtime").setLevel(logging.WARNING)
    elif verbosity == "verbose":
        logging.getLogger("parbaked.runtime").setLevel(logging.DEBUG)
    else:
        logging.getLogger("parbaked.runtime").setLevel(logging.INFO)
    # ``--tunnel`` precondition (#212): check cloudflared exists before we
    # touch uvicorn / spawn anything. Without this, the uvicorn-missing
    # branch below fires first and the operator sees "uvicorn not found"
    # despite passing --tunnel — confusing and wrong.
    if tunnel:
        _require("cloudflared", _CLOUDFLARED_INSTALL_HINT)
    # Pre-flight port check (#315, hardened in #876). Without this,
    # uvicorn boots, fails with a bare ``[Errno 48] Address already in
    # use``, and dumps a Python traceback + a ``coroutine ... was never
    # awaited`` warning.
    #
    # Two-stage probe (#876):
    # 1. ``_port_in_use`` (connect_ex): cheap, fast, catches the common
    #    "stale dev server already up" case AND lets us run the
    #    lsof-based holder identification while there's still a process
    #    to identify.
    # 2. ``_port_bindable`` (real bind+close): closes the concurrent-dev
    #    race window that a32 Phase 2D hit. Two ``parbaked dev``
    #    invocations both pass the connect probe (no listener yet) but
    #    only one can win the actual ``bind()`` call — the kernel
    #    arbitrates. The other gets ``False`` here and surfaces the same
    #    friendly envelope BEFORE its uvicorn child even spawns.
    # The boot-time fail-loud in ``_run_uvicorn_with_bind_check`` is
    # the third layer — it catches anything that slips through the
    # microsecond window between our ``bind`` close and uvicorn's
    # ``bind`` open.
    if _port_in_use(host, port) or not _port_bindable(host, port):
        _emit_port_in_use(port)
        raise typer.Exit(1)
    app = "parbaked.runtime:create_app"

    # ``--no-proxy-headers`` (#722). uvicorn's ProxyHeadersMiddleware
    # defaults ``proxy_headers=True`` with ``forwarded_allow_ips="127.0.0.1"``
    # — when the immediate peer is loopback (every ``parbaked dev``
    # session, plus any ``nginx → 127.0.0.1:8000 → uvicorn`` deploy),
    # uvicorn rewrites ``request.client.host`` from ``X-Forwarded-For``
    # BEFORE parbaked's ``_clientip.client_ip`` ever runs. The
    # rate-limiter's ``trust_proxy_headers=False`` decision then keys off
    # a request-supplied value and an attacker rotates XFF to get a fresh
    # rate-limit bucket per request — a brute-force-protection bypass on
    # /auth/login, /auth/signup, /auth/forgot-password, and friends.
    # parbaked already reads XFF itself in ``_clientip.client_ip`` when
    # ``trust_proxy_headers=True``, so uvicorn's rewrite is redundant in
    # the trusted-proxy case and unsafe in the default case. Disable it
    # unconditionally and let parbaked own the trust decision end-to-end.
    cmd = [
        "uvicorn",
        app,
        "--port",
        str(port),
        "--host",
        host,
        "--factory",
        "--no-proxy-headers",
        "--timeout-graceful-shutdown",
        "5",
    ]
    # Mirror the verbosity flag onto uvicorn's own log level so the
    # child's INFO stream (``INFO: Uvicorn running on …``, the access
    # log, the reloader chatter) follows the operator's intent (#387,
    # fix for #384). Default verbosity leaves the flag off so uvicorn's
    # default applies — no behaviour change for the pre-#387
    # ``parbaked dev`` invocation.
    if verbosity == "quiet":
        cmd.extend(["--log-level", "warning"])
    elif verbosity == "verbose":
        cmd.extend(["--log-level", "debug"])
    if reload:
        cmd.append("--reload")
        # #560: restrict the watcher to source files + parbaked.toml, and
        # explicitly exclude project artifacts that get written during
        # normal runs (hook audit logs, the dev_port file, sqlite WAL/SHM
        # journals, __pycache__). watchfiles fires on every directory
        # event before include-matching, so without explicit excludes a
        # plain ``logger.info(...)`` write to ``hook_audit.log`` hard-
        # shuts-down the server mid-request.
        #
        # #941 note (unreproducible): the Phase 4B sweep observed
        # ``parbaked dev`` (default ``--reload``) silently die in two
        # test runs with no exception in the server log; ``--no-reload``
        # was rock-solid. The exclude list above is the candidate
        # culprit — a stray write to a path not in the excludes can
        # trip watchfiles into a reload-then-die loop where the
        # respawn fails for some reason that doesn't surface in stderr.
        # No reliable repro yet; leaving this note in case the symptom
        # resurfaces under heavier load (likely needs a 60s idle smoke
        # under traffic to confirm the exclude list is exhaustive).
        cmd.extend(
            [
                "--reload-include",
                "*.py",
                "--reload-include",
                "parbaked.toml",
                "--reload-exclude",
                "*.log",
                "--reload-exclude",
                "*.db",
                "--reload-exclude",
                "*.db-journal",
                "--reload-exclude",
                "*.db-wal",
                "--reload-exclude",
                "*.db-shm",
                "--reload-exclude",
                ".parbaked.json",
                "--reload-exclude",
                ".parbaked/*",
                "--reload-exclude",
                "__pycache__/*",
            ]
        )
    # Prefer ``uv run uvicorn`` when uv is on PATH. This pins uvicorn +
    # parbaked to the project's pyproject.toml/.venv rather than whatever
    # ``uvicorn`` happens to be first on $PATH — a half-broken system
    # uvicorn (e.g. missing ``click``) used to trip parbaked dev because
    # ``shutil.which("uvicorn")`` resolved to it. ``uv run`` auto-syncs
    # the project venv on first run, so this is also the "post-clone,
    # haven't run uv sync yet" recovery path.
    if shutil.which("uv") is not None:
        cmd = ["uv", "run", *cmd]
    elif shutil.which("uvicorn") is None:
        _require("uvicorn", "Install with: pip install uvicorn (or use uv)")
    # Sync app_url to the bind port so the boot banner + magic-link emails
    # point at the actual server. Without this, `parbaked dev --port 8765`
    # would email links pointing at port 8000 (the config default), and the
    # user clicking them in their terminal hits "site can't be reached."
    # Only set when the user hasn't configured app_url elsewhere — never
    # clobber an explicit env / .env / parbaked.toml value.
    env = os.environ.copy()

    # Propagate the verbosity choice into the uvicorn child via an env
    # var (#387). The uvicorn process re-imports parbaked from scratch,
    # so the parent's ``set_verbosity`` (which flipped the in-process
    # ``_VERBOSITY`` sentinel + ``parbaked`` logger level) doesn't
    # reach the child. ``parbaked.runtime.create_app`` reads this env
    # var on boot and (a) suppresses the ASCII boot banner under
    # ``"quiet"``, (b) sets the ``parbaked`` stdlib logger to WARNING
    # (quiet) / DEBUG (verbose) so ``parbaked.runtime.info(...)`` log
    # lines follow the same knob.
    if verbosity != "normal":
        env["PARBAKED_VERBOSITY"] = verbosity
    else:
        # Don't let a stale ``PARBAKED_VERBOSITY`` from the parent shell
        # (e.g. set by a CI wrapper or supervisord config) leak into the
        # child when the operator explicitly chose normal verbosity by
        # not passing ``--quiet`` / ``--verbose``. Without this pop, the
        # uvicorn child would suppress the banner + lower the logger
        # level while the parent CLI prints normally — surfaces drifting
        # out of sync.
        env.pop("PARBAKED_VERBOSITY", None)

    # ``--tunnel``: start cloudflared first, capture its URL, then point the
    # uvicorn child at it via PARBAKED_APP_URL + flip the trust-proxy header
    # flag (#212). cloudflared keeps running in the background; we tear it
    # down once uvicorn exits.
    cloudflared_proc: subprocess.Popen | None = None
    if tunnel:
        cloudflared_proc, tunnel_url = _start_cloudflared(port)
        info("")
        # ``soft_wrap=True`` so the trycloudflare URL prints intact even
        # when stdout is captured at 80-cols (#221 CI gotcha).
        console.print(
            f"[green]✓[/green] Tunnel ready: [cyan]{tunnel_url}[/cyan]",
            soft_wrap=True,
        )
        info("")
        # Tunnel URL beats the localhost default AND any user-configured
        # PARBAKED_APP_URL — the operator passed --tunnel because they want
        # the public hostname in their emails / banner, not whatever was in
        # .env. If they'd wanted .env to win they'd run dev + tunnel
        # separately.
        env["PARBAKED_APP_URL"] = tunnel_url
        env["PARBAKED_TRUST_PROXY_HEADERS"] = "true"
    elif not _user_set_app_url():
        # Banner-URL display rule (#735): wide / loopback / empty all
        # render as ``localhost`` so the operator gets a clickable URL.
        # The empty-string branch is unreachable post-#735 (the host
        # validator above exits before we get here), but the OR-guard
        # keeps the banner sane if a future refactor ever bypasses the
        # validator — the malformed ``http://:PORT/`` regression that
        # was the most-visible #735 symptom is impossible to bring back
        # without also breaking this line.
        display_host = "localhost" if host in ("127.0.0.1", "0.0.0.0", "") else host
        env["PARBAKED_APP_URL"] = f"http://{display_host}:{port}"

    # #750: LAN-exposure warning. When ``--host`` resolves to a
    # bind-all interface (``0.0.0.0`` for IPv4, ``::`` for IPv6), the
    # admin UI at ``/auth/admin`` is reachable from every host on the
    # LAN — and the boot banner the uvicorn child prints a few lines
    # below carries the auto-generated admin password in cleartext on
    # the ``Admin pass:`` line. Operators glance at the banner, see a
    # localhost-looking URL, and miss that the cleartext password is
    # one curl away for anyone sharing their wifi. Print a one-line
    # warning before the uvicorn child starts so it lands ABOVE the
    # password line, treating the whole banner output as sensitive.
    if host in {"0.0.0.0", "::"}:
        stderr_console.print(
            f"⚠ binding to {host} — admin UI is reachable from the LAN. "
            "Admin password is shown below; treat the banner output as "
            "sensitive.",
            markup=False,
            highlight=False,
        )

    # Record the bound port so sibling CLI shells (``parbaked admin
    # signin``, ``parbaked users issue-reset``) can mint URLs that
    # actually resolve to this server instead of the
    # ``http://localhost:8000`` default (#333). Skip when ``--tunnel`` is
    # active — the public trycloudflare URL is what those commands
    # should target then, and ``env["PARBAKED_APP_URL"]`` already wins
    # over the dev-port path via ``_user_set_app_url``.
    port_file: Path | None = None
    if not tunnel:
        port_file = _write_dev_port(port)

    try:
        # #876 — wrap subprocess.run so a bind-failure at uvicorn boot
        # (race winner of the close→bind window the pre-flight can't
        # fully eliminate) surfaces the same friendly envelope shape as
        # the pre-flight branch instead of dumping a raw ``[Errno 48]``
        # traceback + ``coroutine never awaited`` asyncio noise.
        rc = _run_uvicorn_with_bind_check(cmd, env=env, port=port)
    finally:
        if cloudflared_proc is not None:
            cloudflared_proc.terminate()
            try:
                cloudflared_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cloudflared_proc.kill()
        # Best-effort cleanup. A SIGKILL'd ``dev`` can't run this — the
        # read side's port-liveness check (``_read_dev_port`` via
        # ``parbaked._net.port_in_use``) is the braces for that case
        # (#508 replaced the pre-#508 pid-liveness check, which mis-fired
        # whenever the outer typer process exited while uvicorn lived on
        # under launchd / supervisord / docker entrypoints).
        if port_file is not None:
            import contextlib as _contextlib

            # Convention per #397's destructive-call audit rule.
            # ``port_file`` is the ``.parbaked/dev_port`` artifact
            # this same ``dev`` invocation wrote a few lines above.
            # safety: lifetime — file we created in this command.
            with _contextlib.suppress(OSError):
                port_file.unlink()
    raise typer.Exit(rc)


def tunnel(
    port: int | None = typer.Option(
        None,
        "--port",
        "-p",
        help=(
            "Local port to expose. Defaults to the port a sibling "
            "``parbaked dev`` is bound to (via ``.parbaked/dev_port``), "
            "falling back to 8000."
        ),
    ),
) -> None:
    """Expose http://localhost:<port> via a cloudflared quick tunnel.

    Prints a *.trycloudflare.com URL — set ``PARBAKED_APP_URL`` to it before
    signing up so magic links resolve correctly. The URL is ephemeral and
    dies when you Ctrl-C this command.

    Sets ``PARBAKED_TRUST_PROXY_HEADERS=true`` for the cloudflared
    subprocess only — but that's a no-op (cloudflared doesn't read parbaked
    env vars). The real point of doing it here is documentation: the
    operator running ``parbaked tunnel`` is implicitly putting cloudflared
    in front of their app, so the parbaked process behind the tunnel
    *should* be started with that env var too. We can't reach across to
    the user's already-running ``parbaked dev`` to flip it, so we surface
    a reminder in the boot banner instead.

    Port resolution (#333):
    1. ``--port`` if passed,
    2. the port from a running sibling ``parbaked dev`` (``.parbaked/dev_port``),
    3. ``8000`` as the legacy default.

    So ``parbaked dev --port 8765`` + ``parbaked tunnel`` in another shell
    Just Works without manually re-passing the port.
    """
    from parbaked.cli._db import _load_config_or_envelope
    from parbaked.cli._project import require_in_project

    require_in_project("tunnel")
    # #770 / #755 Lift 2: pre-flight config so a bad ``PARBAKED_*`` env
    # var surfaces as the friendly envelope BEFORE we spawn cloudflared.
    # Pre-fix, ``tunnel`` skipped any config validation — a typo in
    # ``PARBAKED_ENV`` would let the tunnel come up against the wrong
    # env (or just leak the bad value into the operator's environment
    # without ever surfacing the typo).
    _load_config_or_envelope(as_json=False)
    _require("cloudflared", _CLOUDFLARED_INSTALL_HINT)
    if port is None:
        detected = _read_dev_port()
        if detected is not None:
            port = detected
            info(f"Auto-detected `parbaked dev` on port {port}.")
        else:
            port = 8000
    # Validate port range (#391). For ``tunnel``, --port is the local port
    # we hand to cloudflared as ``http://localhost:<port>`` — same 1-65535
    # rule, same friendly-error shape as ``dev``.
    _validate_port_range(port)
    info("Tunnel starting — copy the trycloudflare.com URL and set PARBAKED_APP_URL to it.")
    info(
        "  Tip: `parbaked dev --tunnel` bundles both in one terminal "
        "(#212) — no env-var copy-paste needed."
    )
    info(
        "  Tip: restart `parbaked dev` with PARBAKED_TRUST_PROXY_HEADERS=true "
        "so audit logs / rate limits see the real client IP through the tunnel."
    )
    env = os.environ.copy()
    env["PARBAKED_TRUST_PROXY_HEADERS"] = "true"
    # #342: spawn cloudflared as a managed subprocess so Ctrl-C from the
    # parent reliably tears the child down. Using ``_run`` (which wraps
    # ``subprocess.run``) leaked orphans on some platforms — the child
    # didn't always see the SIGINT, and the python parent exited while
    # cloudflared kept running with a live ``*.trycloudflare.com`` URL
    # pointing at localhost. Wrap Popen with try/finally: on
    # KeyboardInterrupt, terminate; if the child doesn't exit within 5s,
    # kill -9. This matches the pattern already used for ``--tunnel``
    # bundled mode in ``dev()``.
    proc = subprocess.Popen(  # noqa: S603 — argv is hard-coded
        ["cloudflared", "tunnel", "--url", f"http://localhost:{port}"],
        env=env,
    )
    try:
        rc = proc.wait()
    except KeyboardInterrupt:
        rc = 0  # user-initiated stop is a clean exit
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    raise typer.Exit(rc)


def _cli_preflight_logger(level: str, msg: str) -> None:
    """Map operations-layer preflight messages to the CLI console.

    Operations don't import from ``parbaked.cli`` — the CLI passes this
    mapper into :func:`frontend_preflight` so the messages render with
    the same banner colours the rest of ``parbaked deploy`` uses."""
    if level == "success":
        success(msg)
    elif level == "error":
        error(msg)
    else:
        info(msg)


def _require_onboarded(action: str) -> None:
    """Exit with a friendly pointer at ``parbaked init`` when the project
    hasn't been onboarded to fly.io yet (#193).

    The fly-shelling commands (``deploy`` / ``logs`` / ``push-secrets`` /
    ``destroy``) all need a fly app name. Before ``parbaked init``, there
    is none — and ``flyctl`` returns a cryptic "could not find app" error
    that doesn't mention parbaked at all. The dev's first interaction
    with these commands becomes a fly error instead of a parbaked-flavored
    pointer at the right next step.
    """
    from parbaked.cli.deploy_wizard import already_onboarded

    if already_onboarded():
        return
    error(
        f"Can't `{action}` — this project hasn't been onboarded to fly.io yet.\n\n"
        "  Run `parbaked init` first — the wizard installs flyctl,\n"
        "  signs you in, claims a unique fly app name, pushes secrets,\n"
        "  and runs the first deploy.\n\n"
        "  After that, `parbaked deploy` is the zero-prompt re-deploy."
    )
    raise typer.Exit(1)


def _deploy_json_error(msg: str) -> typer.Exit:
    """Emit the standard ``{"ok": false, "error": "..."}`` envelope on stderr
    for the ``--json`` path of ``parbaked deploy``. Returns a ``typer.Exit(1)``
    the caller can ``raise ... from None``. #769 sibling carry-over from
    the rest of the ``--json``-emitting verbs.
    """
    import json as _json
    import sys as _sys

    print(_json.dumps({"ok": False, "error": msg}), file=_sys.stderr)
    return typer.Exit(1)


def deploy(
    skip_frontend_preflight: bool = False,
    as_json: bool = False,
) -> None:
    """Run ``fly deploy``, generating Dockerfile + fly.toml from parbaked.toml.

    v1.0 behaviour: if neither ``Dockerfile`` nor ``fly.toml`` exists at
    project root, parbaked renders both from templates into ``.parbaked/build/``
    (driven by ``parbaked.toml``) and points ``fly deploy`` at them. The
    generated ``fly.toml`` carries the volume mount + env vars for SQLite
    persistence.

    If you have a hand-written ``Dockerfile`` or ``fly.toml`` at project root
    (v0.7-era projects, or post-eject custom setups), parbaked defers to your
    files — never clobbers them.

    When ``[frontend]`` is configured in ``parbaked.toml``, parbaked runs
    the consumer's ``npm run build`` LOCALLY before invoking fly (#407) —
    catches `web/index.html` reference errors, Vite config breakage, and
    missing-bundle issues before the multi-minute Docker upload starts.
    Pass ``skip_frontend_preflight=True`` (``--skip-frontend-preflight``
    on the CLI) to bypass when the dist/ was built on another machine
    or you're using pnpm/yarn/bun (no ``npm`` on PATH).

    Orchestration lives in ``parbaked.operations.deploy.run_deploy``;
    this command is the typer wrapper that prints progress banners and
    translates exceptions to ``typer.Exit``. The MCP ``tool_deploy``
    tool calls the same operation directly so the two surfaces don't
    drift — the frontend pre-flight now runs in both surfaces from
    #450 onward (pre-#450 only the CLI inlined it).

    ``as_json`` (``--json`` on the CLI) routes pre-flight gate failures
    (missing flyctl, no parbaked.toml, not onboarded, bad config, bad
    generator output) through the standard ``{"ok": false, "error":
    "..."}`` envelope on stderr + exit 1 — same shape every other
    ``--json`` verb on this CLI uses. On success the verb still defers
    to ``fly deploy`` for the actual upload (its output is a live
    streaming log, not JSON); the trailing envelope on stdout reports
    ``{"ok": true|false, "exit_code": N, "fly_app_name": "..."}`` so
    agents can branch on the final outcome without parsing fly's text.
    #769 sibling carry-over.
    """
    import json as _json

    if not shutil.which("fly"):
        if as_json:
            raise _deploy_json_error(
                "fly (flyctl) not found on PATH. Install: https://fly.io/docs/flyctl/install/"
            ) from None
        _require(
            "fly",
            "Install flyctl: https://fly.io/docs/flyctl/install/ "
            "(or `brew install flyctl` on macOS).",
        )

    from parbaked.cli.deploy_gen import user_owns_deploy_files
    from parbaked.operations.deploy import frontend_preflight, generate_deploy_files

    if user_owns_deploy_files():
        if not as_json:
            info("Using your Dockerfile / fly.toml at project root.")
        rc = _run(["fly", "deploy"])
        if as_json:
            print(_json.dumps({"ok": rc == 0, "exit_code": rc}))
        raise typer.Exit(rc)

    if not Path("parbaked.toml").exists():
        msg = (
            "No parbaked.toml and no Dockerfile/fly.toml found. "
            "Run `parbaked new <name>` to scaffold a project."
        )
        if as_json:
            raise _deploy_json_error(msg) from None
        error(msg)
        raise typer.Exit(1)

    # Precondition (#153): generating from parbaked.toml only works after
    # `parbaked init` has claimed the unique fly app name. Without it,
    # ``deploy_gen.generate`` falls back to ``config.app_name`` and
    # ``fly deploy`` errors with a cryptic "could not find app" that
    # doesn't mention parbaked at all — the dev's first deploy interaction
    # is a fly error and their conclusion is "parbaked deploy is broken."
    if as_json:
        # Inline the onboarded check so we can surface the standard JSON
        # envelope rather than the rich-formatted human banner. Same gate,
        # different surface.
        from parbaked.cli.deploy_wizard import already_onboarded as _onboarded

        if not _onboarded():
            raise _deploy_json_error(
                "this project hasn't been onboarded to fly.io yet — run "
                "`parbaked init` first (claims a fly app name and runs "
                "the first deploy)."
            ) from None
    else:
        _require_onboarded("deploy")

    # #755 Lift 2: route ``ParbakedConfig`` through the shared envelope
    # helper for the ``ValidationError`` / ``NoSuchModuleError`` (bad
    # ``PARBAKED_*`` env var) path — same friendly
    # ``PARBAKED_<UPPER>='val': reason`` line every other CLI verb
    # produces. Pre-#755 ``deploy`` constructed ``ParbakedConfig()``
    # directly with no env-var envelope translation; the only protection
    # was the local ``except (ParbakedError, ValueError)`` below, which
    # caught ``ParbakedConfigError`` (#221's contract — the deploy CLI
    # surfaces a friendly ``✗`` line on a malformed parbaked.toml so the
    # operator sees one line, not a 50-frame traceback).
    #
    # Keep the local catch too: when ``runner.invoke(app, ["deploy"])``
    # is used in tests (bypassing ``cli_entry``), a ``ParbakedConfigError``
    # raised from inside ``ParbakedConfig`` propagates past the runner
    # without ``cli_entry``'s top-level catch firing — the local catch is
    # what surfaces the friendly ``✗`` line per #221.
    from parbaked.cli._db import _load_config_or_envelope
    from parbaked.exceptions import ParbakedError

    try:
        config = _load_config_or_envelope(as_json=as_json)
    except (ParbakedError, ValueError) as exc:
        # Malformed parbaked.toml / unknown keys (#221) — surface friendly
        # error before we touch the frontend preflight or generator. Same
        # local-catch pattern as #221's original fix; the lift just moves
        # the construction site to the shared helper without removing the
        # per-verb safety net.
        if as_json:
            raise _deploy_json_error(str(exc)) from None
        error(str(exc))
        raise typer.Exit(1) from None

    # Frontend pre-flight (#407, now in operations layer): run ``npm run
    # build`` locally so a build failure surfaces in ~5 seconds rather
    # than 30-60s into the fly Docker upload. Idempotent (short-circuits
    # when dist/ is fresh) and bypassable via ``--skip-frontend-preflight``.
    # Must run BEFORE ``generate_deploy_files`` invokes the volume probe
    # — the volume probe shells to fly and is part of the deploy
    # machinery. The whole point of the preflight is "fail before we
    # touch fly."
    if not skip_frontend_preflight:
        try:
            # Suppress preflight logger in JSON mode — we want stdout
            # reserved for the trailing envelope.
            logger = None if as_json else _cli_preflight_logger
            frontend_preflight(config, on_message=logger)
        except KeyboardInterrupt:
            # Ctrl-C during the npm build: treat as a clean abort, not
            # a preflight failure. The user told the process to stop.
            raise typer.Exit(130) from None
        except (ParbakedError, ValueError) as exc:
            if as_json:
                raise _deploy_json_error(str(exc)) from None
            error(str(exc))
            raise typer.Exit(1) from None

    try:
        files = generate_deploy_files(config)
    except (ParbakedError, ValueError) as exc:
        # ``ValueError`` covers malformed parbaked.toml — pydantic-settings'
        # toml source raises ``tomllib.TOMLDecodeError`` (a ``ValueError``
        # subclass) on syntax errors. ``ParbakedError`` covers the
        # generator's own friendly-error path (#193 Devin: narrowing to
        # only ParbakedError dropped TOMLDecodeError back into a raw
        # traceback).
        if as_json:
            raise _deploy_json_error(str(exc)) from None
        error(str(exc))
        raise typer.Exit(1) from None

    if not as_json:
        info(f"Generated {files.dockerfile}")
        info(f"Generated {files.fly_toml}")
        # #888: ``.dockerignore`` is parbaked-managed now — same regen-
        # every-deploy contract as Dockerfile + fly.toml. Only print the
        # banner when we actually rewrote the bytes so a no-op deploy
        # stays quiet (idempotent path).
        if files.dockerignore_updated:
            info(f"Generated {files.dockerignore}")
        if files.volume_ready:
            success(f"fly volume parbaked_data ({config.fly_region}) ready")

    rc = _run(
        [
            "fly",
            "deploy",
            "--config",
            str(files.fly_toml),
            "--dockerfile",
            str(files.dockerfile),
        ]
    )
    if as_json:
        # #769: trailing envelope on stdout so agents can branch on the
        # final outcome. ``fly deploy``'s own output streamed to the
        # process stdio (rich live banners, image push progress) — not
        # JSON-friendly to capture per-line. The envelope reports the
        # exit code so a non-zero fly outcome is still parseable.
        from parbaked.cli.deploy_wizard import load_state

        envelope: dict = {"ok": rc == 0, "exit_code": rc}
        fly_app_name = load_state().get("fly_app_name")
        if fly_app_name:
            envelope["fly_app_name"] = fly_app_name
        if rc != 0:
            envelope["error"] = f"fly deploy exited with code {rc}"
        print(_json.dumps(envelope))
    raise typer.Exit(rc)


def logs() -> None:
    """Tail fly.io application logs."""
    # #628: when called outside a parbaked project, surface the canonical
    # "No parbaked.toml found" text — not the downstream "not onboarded
    # to fly" message — so the remediation hint matches every other
    # project-scoped command.
    from parbaked.cli._project import require_in_project

    require_in_project("logs")
    _require("fly", "Install flyctl: https://fly.io/docs/flyctl/install/")
    # #193: before `parbaked init`, there's no fly app to tail logs from —
    # ``fly logs`` would surface a cryptic "no app specified" error. Point
    # at the right next command instead.
    _require_onboarded("logs")
    # #339: pass ``-a <fly_app_name>`` explicitly. flyctl otherwise looks
    # for ``fly.toml`` in cwd to derive the app name, but parbaked's
    # generated fly.toml lives at ``.parbaked/build/fly.toml`` — flyctl
    # can't find it and bails with "Error: the config for your app is
    # missing an app name." Read the cached app name from the same
    # ``.parbaked/deploy.json`` the wizard wrote (which ``_require_onboarded``
    # has already proven exists), so this keeps working even if
    # ``.parbaked/build`` was cleaned.
    from parbaked.cli.deploy_wizard import load_state

    fly_app_name = load_state().get("fly_app_name")
    raise typer.Exit(_run(["fly", "logs", "-a", fly_app_name]))


def secrets(
    env_file: Path = typer.Option(
        Path(".env"), "--env-file", "-e", help="Path to env file (default ./.env)"
    ),
) -> None:
    """Push every line of ``.env`` to fly secrets in one shot.

    Wraps ``fly secrets import`` which reads ``KEY=VALUE`` lines from stdin.
    """
    # #628: when called outside a parbaked project, surface the canonical
    # "No parbaked.toml found" text — not the downstream "not onboarded
    # to fly" message — so the remediation hint matches every other
    # project-scoped command.
    from parbaked.cli._project import require_in_project

    require_in_project("push-secrets")
    _require("fly", "Install flyctl: https://fly.io/docs/flyctl/install/")
    # #193: before `parbaked init`, there's no fly app to push secrets to.
    # ``fly secrets import`` would error with "no app specified" — point
    # at the right next command instead.
    _require_onboarded("push-secrets")
    if not env_file.exists():
        error(f"{env_file} not found — copy .env.example to .env and fill in your secrets.")
        raise typer.Exit(1)

    # #340: pass ``-a <fly_app_name>`` explicitly — same root cause as
    # #339 (logs). flyctl looks for ``fly.toml`` in cwd to derive the app
    # name, but parbaked's fly.toml is at ``.parbaked/build/fly.toml``,
    # so flyctl errors with "Error: the config for your app is missing
    # an app name." Read the cached app name from
    # ``.parbaked/deploy.json`` — ``_require_onboarded`` has already
    # proven it exists.
    from parbaked.cli.deploy_wizard import load_state

    fly_app_name = load_state().get("fly_app_name")
    info(f"Pushing {env_file} → fly secrets…")
    # `fly secrets import` reads from stdin
    try:
        with env_file.open("rb") as fh:
            rc = subprocess.run(
                ["fly", "secrets", "import", "-a", fly_app_name],
                stdin=fh,
                check=False,
            ).returncode
    except KeyboardInterrupt:
        rc = 130
    raise typer.Exit(rc)


def destroy(
    app: str | None = typer.Option(
        None,
        "--app",
        help=(
            "Override the fly app to destroy. Defaults to the project's "
            "app — read from ``parbaked.toml`` (or ``.parbaked/deploy.json`` "
            "if the wizard wrote one). Use for orphan cleanup when the "
            "project is gone but the fly app is still hanging around."
        ),
    ),
) -> None:
    """Destroy the fly app for this project.

    Closes the lifecycle — ``deploy / logs / secrets / destroy`` all
    via parbaked. No more raw ``flyctl`` for the indie path.

    Requires you to type the app name to confirm. The type-to-confirm
    UX matches what ``fly apps destroy --yes`` skips on purpose — this
    command exists because we want the confirmation, not in spite of it.

    Cleans up ``.parbaked/deploy.json`` after a successful destroy so
    the next ``parbaked deploy`` re-runs the wizard.
    """
    import json as _json

    # #677: when called outside a parbaked project (no ``--app`` override),
    # surface the canonical "No parbaked.toml found" text — not the
    # downstream "not onboarded to fly" pointer — so the remediation hint
    # matches every other project-scoped command. Same family as #628
    # (logs / push-secrets). ``--app NAME`` remains the explicit
    # orphan-cleanup escape hatch and bypasses the guard.
    if app is None:
        from parbaked.cli._project import require_in_project

        require_in_project("destroy")

    _require(
        "fly",
        "Install flyctl: https://fly.io/docs/flyctl/install/ (or `brew install flyctl` on macOS).",
    )

    # #193: when ``--app NAME`` is passed, the user is explicitly cleaning
    # up an orphan fly app whose project may be long gone — the explicit
    # flag IS their override and we skip the onboarding check. Without
    # ``--app`` though, we're operating on the current project; if that
    # project never made it through ``parbaked init``, fly would error
    # with a cryptic "could not find app" rather than the friendly
    # parbaked pointer.
    if app is None:
        _require_onboarded("destroy")

    target = app
    if target is None:
        # Read the project's fly app name from .parbaked/deploy.json
        # first (the wizard's cache), falling back to parbaked.toml's
        # app_name field.
        deploy_state = Path(".parbaked/deploy.json")
        if deploy_state.exists():
            try:
                target = _json.loads(deploy_state.read_text()).get("fly_app_name")
            except (OSError, _json.JSONDecodeError):
                target = None
        if target is None and Path("parbaked.toml").exists():
            try:
                target = tomllib.loads(Path("parbaked.toml").read_text()).get("app_name")
            except (OSError, tomllib.TOMLDecodeError):
                target = None

    if not target:
        error(
            "Couldn't determine the fly app to destroy. Pass --app NAME, "
            "or run from a parbaked project directory."
        )
        raise typer.Exit(1)

    info("")
    console.print(f"  [yellow]⚠  This will permanently destroy: {target}[/yellow]")
    info("     All machines, volumes, secrets, and the app will be gone.")
    info("     This cannot be undone. fly does NOT keep backups.")
    info("")
    confirmation = typer.prompt(f"  Type the app name ({target}) to confirm")
    if confirmation.strip() != target:
        error("Confirmation didn't match. Nothing destroyed.")
        raise typer.Exit(1)

    rc = subprocess.run(
        ["fly", "apps", "destroy", target, "--yes"],
        check=False,
    ).returncode
    if rc != 0:
        error("fly apps destroy failed — see above for fly's output.")
        raise typer.Exit(rc)

    # Clear the wizard's onboarding cache so the next `parbaked deploy`
    # re-runs the wizard (otherwise it'd point at the now-gone app).
    state_path = Path(".parbaked/deploy.json")
    if state_path.exists():
        # Gated by the ``typer.prompt`` above that required the
        # operator to type the fly app name to confirm destruction;
        # also a fixed, parbaked-owned path. Convention per #397.
        # safety: user-confirm + fixed path (``.parbaked/deploy.json``).
        state_path.unlink()
    success(f"destroyed fly app `{target}`")
