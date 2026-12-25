### Fixed

- Preserve consumer table schemas and data when MCP `eject` runs after the project's models have already been imported.
- Use the configured base URL or running dev port in MCP `users_approve` welcome emails.
- Require a bare email address on HTTP `/auth/signup`, matching the email shape contract in #1011.
