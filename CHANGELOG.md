# Changelog

## 2.0.1 — 2026-12-22

Review fixes for the `sb` CLI and new README with English and Russian demo GIFs.

### Fixed

- Maintainer tools are limited to a read-only allowlist even when `pipelines.maintainer.tools` in YAML adds write tools. `scan_docs` is no longer added automatically to Handbook (without `--web`) and Maintainer.
- `sb maintain --yes` prints the planned actions to stderr before applying them.
- `sb plan`, `sb agents` and `sb read` no longer crash on a corrupt checklist, a bad `llm-usage.jsonl` row, an unreadable `.pid` file, or a path with a null byte or an absolute path.
- `sb --print maintain "..."` runs the Maintainer instead of asking the Handbook. A chat line such as `status of wiki` is a question, not the `status` command. `--model` without a value no longer swallows the next command. `--verbose` is only read before the command.
- `sb --watch` and `--full` flags are accepted. Watch views report errors instead of printing a traceback.
- `sb plan` and `sb agents` mark an active plan as paused when no orchestrator is running.
- Two restores of one note in a single Maintainer plan collapse into one, so the second no longer undoes the first.

### Changed

- README rewritten in English and Russian, with the demo GIF first (`docs/assets/sb-demo-en.gif`, `docs/assets/sb-demo-ru.gif`).

## 2.0.0 — 2026-12-22

The `sb` CLI. One command for people who ask questions and for operators who run pipelines. See [docs/cli.md](docs/cli.md).

### Added

- `sb` entry point (`scripts/sb`, `python -m second_brain.cli`, `pyproject.toml` script). Without arguments in a terminal it opens an interactive chat with slash commands (`/ask`, `/maintain`, `/read`, `/plan`, `/agents`, `/rag`, `/status`, `/model`, `/new`, `/help`, `/quit`). Without a terminal it prints help.
- Handbook agent: `sb ask "..."` answers questions from the vault with note paths, read-only. `--continue SESSION` keeps history, `--web` allows web tools, `--print` for scripts. The pipeline agent `query` is now `handbook`.
- Maintainer agent: `sb maintain "..."` inspects the vault, plans repairs (restore, rollback, quarantine, RAG reindex, curate-repair) and applies them only after you confirm in the CLI (`--yes` for non-interactive use). The agent has no apply argument. Inspection tools write nothing.
- Every `second_brainctl` command runs as `sb <command>` with the same flags.
- `sb read <path>`, `sb plan` (hybrid orchestrator checklist), `sb agents` (live pid locks, stale locks, plan, broker queue and recent LLM calls per agent; `--watch` for a live layout).
- Live step panel for `ask` and `maintain` in a terminal. `NO_COLOR` and non-TTY output stay plain.
- `models.handbook` (default `models.decision`) and `models.maintainer` (default `models.tools`) with env overrides `LOCAL_HANDBOOK_MODEL`, `LOCAL_MAINTAINER_MODEL`.
- `rich` and `prompt_toolkit` requirements.

### Changed

- `maintain-rollback` and `maintain-quarantine` dry-runs no longer append to `maintain.jsonl` or create `quarantine/`. Dry-run paths take no GPU lock.
- `sb` hides HuggingFace, httpx and sentence-transformers log noise; `--verbose` restores it.

### Upgrade

1. `pip install -r requirements.txt` (adds `rich`, `prompt_toolkit`).
2. Optional: set `models.handbook` and `models.maintainer` in your YAML; see `config/second_brain.example.yaml`.
3. Agent name in logs and session ids is `handbook` instead of `query`. If you set `SECOND_BRAIN_NO_THINKING_AGENTS`, list `handbook` there. The `second_brainctl query` command and the `pipelines.query` YAML key are unchanged.

## 1.1.0 — 2026-12-22

Memory, card identity and vault I/O after the 1.0.0 overnight soak. Live hybrid on Библиотека for more than an hour with `vault.obsidian.rest: false`: 19 cards, 0 model failures, audit `ok`.

### Added

- Resolve each curated card to `ADD` / `UPDATE` / `NOOP` before writing. An existing card is updated in place; a source already covered by that card is a NOOP and its Raw file is removed after a revision snapshot.
- Content retention on UPDATE: restated lines are dropped, lost facts fail the write, cards longer than 16 000 characters are edited through an outline.
- Persistent `MEMORY.md` / `USER.md` and a `memory` tool for the planner and `curate_decide`. Agent sessions are archived in SQLite FTS and searchable with `session_search`.
- `dedup-cards` dry-run report and reviewed apply.
- `scan_docs` / long-read fold for documents that do not fit in one context window.
- Docs and books under `Raw/docs/` and `Raw/books/` are reference sources: they move to `Library/` after a successful write and are never deleted as chat noise.
- `vault.obsidian.rest` and env `OBSIDIAN_REST`. `false` reads and writes vault files directly. Example YAML keeps `rest: true` for people who want the Local REST plugin.

### Fixed

- Repeated `vault_rag` lookups no longer burn curate-write steps. The index stays in sync with the vault and matches Russian word forms.
- Secret-review sources are skipped so they stop re-merging into duplicate cards. URLs are ignored by the base64 key heuristic.
- Orphaned broker jobs from a killed run are dropped on the next start. Empty VRAM swaps are skipped.
- Per-agent thinking can be turned off, so `curate-write` skips hidden reasoning.
- EXISTING_NOTE tails the writer never saw are salvaged. Dedup apply keeps failed merges for retry.

### Upgrade

1. Copy `vault.obsidian.rest` from `config/second_brain.example.yaml`. Set `false` to skip Local REST API.
2. `OBSIDIAN_API_KEY` is required only when REST stays enabled.

## 1.0.0 — 2026-12-19

First stable release. Closes the findings of the 2026-12-18 overnight hybrid run audit: 89 scaffold-only notes and 12 agent status reports were saved as finished notes and their Raw sources were deleted; research digests came back empty; decide and write calls hung on stalled upstream slots; SIGTERM took minutes.

### Breaking changes

- **Write gate.** `verify_thought_markdown` now fails notes with scaffold placeholders (`placeholder_sections:<n>`) or agent status-report phrases (`agent_status_report`). Such notes are not counted as written and their Raw sources stay in place. See [docs/curation.md](docs/curation.md#гейт-записи).
- **Drafts never delete Raw.** Raw is deleted only behind a note that passed the gate, and only after a snapshot in `Raw/_machine/revisions/` (`command: delete_raw_source`). If the snapshot fails, the file stays.
- **Soft-landing message.** Agents with a deliverable (`target_note`, `required_headings` or `final_format`) get `DELIVERABLE_LANDING_MSG`, which asks for the deliverable and forbids summaries, remaining-task lists and continuation requests. Other agents keep the generic message.
- **Decide output budget.** `pipelines.curate_decide.max_tokens` defaults to 4096 (was 8192); the decide prompt is kept under 25 000 characters.
- **Research shard keys.** `pipelines.curate_research.min_candidates_per_shard` is replaced by `max_candidates_per_shard` (10). New keys: `parallel_shards` (0 = auto up to `chat_slots`, dynamically throttled by chars and unified KV), `final_max_tokens` (1536), `final_timeout_sec` (180). Defaults: `max_steps` 4, `max_tokens` 640 (tool-turn decode cap 768; harness does not raise it to the 1024 output floor), `max_parallel_tools` 4, `timeout_sec` 3600. Research `vault_rag` returns at most 3 compact hits. An empty digest falls back to card lines. Shard count is capped at `chat_slots` so a typical batch stays one wave. Research call and shard timeouts are sized for 3-wide Inkling (30 tok/s prefill, 7 tok/s decode); yaml `timeout_sec` is a ceiling, and a leftover 300 s value cannot undercut that floor.
- **`curate_write.max_steps`** defaults to 6 (was 3).
- **JEV renamed to Decisions.** Modules `decisions_client` / `decisions_judge`, YAML section `decisions:` and role `models.decisions`, env `DECISIONS_*`, broker `run_decisions_batch`, `decisions_rerank_rag_hits`. Old `JEV_*` env names and the `jev` YAML keys are still read as aliases.

### Added

- `curate-repair` command: restores sources of scaffold and status-report notes from `Экспорты чатов` into Raw, clears their strikes, marks the notes `status: "draft"`, strips broken `- Из [[…]]` lines in Wiki and reverts Wiki overwrites by revision prefix (`--revert-revisions`). Dry-run by default, `--apply` to write, idempotent.
- `scripts/audit_curation_run.py`: checks a curate-raw run for placeholder notes, Raw deletes vs snapshots and verified sources, empty research digests and decide findings. `--log` lines before `--since` are ignored.
- Raw catalog cards: `raw-catalog.json` stores `user_preview` and `assistant_preview`; research reads those cards, uses compact `vault_rag` hits, and writes `Raw/_machine/research-digest.md`.
- Secret guard (`safety.secret_hits`): Raw with recovery phrases, credential assignments, private-key blocks, provider tokens or key-like base64 is never auto-deleted and is listed in `Raw/_machine/needs-review.jsonl`.
- Dynamic slot budgeting (`chat_slot(input_chars=…, max_tokens=…)`): parallel Qwen and Inkling calls share `pipelines.chat_slot_max_chars` (default 80 000) and `chat_slot_kv_tokens` (default 85% of `headroom_model_limit` under `--kv-unified`). Light tasks run 2-3 wide; oversized prompts automatically run solo, and `HeadroomCompressMiddleware` updates slot usage and remaining context live across ReAct turns.
- `UpstreamRetryMiddleware` and `llm.call_with_upstream_retry`: one retry after an endpoint probe on 5xx and connection errors, in agent loops and one-shot calls. Read timeouts are not retried.
- Size-based call timeouts for decide and write (`config.sized_call_timeout_sec`): ~30 tok/s prefill and ~25 tok/s decode from measured MainW rates; optional `ceiling` only (slot watchdog no longer caps the client timeout).
- `set_reasoning` tool for the hybrid planner (`off | low | medium | high`) with `ReasoningMiddleware`.
- Slot watchdog setting `SECOND_BRAIN_SLOT_WATCHDOG_SEC` / `harness.slot_watchdog_stuck_sec`.
- `run_agent_loop(deadline_sec=…)`: wall-clock deadline for the whole loop; on failure or deadline the partial trace is returned.
- Research fallbacks: a forced tool-less final turn, then `NOISE / MERGE / KEEP` salvage from the trace; per-cycle cache for repeated `vault_rag` queries.
- Live `[agent-step]` log lines with tool arguments and result sizes.
- [docs/curation.md](docs/curation.md) and this changelog.

### Fixed

- curate-write uses a note the agent created with a tool during the loop (it used to fall through to a second one-shot generation) and gates it like the answer; an unchanged older file at the target path is never picked up.
- Source links point to `Экспорты чатов/…` only when the archived file exists; `wiki_link` skips drafts and failed notes and writes clean context lines.
- SIGTERM: rotations and decisions chunks check the stop flag first; a second signal exits immediately (code 143).
- Decisions usage reports real prompt and completion tokens.
- Hybrid planner forensics context is reset before each plan; a fallback plan keeps the planner's last `max_items`.

### Upgrade

1. Rename `min_candidates_per_shard` to `max_candidates_per_shard` in `config/second_brain.yaml` and compare `pipelines.curate_*` with `config/second_brain.example.yaml`.
2. Optionally switch `JEV_*` env vars to `DECISIONS_*`.
3. If an earlier run saved scaffold notes, run `python scripts/second_brainctl.py curate-repair`, review the report, then repeat with `--apply`.

## 0.4.0

Provenance check in `wiki-audit`, normalized doom-loop page ids, `eval-nav`, four new docs.

## 0.3.0

Token budget calculator, `python_calc` tool, bilingual README.

## 0.2.0

Hybrid pipeline antipattern fixes, soft timeouts, vault hygiene, in-package skills.
