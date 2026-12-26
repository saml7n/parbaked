### Added

- Retry, cancel, and purge individual jobs from the admin Jobs dashboard with
  CSRF protection and audit logging (#700).
- Show queue setup guidance when no job functions are registered and the queue
  is empty (#754).

### Fixed

- Display scheduled jobs' `run_after` timestamps with the UTC offset (#471).
