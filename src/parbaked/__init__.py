"""parbaked — a par-baked starter for PoC apps.

The public surface is the kernel runtime::

    from parbaked import create_app, current_user, get_session, send_email, ParbakedConfig

``create_app()`` builds the kernel-runtime FastAPI app (auto-discovers
``routes/``, wires auth + admin + DB + migrations). ``current_user``
is the FastAPI dependency for gating routes on a signed-in active
user. ``get_session`` is the FastAPI dependency for opening a SQLModel
session against parbaked's database — use it in consumer routes that
read or write tables. ``session_scope`` is its ``@contextmanager``
sibling for code that doesn't have a FastAPI ``Depends`` container
(hooks, background jobs, scripts) — see #636. ``send_email`` sends
custom messages through the app's configured email transport. ``ParbakedConfig`` is
the pydantic-settings object that reads ``parbaked.toml`` +
``PARBAKED_*`` env vars.

These submodules document an importable surface alongside the top-level
re-exports:

- ``parbaked.eject`` — off-boarding archive producer. ``parbaked
  eject`` is the CLI wrapper; ``from parbaked.eject import eject``
  is the Python entry point.
- ``parbaked.queue`` — durable + retrying background job queue
  (#308 part 1 / #445). ``from parbaked.queue import register,
  enqueue`` is the consumer surface; the worker is started by
  ``create_app()`` when any function has been registered.
- ``parbaked.fts`` — opt-in SQLite FTS5 search, with ``fts5_available``
  and ``escape_fts_query`` alongside ``FTSIndex``.

There is no embed mode. Existing FastAPI apps adopt the parbaked
shape (routes in ``routes/``, models in ``models.py``, config in
``parbaked.toml``) — see the migration guide in the README.

There are three API tiers (see ``AGENTS.md`` → "Public API surface"
and "Testing-only surface", and ``docs/data-format-guarantees.md``):

1. **Public** — the symbols re-exported here and listed in ``__all__``.
   Stable; breaking changes require a major-version bump + CHANGELOG
   recipe.
2. **Test API (stable but undocumented at the application level)** —
   ``parbaked.app.Parbaked`` (the class behind ``create_app()``; tests
   construct it directly to pass per-test ``secrets_file`` /
   ``database_url``) and ``parbaked.auth.models.SchemaVersion`` (the
   single-row migration marker; tests read it to assert migrations
   applied; ``parbaked.eject`` exports it as part of the off-boarding
   archive). Listed in ``__test_api__`` below. Won't break without a
   CHANGELOG note, but application code should use ``create_app()``.
3. **Internal** — every other module. May change without notice.
"""

__version__ = "1.7.0a4"

# isort: off
# Ordering is load-bearing in this module — the public ``ratelimit``
# function (rebound at the end) must win the attribute-binding race
# against the internal ``parbaked.ratelimit`` submodule, which gets
# bound on this package as a side effect of ``parbaked.runtime``
# importing ``parbaked.app`` importing ``parbaked.ratelimit`` (the
# slowapi-wrapper module). See the comment block by the rebinding
# import at the bottom for the full reasoning.
from fastapi import BackgroundTasks

from parbaked.auth.models import User, UserStatus
from parbaked.auth.require import require_admin, require_scopes
from parbaked.config import ParbakedConfig
from parbaked.eject import eject
from parbaked.exceptions import (
    ParbakedConfigError,
    ParbakedDeployError,
    ParbakedError,
)
from parbaked.fts import FTSError, FTSHit, FTSIndex
from parbaked.queue import JobPolicy
from parbaked.realtime import RealtimeBroker, RealtimeEvent, publish_event, sse_response
from parbaked.runtime import create_app, current_user, get_session, send_email, session_scope
from parbaked.webhook import verify_hmac, webhook

# Bind the public ``ratelimit`` decorator AFTER ``parbaked.runtime``
# imports — the runtime pulls in ``parbaked.app`` which in turn
# imports the internal ``parbaked.ratelimit`` slowapi-wrapper module,
# binding the MODULE on this package's attribute table. We want the
# package attribute ``parbaked.ratelimit`` to be the FUNCTION
# (``from parbaked import ratelimit`` followed by ``@ratelimit(...)``),
# so re-bind it last. The submodule itself remains importable via
# ``from parbaked.ratelimit import install_rate_limiting`` — Python's
# import system reads that off ``sys.modules['parbaked.ratelimit']``,
# not off the package's attribute table. Pre-#916 the package
# attribute resolved to the module, and consumers following AGENTS.md
# hit ``TypeError: 'module' object is not callable`` on the very first
# decorator application.
from parbaked.auth.ratelimit import ratelimit
# isort: on

__all__ = [
    "BackgroundTasks",
    "FTSError",
    "FTSHit",
    "FTSIndex",
    "JobPolicy",
    "ParbakedConfig",
    "ParbakedConfigError",
    "ParbakedDeployError",
    "ParbakedError",
    "RealtimeBroker",
    "RealtimeEvent",
    "User",
    "UserStatus",
    "create_app",
    "current_user",
    "eject",
    "get_session",
    "publish_event",
    "ratelimit",
    "require_admin",
    "require_scopes",
    "send_email",
    "session_scope",
    "sse_response",
    "verify_hmac",
    "webhook",
]

#: Dotted paths to the **Test API** — stable for tests, but **not** part
#: of the application public surface. See the module docstring above for
#: the full three-tier contract. Listed (not re-exported) so the boundary
#: stays explicit: tests import from these paths directly.
__test_api__ = (
    "parbaked.app.Parbaked",
    "parbaked.auth.models.SchemaVersion",
    "parbaked.queue.JobRecord",
)
