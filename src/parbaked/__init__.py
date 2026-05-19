"""parbaked — a par-baked starter for PoC apps.

The public surface is the kernel runtime::

    from parbaked import create_app, current_user, get_session, ParbakedConfig

``create_app()`` builds the kernel-runtime FastAPI app (auto-discovers
``routes/``, wires auth + admin + DB + migrations). ``current_user``
is the FastAPI dependency for gating routes on a signed-in active
user. ``get_session`` is the FastAPI dependency for opening a SQLModel
session against parbaked's database — use it in consumer routes that
read or write tables. ``ParbakedConfig`` is the pydantic-settings
object that reads ``parbaked.toml`` + ``PARBAKED_*`` env vars.

There is no embed mode. Existing FastAPI apps adopt the parbaked
shape (routes in ``routes/``, models in ``models.py``, config in
``parbaked.toml``) — see the migration guide in the README. The
``parbaked.app.Parbaked`` class is internal; reach for it and you're
on your own.
"""

__version__ = "1.3.0a4"

from parbaked.auth.models import User, UserStatus
from parbaked.config import ParbakedConfig
from parbaked.eject import eject
from parbaked.runtime import create_app, current_user, get_session

__all__ = [
    "ParbakedConfig",
    "User",
    "UserStatus",
    "create_app",
    "current_user",
    "eject",
    "get_session",
]
