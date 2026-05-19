"""Importing :mod:`parbaked.auth.service` must not run bcrypt (#261).

The CLI imports the auth service indirectly via ``parbaked.cli.users``, so
any module-level bcrypt work taxes every ``parbaked --help`` / ``parbaked
status`` invocation. The dummy login-equalisation hash is lazy-initialised
via ``functools.cache``; this test pins that import does no bcrypt work.

We run the import in a fresh subprocess because ``parbaked.auth.service``
is almost certainly already in ``sys.modules`` from earlier tests — by then
the bcrypt call (if any) has already happened and a monkeypatch wouldn't
catch it.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap


def test_importing_auth_service_does_not_call_bcrypt() -> None:
    """Importing the module must not invoke ``bcrypt.hashpw``.

    Prior to #261 a module-level ``bcrypt.hashpw(b"x", bcrypt.gensalt())``
    ran at first import — ~100ms tax on every CLI invocation. We now
    lazy-init the dummy hash via ``functools.cache``, so the first
    /auth/login against an unknown email pays the cost, and CLI never
    does.
    """
    script = textwrap.dedent(
        """
        import sys

        # Stub bcrypt before parbaked.auth.service is imported so we can
        # observe any module-level calls. The real bcrypt module is
        # only needed at request time, by which point the test has
        # finished and the stub is fine.
        import bcrypt

        bcrypt_calls = {"hashpw": 0, "gensalt": 0, "checkpw": 0}

        _real_hashpw = bcrypt.hashpw
        _real_gensalt = bcrypt.gensalt
        _real_checkpw = bcrypt.checkpw

        def _spy_hashpw(*a, **kw):
            bcrypt_calls["hashpw"] += 1
            return _real_hashpw(*a, **kw)

        def _spy_gensalt(*a, **kw):
            bcrypt_calls["gensalt"] += 1
            return _real_gensalt(*a, **kw)

        def _spy_checkpw(*a, **kw):
            bcrypt_calls["checkpw"] += 1
            return _real_checkpw(*a, **kw)

        bcrypt.hashpw = _spy_hashpw
        bcrypt.gensalt = _spy_gensalt
        bcrypt.checkpw = _spy_checkpw

        import parbaked.auth.service  # noqa: F401

        # Import alone must not touch bcrypt. The cached dummy hash is
        # produced lazily on first call to ``_dummy_password_hash()``,
        # which only happens inside ``authenticate_user`` when an
        # unknown email is submitted.
        assert bcrypt_calls == {"hashpw": 0, "gensalt": 0, "checkpw": 0}, (
            f"importing parbaked.auth.service called bcrypt: {bcrypt_calls}"
        )
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"subprocess failed:\nstdout={result.stdout}\nstderr={result.stderr}"
    )


def test_dummy_password_hash_is_cached() -> None:
    """The lazy-init helper must memoise the hash so unknown-email logins
    after the first only pay the cheap ``verify_password`` cost.
    """
    from parbaked.auth.service import _dummy_password_hash

    first = _dummy_password_hash()
    second = _dummy_password_hash()
    # ``functools.cache`` returns the exact same string object on every
    # call (not just an equal value).
    assert first is second
