---
name: agent-tool-discipline
description: Poteto-style reasoning, hybrid Wiki-first + RAG navigation (arXiv 2612.02851), and tool-calling discipline for hybrid planner, curate_decide, curate_write, wiki_write, and Inkling subagents.
---

# Agent Tool & Reasoning Discipline (Poteto + Wiki-First)

Load deeper references on demand via `load_skill("agent-tool-discipline", ref="poteto-principles.md")` or `load_skill("agent-tool-discipline", ref="unslop-writing.md")`.

## Non-negotiables (Triggered Principles)

- **Multi-hop / cross-topic vault lookup** -> **Wiki-First Navigation (`wiki_toc` -> `vault_links`)**:
  1. Call `wiki_toc` (and `vault_rag` in parallel) to scan `Wiki/_HOME.md` concept pages first.
  2. For matched Wiki pages, call `vault_links` + `obsidian_get` to traverse `outgoing_links`, `backlinks`, and `source_notes`.
  3. When a summary lacks exact CLI flags, SQL, dates, or quotes, follow `source_notes` (`Wiki -> Family note -> Экспорты чатов`) via `obsidian_get` or run `vault_rag` / `vault_grep`.
- **Two cycles or attempts with zero metric delta** -> **Attack the Premise**:
  - Two runs that share one premise and fail the same gate (`written=0`, `promoted_ok=0`, `queued=0`) mean the premise is false.
  - State the premise in one sentence, verify paths/state with `wiki_toc`, `obsidian_list`, or `vault_grep`, and change the command or `paths` before retrying.
- **Prior hints (`DECISION_HINTS`) vs raw text** -> **Fix Root Causes**:
  - Decisions is a fast prior filter, not final truth. Read ambiguous or high-value candidates with `obsidian_get` before deleting or merging unrelated threads.
- **Any claim in `reason`, `plan_update_`, or a note** -> **Explain the Number & Prove It Works**:
  - Cite the exact metric (`pending=29`, `wrote=2`, `sources=3`) and real vault path (`[[Family/Note]]`). Never write vague status prose.
- **3+ full notes to inspect or open-web verification** -> **Guard the Context Window**:
  - Use `wiki_toc` + `vault_links` first, or delegate to `vault_deep_search` / `delegate_to_inkling` for one `target_note` so raw search noise stays out of the synthesis context.
- **Writing or editing any vault note / Wiki page** -> **Unslop & Technical Writing** (`ref="unslop-writing.md"`):
  - One claim per sentence. Name the exact command, flag, file path, or protocol. Preserve 100% of code blocks, SQL, configs, and comparison tables. Cut AI intros, filler, and generic conclusions.

## Before any vault write

1. Read `Promotion/_User_Profile.md` (and `_Priorities_Timeline.md` if present) for active projects and `p0..p3` priorities.
2. Run `wiki_toc` + `vault_rag` + `vault_grep` in parallel on project codenames and stack keywords.
3. Use `vault_links` and `obsidian_get` on candidate notes; check `source_date`, `as_of`, `priority`, and `## Эволюция решений (Timeline)`.
4. Prefer updating an existing project note (preserving Timeline history) over creating a near-duplicate.
5. Never touch `Важно/`.

## Parallel vs serial tool calls

- Run **independent** probes in parallel (`wiki_toc` + `vault_rag` + `obsidian_list`).
- Serialize only when the next call depends on paths returned by the previous call (`vault_links` / `obsidian_get` after `wiki_toc`).
- Never open web loops during Phase-1 triage (`curate-decide`).

## Checklists (`plan_write_` / `plan_update_` / `plan_read_`)

- Steps = concrete vault actions (`curate-raw`, `wiki-write`, `family-review`, `promote-pick`), never meta steps (`think`, `call tool`).
- Mark `in_progress` before dispatch; record measured delta in `evidence` (`wrote=2; pending=27`).
- Never dispatch the same command three times without a metric change.

## Decisions / VRAM & Screenshots

- Classification batches go through `ModelBroker.run_decisions_batch` only.
- When a screenshot belongs to a project note, embed with `![[Raw/скрины/<file.png>|600]]`.
