- Opt routes into single-instance realtime with SSE, bounded reconnect
  replay, and per-owner delivery. MCP `add_route(stream=True)` scaffolds
  a stream endpoint, and standalone eject preserves the SSE helpers (#712).
