"""Migration 0014: persist recurring schedules and enforce one active run."""

from sqlalchemy import text
from sqlalchemy.engine import Connection

from parbaked.migrations._007_jobs_run_after import _jobs_columns


def up(conn: Connection) -> None:
    if "recurring_key" not in _jobs_columns(conn):
        conn.execute(text("ALTER TABLE _parbaked_jobs ADD COLUMN recurring_key VARCHAR(256)"))
    conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS _parbaked_jobs_recurring ("
            "recurring_key VARCHAR(256) PRIMARY KEY NOT NULL, "
            "function_ref VARCHAR NOT NULL, schedule VARCHAR NOT NULL, "
            "policy_json VARCHAR NOT NULL, paused BOOLEAN NOT NULL, "
            "next_run_at DATETIME, last_run_at DATETIME, updated_at DATETIME NOT NULL)"
        )
    )
    conn.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_recurring_active "
            "ON _parbaked_jobs (recurring_key) "
            r"WHERE recurring_key IS NOT NULL AND recurring_key != '\N' "
            "AND status IN ('pending', 'running')"
        )
    )
