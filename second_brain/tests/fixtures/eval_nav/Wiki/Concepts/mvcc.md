---
title: MVCC
type: concepts
aliases:
  - "Multiversion concurrency control"
---

# MVCC

Each transaction sees a consistent snapshot because updates create new row versions instead of overwriting old ones. Old versions are removed later by a cleanup process.

## Related

- [[Wiki/Technologies/postgres|PostgreSQL]]
