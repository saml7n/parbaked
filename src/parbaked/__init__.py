"""parbaked — a par-baked starter for PoC apps.

The v1.0 public surface is the kernel runtime::

    from parbaked import create_app, current_user, ParbakedConfig

``create_app()`` builds the kernel-runtime FastAPI app (auto-discovers
``routes/``, wires auth + admin + DB + migrations). ``current_user``
is the FastAPI dependency for gating routes on a signed-in active
user. ``ParbakedConfig`` is the pydantic-settings object that reads
``parbaked.toml`` + ``PARBAKED_*`` env vars.

Pre-v1.0 ``Parbaked(app)`` library-mode setup is gone from the public
surface. The class still exists at ``parbaked.app.Parbaked`` for
internal use + tests, but it's no longer the recommended entry. New
projects: scaffold with ``parbaked new`` and let the kernel runtime
do the wiring.
"""

__version__ = "1.3.0a1"

from parbaked.config import ParbakedConfig
from parbaked.runtime import create_app, current_user

__all__ = [
    "ParbakedConfig",
    "create_app",
    "current_user",
]
