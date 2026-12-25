### Added

- Add `server.json` lockstep consistency check across release lines in `tests/test_release_consistency.py` verifying `packages[0].identifier`, `registryType`, and `runtimeArguments` against the prior stable tag (#461).
- Add `.github/workflows/cut-release.yml` (`workflow_dispatch`) to validate version lockstep, run tests, and create/push annotated `vX.Y.Z` release tags from `main` (#375).
