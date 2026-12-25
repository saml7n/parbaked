### Added

- Publish the JSON admin API in OpenAPI and document its response envelopes in AGENTS.md (#462).
- Add `POST /admin/api/logout` to revoke the presented admin Bearer token (#463).

### Changed

- `GET /admin/api/users` returns users in ID order in pages of 100 by default, capped at 1000, with a `next_cursor` for subsequent pages (#464).
