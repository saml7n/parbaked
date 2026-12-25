"""Pin the v1.3 public API surface (#159 decision (c)).

The user picked option (c) in the issue: re-export ``User`` + ``UserStatus``
at the top level (most-likely-imported types for route handlers), and leave
email transports in ``parbaked.email`` so the top level stays small.

These tests pin both halves of that decision so we don't accidentally drift:

- ``User`` / ``UserStatus`` ARE re-exported at the top level — and the old
  ``parbaked.auth.models`` import path still works for backwards compat.
- ``ConsoleEmail`` / ``ResendEmail`` / ``EmailTransport`` are NOT re-exported
  at the top level — keep importing them from ``parbaked.email``.

Also pins that the generated ``fly.toml`` body doesn't contain a bare
``[build]`` section (#159 fix 2) — fly.io's docs say to omit the section
when no builder is specified.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from parbaked import ParbakedConfig
from parbaked.cli.deploy_gen import generate


def test_user_importable_at_top_level() -> None:
    """``from parbaked import User, UserStatus`` works — these are the
    types route handlers reach for most often."""
    from parbaked import User, UserStatus

    # Same objects as the canonical ones in auth.models
    from parbaked.auth.models import User as CanonicalUser
    from parbaked.auth.models import UserStatus as CanonicalUserStatus

    assert User is CanonicalUser
    assert UserStatus is CanonicalUserStatus


def test_old_user_import_still_works() -> None:
    """Backwards compat: existing code importing from ``parbaked.auth.models``
    keeps working. The re-export is additive, not a move."""
    from parbaked.auth.models import User, UserStatus

    assert User is not None
    assert UserStatus is not None


def test_email_transports_NOT_at_top_level() -> None:
    """Deliberate decision (c): email transports stay in ``parbaked.email``.
    Pin this so future refactors don't quietly broaden the surface."""
    with pytest.raises(ImportError):
        from parbaked import ConsoleEmail  # noqa: F401


def test_generated_fly_toml_has_no_empty_build_section(tmp_path: Path) -> None:
    """#159 fix 2: ``[build]`` immediately followed by ``[env]`` was an
    empty section. fly.io's docs say to omit ``[build]`` when no builder
    is specified — render the template and confirm it's gone."""
    cfg = ParbakedConfig(app_name="myapp")
    _, fly_toml = generate(tmp_path / "build", cfg)
    body = fly_toml.read_text()
    assert "[build]" not in body


def test_background_tasks_is_re_exported_at_top_level() -> None:
    """#274: indie devs shouldn't need to import from fastapi directly."""
    import parbaked
    from parbaked import BackgroundTasks  # noqa: F401

    assert "BackgroundTasks" in parbaked.__all__


def test_job_policy_is_reexported_at_top_level() -> None:
    import parbaked
    from parbaked import JobPolicy
    from parbaked.queue import JobPolicy as CanonicalJobPolicy

    assert JobPolicy is CanonicalJobPolicy
    assert "JobPolicy" in parbaked.__all__


def test_test_api_surface_is_pinned() -> None:
    """#232: ``Parbaked`` (the class behind ``create_app()``) and
    ``SchemaVersion`` (the migration marker) are the **test API** —
    stable for tests, but **not** part of the application public API.
    They aren't in ``parbaked.__all__``; they're listed in
    ``parbaked.__test_api__`` as dotted paths so the boundary stays
    explicit. 20+ test files import these directly — pin the contract
    so a future refactor doesn't silently break test setup.

    #308 part 1 / #445 adds ``parbaked.queue.JobRecord`` to the test
    API: tests that exercise the durable queue need to construct /
    assert on JobRecord rows directly, same precedent as
    ``SchemaVersion``.
    """
    import parbaked

    assert hasattr(parbaked, "__test_api__")
    assert parbaked.__test_api__ == (
        "parbaked.app.Parbaked",
        "parbaked.auth.models.SchemaVersion",
        "parbaked.queue.JobRecord",
    )

    # The dotted paths must actually resolve — otherwise the
    # documentation is lying.
    from parbaked.app import Parbaked
    from parbaked.auth.models import SchemaVersion
    from parbaked.queue import JobRecord

    assert Parbaked is not None
    assert SchemaVersion is not None
    assert JobRecord is not None

    # And they're deliberately NOT in __all__ (tier-1 vs tier-2 boundary).
    assert "Parbaked" not in parbaked.__all__
    assert "SchemaVersion" not in parbaked.__all__
    assert "JobRecord" not in parbaked.__all__
