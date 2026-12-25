### Fixed

- Wrap all SQLite concurrent-race errors across `apply_migrations` (including `database is locked` contention and duplicate schema-version PK races in `_set_version`, `_users_table_exists`, post-create steps, and forward migrations) as `MigrationStateCorrupt` instead of leaking raw SQLAlchemy exceptions.
