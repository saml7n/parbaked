### Fixed

- `parbaked.require_admin` now accepts Admin Bearer JWTs (`Authorization: Bearer <jwt>`)
  in addition to the `parbaked_admin_session` cookie, preserving expiry, per-app
  issuer, revocation, and non-admin rejection (HTTP 403 for valid user Bearer JWTs)
  checks while leaving HTML admin cookie and CSRF protections unchanged (#462, #463).
