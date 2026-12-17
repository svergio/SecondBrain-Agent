---
name: epistemic-temporal-memory
description: Temporal + epistemic discipline for second-brain notes — source_date/as_of, priority tags, provenance, evolution timeline, and source-tier honesty. Use when writing/updating family notes, promote, or resolving conflicting project decisions.
---

# Epistemic & Temporal Memory

Adapted from Abilityai/Cornelius epistemic-classification, reasoning-checks, and ref-supersede — mapped onto this vault.

## Two orthogonal axes

### 1. Provenance (who authored the thinking)

| Value | Meaning |
|---|---|
| `originated` | User's own architectural/project decision |
| `endorsed` | External idea the user explicitly adopted |
| `encountered` | Read/recorded, not yet endorsed (default for external docs) |
| `ai-inferred` | Agent synthesis — never pretend it is the user's voice |

Never silently mint `originated`/`endorsed`. Prefer `ai-inferred` for agent drafts.

### 2. Source tier (how much to trust a source)

`primary` | `credible-interpreter` | `discovery-tier` (may raise questions, never settle alone) | `rejected`

Prefer primary over summaries. Reject content-farm / unsourced hype at the door.

## Time fields (frontmatter)

- `source_date`: when the **source chat/screenshot** happened (not write day).
- `source_span`: optional range for N→1 merges (`2026-10..2026-12`).
- `created` / `updated`: vault note lifecycle.
- `as_of`: date the **current decision** is considered true.

## Priority

`priority: p0|p1|p2|p3` plus tag `priority/pN` (see second-brain-pkm).

## Evolution instead of flat overwrite

When new Raw/session changes a project decision (stack, architecture, tool choice):

1. `snapshot_before_write` into `Raw/_machine/revisions/`.
2. Update the living canon (abstract + main sections) with fresh `as_of`.
3. Append to `## Эволюция решений (Timeline)`:

```markdown
## Эволюция решений (Timeline)

- **2026-11**: Firecrawl for site fetch.
- **2026-12**: Scrapling default (cost/credits); Firecrawl reserved for hard cases.
```

Do not delete history. Do not leave contradictory claims without dating them.

## Pre-promote checks (lightweight)

Before `promote-pick` / writing Promotion canon:

1. **Falsifier**: what concrete observation would prove this wrong?
2. **Attractor**: is the conclusion only echoing the most-linked hubs?
3. **Provenance base**: count originated/endorsed vs ai-inferred among load-bearing notes.

## Conflict policy (this vault)

Update **in place** with Timeline section — do not spawn a parallel superseded sibling for ordinary project notes unless the old snapshot must remain a separate named era.
