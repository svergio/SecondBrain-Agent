# SecondBrain-Agent

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

Автономный агентный движок для [Obsidian](https://obsidian.md): multi-step tool-using harness, role-specialized model orchestration, hybrid retrieval (`vault_rag`: FTS5 + dense embeddings, optional FAISS IVF / e-means), online context compression (Headroom), and long-form note synthesis under finite context/output budgets.

Works with any **OpenAI-compatible** endpoint — local (Ollama, LM Studio, vLLM, llama.cpp / llama-swap, oMLX) or hosted (OpenRouter, OpenAI, DeepSeek, Together). Assign distinct model ids to roles (`decision` / `tools` / `vision` / `stt`), or one model for all roles.

## Architecture (control loop)

The runtime treats curation as a **phased control loop** rather than a single chat completion:

1. **Plan / triage** (`decision`) — inspect vault state, choose a pipeline action.
2. **Reconnaissance / staging** (`tools`) — multi-hop search, vault reads, optional web verification, structured dossiers.
3. **Synthesis / write** (`decision`) — evergreen Obsidian notes, wiki pages, or merges.
4. **Phase rotate** — when VRAM is shared, the model broker serializes GPU residency and runs shared-context garbage collection at boundaries.

Across phases the system keeps a **shared working memory**: session transcripts, a persistent todo board, revision snapshots, and compactable tool traces.

### Harness mechanisms

| Mechanism | Rationale |
|---|---|
| Interleaved reasoning + tools | Separate latent reasoning from action text; log per-step thought/tool traces for auditability |
| Schema-preserving soft stop | On step budget / loop detection: force `tool_choice=none` while **keeping tool schemas** so provider KV prefixes stay reusable |
| Repetition detector | Identical tool+args streaks (or strict alternation) trigger early soft stop |
| Dynamic generation budget | After compression: `room ≈ ⌊ctx·0.99⌋ − input` → clamp `max_tokens` to avoid context overflow |
| Shared-context GC | At rotate: prune queues, compact session JSONL, drop completed todos, trim revision snapshots |
| Output-limit continuation | If `finish_reason=length`, continue generation (bounded) and stitch contiguous text |
| Side-channel compute | SQL analytics (`duckdb_*`) and exact Python (`jupyter_exec`) instead of unverified arithmetic in prose |
| Retrieval-oriented ontology | Dynamic thematic folders; epistemic tags (`evidence`, `conclusion`, `definition`, `architecture`, `runbook`, …) |

## Capabilities

- Pipelines: Raw curation → family notes, wiki, thought docs, VLM ingest, PDF/DOCX convert, hybrid orchestrator, Telegram + STT
- Tools: hybrid RAG / grep, Obsidian REST writes (`put` / `patch` / `append`), web search & scrape, vision, skills, role delegation, DuckDB, Jupyter, todos
- Headroom + in-turn GC (duplicate tool payloads, stale errors, aged raw think blocks) without breaking `tool_calls` ↔ `ToolMessage` pairing
- Optional FAISS IVF vector index for large vaults (`vault.rag.vec_index: faiss_ivf`)
- Agent skills under `.agents/skills/` (Obsidian markdown/bases/canvas, Headroom, analytics)

## Quick start (~5 minutes)

```bash
git clone https://github.com/svergio/SecondBrain-Agent.git
cd SecondBrain-Agent

python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env
# Provider URL, API key, Obsidian vault path

cp config/second_brain.example.yaml config/second_brain.yaml
# Role model ids, tool allowlists, step/token ceilings, vault sections

python scripts/second_brainctl.py status
python scripts/second_brainctl.py incoming-convert
python scripts/second_brainctl.py curate-raw --max-files 10 --max-items 3
python scripts/second_brainctl.py orchestrate-hybrid --once
# longer soak:
# python scripts/second_brainctl.py orchestrate-hybrid --apply --full --sleep-seconds 20 --max-cycles 80
```

### Config surfaces

| File | Contents |
|---|---|
| `.env` | Secrets, provider URL (`LLM_BASE_URL` / `OMLX_BASE_URL`), keys, vault path |
| `config/second_brain.yaml` | Role models, tool lists, `max_steps` / `max_tokens`, RAG, locale, harness |

### External dependencies

1. **Required for live Obsidian writes:** [Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api) — key & port in `.env`.
2. **Optional:** [SearXNG](https://docs.searxng.org/) for `web_search`.
3. **Optional:** DuckDB MCP and Jupyter MCP (local Python fallbacks if offline).
4. **Optional:** Telegram bot + STT backend (GigaAM / Whisper / compatible ASR).
5. **Optional:** `faiss-cpu` when using `faiss_ivf` RAG.

More: [docs/getting-started.md](docs/getting-started.md) · [docs/installation.md](docs/installation.md) · [docs/configuration.md](docs/configuration.md)

## Model roles

Ids are yours to choose in YAML/env; code refers only to roles:

| Role | Function |
|---|---|
| `decision` | Planning, batch triage, long-form synthesis |
| `tools` | Multi-step retrieval, staging dossiers, mid-batch research delegation |
| `vision` | Screenshots / weak OCR |
| `stt` | Speech recognition (`audio-ingest`, Telegram voice, `transcribe_audio`) |

With `provider.swap_manage_vram: true`, the broker keeps **one resident model phase** at a time (useful for local swap routers). For cloud APIs set `false`.

Default pipeline ceilings (override in YAML):

| Pipeline | `max_steps` | `max_tokens` |
|---|---:|---:|
| `hybrid_planner` | 24 | 4096 |
| `curate_decide` | 16 | 8192 |
| `curate_stage` | 32 | 12288 |
| `curate_write` / `thought_write` | 3–4 | 16k–24k (+ continuation) |

## Documentation

| Doc | Topic |
|---|---|
| [docs/getting-started.md](docs/getting-started.md) | First run & CLI |
| [docs/installation.md](docs/installation.md) | Python, Obsidian REST, SearXNG |
| [docs/configuration.md](docs/configuration.md) | `.env` vs YAML, providers, RAG, STT |
| [docs/architecture.md](docs/architecture.md) | Harness, broker, pipelines |
| [docs/paths.md](docs/paths.md) | Vault layout |
| [docs/obsidian.md](docs/obsidian.md) | Sections, bases, protected folders |

## Repository layout

```
second_brain/                 # Python package (harness, broker, pipelines, tools)
.agents/skills/               # Optional agent skills
config/second_brain.example.yaml
scripts/second_brainctl.py
requirements.txt
.env.example
docs/
```

## Tests

```bash
pip install -r requirements.txt
PYTHONPATH=. pytest second_brain/tests -q -k 'not emeans_ivf_search_roundtrip'
```
