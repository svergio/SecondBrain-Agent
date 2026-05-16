# SecondBrain-Agent

Экспериментальный проект: разобраться на практике, что имеют в виду под **самообучаемой** и **саморевью** personal wiki / Second Brain — когда сырьё превращается в заметки, vault сам себя структурирует, а отдельные «агенты» спорят о качестве и убирают мусор.

Это не готовый продукт и не «магический AGI в Obsidian». Это **рабочий стенд**: локальные LLM (Ollama / опционально Groq), RAG по vault, пайплайн ingest → wiki → health-check (Jury + Cleaner), ночной цикл. Идеи из статей и тредов про self-improving knowledge bases здесь сведены в конкретный код, который можно запустить, сломать и переделать.

**Что здесь пробуем:**

| Идея из разговоров | Как отражено в коде |
|--------------------|---------------------|
| Wiki учится на новых источниках | SecondBrain ingest, research-маршрут, chunk + merge |
| Система «знает» диски и проекты | System scan → заметки System/Research |
| Связи и атомарность | Wiki Engineer (wikilinks, split) |
| Саморевью качества | **Jury** (LLM + RAG + граф) → **Cleaner** (LLM подтверждает действия) |
| Не взорвать контекст модели | RAG (`shared/rag_context.py`) вместо заливки всего vault в промпт |

Vault (Obsidian) и код разделены: `{VAULT_ROOT}` vs `{REPO_ROOT}`. Пути задаются локально — см. **[docs/paths.md](docs/paths.md)**.

---

## Быстрый старт

```powershell
cd {REPO_ROOT}
copy config\paths.example.yaml config\paths.local.yaml
copy .env.example .env
# vault_root и scan_roots в paths.local.yaml или .env
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py --agent rag --mode index
```

Документация: **[docs/installation.md](docs/installation.md)** · **[docs/obsidian.md](docs/obsidian.md)** · **[docs/getting-started.md](docs/getting-started.md)**

## Jury + Cleaner (LLM)

- **Jury** — граф + RAG-кандидаты + валидация тела заметки.
- **Cleaner** — читает заметку и отчёт Jury, затем move/archive/delete.

## Автономный pipeline

`python main.py --agent pipeline --mode run`

1. System scan  
2. SecondBrain ingest  
3. SecondBrain research ingest  
4. Wiki Engineer refactor  
5. Smart Connections sync  

## RAG и контекст

Семантический контекст из Smart Connections индекса `{VAULT_ROOT}/.smart-env/multi` для всех LLM-агентов.

## Секреты

`.env` и `config/paths.local.yaml` не коммитятся. Логи — в `SECOND_BRAIN_LOG_DIR` (или `{REPO_ROOT}/logs` по умолчанию). Шаблоны: `.env.example`, `config/paths.example.yaml`.
