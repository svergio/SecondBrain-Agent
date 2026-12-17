---
name: pstack-principles
description: Poteto reasoning for Second Brain vault pipelines — Attack the Premise, Fix Root Causes, Explain the Number, Guard the Context Window, Sequence Verifiable Units.
---

# Principles (Second Brain)

Adapted from poteto-mode for hybrid planner, curate-decide, wiki-write, and Inkling subagents.

## Laziness protocol

Bias to deletion and the smallest change that moves a measured vault metric. Prefer updating one existing note over creating a near-duplicate.

## Attack the Premise

If two or more cycles share one premise and return zero delta (`queued=0`, `written=0`, `picked=0`, `skipped_missing=N`), write the premise down and test it with a read tool (`wiki_toc`, `obsidian_list`, `vault_grep`) before another dispatch that assumes it.

## Fix Root Causes

Trace every symptom to the first wrong decision:

- `wiki-write` with `paths: ["Wiki"]` or a family folder name does not select pending terms — use `[]` or exact pending entity names.
- `promote-pick` needs full existing `.md` paths under live families, never bare folder names.
- Surface-word routing (`чат`, `письмо`) must not override a DWH/Homelab engineering body.

## Sequence verifiable units

Break multi-step nights into small units that each end in a check (`plan_update_` evidence: `wrote=2; pending=27`). Verify each before the next.

## Explain the Number

Before trusting `pending`, `queued`, `written`, or `sources`: know what the count measures (inventory vs filter vs success) and cite the exact path or queue key that moved it.

## Guard the Context Window

Start from `wiki_toc` + `vault_links`; open few high-signal files via `obsidian_get`. Delegate multi-hop vault/web work to `vault_deep_search` / `delegate_to_inkling` scoped to one `target_note`.
