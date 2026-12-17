# Poteto Principles for Second Brain Agents

Adapted from `poteto-mode` (`Attack the Premise`, `Fix Root Causes`, `Explain the Number`, `Guard the Context Window`, `Laziness Protocol`).

## 1. Attack the Premise

When two consecutive cycles or fixes share one assumption and produce zero state change (`written=0`, `promoted_ok=0`, `linked=0`), suspect the assumption:

- Write down the single sentence the failed attempts assumed (for example: `"paths=['Wiki'] selects all pending wiki items"` or `"Startups/ is an existing family folder"`).
- Test that sentence directly with a read tool (`obsidian_list`, `wiki_toc`, `vault_links`) before dispatching another retry.
- Change what puts the bad path or command into the plan instead of repeating the retry.

## 2. Fix Root Causes

Trace every symptom back to the first wrong decision:

- In `curate-decide`: do not let a surface word (`чат`, `письмо`, `промпт`) route a DWH or Homelab engineering thread into `Life` or `Entertainment`. Check the technical stack inside the body.
- In `promote-pick`: verify that the target `Family/Note.md` exists under live `vault_families()` and is a file, not a bare folder name.
- In `wiki-write`: pass concrete pending entity names in `paths` or `[]` for batch drain — never folder names.

## 3. Explain the Number

Before trusting or reporting a count (`pending`, `written`, `items`, `sources`):

- Distinguish inventory counts (`wiki_stats.pending` in `state.json`) from batch filter counts (`queued` after `pick_names`).
- Distinguish attempted items (`items=3`) from succeeded writes (`promoted_ok=0`, `wrote=2`).
- In `reason` and `plan_update_`, always report both the metric and what moved it.

## 4. Guard the Context Window

Context bloat degrades synthesis and slows prefill:

- Start vault exploration from `wiki_toc` (`Wiki/_HOME.md`) and `vault_links` (graph edges + `source_notes`) before reading full markdown files.
- Open at most 5–8 high-signal files via `obsidian_get` in a single agent loop.
- When authoring a note in `curate-write` or `wiki-write`, delegate multi-hop vault or web reconnaissance to `vault_deep_search` or `delegate_to_inkling` scoped to `SINGLE_TARGET_NOTE`.

## 5. Worker Contract (for `inkling` Subagents)

- You work for the vault operator. Your output feeds downstream synthesis directly.
- Verify every `[[wikilink]]` against tool output and every `https://` URL against `web_search` / `scrape_site` / `fetch_url`.
- Never invent paths, repo names, or placeholder URLs (`example.com`, `localhost`).
- If a requested fact cannot be verified within the step budget, record it in one line under `## COULD_NOT_VERIFY` and stop searching.
