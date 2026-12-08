# SecondBrain-Agent

Obsidian-native ReAct harness for a personal second brain. Generation runs on **MainW** llama-swap (via `OMLX_BASE_URL`); the Mac hosts the vault, CLI, and hybrid FTS+embedding `vault_rag`.

## Models (ModelBroker)

| Role | Default id | Use |
|---|---|---|
| Decision / synthesis | `qwen4-35b-iq2` | curate-decide, note synthesis, wiki draft |
| Tool agent / planner | `inkling-2-mini` | agent loops, hybrid planner, mid-batch `delegate_to_inkling` |
| Vision | `qwen25-vl-7b` | `vlm-ingest`, PDF weak-text OCR in `incoming-convert` |

Broker serializes GPU work, rotates weights between phases, and can delegate mid-batch without dropping the queue.

## What you get

- LangGraph `create_agent` harness with in-process **Headroom** compression, session JSONL memory, vault grounding
- Pipelines: `curate-raw`, `wiki-*`, `thought-*`, `vlm-ingest`, `incoming-convert`, hybrid orchestrator, JEV gate
- Tools: `vault_rag` / grep / Obsidian REST / web / scrape / vision / skills / `delegate_to_inkling`
- Incoming PDF/DOCX → `Raw/*.md` (pymupdf4llm, VLM fallback via MainW)

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # set OMLX_BASE_URL, OBSIDIAN_*, SECOND_BRAIN_VAULT_ROOT

python scripts/second_brainctl.py status
python scripts/second_brainctl.py incoming-convert
python scripts/second_brainctl.py curate-raw --max-files 10 --max-items 3
python scripts/second_brainctl.py orchestrate-hybrid --once
```

Docs: [docs/getting-started.md](docs/getting-started.md) · [docs/architecture.md](docs/architecture.md) · [docs/configuration.md](docs/configuration.md) · [docs/paths.md](docs/paths.md) · [docs/obsidian.md](docs/obsidian.md) · [docs/installation.md](docs/installation.md)

## Layout

```
second_brain/          # Python package (source of truth also lives in BibLLMsteak)
scripts/second_brainctl.py
requirements.txt
docs/
```

Upstream embed path (BibLLMsteak): `local-llm-agent/tools/second_brain` + `local-llm-agent/scripts/second_brainctl.py`.
