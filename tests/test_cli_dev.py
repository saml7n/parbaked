"""Tests for ``parbaked dev`` host validation (#735).

#735 STABLE-BLOCKER (security-relevant) — pre-fix, ``parbaked dev
--host '' --port N`` (and ``env PARBAKED_DEV_HOST='' parbaked dev``)
silently bypassed the safe ``127.0.0.1`` default and bound to ALL
interfaces (LAN-exposed) while the banner printed the malformed URL
``http://:PORT/``. This is the input-validation parity gap that the
existing ``--port`` family hardening (#391) had closed for ports but
left open on the host side.

Post-fix, the CLI rejects:

- empty ``--host ''``
- empty ``PARBAKED_DEV_HOST=''``
- whitespace-only ``--host '  '`` (after ``.strip()`` → empty)
- control characters (NUL, newline, anything ``ord(c) < 0x20``, plus
  DEL ``0x7f``)

… with the friendly ``✗ --host …`` line on stderr + exit code 2
(Typer's usage-error code, matching how Typer surfaces bad option
values).

Sanity tests cover the unchanged happy paths (default ``127.0.0.1``,
explicit ``localhost``, explicit ``0.0.0.0``) so the validator can't
regress into rejecting valid hosts. Sanity tests mock ``subprocess.run``
at the boundary the rest of ``test_cli_ops.py`` mocks — uvicorn is
never actually exec'd, we only verify the CLI argv gets built.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from parbaked.cli.main import app

# ---------- helpers (mirror test_cli_ops.py shape) ----------


def _kernel_project(tmp_path: Path) -> None:
    """Seed the cwd so ``parbaked dev`` thinks it's inside a project.

    Same shape as ``test_cli_ops.py::_kernel_project`` — without
    ``parbaked.toml`` the command short-circuits with "no parbaked.toml"
    before the host validator (or argv builder) ever runs.
    """
    toml = tmp_path / "parbaked.toml"
    if not toml.exists():
        toml.write_text('app_name = "demo"\n')
    (tmp_path / "routes").mkdir(exist_ok=True)


def _capture_run(captured: dict):
    """Stub ``subprocess.run`` so the happy-path sanity tests don't
    actually exec uvicorn. Mirrors the helper of the same name in
    ``test_cli_ops.py`` (kept local so this file is self-contained
    and the issue's "create if missing" instruction holds).
    """

    def fake_run(cmd, *args, env=None, check=False, stdin=None, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = env

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    return fake_run


# Pre-flight port probe stub: default "port free" so the host-validator
# tests aren't gated on whether port 8000 happens to be free on the
# test runner.
class _FakeSocketFree:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        pass

    def settimeout(self, _t) -> None:
        pass

    def connect_ex(self, _addr) -> int:
        # Non-zero = port free (matches the _port_in_use semantics).
        return 1

    def setsockopt(self, *_args) -> None:
        pass

    def bind(self, _addr) -> None:
        # #876 bind-tightening: ``_port_bindable`` does a real ``bind()``
        # to close the concurrent-dev race window. The "free" stub must
        # succeed (no raise) so the bind probe agrees with the connect
        # probe and we don't false-positive on the pre-flight.
        return None


@pytest.fixture
def runner() -> CliRunner:
    # ``error()`` writes to ``stderr_console`` (a rich Console with
    # ``stderr=True``). The default CliRunner mixes stderr into the
    # captured ``output`` stream, which is what the rest of the
    # parbaked test suite asserts against (see
    # ``test_cli_ops.py::test_dev_exits_with_friendly_error_when_port_in_use``).
    # Newer Click drops ``mix_stderr`` — mixing is the default — so we
    # rely on ``result.output`` to contain both streams.
    return CliRunner()


@pytest.fixture(autouse=True)
def _isolate_os_environ():
    """Same env-snapshot/restore pattern as ``test_cli_ops.py``.

    Tests that set ``PARBAKED_DEV_HOST=''`` must not leak it into
    subsequent tests (or into any concurrent test session that reads
    ``os.environ`` at parbaked import time).
    """
    import os as _os

    snapshot = dict(_os.environ)
    try:
        yield
    finally:
        for key in list(_os.environ.keys()):
            if key not in snapshot:
                del _os.environ[key]
        for key, value in snapshot.items():
            if _os.environ.get(key) != value:
                _os.environ[key] = value


@pytest.fixture(autouse=True)
def _port_free_by_default():
    """Default the port-probe to "free" for every test in this file.

    The sanity tests would otherwise trip the lsof code path if the
    test runner happens to have port 8000 listening (a stale dev from
    a prior session is the common case). The rejection tests don't
    reach the port-probe at all — the host validator fires first —
    but patching here keeps the picture symmetric.
    """
    with patch("parbaked.cli.ops.socket.socket", _FakeSocketFree):
        yield


# ---------- rejection tests (the #735 fix) ----------


def test_dev_rejects_empty_host_flag(runner, tmp_path, monkeypatch) -> None:
    """``parbaked dev --host ''`` must exit non-zero with the friendly
    rejection. Pre-fix this bound to ALL interfaces."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    # Random-ish port to avoid colliding with anything the test runner
    # has stale on 8000 — irrelevant since we never reach the bind, but
    # makes the test name's "<random>" intent explicit.
    result = runner.invoke(app, ["dev", "--host", "", "--port", "8923"])
    assert result.exit_code != 0, result.output
    assert "must not be empty" in result.output


def test_dev_rejects_empty_host_env(runner, tmp_path, monkeypatch) -> None:
    """``env PARBAKED_DEV_HOST='' parbaked dev`` — same bypass shape,
    same rejection. The precedence chain resolves to '' from the env,
    which the validator then catches."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DEV_HOST", "")
    result = runner.invoke(app, ["dev"])
    assert result.exit_code != 0, result.output
    assert "must not be empty" in result.output


def test_dev_rejects_whitespace_only_host(runner, tmp_path, monkeypatch) -> None:
    """``--host '  '`` after ``.strip()`` becomes empty → same
    rejection. Without the strip, uvicorn would receive a literal
    space-string and uvicorn surfaces an opaque ``[Errno 8]
    nodename nor servname provided, or not known``."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    result = runner.invoke(app, ["dev", "--host", "  "])
    assert result.exit_code != 0, result.output
    assert "must not be empty" in result.output


def test_dev_rejects_control_char_host(runner, tmp_path, monkeypatch) -> None:
    """``--host $'evil\\x00host'`` rejected with "control characters".

    NUL in particular is the classic injection surface — many libc
    string parsers truncate at the first NUL, so an attacker who can
    set this env var via a less-validated upstream can desync what
    parbaked thinks the bind host is vs what uvicorn / the kernel
    sees."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    result = runner.invoke(app, ["dev", "--host", "evil\x00host"])
    assert result.exit_code != 0, result.output
    assert "control characters" in result.output


def test_dev_rejects_newline_in_host(runner, tmp_path, monkeypatch) -> None:
    """``--host $'two\\nlines'`` rejected — newline is < 0x20, so the
    same control-char check catches it."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    result = runner.invoke(app, ["dev", "--host", "two\nlines"])
    assert result.exit_code != 0, result.output
    assert "control characters" in result.output


# ---------- #743 rejection tests (sibling-family completion of #735) ----------
#
# Pre-#743 the #735 validator only caught empty + control-char hosts.
# Two traceback-leak shapes remained:
# - non-ASCII chars (e.g. ``fôô``, ``U+202E RLO``) leaked a
#   ``TypeError: encoding of hostname failed`` from CPython's
#   ``sock.connect_ex`` IDNA path — past the ``OSError``-only except
#   in ``_port_in_use``.
# - invalid-syntax hosts (e.g. ``"not a valid host"`` with interior
#   spaces) reached uvicorn and surfaced an opaque ``[Errno 8]``
#   gaierror, with no friendly ``✗ --host …`` line.
# Now both shapes are rejected at the CLI layer with exit 2.


def test_dev_rejects_non_ascii_host_flag(runner, tmp_path, monkeypatch) -> None:
    """``--host fôô`` (Latin-1 accented chars) rejected with the friendly
    ASCII-only message. Pre-743, this leaked
    ``TypeError: encoding of hostname failed`` from the IDNA path
    inside CPython's ``sock.connect_ex`` because the ``_port_in_use``
    pre-flight only caught ``OSError``."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    result = runner.invoke(app, ["dev", "--host", "fôô"])
    assert result.exit_code != 0, result.output
    assert "ASCII" in result.output


def test_dev_rejects_rlo_host(runner, tmp_path, monkeypatch) -> None:
    """``--host $'host\\u202ebad'`` (Right-to-Left Override, the
    Trojan-Source character) rejected. Same shape as the non-ASCII
    case but with a homoglyph/visual-spoof angle on top of the
    traceback-leak: U+202E reverses display order, which is exactly
    the supply-chain-attack pattern operators ought to be protected
    from at the CLI surface."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    result = runner.invoke(app, ["dev", "--host", "host‮bad"])
    assert result.exit_code != 0, result.output
    assert "ASCII" in result.output


def test_dev_rejects_whitespace_inside_host(runner, tmp_path, monkeypatch) -> None:
    """``--host "not a valid host"`` rejected with the friendly
    "contains whitespace" message. ``.strip()`` only handles
    leading/trailing whitespace — interior spaces would otherwise
    reach uvicorn and leak an opaque ``[Errno 8]`` gaierror."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    result = runner.invoke(app, ["dev", "--host", "not a valid host"])
    assert result.exit_code != 0, result.output
    assert "whitespace" in result.output


def test_dev_accepts_ascii_hostname(runner, tmp_path, monkeypatch) -> None:
    """``--host my-server.local`` (a normal DNS name with hyphens +
    dots) still accepted. Guards against the validator becoming
    over-eager and rejecting valid ASCII hostnames."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--host", "my-server.local"])
    assert result.exit_code == 0, result.output
    cmd = captured["cmd"]
    assert "--host" in cmd
    assert cmd[cmd.index("--host") + 1] == "my-server.local"


# ---------- #773 rejection tests (sibling-family completion of #735/#743) ----------
#
# Pre-#755 Lift 4, the char-level gates above caught empty/control-char/
# non-ASCII/whitespace but couldn't reject syntactically-invalid IPs:
# ``1.2.3.4.5``, ``...``, ``256.256.256.256`` are all pure ASCII LDH,
# no whitespace, no control chars — every char-level gate passed and
# the value reached uvicorn, which surfaced an opaque
# ``[Errno 8] nodename nor servname provided`` gaierror.
#
# Post-lift, the structural validator parses the IP shape first and
# falls back to RFC 952/1123 hostname rules — invalid IPs that look
# like IPs (digits + dots) trip the dot-count / out-of-range checks.


@pytest.mark.parametrize(
    "bad_ip",
    [
        "1.2.3.4.5",  # 5 octets — too many for IPv4.
        "256.256.256.256",  # octet out of 0-255 range.
        "999.999.999.999",  # same shape, more extreme.
    ],
)
def test_dev_rejects_syntactically_invalid_ip(runner, tmp_path, monkeypatch, bad_ip: str) -> None:
    """#773: ``parbaked dev --host 1.2.3.4.5`` (and siblings) rejected
    at the CLI layer instead of leaking uvicorn's opaque ``[Errno 8]``
    gaierror. The structural validator parses IPs via
    ``ipaddress.ip_address`` and falls back to RFC 1123 hostname
    rules — invalid-IP shapes (extra octets, out-of-range values)
    fail both branches."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    result = runner.invoke(app, ["dev", "--host", bad_ip])
    assert result.exit_code != 0, result.output
    # Friendly envelope shape: ✗ glyph + --host name + the bad value.
    assert "--host" in result.output
    assert bad_ip in result.output


@pytest.mark.parametrize(
    "bad_hostname",
    [
        "...",  # pure dots — empty labels.
        "-leading-hyphen",  # RFC 952 — labels can't start with hyphen.
        "trailing-hyphen-",  # RFC 952 — labels can't end with hyphen.
        "host..with..dotdot",  # consecutive dots — empty labels.
    ],
)
def test_dev_rejects_invalid_hostname_shapes(
    runner, tmp_path, monkeypatch, bad_hostname: str
) -> None:
    """#773 family: invalid hostname shapes that pass the char-level
    LDH gate but violate RFC 952/1123 structural rules. The structural
    validator splits on dots and inspects each label for
    leading-hyphen / trailing-hyphen / empty labels — these all reject
    where the pre-lift char-level ladder accepted them."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    result = runner.invoke(app, ["dev", "--host", bad_hostname])
    assert result.exit_code != 0, result.output
    assert "--host" in result.output


def test_dev_rejects_overlong_hostname(runner, tmp_path, monkeypatch) -> None:
    """#773: ``--host <254-char-name>`` rejected — exceeds RFC 1035
    253-char cap. Pre-lift the char-level ladder had no length cap;
    uvicorn would have surfaced an opaque gaierror or a corrupted
    banner URL."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    overlong = "x" * 254
    result = runner.invoke(app, ["dev", "--host", overlong])
    assert result.exit_code != 0, result.output
    assert "--host" in result.output


def test_dev_rejects_overlong_label(runner, tmp_path, monkeypatch) -> None:
    """#773: single label > 63 chars violates RFC 1035 §2.3.1.
    Same root cause as the overlong-total case but a different
    pin in the structural validator."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    overlong_label = "x" * 64 + ".example.com"
    result = runner.invoke(app, ["dev", "--host", overlong_label])
    assert result.exit_code != 0, result.output
    assert "--host" in result.output


def test_dev_accepts_ipv6_localhost(runner, tmp_path, monkeypatch) -> None:
    """#755 Lift 4: ``--host ::1`` (IPv6 loopback) accepted. Pre-lift
    the char-level LDH gate would have rejected ``::1`` on the ``:``
    character (not in ``letters+digits+hyphen+dot``); the structural
    validator parses it as a valid IPv6 address via
    ``ipaddress.ip_address`` and lets it through."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--host", "::1"])
    assert result.exit_code == 0, result.output
    cmd = captured["cmd"]
    assert "--host" in cmd
    assert cmd[cmd.index("--host") + 1] == "::1"


def test_dev_accepts_ipv6_documentation_prefix(runner, tmp_path, monkeypatch) -> None:
    """#755 Lift 4: ``--host 2001:db8::1`` accepted. Full IPv6 address
    with documentation prefix — same path through the structural
    validator as ``::1`` but with more bytes to encode."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--host", "2001:db8::1"])
    assert result.exit_code == 0, result.output
    cmd = captured["cmd"]
    assert "--host" in cmd
    assert cmd[cmd.index("--host") + 1] == "2001:db8::1"


def test_dev_accepts_ip_with_dots(runner, tmp_path, monkeypatch) -> None:
    """``--host 192.168.1.1`` (a normal IPv4 address) still accepted.
    Dots are ASCII-printable so the non-ASCII check leaves them alone,
    digits are obviously ASCII, no whitespace anywhere — the happy
    path for the most common LAN-bind shape."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--host", "192.168.1.1"])
    assert result.exit_code == 0, result.output
    cmd = captured["cmd"]
    assert "--host" in cmd
    assert cmd[cmd.index("--host") + 1] == "192.168.1.1"


# ---------- sanity tests (happy paths must still work) ----------
#
# Each of these mocks ``subprocess.run`` so uvicorn never actually
# launches — we're only smoke-testing that the validator lets valid
# host values through and that the resulting argv lands what the
# operator asked for.


def test_dev_accepts_default_host(runner, tmp_path, monkeypatch) -> None:
    """No ``--host`` flag → default ``127.0.0.1`` still works. The
    validator must not reject the unchanged pre-#735 happy path."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0, result.output
    cmd = captured["cmd"]
    # ``--host 127.0.0.1`` lands as adjacent argv entries.
    assert "--host" in cmd
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1"


def test_dev_accepts_localhost(runner, tmp_path, monkeypatch) -> None:
    """``--host localhost`` still accepted — DNS name, no control
    chars, non-empty."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--host", "localhost"])
    assert result.exit_code == 0, result.output
    cmd = captured["cmd"]
    assert "--host" in cmd
    assert cmd[cmd.index("--host") + 1] == "localhost"


def test_dev_accepts_0_0_0_0(runner, tmp_path, monkeypatch) -> None:
    """``--host 0.0.0.0`` (explicit LAN-bind, the documented opt-in)
    still accepted. The fix specifically calls out 0.0.0.0 as the
    intended value for LAN access in its rejection message, so this
    sanity check guards against an over-eager "block all wide binds"
    follow-up."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--host", "0.0.0.0"])
    assert result.exit_code == 0, result.output
    cmd = captured["cmd"]
    assert "--host" in cmd
    assert cmd[cmd.index("--host") + 1] == "0.0.0.0"


# ---------- #745 pre-flight tests (sibling-family completion of #734) ----------
#
# #734 wrapped ``load_config()`` so every CLI verb that called it
# surfaced bad ``PARBAKED_*`` env vars as the friendly envelope. But
# ``parbaked dev`` shells out to ``uvicorn parbaked.runtime:create_app
# --factory`` — the uvicorn CHILD re-constructed ``ParbakedConfig()``
# inside ``create_app`` with no equivalent wrap, so a typo like
# ``PARBAKED_ENV=prod`` in ``.env`` leaked a raw 60-line pydantic
# traceback (``Process SpawnProcess-1`` banner + Rich panel) on every
# reload cycle. Closes #745.
#
# Fix shape:
# - Parent ``dev`` calls ``load_config(as_json=False)`` BEFORE spawning
#   uvicorn — typo surfaces as the standard ``✗ PARBAKED_<UPPER>=…``
#   line + exit 1, child never starts.
# - Belt-and-braces: ``create_app`` also catches the same shapes for
#   direct ``uvicorn parbaked.runtime:create_app --factory`` invocations
#   that bypass the parbaked CLI (tested in ``test_create_app_stable``).


def test_dev_preflights_bad_env_var_before_spawning_uvicorn(runner, tmp_path, monkeypatch) -> None:
    """``PARBAKED_ENV=prod`` (typo for ``production``) surfaces as the
    friendly ``✗ PARBAKED_ENV=...`` envelope + exit 1. Critically:
    ``subprocess.run`` is NEVER called — pre-fix the parent happily
    spawned uvicorn, the child crashed inside ``create_app`` with the
    raw pydantic ``ValidationError`` traceback on every reload."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.setenv("PARBAKED_ENV", "prod")
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 1, result.output
    # Friendly envelope shape: ✗ glyph + PARBAKED_ENV named.
    assert "PARBAKED_ENV" in result.output
    # No raw pydantic traceback leaked.
    assert "Traceback" not in result.output
    assert "ValidationError" not in result.output
    # uvicorn never spawned.
    assert "cmd" not in captured, (
        f"uvicorn was spawned despite bad PARBAKED_ENV: cmd={captured.get('cmd')!r}"
    )


def test_dev_preflights_bad_database_url(runner, tmp_path, monkeypatch) -> None:
    """``PARBAKED_DATABASE_URL=not://valid`` surfaces the friendly
    envelope, NOT a raw sqlalchemy ``NoSuchModuleError`` traceback.
    Same shape as the ``PARBAKED_ENV`` case but exercises the
    sqlalchemy-side translation path (``_format_no_such_module``).
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", "not://valid")
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 1, result.output
    assert "PARBAKED_DATABASE_URL" in result.output
    assert "Traceback" not in result.output
    assert "NoSuchModuleError" not in result.output
    assert "cmd" not in captured, (
        f"uvicorn was spawned despite bad PARBAKED_DATABASE_URL: cmd={captured.get('cmd')!r}"
    )


def test_dev_preflights_schema_version_corruption(runner, tmp_path, monkeypatch) -> None:
    """#850 — pre-flight ``MigrationStateCorrupt`` BEFORE spawning
    uvicorn. Pre-fix, ``parbaked dev`` against a DB with corrupt
    ``_parbaked_schema_version`` (multi-row, future-version, etc.)
    boot uvicorn, which called ``create_app()`` → ``apply_migrations()``
    → raised, and the exception propagated up through uvicorn +
    asyncio as a 50-line Python traceback. Regression of the
    no-raw-tracebacks contract (#538 family) on the most-used verb.
    Sibling-family completion of #807 (which fixed ``admin migrate``
    but not ``dev``). Same pre-flight shape as #745 above."""
    import sqlite3
    from io import StringIO

    from fastapi import FastAPI

    from parbaked import ParbakedConfig
    from parbaked.app import Parbaked
    from parbaked.email import ConsoleEmail

    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    db = tmp_path / "pb.db"

    # Boot once to materialise the schema_version table at LATEST_VERSION.
    Parbaked(
        FastAPI(),
        config=ParbakedConfig(
            app_url="http://t",
            jwt_secret="x" * 32,
            approval_token_secret="x" * 32,
            admin_email="admin@example.com",
            database_url=f"sqlite:///{db}",
        ),
        secrets_file=tmp_path / ".parbaked.json",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    # Inject multi-row corruption — the #807 invariant violation.
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO _parbaked_schema_version (id, version) VALUES (2, 5)")
    conn.commit()
    conn.close()

    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{db}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")

    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 1, result.output
    # Friendly envelope: schema_version corruption mentioned, recovery
    # hint present, NO raw traceback / MigrationStateCorrupt class name.
    assert "schema_version corruption" in result.output, result.output
    assert "2 rows" in result.output
    assert "Traceback" not in result.output
    assert "MigrationStateCorrupt" not in result.output
    # uvicorn must NOT spawn — the whole point of the pre-flight.
    assert "cmd" not in captured, (
        f"uvicorn was spawned despite schema_version corruption: cmd={captured.get('cmd')!r}"
    )


def test_dev_preflights_broken_hooks_import(runner, tmp_path, monkeypatch) -> None:
    """#4 (a31 LOWs) — pre-flight ``hooks.py`` autoload at the
    ``parbaked dev`` CLI boundary. Sibling-family of #850's
    ``MigrationStateCorrupt`` pre-flight (the test above) and #538's
    no-raw-traceback contract: pre-fix a broken ``hooks.py``
    (syntax error / ImportError on a sibling module) raised
    :class:`RuntimeError` inside ``_autoload_consumer_hooks`` →
    propagated up through uvicorn + asyncio as a 30-line traceback to
    stderr, burying the buried-but-actionable
    ``"Failed to import hooks file …"`` message. Now the CLI catches
    the same RuntimeError at the boundary and surfaces a friendly
    ``✗`` line + exit 1 WITHOUT spawning uvicorn."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    # Clear PARBAKED_* env so the test sees a clean baseline.
    import os as _os

    for key in list(_os.environ):
        if key.startswith("PARBAKED_"):
            monkeypatch.delenv(key, raising=False)
    # Drop a broken hooks.py — syntax error is the simplest repro and
    # the one most consumers hit when they typo a decorator or forget
    # to import a symbol.
    (tmp_path / "hooks.py").write_text(
        "def on_signup(user):\n"
        "    return undefined_symbol  # NameError at import is enough\n"
        "this is a syntax error\n"
    )

    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 1, result.output
    # Friendly envelope: hooks.py mentioned, NO raw traceback. The
    # autoload helper's own message names the file + the fix path; we
    # just surface it without the stack.
    assert "hooks" in result.output.lower(), result.output
    assert "Traceback" not in result.output
    # uvicorn MUST NOT spawn — the whole point of the pre-flight.
    assert "cmd" not in captured, (
        f"uvicorn was spawned despite broken hooks.py: cmd={captured.get('cmd')!r}"
    )


def test_dev_corruption_exit_code_matches_under_verbose(runner, tmp_path, monkeypatch) -> None:
    """WATCH-2A-1 (a31 LOWs) — ``parbaked dev`` under corrupt DB must
    exit RC=1 in EVERY verbosity mode. Pre-fix, the TESTER reported
    that ``parbaked --verbose dev`` returned RC=0 while ``parbaked
    dev`` returned RC=1 against the same corrupt DB — same envelope
    text, different exit code. The default mode (RC=1) is canonical:
    corrupt DB is an error, the operator must see exit-status
    non-zero so CI / supervisord / containers restart-on-failure
    semantics fire. Pin both modes to RC=1 so the verbose path can't
    silently swallow the error again."""
    import sqlite3
    from io import StringIO

    from fastapi import FastAPI

    from parbaked import ParbakedConfig
    from parbaked.app import Parbaked
    from parbaked.email import ConsoleEmail

    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    db = tmp_path / "pb.db"

    Parbaked(
        FastAPI(),
        config=ParbakedConfig(
            app_url="http://t",
            jwt_secret="x" * 32,
            approval_token_secret="x" * 32,
            admin_email="admin@example.com",
            database_url=f"sqlite:///{db}",
        ),
        secrets_file=tmp_path / ".parbaked.json",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO _parbaked_schema_version (id, version) VALUES (2, 5)")
    conn.commit()
    conn.close()

    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{db}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "admin@example.com")

    # Run all three verbosity modes against the same corruption. RC=1
    # is the invariant — the envelope text is identical, only the RC
    # was reported to drift, so RC is the load-bearing assertion.
    for argv in (["dev"], ["--verbose", "dev"], ["--quiet", "dev"]):
        captured: dict = {}
        with (
            patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
            patch(
                "parbaked.cli.ops.subprocess.run",
                side_effect=_capture_run(captured),
            ),
        ):
            result = runner.invoke(app, argv)
        assert result.exit_code == 1, (
            f"argv={argv!r}: expected RC=1 under corrupt DB, "
            f"got RC={result.exit_code}\noutput: {result.output!r}"
        )
        # uvicorn must NOT spawn in any verbosity mode — the pre-flight
        # fires before subprocess.run regardless of --quiet/--verbose.
        assert "cmd" not in captured, (
            f"argv={argv!r}: uvicorn spawned despite corruption: cmd={captured.get('cmd')!r}"
        )


def test_dev_spawns_uvicorn_with_valid_env(runner, tmp_path, monkeypatch) -> None:
    """Sanity: a valid ``PARBAKED_*`` env doesn't trip the pre-flight.
    Without this, a regression in the try/wrap would false-positive
    on every well-formed env and break ``parbaked dev`` outright.
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    # Clear any PARBAKED_* the test runner inherited so the baseline
    # matches a fresh project.
    import os as _os

    for key in list(_os.environ):
        if key.startswith("PARBAKED_"):
            monkeypatch.delenv(key, raising=False)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev"])
    assert result.exit_code == 0, result.output
    # uvicorn IS spawned with the expected argv. The argv may be
    # prefixed with ``uv run`` when uv is on PATH (see the ``uv run``
    # branch in ``ops.dev``) — match anywhere in the argv list.
    assert "cmd" in captured
    cmd = captured["cmd"]
    assert "uvicorn" in cmd
    assert "parbaked.runtime:create_app" in cmd


# ---------- LAN-exposure banner warning (#750) ----------
#
# Pre-fix, ``parbaked dev --host 0.0.0.0`` printed the auto-generated
# admin password on the ``Admin pass:`` banner line WITHOUT flagging
# that the admin UI was reachable from every host on the LAN. The
# operator's mental model — "I'm running localhost; nobody else can
# see this" — quietly stopped being true.
#
# Post-fix, a one-line warning lands ABOVE the uvicorn child's banner
# (i.e. printed by the parent ``parbaked dev`` process before
# ``subprocess.run`` for uvicorn) whenever ``host`` resolves to a
# bind-all interface: ``0.0.0.0`` for IPv4, ``::`` for IPv6.


def test_dev_banner_warns_on_0_0_0_0_host(runner, tmp_path, monkeypatch) -> None:
    """``parbaked dev --host 0.0.0.0`` prints the LAN-exposure
    warning before the uvicorn child starts (#750).

    Mocks ``subprocess.run`` so uvicorn never actually exec's. The
    warning is emitted by the parent CLI process, so we capture it
    via ``result.output`` and check for the LAN-warning sigil + the
    word ``LAN`` (since the operator scans the line for "LAN" / "⚠"
    when triaging the banner).
    """
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--host", "0.0.0.0"])
    assert result.exit_code == 0, result.output
    # Warning sigil + LAN keyword + sensitivity hint must all appear
    # — together they flag the LAN-exposure root cause AND the
    # admin-password cleartext risk that motivated #750.
    assert "⚠" in result.output, result.output
    assert "LAN" in result.output, result.output
    assert "sensitive" in result.output, result.output
    assert "0.0.0.0" in result.output, result.output


def test_dev_banner_warns_on_ipv6_any_host(runner, tmp_path, monkeypatch) -> None:
    """``parbaked dev --host ::`` (IPv6 bind-all) triggers the same
    LAN warning (#750). ``::`` is the IPv6 analogue of ``0.0.0.0``
    — same LAN-exposure shape, same warning."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--host", "::"])
    assert result.exit_code == 0, result.output
    assert "⚠" in result.output, result.output
    assert "LAN" in result.output, result.output
    assert "sensitive" in result.output, result.output
    # Banner echoes the literal host value so the operator knows
    # which flag value triggered the warning.
    assert "::" in result.output, result.output


def test_dev_banner_no_warning_on_127_0_0_1(runner, tmp_path, monkeypatch) -> None:
    """Sanity: the loopback default does NOT print the LAN warning
    (#750). The warning is gated on bind-all interfaces only — false
    positives on the normal-case loopback would train operators to
    ignore the sigil."""
    monkeypatch.chdir(tmp_path)
    _kernel_project(tmp_path)
    captured: dict = {}
    with (
        patch("parbaked.cli.ops.shutil.which", return_value="/x/uvicorn"),
        patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)),
    ):
        result = runner.invoke(app, ["dev", "--host", "127.0.0.1"])
    assert result.exit_code == 0, result.output
    # No LAN-exposure warning on loopback. Check the unambiguous
    # tokens — ``LAN`` is the dead giveaway, ``sensitive`` is the
    # secondary one. ``⚠`` is too generic (it shows up on the
    # auto-generated-secrets notes in normal dev runs).
    assert "LAN" not in result.output, result.output
    assert "sensitive" not in result.output, result.output
