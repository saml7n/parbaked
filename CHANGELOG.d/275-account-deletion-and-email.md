### Added

- Send custom messages through the app's configured email backend with
  `from parbaked import send_email`, including an optional HTML body.

### Fixed

- `DELETE /auth/me` returns HTTP 500 and leaves the account row unchanged
  if its `on_delete` hook fails (for example, on a foreign-key constraint),
  instead of reporting success while consumer rows remain (#275).
