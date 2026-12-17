# Skills

Модуль `second_brain.skills`: каталог инструкций `SKILL.md`, которые агент читает по запросу или получает в системном промпте заранее.

Словарь: **skill** = папка с `SKILL.md` (YAML frontmatter `name` / `description` + тело); **catalog** = список навыков в промпте; **preload** = тексты навыков, вшитые в system prompt до старта цикла; **allowlist** = закрытый список разрешённых имён.

## Где лежат

`skills_root()` выбирает первую существующую папку:

1. env `SECOND_BRAIN_SKILLS_ROOT` (если задан, используется без проверок);
2. `.agents/skills/` внутри пакета;
3. `.agents/skills/` в корне репозитория;
4. `.agents/skills/` на уровень выше корня.

Навык = `<root>/<имя>/SKILL.md`. Дополнительные файлы: `references/<файл>` или файл рядом с `SKILL.md`.

В пакете лежат 8 навыков:

| Навык | Тема |
|---|---|
| `agent-tool-discipline` | порядок вызова тулов, Wiki-first навигация |
| `pstack-principles` | принципы рассуждения для пайплайнов |
| `pstack-clean-code` | стиль технических текстов без воды |
| `second-brain-pkm` | методология заметок, Wiki, провенанс |
| `epistemic-temporal-memory` | даты, приоритеты, источники |
| `obsidian-markdown` | синтаксис Obsidian Flavored Markdown |
| `obsidian-bases` | файлы `.base` |
| `json-canvas` | файлы `.canvas` |

## Allowlist

`SECOND_BRAIN_SKILLS_ALLOWLIST` содержит ровно эти 8 имён. Всё остальное игнорируется:

- `discover_skills` пропускает папки, чьё `name` не в списке;
- `load_skill` бросает `FileNotFoundError` для чужого имени;
- `with_skills` молча пропускает такие имена.

Имя берётся из frontmatter, при его отсутствии из имени папки. Список зашит в код: чтобы добавить навык, его имя нужно внести в `skills.py`.

## Каталог в промпте

`skills_catalog_block()` строит блок `## Available agent skills`: по строке на навык (`name` и описание до 180 символов) и подсказку вызывать `list_skills` / `load_skill` перед записью markdown, bases или canvas.

Блок добавляется в двух местах `harness.py`: к промпту по умолчанию и в `run_agent_loop`, если в системном промпте ещё нет строки `Available agent skills`.

## Тулы

| Тул | Поведение |
|---|---|
| `list_skills` | строки `name<TAB>description`; без навыков возвращает заглушку |
| `load_skill(name, ref="")` | тело `SKILL.md` без frontmatter; с `ref` читает `references/<ref>` или `<ref>` внутри папки навыка; выход за папку даёт `PermissionError` |

Ответ `load_skill` обрезается до 24000 символов с пометкой `[skill truncated]`. Ошибки тул возвращает строкой `TOOL_ERROR ...`. Оба тула включены в списки тулов пайплайнов (`config.py`, секция `pipelines` в YAML).

## Preload

`with_skills(system, names, max_chars=12000)` дописывает после `---` тела навыков из списка `names`. Элемент списка: имя или пара `(имя, ref)`. Бюджет символов делится между навыками по порядку; при остатке 200 и меньше цикл останавливается. Недоступные навыки пропускаются без ошибки.

| Константа | Навыки | Где используется |
|---|---|---|
| `WRITE_PRELOAD_DEFAULT` | `obsidian-markdown`, `pstack-clean-code`, `epistemic-temporal-memory`, `second-brain-pkm` | wiki write, thought write, curate write |
| `PLANNER_PRELOAD_DEFAULT` | `agent-tool-discipline`, `pstack-principles`, `epistemic-temporal-memory`, `second-brain-pkm` | hybrid-планировщик, curate (стадия prep) |
| `DECIDE_PRELOAD_DEFAULT` | `agent-tool-discipline`, `pstack-principles`, `second-brain-pkm` | `curate-decide` |
| `SUBAGENT_PRELOAD_DEFAULT` | `agent-tool-discipline`, `pstack-principles` | делегат на роли `tools` (лимит 6000 символов) |
| `HUBS_PRELOAD` | `obsidian-bases`, `json-canvas` | в коде не найдено использований |

`family-review` задаёт список прямо в вызове: `obsidian-markdown`, `epistemic-temporal-memory`, `second-brain-pkm` для лечения заметки и `json-canvas` для canvas.

## Как добавить навык

1. Создайте `.agents/skills/<имя>/SKILL.md` с frontmatter:

```text
---
name: <имя>
description: <одна строка, до 180 символов видно в каталоге>
---
```

2. Длинные справки положите в `references/` и открывайте через `load_skill(name, ref=...)`.
3. Добавьте `<имя>` в `SECOND_BRAIN_SKILLS_ALLOWLIST` в `skills.py`.
4. Если навык нужен всегда, включите его в нужную `*_PRELOAD_DEFAULT` или в явный список вызова `with_skills`. Иначе агент возьмёт его сам по каталогу.

## Related

- [harness.md](harness.md) - сборка system prompt и тулов
- [architecture.md](architecture.md) - пайплайны, где используются preload
- [model-broker.md](model-broker.md) - делегат на роль `tools`
