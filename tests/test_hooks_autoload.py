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
