# SecondBrain-Agent

[![CI](https://github.com/svergio/SecondBrain-Agent/actions/workflows/ci.yml/badge.svg?branch=test)](https://github.com/svergio/SecondBrain-Agent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

**Local-first agent harness for a personal knowledge vault:** LangGraph ReAct loop, middleware stack (budget / compaction / loop detection), multi-model broker, skills, sessions, and vault I/O. Obsidian is the data plane — the harness is the product.

Работает с любым OpenAI-совместимым API (локальным или облачным). Роли `decision` / `tools` / `vision` / `stt` — разные model id или одна модель на всё.

## Harness (30 секунд)

```mermaid
flowchart LR
  loop[run_agent_loop] --> mw[Middleware stack]
  mw --> tb[ToolBudget<br/>soft landing]
  mw --> hr[Headroom<br/>dynamic outputLimit]
  mw --> dl[Repetition / doom-loop]
  mw --> tools[Tools + Skills]
  tools --> broker[ModelBroker<br/>decision / tools / vision]
  broker --> vault[Vault I/O<br/>REST + Raw/_machine]
  vault --> sess[Sessions JSONL<br/>todos · revisions]
  sess --> loop
```

Подробнее: [docs/harness.md](docs/harness.md) · [docs/architecture.md](docs/architecture.md)

## Ключевые решения

- **Soft landing** — при исчерпании бюджета шагов: `tool_choice=none`, схемы tools **не снимаются** (KV-префикс system+tools переиспользуется). → [harness.md](docs/harness.md#soft-landing)
- **Doom-loop detection** — канонизированные `(tool, args)`; 3× подряд или A-B-A-B → ранняя остановка. → [harness.md](docs/harness.md#doom-loop)
- **Hybrid RAG** — FTS5 + dense embeddings; default brute-force cosine, опционально spherical IVF (e-means) с fallback. → [architecture.md](docs/architecture.md) · `vault_rag*.py`

## Quickstart

```bash
git clone https://github.com/svergio/SecondBrain-Agent.git
cd SecondBrain-Agent

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
cp config/second_brain.example.yaml config/second_brain.yaml

python scripts/second_brainctl.py status
python scripts/second_brainctl.py curate-raw --max-files 10 --max-items 3
python scripts/second_brainctl.py orchestrate-hybrid --once
```

| Файл | Содержимое |
|---|---|
| `.env` | Секреты, URL провайдера, vault path |
| `config/second_brain.yaml` | Роли моделей, tool allowlists, потолки, RAG |

**Зависимости:** [Obsidian Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api) обязателен для записи; SearXNG / DuckDB MCP / Jupyter MCP / Telegram+STT — опционально.

## Пайплайны

| Команда | Что делает | Бюджет (ориентир) | Роль |
|---|---|---|---|
| `curate-raw` | Raw triage → delete / merge / single note | decide 16×8k · stage 32×12k · write 24k | decision → tools → decision |
| `wiki-*` | extract / write / link / audit | extract ~8 · write ~12k | decision (+ tools research) |
| `thought-*` | deep evergreen notes | ~16k–24k + continuation | decision |
| `orchestrate-hybrid` | фазовый планнер поверх пайплайнов | planner 24×4k | decision plan, tools execute |
| `vlm-ingest` | скрины → Raw markdown | vision | vision |
| `incoming-convert` | PDF/DOCX → md | — | — |
| `audio-ingest` / Telegram | STT → inbox | stt | stt |

Потолки переопределяются в YAML. Роли: `decision` (план/синтез), `tools` (многошаговый retrieval), `vision`, `stt`.

## Документация

| Документ | Тема |
|---|---|
| [docs/harness.md](docs/harness.md) | Middleware, sessions, continuation |
| [docs/architecture.md](docs/architecture.md) | Слои, broker, пайплайны, RAG |
| [docs/getting-started.md](docs/getting-started.md) | Первый запуск |
| [docs/installation.md](docs/installation.md) | Установка |
| [docs/configuration.md](docs/configuration.md) | `.env` / YAML |
| [docs/paths.md](docs/paths.md) | Структура vault |
| [docs/obsidian.md](docs/obsidian.md) | Разделы, bases, защита |
| [SECURITY.md](SECURITY.md) | Security |
| [LICENSE](LICENSE) | MIT |

## Roadmap

| Тема | Статус |
|---|---|
| CI pytest на ветке `test` | in progress |
| `docs/skills.md`, `docs/model-broker.md`, `docs/vault-rag.md` | planned |
| EN short-form README для hiring | planned |

```
second_brain/          # harness, broker, pipelines, tools
.agents/skills/        # agent skills
config/                # example YAML
scripts/second_brainctl.py
docs/
```
