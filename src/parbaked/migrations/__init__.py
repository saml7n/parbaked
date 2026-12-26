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
from parbaked.migrations._003_email_lowercase import up as _003
from parbaked.migrations._004_admin_signin_nonce import up as _004
from parbaked.migrations._005_admin_revocations import up as _005
from parbaked.migrations._006_jobs import up as _006
from parbaked.migrations._007_jobs_run_after import up as _007
from parbaked.migrations._008_jobs_policy_idem import up as _008
from parbaked.migrations._009_jobs_idem_unique import up as _009
from parbaked.migrations._010_email_change_nonce import up as _010
from parbaked.migrations._011_approval_decision_nonce import up as _011
from parbaked.migrations._012_invites_and_magic_link import up as _012
from parbaked.migrations._013_lockout_and_pwd_iat import up as _013
from parbaked.migrations._014_jobs_recurring import up as _014
from parbaked.migrations._015_api_keys import up as _015
from parbaked.migrations._016_worker_heartbeat import up as _016
from parbaked.migrations._017_email_changed_at import up as _017
from parbaked.migrations._runner import (
    LATEST_VERSION,
    MigrationResult,
    MigrationStateCorrupt,
    apply_migrations,
    current_version,
)

# Index in the list = migration version number.
#
# ``is_admin`` (added in _002 for #38) is now an orphan column as of v1.3.
# The User SQLModel no longer maps it and no code path reads it. We keep
# _002 in the chain so the column is still added on upgrade — the
# stability contract in ``docs/data-format-guarantees.md`` is forward-
# only / additive, and dropping the column would require a major-version
# bump. Same precedent as the v1.1 ``google_sub`` orphan in _001.
#
# _003 (#261) lower-cases every stored email and re-creates the unique
# email index with ``COLLATE NOCASE`` so the DB itself enforces the
# case-insensitivity that #164 introduced at the application layer.
#
# ``_004`` (added for #205) creates the single-row
# ``_parbaked_admin_signin_nonce`` table and seeds it. The table backs
# the one-shot enforcement on admin sign-in magic links — see the model
# docstring and ``parbaked.auth.tokens.verify_admin_signin_token``.
#
# ``_005`` (added for #424) creates the ``_parbaked_admin_revocations``
# table. The table holds ``(jti, exp)`` rows written by the admin
# logout handler — persisting the revocation set so a parbaked restart
# can't silently un-revoke a previously-logged-out cookie. See the
# model docstring and ``parbaked.admin._is_revoked`` / ``_revoke_jti``.
#
# ``_006`` (added for #308 part 1 / #445) creates the ``_parbaked_jobs``
# table backing the durable + retrying job queue. The table holds one
# row per enqueued unit of work; the in-process worker started by
# ``create_app()`` polls it on a 2s cadence, retries failed jobs up to
# 3 times with exponential backoff, and survives a process restart.
# See :class:`parbaked.queue.JobRecord` for the model and
# :class:`parbaked.queue.JobWorker` for the polling loop.
#
# ``_007`` (added for #308 part 2 / #446) adds the ``run_after`` column
# to ``_parbaked_jobs``. Nullable ISO 8601 timestamp; a row with a
# non-null ``run_after`` is held out of the worker's pickup query until
# wall-clock has passed that instant — the foundation for the
# ``enqueue(fn, run_after=...)`` scheduling recipe. PRAGMA-guarded so
# the migration is a no-op on fresh DBs where ``create_all`` already
# planted the column from the updated :class:`JobRecord` model.
#
# ``_008`` (added for #308 part 3 / #447) adds two nullable columns to
# ``_parbaked_jobs``: ``policy_json`` (the JSON-serialised
# :class:`parbaked.queue.JobPolicy` snapshot captured at enqueue time so
# changes to ``@register(...)`` don't retroactively re-tune in-flight
# rows) and ``idempotency_key`` (operator-supplied dedupe key checked
# by :func:`parbaked.queue.enqueue` against any pending/running/done row
# with the same ``function_ref``). Also creates the composite index
# ``(function_ref, idempotency_key)`` that backs the dedupe lookup at
# scale. PRAGMA-guarded; ``CREATE INDEX IF NOT EXISTS`` is naturally
# idempotent.
#
# ``_009`` (added for #475 (1)) replaces _008's non-unique
# ``idx_jobs_idem`` with a *partial* UNIQUE index
# ``idx_jobs_idem_unique`` on ``(function_ref, idempotency_key) WHERE
# idempotency_key IS NOT NULL AND status IN ('pending','running','done')``.
# The non-unique index admitted a race where two concurrent
# ``enqueue(fn, idempotency_key="X")`` calls could both miss the dedupe
# SELECT and both INSERT — the partial unique constraint closes that
# window at the DB layer. The partial predicate matches
# :data:`parbaked.queue._IDEMPOTENT_STATUSES` so failed/cancelled rows
# can still be re-enqueued under the same key (the spec's contract).
# Pre-existing duplicates are handled by logging a loud warning + falling
# back to the non-unique index; the operator reconciles by hand and
# re-runs migrations. See the migration docstring for the rationale.
#
# ``_010`` (added for #542) adds the ``email_change_nonce`` column to
# ``users``. The column holds the current per-user nonce that gates
# email-change verify-link replay — mirrors the per-admin
# ``_parbaked_admin_signin_nonce`` (added in _004 for #205) but
# per-user rather than single-row. PRAGMA-guarded ``ALTER TABLE ADD
# COLUMN`` so the migration is a no-op on fresh DBs where ``create_all``
# already planted the column from the updated :class:`User` model. See
# the migration docstring for the replay scenario and the service-layer
# rotation contract.
#
# ``_011`` (added for #629) adds the ``approval_decision_nonce`` column
# to ``users``. The admin notification email ships approve + reject
# magic links that BOTH carry ``aud=parbaked-approval`` and (pre-fix)
# verified independently — clicking Approve and then Reject from the
# SAME email silently flipped the user to ``rejected``. The column
# holds a nonce minted into BOTH tokens at the same time; the first
# successful click rotates it and burns the peer. Mirrors the #542
# email-change pattern but per-decision-cycle rather than per-request.
# PRAGMA-guarded ``ALTER TABLE ADD COLUMN`` so the migration is a no-op
# on fresh DBs where ``create_all`` already planted the column from the
# updated :class:`User` model.
MIGRATIONS = [
    _001,
    _002,
    _003,
    _004,
    _005,
    _006,
    _007,
    _008,
    _009,
    _010,
    _011,
    _012,
    _013,
    _014,
    _015,
    _016,
    _017,
]

__all__ = [
    "MIGRATIONS",
    "LATEST_VERSION",
    "MigrationResult",
    "MigrationStateCorrupt",
    "apply_migrations",
    "current_version",
]
