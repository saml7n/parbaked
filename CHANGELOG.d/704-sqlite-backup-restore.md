### Added

- `parbaked backup [--out PATH]` writes a consistent copy of the SQLite database using SQLite's online backup API (default `.parbaked/backups/parbaked-YYYY-MM-DD.db`), with `--json` output (#704).
- `parbaked restore PATH --yes` restores a backup after checking it is a parbaked SQLite database whose schema version is not newer than the installed parbaked; it refuses without `--yes` or while a server holds the database's `<db>.server.lock`, and saves a `pre-restore-*.db` copy first (#704).
- The app takes a scheduled backup on boot (`parbaked dev` and production) and every 24 hours, keeping the last 7 daily and 4 weekly backups; `--out` backups are never pruned, even when named like a scheduled one. Configure with the `[backups]` block in `parbaked.toml` (`enabled`, `dir`, `daily`, `weekly`, `hours`) or `PARBAKED_BACKUPS_*` env vars (#704).
- `/auth/admin/backups` lists backups with size and timestamp and serves downloads to signed-in admins; only files from the listing can be downloaded (#704).

### Changed

- Generated `fly.toml` sets `PARBAKED_BACKUPS_DIR=/data/backups` so backups persist on the existing `parbaked_data` volume. A second `[[mounts]]` entry is not used because a Fly Machine can mount only one volume (#704).
- The scaffolded `.gitignore` ignores `*.server.lock` and `*.restore.lock` (#704).
- The server refuses to boot while another server or `parbaked restore` holds the database lock, so a second worker on the same SQLite file (e.g. `--workers 4`) no longer starts; the README and AGENTS.md examples now use one worker (#704).
- The admin Backups page hides pre-restore copies that kept a WAL or journal file, since a single-file download would miss committed data; the copy and its sidecars stay on disk for recovery (#704).
- Backups are written in rollback-journal mode, and restore validates backups without creating `-wal`/`-shm` files (#704).
- Restore keeps unexpired admin-session revocations from the live database, so restoring an older snapshot cannot revive a logged-out admin session (#704).
- Offline CLI and MCP database writes (e.g. `parbaked users approve` / `reject`) hold `<db>.restore.lock` for each transaction and fail with an `ok: false` error while `parbaked restore` runs, instead of committing a write the restore would then overwrite (#704).

### Tests

- Add `tests/test_backup_restore.py` covering online backup, retention, scheduling, restore guards, CLI JSON/exit codes in a real subprocess, admin listing/download auth and path safety, and the Fly template (#704).
