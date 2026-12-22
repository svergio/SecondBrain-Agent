# SecondBrain-Agent

English | [Русский](README.ru.md)

[![CI](https://github.com/svergio/SecondBrain-Agent/actions/workflows/ci.yml/badge.svg?branch=test)](https://github.com/svergio/SecondBrain-Agent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

**Local-first agent harness for a personal knowledge vault:** LangGraph ReAct loop, middleware stack (budget / compaction / loop detection), multi-model broker, skills, sessions, and vault I/O. Obsidian is the data plane — the harness is the product.

Works with any OpenAI-compatible API (local or cloud). The `decision` / `tools` / `vision` / `stt` roles can be different model ids, or a single model for everything.

## Harness in 30 seconds

```mermaid
flowchart LR
  loop[run_agent_loop] --> mw[Middleware stack]
  mw --> tb[ToolBudget<br/>soft landing]
  mw --> hr[Headroom<br/>dynamic outputLimit]
  mw --> dl[Repetition / doom-loop]
  mw --> tools[Tools + Skills]
  tools --> broker[ModelBroker<br/>decision / tools / vision]
  broker --> vault[Vault I/O<br/>files / optional REST]
  vault --> sess[Sessions JSONL<br/>todos · revisions]
  sess --> loop
```

Details (docs are written in Russian): [docs/cli.md](docs/cli.md) · [docs/harness.md](docs/harness.md) · [docs/architecture.md](docs/architecture.md)

## Key decisions

- **Soft landing** — when the step budget runs out: `tool_choice=none`, tool schemas are **not stripped** (the system+tools KV prefix stays reusable). An agent with a defined deliverable (a note with required sections, an answer format) is asked for the deliverable itself, not for a progress report. → [harness.md](docs/harness.md#soft-landing)
- **Write gate** — a curated note must have every required section with real text and no agent status report; only then are its Raw sources deleted, each with a snapshot in `revisions`. Raw files that contain keys or passwords are never deleted and go to `needs-review.jsonl`. → [curation.md](docs/curation.md)
- **Dynamic slot budget** — `chat_slots` defaults to 3, matching llama-server `-np 3`. Parallel calls on both `decision` (Qwen) and `tools` (Inkling) also share `chat_slot_max_chars` (80k) and the `--kv-unified` token pool (85% of `headroom_model_limit`). Light shards run up to that ceiling. A 60-100k-char prompt runs solo. A request that waits for budget can still appear as in-flight on the proxy. → [model-broker.md](docs/model-broker.md#чат-слоты-и-динамический-бюджет)
- **Provider failures** — one retry on 5xx and connection errors inside the agent loop and one-shot calls. Call timeouts use measured rates of about 30 tok/s for prefill and 25 tok/s for decode. Slot watchdog unloads a stuck slot and does not cap the client timeout. Pipeline `timeout_sec` stays the optional ceiling. → [curation.md](docs/curation.md#сбои-провайдера)
- **Doom-loop detection** — canonicalized `(tool, args)`; 3x in a row or an A-B-A-B pattern stops early; page paths are normalized, so `Wiki/X.md`, `/Wiki/X` and `[[Wiki/X|X]]` count as one call. → [harness.md](docs/harness.md#doom-loop)
- **Hybrid RAG** — FTS5 + dense embeddings; brute-force cosine by default, optional spherical IVF (e-means) with fallback. → [architecture.md](docs/architecture.md) · `vault_rag*.py`
- **Token budget calculator** — output `max_tokens` comes from a config-driven calculator (`token_budget:` in YAML: options, weights, tiers, cap), also exposed to the model as the `token_budget_calc` tool.
- **`python_calc` tool** — exact math in an isolated, stdlib-only Python venv created on first use.
- **Provenance check** — `wiki-audit` measures the share of cited claims per page before the LLM judge (`wiki.provenance_min_ratio`); uncited pages go back to rewrite.
- **Navigation eval** — `second_brainctl.py eval-nav` compares plain RAG, wiki navigation (`_HOME.md` + links) and their union on a question set, offline and without an LLM judge.

## Quickstart

```bash
git clone https://github.com/svergio/SecondBrain-Agent.git
cd SecondBrain-Agent

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
cp config/second_brain.example.yaml config/second_brain.yaml
```

Fill `.env` and the `models:` ids as described in [docs/user-setup.md](docs/user-setup.md). Then:

![sb demo](docs/assets/sb-demo.gif)

```bash
scripts/sb ask "What lives in my homelab notes?"
python scripts/second_brainctl.py status
python scripts/second_brainctl.py curate-raw --max-files 10 --max-items 3
python scripts/second_brainctl.py orchestrate-hybrid --once
```

| File | Contents |
|---|---|
| `.env` | Secrets, provider URL, vault path |
| `config/second_brain.yaml` | Model roles, tool allowlists, ceilings, RAG, token budget |

**Dependencies:** vault notes are read and written as files. [Obsidian Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api) is optional (`vault.obsidian.rest: true`); SearXNG and STT are optional.

## Pipelines

| Command | What it does | Budget (guideline) | Role |
|---|---|---|---|
| `curate-raw` | Raw triage → delete / merge / single note | research reads Raw cards, 4 steps, tool-turn 640 tokens, shards ≤ `chat_slots` (ceiling 3600 s) · decide 4k · write 6 steps, `max_tokens` from the calculator | decisions → tools → decision |
| `curate-repair` | restore sources of scaffold notes into Raw, mark notes as drafts, revert Wiki overwrites | dry-run by default, `--apply` | — |
| `wiki-*` | extract / write / link / audit | extract ~8 steps · write from the calculator (12k floor) | decision (+ tools research) |
| `thought-*` | deep evergreen notes | calculator + continuation | decision |
| `orchestrate-hybrid` | phase planner on top of the pipelines | planner 24x4k | decision plans, tools execute |
| `vlm-ingest` | screenshots → Raw markdown | vision | vision |
| `incoming-convert` | PDF/DOCX → md | — | — |
| `audio-ingest` | STT → inbox | stt | stt |

Ceilings are overridable in YAML. Roles: `decision` (plan/synthesis), `tools` (multi-step retrieval), `vision`, `stt`.

## Token budget calculator

```yaml
token_budget:
  max_output_cap: 65536
  options: [4096, 6144, 8192, 12288, 16384, 24576, 32768, 49152, 65536]
  tiers:
    - {tokens: 16384}
    - {tokens: 24576, min_score: 8000, min_sources: 2, min_code_blocks: 2}
    - {tokens: 32768, min_score: 16000, min_sources: 4, min_code_lines: 120}
```

Score = sources, characters, code, URLs and RAG hits weighted from `weights:`. The highest matching tier wins, then the value is snapped to `options` and `max_output_cap` (env `SECOND_BRAIN_MAX_OUTPUT_TOKENS`). Add more options or tiers to let the agent write longer notes.

## Documentation

| Document | Topic |
|---|---|
| [docs/harness.md](docs/harness.md) | Middleware, soft landing, streaming, retries, sessions |
| [docs/curation.md](docs/curation.md) | `curate-raw` write gate, Raw deletion, secrets, research budget, `curate-repair`, run audit |
| [docs/architecture.md](docs/architecture.md) | Layers, broker, pipelines, RAG |
| [docs/getting-started.md](docs/getting-started.md) | First run |
| [docs/installation.md](docs/installation.md) | Installation |
| [docs/user-setup.md](docs/user-setup.md) | Point the project at your vault, server, and model ids |
| [docs/configuration.md](docs/configuration.md) | `.env` / YAML |
| [AGENTS.md](AGENTS.md) | Notes for coding agents that change this repo |
| [docs/vault-rag.md](docs/vault-rag.md) | Hybrid search: FTS5 + embeddings, RRF, IVF, rerank |
| [docs/model-broker.md](docs/model-broker.md) | Phases, model rotation, stop handling, chat slots, token calculator |
| [docs/skills.md](docs/skills.md) | Bundled skills, allowlist, `list_skills` / `load_skill` |
| [docs/wiki-navigation.md](docs/wiki-navigation.md) | `_HOME.md`, `wiki_toc`, `vault_links`, incremental updates |
| [docs/paths.md](docs/paths.md) | Vault layout |
| [docs/obsidian.md](docs/obsidian.md) | Sections, bases, protection |
| [CHANGELOG.md](CHANGELOG.md) | Release notes |
| [SECURITY.md](SECURITY.md) | Security |
| [LICENSE](LICENSE) | MIT |

## Roadmap

| Topic | Status |
|---|---|
| CI pytest on the `test` branch | done |
| English translation of `docs/` | planned |

```
second_brain/          # harness, broker, pipelines, tools
.agents/skills/        # agent skills
config/                # example YAML
scripts/second_brainctl.py
docs/
```
