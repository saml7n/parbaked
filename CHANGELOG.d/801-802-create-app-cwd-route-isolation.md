### Fixed

- Remove process-global `os.chdir()` mutation from `create_app(config_path=...)` by threading `project_root` explicitly through config loading, model/hook autoloading, route discovery, relative SQLite/secrets resolution, and frontend mounting (#801).
- Isolate auto-discovered route modules in `sys.modules` under a per-app `parbaked_routes_<app_id>.*` namespace so multiple apps with the same `routes/` layout no longer overwrite each other's modules (#802).
