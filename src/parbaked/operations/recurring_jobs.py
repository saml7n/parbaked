"""Shared envelopes for CLI and MCP recurring job operations."""

from collections.abc import Callable
from typing import Any

from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from parbaked.queue import (
    _CORRUPT_ROW_EXC,
    QueueFullError,
    list_recurring_jobs,
    pause_recurring_job,
    resume_recurring_job,
)


def recurring_jobs_operation(
    open_engine: Callable[[], Engine], *, paused: bool | None = None, key: str | None = None
) -> dict[str, Any]:
    if paused is not None and (not isinstance(key, str) or not key):
        return {"ok": False, "error": "key must be a non-empty string"}
    engine = open_engine()
    try:
        with Session(engine) as session:
            if paused is None:
                return {"ok": True, "jobs": list_recurring_jobs(session)}
            assert key is not None
            return (pause_recurring_job if paused else resume_recurring_job)(session, key)
    except QueueFullError as exc:
        return {"ok": False, "error": str(exc)}
    except OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
        return {
            "ok": False,
            "error": "Recurring jobs not initialized — run `parbaked dev` once to apply migrations",
        }
    except _CORRUPT_ROW_EXC:
        return {"ok": False, "error": "Could not read _parbaked_jobs_recurring data"}
    finally:
        engine.dispose()
