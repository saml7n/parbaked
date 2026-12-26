### Added

- Configure an SMTP server with `PARBAKED_SMTP_HOST` (port 587 by default),
  optional credentials, and `PARBAKED_FROM_EMAIL` to send outbound email
  without a Resend account or extra dependencies. Resend still takes
  precedence when configured (#1034).
