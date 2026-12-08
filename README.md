# second_brain package

Единый стек локального второго мозга:

- LangGraph `create_agent` + `ChatOpenAI` → oMLX / MainW llama-swap (генерация)
- Obsidian Local REST API для vault notes
- **Vault RAG** (`vault_rag.py`): hybrid FTS5 + embeddings over families/Wiki/distilled — tool `vault_rag`, MCP `vault-rag`
- SearXNG + sequentialthinking
- **Свой Jev-судья** (`jev_client.py` + `jev_judge.py`) — TypeSafe System One `Choice` / `Score` / `Noul`
- Shared locks: `gpu_lock.py` — all LLM/VLM on **MainW** llama-swap (serialized via `model_broker`); Mac = vault + `vault_rag` only
- Package path: `tools/second_brain` (MCP wrappers stay under `mcp/`)
- MCP thin-wrap: `mcp/local_mini_agent/server.py`, `mcp/vault_rag/server.py`
- CLI: `scripts/second_brainctl.py`

## Clients (who calls what)

| Client | Entry | Role |
|---|---|---|
| Cursor parent | IDE MCP pack | Orchestrate rare steps; prefer delegating long loops |
| `local-mini-agent` | `mcp/local_mini_agent` → `run_local_agent` / `run_second_brain_*` | Cheap CDT/scrape/vault tool-loops (+ ctl whitelist) |
| LibreChat | `LibreChat/librechat.yaml` `vault-obsidian` only | Web chat over vault — **no** Cursor MCP pack |
| Host CLI | `scripts/second_brainctl.py` | Canonical vault pipeline |

When to delegate CDT/orchestrate: see [`mcp/local_mini_agent/README.md`](../../mcp/local_mini_agent/README.md).

## Agent pool

| Role | CLI | Notes |
|---|---|---|
| Chat clean | `chat-clean` | Cursor/Claude/promo dumps → cleaned (no GPU) |
| Chat distill | `chat-distill` | cleaned → knowledge cards (brilliance) |
| Intake | `intake` | distilled/taxonomy Raw → family |
| Thought writer | `thought-write` / `thought-batch` | local-llm; Cursor `thought-apply` fallback |
| Wiki | `wiki-search` / `wiki-extract` / `wiki-write` / `wiki-link` / `wiki-audit` | hybrid + Jev |
| Query | `query --q "..."` | vault paths; `--file-back`; `--web` optional |
| Hubs | `hubs-update` / `--apply` | `_HOME` «Недавнее (agent)» |
| Maintain | `contradict-scan` / `refactor-apply --rel --keep` | no delete |
| Graph lint | `graph-lint` / `--enqueue` | orphans/stubs/broken |
| Promote | `promote --rel` / `promote-enqueue` / `promote-queued` | → `Promotion/` (never `Важно/`) |
| VLM | `vlm-ingest --path image\|folder` | **MainW** `qwen25-vl-7b` + validate `qwen4-35b-iq2` |
| TG bot | `tg-audio` / `tg-audio-loop` | Черновик (текст/ГС) + кнопки → один `Raw/inbox/`; «Спросить vault» / `/ask` → RAG + Obsidian |
| Obsidian Galaxy | `obsidian-universe/` (`npm run dev` → **:5175**) | R3F 3D clusters + live `Wiki/_machine/*.pid` agents |
| Orchestrator | `orchestrate-hybrid` (default in `run_pipeline.sh`) | Inkling plans one step → CLI runs Brilliance/audit; loop until idle |
| Legacy ladder | `SECOND_BRAIN_USE_LEGACY_FULL_VAULT=1` + `full_vault_orchestrate.sh` | fixed bash 1–16 + `orchestrate --apply` |
| Canon batch | `orchestrate --apply` / `evolve --loop` | fixed Python ladder 0–16 |
| Raw drain | `raw-drain` / `--dry-run` | delete flat `{bot}-*.md` after clean→distill→intake |

**Split:** all LLM/VLM/code on MainW llama-swap; Mac = Obsidian vault + second_brain code + `vault_rag` embeddings (sentence-transformers). Role table: `config/mainw-model-roles.md`.

**Defaults:** `qwen4-35b-iq2` = decision/text/vision-validate; **Inkling 2 Mini** = tool agent (`LOCAL_TOOLS_MODEL`); `qwen25-vl-7b` = VLM; neo-coder = code.

High-confidence ladder: family note → **`Promotion/`**. `Важно/` is personal; agents refuse writes.

### Canon ladder (`orchestrate`)

```
0  ensure_model         (skip when SECOND_BRAIN_SKIP_OMLX_LOAD=1 / MainW)
1  vlm-ingest           (MainW qwen25-vl-7b; stages Raw/скрины → vlm-inbox)
2  chat-clean           (flat Raw/{bot}-*.md → cleaned/)
3  chat-distill         (MainW → Raw/_machine/distilled/)
4  intake               (MainW)
5  thought-batch        (MainW)
6  raw-drain            (+force leftovers; keep cursor/_machine/_*.md)
7  wiki-search          (skip wiki LLM if SearX DOWN)
8  wiki-extract
9  wiki-write
10 wiki-link
11 wiki-audit
12 graph-lint --enqueue
13 hubs-update [--apply]
14 contradict-scan
15 promote-queued
16 status               (includes raw_remaining_flat)
```

Chat-export layout:
- `Экспорты чатов/` and `Raw/`: flat `{platform}-*.md` for chatbots; only `cursor/` keeps a folder.
- `chat-clean` — deterministic; Cursor drops `[tool:…]` and code fences.
- `chat-distill` — LLM cards (ideas/decisions/project-docs), no code.
- CLI: `chat-clean --prefix claude --max-files 3`, `chat-distill --max-files 3`.

CLI-only; LibreChat is not the orchestrator. Full run: `scripts/run_pipeline.sh` (`orchestrate-hybrid` + `run_agents_hard`). Legacy: `SECOND_BRAIN_USE_LEGACY_FULL_VAULT=1`. One-shot: `night_orchestrate_to_promotion.sh`.

Hybrid env: `HYBRID_MAX_CYCLES`, `HYBRID_MAX_FILES`, `HYBRID_MAX_ITEMS`, `HYBRID_IDLE_WIKI_PENDING`, `OMLX_BASE_URL_FALLBACK` (ngrok always; ZT unreliable).

**Inkling planner (256k):** one whitelisted CLI step per cycle; promote cap `HYBRID_PROMOTE_MAX` (10); wiki batch `HYBRID_WIKI_BATCH_MAX` (8); full wiki/promote only with `reason` `full_wiki` / `full_promote` or `wiki_scope: full`. No `run_agents_hard` unless `SECOND_BRAIN_RUN_AGENTS_HARD=1`. Env: `HYBRID_PLANNER_AGENT_STEPS`, `HYBRID_HUBS_APPLY`, planner timeout, context packer vars.

Promote queue (`Promotion/_queue.md`) — **enqueue is explicit** (not from contradict):

```md
## YYYY-MM-DD — promote — Title
- kind: promote
- source: `Ideas/Foo.md`
- reason: explicit
- status: queued
```

`contradict` / `graph-lint` blocks are never auto-promoted.

## Wiki write (hybrid)

1. gather: SearXNG + `vault_rag` + `obsidian_search`
2. draft: один `ChatOpenAI` по шаблону kind
3. Jev-gate (если `JEV_ENABLED=1`)
4. Link-verify (`link_verify.py`)
5. `obsidian_put` + schema verify (+ incremental vault-rag upsert)
6. PID-lock / `gpu_lock`
7. retry max 2; metrics → `Wiki/_machine/write-metrics.jsonl`

## Vault RAG

Index DB: `local-llm-agent/data/vault-rag.db` (override `VAULT_RAG_DB`).

Corpus: `AI/`…`Entertainment/` + `Wiki/` (no `_machine`) + `Raw/_machine/distilled/`.

```bash
.venv-local-agent/bin/python scripts/second_brainctl.py vault-rag-reindex
.venv-local-agent/bin/python scripts/second_brainctl.py vault-rag-search --q "homelab zerotier"
.venv-local-agent/bin/python scripts/second_brainctl.py vault-rag-status
```

Default embeddings (Mac-local only compute): `sentence-transformers/all-MiniLM-L6-v2` (`VAULT_RAG_EMBED_BACKEND=st`).

Agents (`query` / `intake` / `wiki` / `thought`) prefer `vault_rag` before Obsidian keyword search.

## Env

| var | default | meaning |
|---|---|---|
| `JEV_ENABLED` | `0` | TypeSafe quality gate |
| `LOCAL_VLM_MODEL` | `qwen25-vl-7b` | MainW VLM id (`qwen-vl`) |
| `LOCAL_VISION_VALIDATOR_MODEL` | `qwen4-35b-iq2` | multimodal validate after VLM |
| `OMLX_BASE_URL` | ngrok `…/v1` | **all** LLM/VLM (MainW llama-swap via ngrok) |
| `OMLX_BASE_URL_FALLBACK` | same ngrok | belt-and-suspenders; ZT not used for API |
| `OMLX_*` / `OBSIDIAN_*` / `SEARXNG_URL` | | generation / vault / search |
| `VAULT_RAG_DB` | `data/vault-rag.db` | SQLite index path |
| `VAULT_RAG_EMBED_BACKEND` | `st` | `st` \| `omlx` \| `auto` |
| `VAULT_RAG_EMBED_MODEL` | MiniLM | embed model id |

## Commands

```bash
.venv-local-agent/bin/python scripts/second_brainctl.py status
.venv-local-agent/bin/python scripts/second_brainctl.py vault-rag-reindex
.venv-local-agent/bin/python scripts/second_brainctl.py vault-rag-search --q "что у нас по Homelab"
.venv-local-agent/bin/python scripts/second_brainctl.py query --q "что у нас по Homelab"
.venv-local-agent/bin/python scripts/second_brainctl.py thought-write --rel Raw/....md
.venv-local-agent/bin/python scripts/second_brainctl.py hubs-update          # dry-run
.venv-local-agent/bin/python scripts/second_brainctl.py hubs-update --apply
.venv-local-agent/bin/python scripts/second_brainctl.py contradict-scan
.venv-local-agent/bin/python scripts/second_brainctl.py refactor-apply --rel A.md --keep B.md
.venv-local-agent/bin/python scripts/second_brainctl.py graph-lint --enqueue
.venv-local-agent/bin/python scripts/second_brainctl.py promote --rel Ideas/Note.md
.venv-local-agent/bin/python scripts/second_brainctl.py promote-enqueue --rel Ideas/Note.md
.venv-local-agent/bin/python scripts/second_brainctl.py promote-queued --max-items 3
.venv-local-agent/bin/python scripts/second_brainctl.py vlm-ingest --path /path/to.png
.venv-local-agent/bin/python scripts/second_brainctl.py orchestrate --apply --max-items 3
.venv-local-agent/bin/python scripts/second_brainctl.py intake --max-files 5
.venv-local-agent/bin/python scripts/second_brainctl.py wiki-write --max-items 20 --loop
# night: PROMOTE_RELS='Ideas/Note.md' scripts/night_orchestrate_to_promotion.sh
```


## Thought document

`thought-prepare` builds a dossier. `thought-write` / `thought-batch` draft via local oMLX (`write_backend: local-llm`). `thought-apply` remains Cursor fallback. Successful apply may delete the Raw source. Never writes `Важно/`.

## VLM

Primary extract: MainW `qwen25-vl-7b`. Validate/group: `qwen4-35b-iq2` (or inkling). Queued via `model_broker` so llama-swap does not thrash weights mid-batch. Drafts land in `Raw/_machine/vlm-inbox/`.

Machine JSON under `Raw/_machine` and `Wiki/_machine` stays on filesystem. Vault note content goes through Obsidian REST only (except VLM inbox drafts on FS under `_machine`).
