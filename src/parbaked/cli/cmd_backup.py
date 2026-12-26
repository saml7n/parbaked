"""``parbaked backup`` / ``parbaked restore`` (#704)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import typer

from parbaked.cli._console import error, success, warn
from parbaked.cli._db import load_config
from parbaked.cli._project import require_in_project


def _fail(msg: str, *, as_json: bool, code: int = 1) -> typer.Exit:
    if as_json:
        print(json.dumps({"ok": False, "error": msg}), file=sys.stderr)
    else:
        error(msg)
    return typer.Exit(code)


def backup(
    out: Path | None = typer.Option(
        None,
        "--out",
        "-o",
        help="Backup file to write (default: <backups dir>/parbaked-YYYY-MM-DD.db).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit a JSON envelope."),
) -> None:
    """Back up the SQLite database with SQLite's online backup API."""
    from parbaked.backup import (
        BackupError,
        backup_dir,
        create_backup,
        manual_backup_lock,
        manual_backup_names,
        protect_manual_backup,
        scheduled_backup_name,
        sqlite_db_path,
        unprotect_manual_backup,
    )

    require_in_project("backup", as_json=as_json)
    config = load_config(as_json=as_json)
    try:
        db_path = sqlite_db_path(config.database_url)
        target = out or backup_dir(config) / scheduled_backup_name(datetime.now(UTC).date())
        if out is None:
            with manual_backup_lock(target.parent):
                if target.name in manual_backup_names(target.parent):
                    raise BackupError(
                        f"{target} is a manual --out backup; pass --out to write elsewhere."
                    )
                info = create_backup(db_path, target)
        else:
            added = protect_manual_backup(target, backup_dir(config))
            try:
                info = create_backup(db_path, target)
            except BaseException:
                # Another write may have published this name meanwhile; keep its exemption.
                if added and not target.exists():
                    unprotect_manual_backup(target, backup_dir(config))
                raise
    except (BackupError, OSError, RuntimeError) as exc:
        raise _fail(str(exc), as_json=as_json) from None
    if as_json:
        print(json.dumps({"ok": True, "backup": info.to_dict(), "database": str(db_path)}))
        return
    success(f"Backed up {db_path} → {info.path} ({info.size_bytes:,} bytes)")


def restore(
    path: Path = typer.Argument(..., help="Backup file to restore from."),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Confirm replacing the current database (required)."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit a JSON envelope."),
) -> None:
    """Restore the SQLite database from a backup. Requires --yes."""
    from parbaked.backup import BackupError, backup_dir, restore_backup, sqlite_db_path
    from parbaked.migrations import LATEST_VERSION

    require_in_project("restore", as_json=as_json)
    config = load_config(as_json=as_json)
    if not yes:
        raise _fail(
            "Restore replaces the current database. Re-run with --yes to confirm "
            "(a pre-restore copy is saved first).",
            as_json=as_json,
            code=2,
        )
    try:
        db_path = sqlite_db_path(config.database_url)
        result = restore_backup(
            path,
            db_path,
            latest_version=LATEST_VERSION(),
            pre_restore_dir=backup_dir(config),
        )
    except (BackupError, OSError, RuntimeError) as exc:
        raise _fail(str(exc), as_json=as_json) from None
    if as_json:
        print(json.dumps({"ok": True, **result}))
        return
    success(f"Restored {db_path} from {path} (schema version {result['schema_version']})")
    if result["pre_restore_backup"]:
        warn(f"Previous database saved to {result['pre_restore_backup']}")
