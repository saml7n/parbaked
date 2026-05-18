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
