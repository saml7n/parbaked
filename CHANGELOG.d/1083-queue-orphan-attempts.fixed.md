- Count a job left running when a worker stops against its retry budget. Jobs
  with no attempts left are marked failed on restart instead of running again.
- Clarify queue retry delays and the restriction against purging pending jobs
  in the agent guide.
