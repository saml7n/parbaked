### Changed

- Refactored the catch-all SPA frontend mount (`SPAStaticFiles`) into a dedicated ASGI middleware (`SPAFallbackMiddleware`) that handles scope-type discrimination (HTTP, WebSocket, lifespan), owns its backend-reserved prefix/exact configuration, and wraps a plain Starlette `StaticFiles` (#797).
- Formalised kernel middleware stack ownership in `parbaked.runtime._MIDDLEWARE_STACK` with `SecurityHeadersMiddleware`, mandatory vs optional enforcement, and ordering documentation in `docs/middleware-ownership.md` (#837).

### Tests

- Added regression and ordering tests for `SPAFallbackMiddleware` and `_MIDDLEWARE_STACK` in `tests/test_middleware_ownership.py` (#797, #837).
