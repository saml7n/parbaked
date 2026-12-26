- Pause signups or serve a maintenance page without redeploying via
  `parbaked maintenance`, the admin dashboard, or `/admin/api/maintenance`.
  File-backed SQLite apps retain the mode across restarts, and health and
  admin routes remain reachable during full maintenance (#1027).
