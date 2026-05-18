"""Forward-only schema migrations for parbaked's own DB (#10).

Why not Alembic: parbaked has its own DB (#47), one supported engine
(SQLite), and a tiny number of columns. Alembic — and the ``env.py`` /
``versions/`` / ``alembic.ini`` ecosystem around it — is far more weight
than the problem needs. The "tiny maintenance surface" principle wins.

Each migration is a callable ``up(conn)`` taking a SQLAlchemy connection.
Migrations are kept idempotent (CREATE IF NOT EXISTS, ALTER...ADD COLUMN
guarded by PRAGMA checks) so the same script can run against:

- a brand-new DB that ``create_all`` just populated to the latest schema
- a v0.7 DB with the bare ``users`` table
- a v0.8 DB that already has the new columns from ``create_all``

The :class:`SchemaVersion` table records the highest applied migration
index so we don't re-run migrations on every boot. v0.8 deployments
boot once into v0.9 and ``apply_migrations`` records the version going
forward.
"""

from __future__ import annotations

from parbaked.migrations._001_v08_columns import up as _001
from parbaked.migrations._002_is_admin import up as _002
from parbaked.migrations._003_drop_is_admin import up as _003
from parbaked.migrations._runner import LATEST_VERSION, apply_migrations

# Index in the list = migration version number.
# _002 (add is_admin) + _003 (drop is_admin) cancel out — kept so DBs
# upgrading from v1.2 walk both steps and stamp the latest version row.
MIGRATIONS = [_001, _002, _003]

__all__ = ["MIGRATIONS", "LATEST_VERSION", "apply_migrations"]
