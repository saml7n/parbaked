"""Consumer ``hooks.py`` is auto-discovered at boot (#288).

Without this, lifecycle hooks documented in AGENTS.md are unreachable
through ``parbaked dev`` — the CLI invokes ``create_app()`` with no
kwargs, and ``create_app(on_signup=...)`` is the only API for wiring
them. This file pins the convention: drop ``hooks.py`` next to
``models.py``, expose module-level ``on_signup`` / ``on_verify`` /
``on_approve`` / ``on_reject`` / ``on_delete`` callables, parbaked
picks them up.
"""

from __future__ import annotations

import logging
import os
import sys
import textwrap
from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from parbaked import runtime
from parbaked.email import ConsoleEmail

# Mirror tests/test_models_autoload.py — strip leaked consumer-side
# SQLModel registrations so each test sees a clean metadata.
_PARBAKED_TABLES = {
    "users",
    "_parbaked_schema_version",
    "_parbaked_admin_signin_nonce",
    "_parbaked_admin_revocations",
    "_parbaked_jobs",
}


def _clear_consumer_tables() -> None:
    for name in list(SQLModel.metadata.tables):
        if name not in _PARBAKED_TABLES:
            SQLModel.metadata.remove(SQLModel.metadata.tables[name])


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_") or k == "DATABASE_URL":
            monkeypatch.delenv(k, raising=False)
    # Make the test workspace importable for any side-effect ``import``s
    # that the autoload performs (matches the models-autoload pattern).
    monkeypatch.syspath_prepend(str(tmp_path))
    # Drop any cached autoload module from a prior test.
    sys.modules.pop("parbaked_consumer_hooks", None)
    sys.modules.pop("hooks", None)
    runtime._reset_for_tests()
    _clear_consumer_tables()
    yield
    sys.modules.pop("parbaked_consumer_hooks", None)
    sys.modules.pop("hooks", None)
    # #409 fix adds project_root to sys.path inside the autoload helper —
    # if a test pointed the helper at a nested project dir under
    # ``tmp_path`` it leaves a stale entry behind. Drop anything that
    # still points into this test's tmp_path so the next test sees a
    # clean sys.path.
    tmp_prefix = str(tmp_path.resolve())
    sys.path[:] = [p for p in sys.path if not p.startswith(tmp_prefix)]
    _clear_consumer_tables()
    runtime._reset_for_tests()


def _build_app(tmp_path: Path, **kwargs):
    return runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
        **kwargs,
    )


# -------------------- discovery --------------------


def test_hooks_py_on_signup_is_wired(tmp_path: Path) -> None:
    """Drop a ``hooks.py`` with ``on_signup``, expect it to fire when
    a user signs up via the auth router."""
    # Use a sentinel file the hook writes to so we can verify it fired
    # without smuggling state through globals (which the autoload
    # module-name machinery makes awkward across tests).
    sentinel = tmp_path / "signup_fired.txt"
    (tmp_path / "hooks.py").write_text(textwrap.dedent(f"""
        from pathlib import Path

        def on_signup(user):
            Path({str(sentinel)!r}).write_text(user.email)
    """).lstrip())

    app = _build_app(tmp_path)
    client = TestClient(app)
    r = client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "password": "correct-horse-battery-staple",
            "name": "Alice",
        },
    )
    assert r.status_code == 201, r.text
    assert sentinel.exists(), "on_signup did not fire — hooks.py autoload broken"
    assert sentinel.read_text() == "alice@example.com"


def test_hooks_py_with_no_recognised_symbols_is_a_no_op(tmp_path: Path) -> None:
    """A ``hooks.py`` that exists but defines only helper functions /
    unrelated names must boot cleanly. Only the five known hook names
    are wired; everything else is ignored."""
    (tmp_path / "hooks.py").write_text(textwrap.dedent("""
        # No recognised hook names here — just some helpers.

        SOME_CONSTANT = 42

        def helper():
            return "not a hook"

        def on_something_unknown(user):
            raise RuntimeError("must not fire — not a recognised hook name")
    """).lstrip())

    app = _build_app(tmp_path)
    client = TestClient(app)
    # Sanity: boot succeeded and routes serve.
    assert client.get("/health").status_code == 200


def test_explicit_kwarg_overrides_hooks_py(tmp_path: Path) -> None:
    """``create_app(on_signup=...)`` takes precedence over
    ``hooks.py``'s ``on_signup``. Tests and advanced wiring keep the
    direct-kwarg path."""
    # The hooks.py one would write "from-disk"; the explicit kwarg
    # writes "from-kwarg". The latter must win.
    sentinel = tmp_path / "winner.txt"
    (tmp_path / "hooks.py").write_text(textwrap.dedent(f"""
        from pathlib import Path

        def on_signup(user):
            Path({str(sentinel)!r}).write_text("from-disk")
    """).lstrip())

    def explicit_on_signup(user) -> None:
        sentinel.write_text("from-kwarg")

    app = _build_app(tmp_path, on_signup=explicit_on_signup)
    client = TestClient(app)
    r = client.post(
        "/auth/signup",
        json={
            "email": "bob@example.com",
            "password": "correct-horse-battery-staple",
            "name": "Bob",
        },
    )
    assert r.status_code == 201, r.text
    assert sentinel.read_text() == "from-kwarg", (
        "Explicit on_signup kwarg lost to hooks.py — precedence is wrong "
        "(hooks.py is the fallback, not the override)."
    )


def test_non_callable_hook_logs_warning_and_boots(tmp_path: Path, caplog) -> None:
    """A ``hooks.py`` that exposes ``on_signup = "not callable"`` must
    NOT crash boot — the module imported fine, the typo is recoverable.
    Log a clear WARNING naming the offending symbol and skip it."""
    (tmp_path / "hooks.py").write_text(textwrap.dedent("""
        # Common mistake — meant to assign a function but assigned a string.
        on_signup = "I am not a function"

        def on_approve(user):
            pass
    """).lstrip())

    with caplog.at_level(logging.WARNING, logger="parbaked.runtime"):
        app = _build_app(tmp_path)

    # Boot succeeded
    client = TestClient(app)
    assert client.get("/health").status_code == 200

    # And a clear warning fired, naming on_signup so the dev can find it
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "on_signup" in r.getMessage() and "not callable" in r.getMessage()
        for r in warnings
    ), (
        "expected a WARNING naming on_signup as not-callable; "
        f"got: {[r.getMessage() for r in warnings]}"
    )


# -------------------- async hooks (#800) --------------------
#
# Pre-fix, ``async def on_signup(...)`` autoloaded fine and the
# hook-firing code called it synchronously — the coroutine was created
# and dropped, Python emitted a stray ``RuntimeWarning: coroutine was
# never awaited`` (buried in stderr, easy to miss under JSON logs), and
# the hook silently never ran. Same shape as the #767
# silent-correctness-failure family. Native async-hook support is a
# v1.5 roadmap item; for v1.4 we warn-and-skip so the consumer sees
# the problem at boot, not via a missing side-effect days later.


def test_async_hook_emits_warning_at_load(tmp_path: Path, caplog) -> None:
    """``async def on_signup(...)`` in ``hooks.py`` must trigger a clear
    WARNING at autoload time naming the hook and explaining that async
    hooks are not supported in v1.4 (#800). Pre-fix, the autoload
    accepted the coroutine function silently and the v1.4 sync hook
    runner dropped the unawaited coroutine on the floor."""
    (tmp_path / "hooks.py").write_text(textwrap.dedent("""
        async def on_signup(user):
            # A real consumer would `await` something here; under v1.4
            # this coroutine would just be created and dropped.
            return user
    """).lstrip())

    with caplog.at_level(logging.WARNING, logger="parbaked.runtime"):
        app = _build_app(tmp_path)

    # Boot succeeded — async hook is a warn-and-skip, not a hard fail.
    client = TestClient(app)
    assert client.get("/health").status_code == 200

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "on_signup" in r.getMessage() and "async" in r.getMessage().lower()
        for r in warnings
    ), (
        "expected a WARNING naming on_signup and mentioning 'async'; "
        f"got: {[r.getMessage() for r in warnings]}"
    )
    # And the warning must mention v1.4 / not supported so the consumer
    # understands this is the version contract, not a bug in their hook.
    assert any(
        "on_signup" in r.getMessage()
        and ("v1.4" in r.getMessage() or "not supported" in r.getMessage())
        for r in warnings
    ), (
        "expected the async-hook WARNING to mention v1.4 / not-supported "
        f"so the consumer knows it's a version contract; got: "
        f"{[r.getMessage() for r in warnings]}"
    )


def test_async_hook_does_not_register(tmp_path: Path) -> None:
    """The async hook must NOT be registered — the v1.4 sync hook
    runner would silently drop the coroutine. Better to skip explicitly
    (and warn) than to register-and-silently-drop (#800).

    Asserts the discovered dict doesn't contain the async hook name,
    and that signup still succeeds end-to-end (the hook is absent, not
    raising)."""
    sentinel = tmp_path / "async_signup_fired.txt"
    (tmp_path / "hooks.py").write_text(textwrap.dedent(f"""
        from pathlib import Path

        async def on_signup(user):
            # If this ever ran (sync-called → returns a coroutine that
            # nobody awaits), the file would not be written — so the
            # sentinel doubles as a smoke check.
            Path({str(sentinel)!r}).write_text(user.email)
    """).lstrip())

    # Direct autoload check: the async hook must be skipped, not
    # registered.
    discovered = runtime._autoload_consumer_hooks(tmp_path)
    assert "on_signup" not in discovered, (
        "async on_signup was registered — v1.4 sync hook runner would "
        "silently drop the coroutine. Expected warn-and-skip."
    )

    # End-to-end: boot the app, signup succeeds, and the hook is NOT
    # invoked (sentinel does not exist).
    app = _build_app(tmp_path)
    client = TestClient(app)
    r = client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "password": "correct-horse-battery-staple",
            "name": "Alice",
        },
    )
    assert r.status_code == 201, r.text
    assert not sentinel.exists(), (
        "async on_signup wrote the sentinel — it must not have been "
        "registered at all (warn-and-skip in autoload), let alone "
        "called sync."
    )


def test_sync_hook_still_registers_and_runs(tmp_path: Path) -> None:
    """Sanity check that the #800 fix didn't break the headline
    happy-path: a plain ``def on_signup(...)`` (sync) still registers
    and fires on signup, exactly like before."""
    sentinel = tmp_path / "sync_signup_fired.txt"
    (tmp_path / "hooks.py").write_text(textwrap.dedent(f"""
        from pathlib import Path

        def on_signup(user):
            Path({str(sentinel)!r}).write_text(user.email)
    """).lstrip())

    discovered = runtime._autoload_consumer_hooks(tmp_path)
    assert "on_signup" in discovered, (
        "sync on_signup was not registered — the #800 async-skip path "
        "must not regress the headline sync-hook contract."
    )

    app = _build_app(tmp_path)
    client = TestClient(app)
    r = client.post(
        "/auth/signup",
        json={
            "email": "bob@example.com",
            "password": "correct-horse-battery-staple",
            "name": "Bob",
        },
    )
    assert r.status_code == 201, r.text
    assert sentinel.exists() and sentinel.read_text() == "bob@example.com", (
        "sync on_signup did not fire after the #800 fix; the warn-and-skip "
        "guard must not catch sync functions."
    )


def test_hooks_py_syntax_error_aborts_with_clear_diagnostic(tmp_path: Path) -> None:
    """A ``hooks.py`` that fails to import must loudly abort boot — same
    contract as ``_autoload_consumer_models`` (#181). Silently swallowing
    the failure would leave the consumer with documented-but-non-firing
    hooks, a much worse debug experience than a clear boot stop."""
    (tmp_path / "hooks.py").write_text("def oops(:\n    pass\n")

    with pytest.raises(RuntimeError) as exc_info:
        _build_app(tmp_path)

    msg = str(exc_info.value)
    # Names the offending file
    assert "hooks.py" in msg
    # Surfaces the underlying SyntaxError so the dev sees WHY
    assert "SyntaxError" in msg


def test_no_hooks_py_is_silent_no_op(tmp_path: Path) -> None:
    """The common case: no ``hooks.py``, boot cleanly. The autoload
    must not log noise or warn — most parbaked projects don't wire
    hooks."""
    app = _build_app(tmp_path)
    client = TestClient(app)
    assert client.get("/health").status_code == 200


def test_hooks_py_import_error_names_the_file(tmp_path: Path) -> None:
    """``hooks.py`` that imports a missing dep must abort boot with a
    diagnostic naming the file. Mirrors the models-autoload contract for
    a different failure mode (ModuleNotFoundError vs SyntaxError)."""
    (tmp_path / "hooks.py").write_text(
        "import this_module_definitely_does_not_exist_xyz_42\n"
    )

    with pytest.raises(RuntimeError) as exc_info:
        _build_app(tmp_path)

    msg = str(exc_info.value)
    assert "hooks.py" in msg
    assert (
        "ModuleNotFoundError" in msg or "this_module_definitely_does_not_exist" in msg
    ), msg


# -------------------- sibling-module imports inside hooks.py (#409) --------
#
# #332 wired the CLI to call hooks.py callbacks; #356 did the same for the
# MCP path. But neither put the project root on ``sys.path`` at autoload
# time, so a hook body that imports a project-root sibling
# (``from models import Link``, ``from utils import slack_ping``) fired ✓
# in the CLI summary but raised ``ModuleNotFoundError`` inside the
# swallowed-traceback log — the silent-side-effect worst case #409
# documents. The HTTP path got it for free via uvicorn's cwd-on-sys.path
# default. These tests pin the fix on the underlying autoload helper:
# ``_autoload_consumer_hooks(project_root)`` adds ``project_root`` to
# ``sys.path`` so sibling imports resolve identically on every surface.


def _isolated_project_root(tmp_path: Path) -> Path:
    """Subdirectory of ``tmp_path`` that is NOT on ``sys.path``.

    The autouse ``_isolated`` fixture prepends ``tmp_path`` to
    ``sys.path`` so the autoload's side-effect imports work
    (mirrors the models-autoload fixture). For #409 tests we
    specifically want to assert that ``_autoload_consumer_hooks``
    adds the project root itself — using the already-prepended
    ``tmp_path`` would make the assertion trivially pass.
    """
    project = tmp_path / "isolated_project"
    project.mkdir()
    return project


def test_hooks_py_top_level_sibling_import_resolves(tmp_path: Path) -> None:
    """A ``hooks.py`` that does ``from utils import slack_ping`` at the
    top of the file (very common pattern: hook delegates to a shared
    helper module in the project) must import cleanly — not raise
    ``ModuleNotFoundError`` because the project root isn't on
    ``sys.path``. Headline #409 case."""
    project = _isolated_project_root(tmp_path)
    assert str(project.resolve()) not in sys.path  # belt-and-braces

    (project / "utils.py").write_text(textwrap.dedent("""
        def slack_ping(email):
            return f"pinged {email}"
    """).lstrip())
    (project / "hooks.py").write_text(textwrap.dedent("""
        from utils import slack_ping

        def on_approve(user):
            slack_ping(user.email)
    """).lstrip())

    discovered = runtime._autoload_consumer_hooks(project)
    assert "on_approve" in discovered, (
        "top-of-file sibling import in hooks.py should resolve via the "
        "project-root-on-sys.path fix (#409); got empty discovery dict, "
        "which means autoload raised silently — or the discovery wasn't "
        "wired through. Check _autoload_consumer_hooks(project_root)."
    )


def test_hooks_py_lazy_sibling_import_resolves_at_fire_time(
    tmp_path: Path,
) -> None:
    """The exact #409 repro: ``on_approve`` body lazy-imports a
    project-root sibling at call time. Without the project root on
    ``sys.path`` the import raises ``ModuleNotFoundError`` inside
    ``Hooks.fire``'s exception-swallow, the hook is silently broken,
    and the CLI prints ✓ approved with no side-effects."""
    project = _isolated_project_root(tmp_path)

    # Unique module name so we can't accidentally pick up a sibling
    # already on the path from another test run / from the parbaked
    # source tree itself.
    helper_name = "lazy_409_helper"
    (project / f"{helper_name}.py").write_text(textwrap.dedent("""
        def slack_ping(email):
            return f"pinged {email}"
    """).lstrip())
    sentinel = project / "lazy_fired.txt"
    (project / "hooks.py").write_text(textwrap.dedent(f"""
        from pathlib import Path

        def on_approve(user):
            # Lazy import — fires at hook-call time, not at module load.
            # This is the exact #409 shape: a hook body imports a
            # project-root sibling at call time.
            from {helper_name} import slack_ping
            Path({str(sentinel)!r}).write_text(slack_ping(user.email))
    """).lstrip())

    discovered = runtime._autoload_consumer_hooks(project)
    on_approve = discovered["on_approve"]

    # Fire the hook against a fake user — we just need .email.
    class _U:
        email = "alice@example.com"

    on_approve(_U())  # must not raise ModuleNotFoundError

    assert sentinel.exists(), (
        "Lazy sibling import inside on_approve raised silently — the "
        "exact #409 silent-fail. Project root must stay on sys.path "
        "long enough for hook bodies to resolve their lazy imports."
    )
    assert sentinel.read_text() == "pinged alice@example.com"


def test_hooks_autoload_does_not_duplicate_sys_path_entry(
    tmp_path: Path,
) -> None:
    """Repeated calls (test scenarios; the MCP server can re-load hooks
    on subsequent tool calls if cwd changes; defensive belt) must not
    push duplicate copies of the project root onto ``sys.path``.
    Idempotent guard prevents sys.path growing without bound across
    long-lived processes."""
    project = _isolated_project_root(tmp_path)
    (project / "hooks.py").write_text("def on_approve(user): pass\n")

    # First call should add the entry; second and third must be no-ops
    # at the sys.path level (the path is already there).
    for _ in range(3):
        runtime._autoload_consumer_hooks(project)

    root_str = str(project.resolve())
    occurrences = sum(1 for entry in sys.path if entry == root_str)
    assert occurrences == 1, (
        f"Expected exactly one copy of {root_str!r} on sys.path after "
        f"repeated autoload calls; found {occurrences}. The autoload "
        "should be idempotent — check the ``if root_str not in sys.path`` "
        "guard in _autoload_consumer_hooks."
    )


def test_no_hooks_py_does_not_touch_sys_path(tmp_path: Path) -> None:
    """The missing-hooks.py branch is a true no-op — sys.path must
    not be mutated when there's nothing to load. (Preserves the #332
    no-op contract; we don't want to start adding random tmp paths to
    sys.path just because someone ran the CLI in a parbaked-toml-less
    directory.)"""
    project = _isolated_project_root(tmp_path)
    assert not (project / "hooks.py").exists()
    sys_path_before = list(sys.path)

    result = runtime._autoload_consumer_hooks(project)

    assert result == {}
    assert sys.path == sys_path_before, (
        "No hooks.py present → autoload must not mutate sys.path. "
        f"Diff: added={set(sys.path) - set(sys_path_before)} "
        f"removed={set(sys_path_before) - set(sys.path)}"
    )
