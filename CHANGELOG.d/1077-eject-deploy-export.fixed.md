- Keep `parbaked-export/` out of deploy images and git in the `.dockerignore`
  and scaffold `.gitignore` templates.
- `parbaked eject` now includes `parbaked.toml` and `uv.lock`, so `docker build .`
  works in the export. The export's `.dockerignore` keeps `data/` out of the image.
- Declare consumer enum types in `schema.postgres.sql`.
- Write SQL NULL as unquoted `\\N` in eject CSVs, and export JSON as JSON text,
  binary data as hex and enums as their stored labels.
- `restore_sqlite.py` keeps literal `\\N` strings when loading from CSV and
  restores API key IDs in SQLite's UUID format.
- Keep full precision for JSON floats in eject CSVs, and stop formula-escaping
  negative numbers, so negative enum labels restore from CSV.
- Remove a `database_url` that points outside the export from the exported
  `parbaked.toml`, and keep a `uv.lock` created inside the export on re-eject.
