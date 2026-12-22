# Agent notes

This file is for coding agents that change SecondBrain-Agent.

## What this repo is

A local-first harness for an Obsidian vault. The CLI is `scripts/second_brainctl.py`. Runtime code lives in `second_brain/`. Docs are in `docs/` and are written in Russian.

Users retarget the project with `.env` and `config/second_brain.yaml`. Do not hardcode their vault path, model ids, or provider URL. The setup path is [docs/user-setup.md](docs/user-setup.md).

## Files that stay local

Never commit `.env`, `config/second_brain.yaml`, vault files, API keys, or machine-specific URLs. Example templates are `.env.example` and `config/second_brain.example.yaml`.

## Where to change behavior

| Change | Where |
|---|---|
| Model ids, tools, step budgets, `chat_slots` | `config/second_brain.yaml` |
| Secrets, vault path, Obsidian REST | `.env` |
| Write gate, Raw deletes, secrets | `second_brain/thought_schema.py`, `second_brain/safety.py`, `second_brain/pipelines/curation.py` |
| Slot budget | `second_brain/chat_slots.py` |
| Call timeout | `config.sized_call_timeout_sec` |
| Hybrid planner | `second_brain/pipelines/hybrid_orchestrate.py` |

Keep `docs/` and `second_brain/docs/` in sync when you edit a page. Keep `README.md` and `README.ru.md` in the same sections.

## Verify

```bash
PYTHONPATH=. pytest second_brain/tests/ -q
python scripts/second_brainctl.py --help
```

Live pipelines write the vault named by `SECOND_BRAIN_VAULT`. Do not run them against a personal vault unless the operator asked. Prefer a temp vault. Set `vault.obsidian.rest: false` or `OBSIDIAN_REST=0` to skip Local REST API.

Do not add `Co-authored-by` trailers.
