### Added

- Show a colour-coded worker heartbeat indicator (green / amber / red stale)
  with poll interval and PID in the admin Jobs dashboard, backed by a
  SQLite-persisted heartbeat updated on each worker poll (#701).
- Show a clickable queue health summary strip (pending, running, rolling-24h
  done/failed counts, and oldest pending age) above the admin Jobs table,
  computed in a single SQL aggregate query and supporting `?since=24h` (#702).
- Add a server-side function-name filter dropdown (`?function=<ref>`) to the
  admin Jobs dashboard that combines with status and `since` filters (#703).
