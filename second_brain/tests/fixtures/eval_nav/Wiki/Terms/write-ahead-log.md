---
title: Write-Ahead Log
type: terms
aliases:
  - "WAL"
---

# Write-Ahead Log

Changes are appended to a sequential log and flushed before the main data files are touched, so a crash can be recovered by replaying it. Shipping the log to another machine keeps it in sync.

## Related

- [[Wiki/Technologies/postgres|PostgreSQL]]
- [[replication]]
