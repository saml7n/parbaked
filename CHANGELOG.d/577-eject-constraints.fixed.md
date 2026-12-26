- Preserve consumer foreign keys, their update and delete actions, and check
  constraints from the live SQLite database in default and standalone eject.
  Restore with the bundled `restore_sqlite.py` script and native row payload
  for lossless SQLite-to-SQLite restores into an owner-only database.
