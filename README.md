# SecondBrain-Agent: local AI agent and CLI for your Obsidian knowledge vault

English | [Русский](README.ru.md)

[![CI](https://github.com/svergio/SecondBrain-Agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/svergio/SecondBrain-Agent/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/svergio/SecondBrain-Agent)](https://github.com/svergio/SecondBrain-Agent/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

SecondBrain-Agent is a local-first AI agent harness and CLI that searches, curates, and maintains your Obsidian Markdown knowledge vault. Built for engineers and researchers who keep a personal second brain in plain Markdown files, it pairs a LangGraph ReAct loop, middleware for token budgets and loop detection, hybrid RAG, and revision-safe vault I/O. It works with any OpenAI-compatible API, including Ollama, LM Studio, vLLM, llama-swap, and OpenRouter, using either dedicated models per role (`decision`, `tools`, `handbook`, `maintainer`, `vision`, `stt`) or a single local LLM for everything.

![sb CLI demo: ask your vault, read notes, watch agents, repair with confirmation](docs/assets/sb-demo-en.gif)

## What you get

- **Handbook agent (`sb ask`):** Read-only answers grounded in your knowledge base with cited note paths, multi-turn session history (`--continue`), and optional web search (`--web`).
- **Maintainer agent (`sb maintain`):** Inspects vault health, revision snapshots, and audit reports, builds a repair plan, and modifies files only after you confirm in the terminal (`--yes` for non-interactive runs).
- **Direct vault inspection (`sb read`, `sb plan`, `sb agents --watch`):** Render Markdown notes in the terminal without an LLM call, check the active hybrid orchestrator checklist, and watch live pipeline locks, model broker queues, and recent token usage.
- **Unified operator CLI (`sb <command>`):** Run every `second_brainctl` pipeline command through `sb` with the same flags, or launch `sb` with no arguments for an interactive terminal chat with slash commands.
- **Hybrid RAG for Obsidian:** Combines SQLite FTS5 keyword search with dense vector embeddings (`sentence-transformers` or an OpenAI-compatible endpoint), Reciprocal Rank Fusion, optional spherical FAISS IVF (`e-means`), and Decisions reranking.
- **Safe curation with write gate and snapshots:** Raw notes are deleted only after the synthesized card passes section and status-report checks, every removed source is backed up in `Raw/_machine/revisions/`, and files containing secrets are routed to `needs-review.jsonl`.
- **Local-first file I/O:** Reads and writes `.md` files directly on disk with no cloud lock-in; the Obsidian app and Local REST API plugin are optional.

## Quickstart

**Requirements:** Python 3.11+ and any OpenAI-compatible LLM server (local or cloud). [Obsidian Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api), SearXNG, and speech-to-text (STT) are optional.

```bash
git clone https://github.com/svergio/SecondBrain-Agent.git
cd SecondBrain-Agent

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install -e .

cp .env.example .env
cp config/second_brain.example.yaml config/second_brain.yaml
```

Set your vault path, server URL, and `models:` IDs as described in [docs/user-setup.md](docs/user-setup.md). If you skip `pip install -e .`, invoke `./scripts/sb` instead of `sb`.

```bash
# Ask your vault (read-only Handbook agent)
sb ask "What lives in my homelab notes?"

# Plan and confirm vault repairs (Maintainer agent)
sb maintain "Roll back broken notes from the last hour"

# Read a note without calling an LLM, inspect the active plan, or watch running agents
sb read Ideas/homelab.md
sb plan
sb agents --watch

# Interactive terminal REPL (/ask, /maintain, /read, /plan, /agents, /rag, /status)
sb

# Operator pipelines (every second_brainctl command works as sb <command>)
sb status
sb curate-raw --max-files 10 --max-items 3
sb orchestrate-hybrid --once
```

| File | Contents |
|---|---|
| `.env` | API keys, LLM provider URL (`LLM_BASE_URL`), absolute vault path (`SECOND_BRAIN_VAULT`), optional `OBSIDIAN_REST=0` |
| `config/second_brain.yaml` | Model IDs per role, per-pipeline tool allowlists, step ceilings, RAG settings, token budget calculator |

## CLI at a glance

`sb` provides two modes in one binary without implicit mode switching. Full command reference: [docs/cli.md](docs/cli.md).

| Mode | Command | What it does |
|---|---|---|
| Agent | `sb` | Interactive TTY chat (defaults to Handbook; supports `/ask`, `/maintain`, `/read`, `/plan`, `/agents`, `/rag`, `/status`, `/model`, `/new`, `/help`, `/quit`) |
| Agent | `sb ask "<query>"` | Read-only vault Q&A with note paths (`--continue SESSION`, `--web`, `--model`, `--print`) |
| Agent | `sb maintain "<task>"` | Inspects revisions and status, proposes a repair plan, and writes only after confirmation (`--yes` for scripts) |
| Agent | `sb read <path>` | Prints a vault note in the terminal without an LLM (`--full` removes the ~400-line cap) |
| Agent | `sb plan [--watch]` | Displays the active `orchestrate-hybrid` checklist from `Raw/_machine/hybrid-checklist.json` |
| Agent | `sb agents [--watch]` | Shows live `.pid` pipeline locks, stale locks, broker queue, and recent `llm-usage.jsonl` calls |
| Operator | `sb status` | Checks vault access, locks, queues, and the LLM `/v1/models` endpoint |
| Operator | `sb curate-raw` | Triages `Raw/`, runs research shards and decide planning, and writes verified notes |
| Operator | `sb curate-repair` | Restores Raw sources for scaffold notes, marks drafts, and reverts Wiki overwrites (`--apply`) |
| Operator | `sb orchestrate-hybrid` | Runs the ReAct phase planner across curation, wiki, and maintenance pipelines (`--once`) |
| Operator | `sb vault-rag-search` / `sb vault-rag-reindex` | Searches or rebuilds the hybrid SQLite FTS5 + embedding index |
| Operator | `sb maintain-revisions` / `sb maintain-rollback` / `sb maintain-quarantine` | Lists revision snapshots, rolls back changes, or quarantines broken notes |

## How it works: LangGraph agent harness and architecture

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

Details (technical docs are currently in Russian): [docs/cli.md](docs/cli.md) · [docs/harness.md](docs/harness.md) · [docs/architecture.md](docs/architecture.md)

### Key decisions

- **Soft landing:** When the step budget runs out, the harness sets `tool_choice=none` without stripping tool schemas (preserving the `system+tools` KV cache prefix) and asks agents with a defined deliverable for the note or answer itself rather than a progress summary. See [harness.md](docs/harness.md#soft-landing).
- **Write gate:** A curated note must contain every required section with real prose and no agent status-report phrases before its Raw sources are deleted behind a snapshot in `revisions`; Raw files containing keys or passwords are kept and logged to `needs-review.jsonl`. See [curation.md](docs/curation.md).
- **Dynamic slot budget:** `chat_slots` defaults to 3 (matching `llama-server -np 3`), while parallel `decision` and `tools` calls share `chat_slot_max_chars` (80k) and the unified KV pool (85% of `headroom_model_limit`) so light shards run in parallel and 60-100k-char prompts run solo. See [model-broker.md](docs/model-broker.md#чат-слоты-и-динамический-бюджет).
- **Provider failures:** The agent loop and one-shot calls retry once on HTTP 5xx and connection errors, size call timeouts from measured prefill (~30 tok/s) and decode (~25 tok/s) rates, and use the slot watchdog only to unload stalled slots. See [curation.md](docs/curation.md#сбои-провайдера).
- **Doom-loop detection:** Tool calls are canonicalized by `(tool, args)` with normalized vault paths (`Wiki/X.md`, `/Wiki/X`, and `[[Wiki/X|X]]` map to one ID), stopping early on 3 identical calls or an A-B-A-B cycle. See [harness.md](docs/harness.md#doom-loop).
- **Hybrid RAG:** Combines SQLite FTS5 and dense embeddings with brute-force cosine search by default or optional spherical IVF (`e-means`) with automatic fallback. See [architecture.md](docs/architecture.md) and [vault-rag.md](docs/vault-rag.md) (`vault_rag*.py`).
- **Token budget calculator:** Output `max_tokens` is computed from `token_budget:` in YAML (options, weights, tiers, cap) and exposed to agents via the `token_budget_calc` tool.
- **`python_calc` tool:** Executes exact arithmetic in an isolated, stdlib-only Python virtual environment created on first use.
- **Provenance check:** `wiki-audit` measures the ratio of cited claims per page (`wiki.provenance_min_ratio`) before calling the LLM judge and sends uncited pages back for rewrite.
- **Navigation eval:** `second_brainctl.py eval-nav` benchmarks plain RAG, wiki navigation (`_HOME.md` + links), and their union against a question set offline without an LLM judge.

## Pipelines

| Command | What it does | Budget (guideline) | Role |
|---|---|---|---|
| `curate-raw` | Raw triage to delete, merge, or write/update a note | Research: 4 steps, 640-token tool turns, shards up to `chat_slots` (3600 s ceiling); decide: 4k tokens; write: 6 steps, `max_tokens` from calculator | `decisions` -> `tools` -> `decision` |
| `curate-repair` | Restores Raw sources of scaffold notes, marks drafts, reverts Wiki overwrites | Dry-run by default; pass `--apply` to write | none |
| `wiki-*` | Extracts topics, writes pages, links references, and audits citations | Extract: ~8 steps; write: calculator budget (12k floor) | `decision` (+ `tools` research) |
| `thought-*` | Synthesizes deep evergreen notes from Raw sources | Calculator budget + continuation | `decision` |
| `orchestrate-hybrid` | ReAct phase planner on top of the pipelines | Planner: up to 24 steps x 4k tokens | `decision` plans, `tools` executes |
| `vlm-ingest` | Converts screenshots and images into Raw Markdown | Single-call vision budget | `vision` |
| `incoming-convert` | Converts PDF and DOCX files from `Raw/incoming/` into Markdown | Deterministic parser (+ optional VLM fallback) | none / `vision` |
| `audio-ingest` | Transcribes audio drops from `Raw/incoming/` into `Raw/inbox/` | Single-call ASR budget | `stt` |

All step and token ceilings are configurable in `config/second_brain.yaml`. Roles: `decision` (planning and synthesis), `tools` (multi-step retrieval and research), `handbook` (vault Q&A), `maintainer` (repair planning), `vision`, `stt`, and `decisions`.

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

The calculator scores each task using source count, character length, code blocks, URLs, and RAG hits weighted by `weights:`. The highest matching tier wins and is snapped to `options` and `max_output_cap` (overridable via `SECOND_BRAIN_MAX_OUTPUT_TOKENS`). Add higher options or tiers in YAML when you want longer synthesized notes.

## Documentation

| Document | Topic |
|---|---|
| [docs/README.md](docs/README.md) | Documentation index |
| [docs/cli.md](docs/cli.md) | Unified `sb` CLI: Handbook, Maintainer, interactive chat, operator commands |
| [docs/getting-started.md](docs/getting-started.md) | First run and common CLI workflows |
| [docs/installation.md](docs/installation.md) | Python dependencies, optional Obsidian REST and SearXNG setup |
| [docs/user-setup.md](docs/user-setup.md) | Pointing the project at your own vault, LLM server, and model IDs |
| [docs/configuration.md](docs/configuration.md) | `.env` variables, `config/second_brain.yaml` keys, provider profiles |
| [docs/architecture.md](docs/architecture.md) | System layers, ReAct loop, ModelBroker, Headroom, pipelines |
| [docs/harness.md](docs/harness.md) | Middleware stack, soft landing, doom-loop detection, retries, sessions |
| [docs/curation.md](docs/curation.md) | `curate-raw` write gate, Raw deletion, secret guard, research budget, `curate-repair`, audit |
| [docs/vault-rag.md](docs/vault-rag.md) | Hybrid search: SQLite FTS5 + embeddings, RRF, FAISS IVF, Decisions rerank |
| [docs/model-broker.md](docs/model-broker.md) | Phases, VRAM model rotation, stop handling, chat slots, token calculator |
| [docs/skills.md](docs/skills.md) | Bundled agent skills, allowlists, `list_skills` and `load_skill` |
| [docs/wiki-navigation.md](docs/wiki-navigation.md) | `_HOME.md`, `wiki_toc`, `vault_links`, incremental wiki updates |
| [docs/paths.md](docs/paths.md) | Vault directory structure and `_machine` metadata paths |
| [docs/obsidian.md](docs/obsidian.md) | Thematic sections (`families`), bases, canvases, protected folders |
| [AGENTS.md](AGENTS.md) | Guidelines for coding agents working in this repository |
| [CHANGELOG.md](CHANGELOG.md) | Release notes and upgrade instructions |
| [SECURITY.md](SECURITY.md) | Security policy and secret handling |
| [LICENSE](LICENSE) | MIT license |

## Roadmap

| Topic | Status |
|---|---|
| Unified `sb` CLI with `ask` (Handbook) and `maintain` (Maintainer) agents | done (v2.0.0) |
| CI pytest workflow on `main` and `test` branches | done |
| English translation of `docs/` | planned |

```
second_brain/          # agent harness, model broker, pipelines, CLI, tools
.agents/skills/        # bundled agent skills
config/                # example YAML configuration
scripts/               # sb and second_brainctl.py entry points
docs/                  # technical documentation and CLI reference
```

## FAQ

### Does Obsidian need to be running?
No. A vault is a standard folder of `.md` files on disk. Set `vault.obsidian.rest: false` in `config/second_brain.yaml` (or `OBSIDIAN_REST=0` in `.env`) to read and write files directly. Enable the [Obsidian Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api) plugin only if you want live operations routed through a running Obsidian app.

### Which local or cloud LLM servers work with SecondBrain-Agent?
Any server that exposes an OpenAI-compatible `/v1` API works: Ollama, LM Studio, `llama-server`, llama-swap, vLLM, or cloud endpoints such as OpenRouter and OpenAI. Set `LLM_BASE_URL` in `.env` and map your server's model IDs under `models:` in `config/second_brain.yaml`.

### Can I run everything with a single model?
Yes. Point `decision`, `tools`, `handbook`, and `maintainer` to the same model ID in `config/second_brain.yaml`. If your server does not expose a `/v1/systemone` classifier endpoint, set `decisions.enabled: false`. The `vision` and `stt` roles are used only when you run `vlm-ingest` or `audio-ingest`.

### Is writing to my Obsidian vault safe?
Yes. Three mechanisms protect your files:
1. **Write gate:** `curate-raw` checks that every synthesized note has all required headings with real text and no agent status-report phrases before marking it complete. Drafts never delete Raw sources.
2. **Revision snapshots and secret guard:** Before any Raw file is deleted, a snapshot is saved in `Raw/_machine/revisions/`. Files containing API keys, passwords, private keys, or recovery phrases are never auto-deleted and are recorded in `Raw/_machine/needs-review.jsonl`.
3. **Confirmation before repair:** `sb maintain` runs read-only inspection tools to build a repair plan and prompts `Apply these N changes? [y/N]` before touching the vault.
