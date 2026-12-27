- Run `parbaked seed` or the MCP `seed` tool to load local fixtures from `seed.py`.
  Use `ensure_user` and `get_or_create` for repeatable inserts without overwriting existing rows.
  Production requires an explicit override, and `parbaked eject` preserves `seed.py` (#1029).
