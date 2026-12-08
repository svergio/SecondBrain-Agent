# Architecture

```mermaid
flowchart TB
  incoming[Raw/incoming PDF DOCX] --> convert[incoming-convert]
  convert --> rawMd[Raw/*.md]
  screens[Raw screenshots] --> vlm[vlm-ingest]
  vlm --> rawMd
  rawMd --> curate[curate-raw]
  curate --> decide[curate-decide qwen4]
  decide --> inkling[inkling prep budgets]
  inkling --> synth[qwen4 synthesize notes]
  synth --> families[Family notes]
  families --> wiki[wiki-search extract write link audit]
  families --> thought[thought-prepare apply batch]
  wiki --> vaultRag[vault_rag FTS plus embeddings]
  thought --> vaultRag
  hybrid[orchestrate-hybrid inkling planner] --> curate
  hybrid --> wiki
  hybrid --> thought
  hybrid --> convert
  harness[LangGraph harness Headroom session] --> decide
  harness --> wiki
  harness --> thought
  broker[ModelBroker MainW] --> harness
  jev[JEV Choice Score Noul] --> wiki
```

## Layers

1. **CLI** — `scripts/second_brainctl.py` whitelists pipeline commands.
2. **Harness** — `second_brain.harness.run_agent_loop`: LangGraph agent, Headroom middleware, session history, optional `delegate_to_inkling`.
3. **ModelBroker** — serializes MainW llama-swap; rotate decision ↔ tools; mid-batch delegate allowed.
4. **Pipelines** — curation, wiki, thought, VLM, incoming convert, hybrid planner, promote/graph/hubs.
5. **Vault I/O** — Obsidian Local REST for notes; filesystem for `Raw/_machine` and `Wiki/_machine` metrics/locks.
6. **Retrieval** — `vault_rag` hybrid index over families + Wiki + distilled Raw.

## Key flows

### curate-raw

1. Optional `incoming-convert` when `SECOND_BRAIN_INCOMING_CONVERT=1`.
2. Summarize Raw candidates.
3. `curate-decide` agent-loop on `qwen4` (`max_steps=3`, ≤2 tool calls → JSON).
4. Oneshot fallback if the loop fails / thrash.
5. Inkling stage: budgets / prep.
6. Qwen4 synthesize Obsidian notes; drain consumed Raw.

### incoming-convert

`Raw/incoming/*.{pdf,docx}` → markdown under `Raw/` → move source to `Raw/incoming/_processed/`.

PDF: pymupdf4llm tier-1; weak text → MainW `_chat_vision` (`qwen25-vl-7b`). DOCX: `python-docx` paragraphs/tables.

### hybrid orchestrator

Inkling planner picks one whitelisted CLI step per cycle using vault snapshot + optional vision peek; executes; repeats until idle / max cycles.

### wiki / thought

Agent loops with vault tools; wiki path may JEV-gate and link-verify before `obsidian_put`.
