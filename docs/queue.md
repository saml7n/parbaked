# Durable background jobs

Register a function with `@q.register` and call `q.enqueue` to persist work in
SQLite. The worker picks up jobs in the background and resumes pending work
after a restart.

- **Retries:** Make side effects safe to repeat. By default, a job gets up to
  three attempts with an exponential delay between failures.
- **Scheduling:** Pass an aware UTC datetime as `run_after` to defer a job.
  Use `@q.register(cron=...)` or `@q.register(every=...)` for recurring work.
- **Idempotency:** Pass a stable `idempotency_key` to avoid enqueuing the same
  work twice while a matching job is pending, running, or done.

See [Durable background work](../AGENTS.md#durable-background-work--parbakedqueue)
for examples and the full operator workflow. In the admin Jobs page, use the
Recurring tab to pause or resume schedules. A running attempt cannot be
interrupted.
