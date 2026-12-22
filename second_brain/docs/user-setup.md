# Под свой сетап

Как перенести SecondBrain-Agent на другой vault, другой OpenAI-совместимый сервер и другие id моделей. Секреты и пути живут в `.env`. Поведение агента живёт в `config/second_brain.yaml`. Полный список ключей: [configuration.md](configuration.md).

Правило одно: не правьте код под чужие имена моделей и пути. Меняйте YAML и `.env`.

## 1. Скопируйте шаблоны

```bash
cp .env.example .env
cp config/second_brain.example.yaml config/second_brain.yaml
```

Оба файла в git не попадают. `SECOND_BRAIN_CONFIG` может указать другой YAML.

## 2. Провайдер

В `.env` задайте endpoint `/v1`:

```bash
LLM_BASE_URL=http://127.0.0.1:8080/v1
LLM_API_KEY=
```

`OMLX_BASE_URL` и `OMLX_API_KEY` читаются как те же значения.

Проверьте, какие id реально отдаёт сервер:

```bash
curl -sS "$LLM_BASE_URL/models"
```

В YAML подставьте эти id. Плейсхолдеры `your-decision-model` работать не будут.

| Роль | YAML | Зачем |
|---|---|---|
| `decision` | `models.decision` | План, decide, синтез заметки |
| `tools` | `models.tools` | Research и делегирование |
| `vision` | `models.vision` | Скрины и VLM |
| `stt` | `models.stt` | Расшифровка аудио |
| `decisions` | `models.decisions` | Классификатор, если сервер умеет `/v1/systemone` |

Одна chat-модель может стоять на `decision` и `tools`. Тогда выключите ротацию VRAM: см. шаг 4.

`models.planner_candidates` перечисляйте только id, которые есть в `/v1/models`. Мёртвый алиас останавливает `orchestrate-hybrid` на первой ротации.

## 3. Vault и Obsidian

1. Создайте пустой vault или укажите существующий.
2. В `.env` поставьте абсолютный путь в `SECOND_BRAIN_VAULT`.
3. По желанию поставьте [Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api) и включите `vault.obsidian.rest: true`.
4. Если REST включён, совместите `OBSIDIAN_HOST`, `OBSIDIAN_PORT` и `OBSIDIAN_PROTOCOL` с плагином и скопируйте ключ в `OBSIDIAN_API_KEY`.
5. Откройте в Obsidian тот же vault, что указан в `SECOND_BRAIN_VAULT`, если правите заметки руками.

При `vault.obsidian.rest: false` агент читает и пишет `.md` напрямую. Поиск идёт через `vault_rag` и `vault_grep`. Скилы `obsidian-markdown` остаются: они задают формат заметок.

Первый прогон на копии vault безопаснее, чем на единственном экземпляре.

## 4. Локальный сервер с одной GPU

Типичный случай: llama-swap или llama-server с `--kv-unified`.

В YAML:

```yaml
provider:
  swap_manage_vram: true

harness:
  headroom_model_limit: 200000   # равен -c / --ctx-size сервера

pipelines:
  chat_slots: 3                  # не больше, чем -np сервера
  chat_slot_max_chars: 80000
  chat_slot_kv_tokens: 0         # 0 = 85% от headroom_model_limit
```

Если сервер держит только одну модель в VRAM, роли `decision` и `tools` с разными id означают ротацию. `models.heavy` перечисляет id, после которых нужна длинная пауза.

`chat_slots` — потолок одновременных запросов одной модели. Реальное число режется суммой символов и бюджетом KV. Запрос, который ждёт бюджет, всё ещё может светиться на прокси как in-flight.

Если prefill на длинном промпте внезапно падает до десятков tok/s, сначала смотрите занятость GPU-памяти и размер KV, а не таймаут клиента. Slot watchdog снимает только слот без прогресса.

## 5. Облако или один endpoint без swap

```yaml
provider:
  swap_manage_vram: false
```

Все текстовые роли могут указывать на один id. Decisions выключите, если у провайдера нет `/v1/systemone`:

```yaml
decisions:
  enabled: false
```

SearXNG нужен только для `web_search`. Иначе уберите веб-тулы из YAML.

## 6. Проверка

```bash
python scripts/second_brainctl.py status
python scripts/second_brainctl.py curate-raw --max-files 5 --max-items 2
python scripts/second_brainctl.py orchestrate-hybrid --once
```

`status` должен увидеть vault, REST и `/models`. Маленький `curate-raw` проверяет research, decide и запись. После прогона:

```bash
python scripts/audit_curation_run.py --vault "$SECOND_BRAIN_VAULT" --since <UTC>
```

## Что не класть в репозиторий

- `.env`, `config/second_brain.yaml`
- абсолютные пути домашней машины
- реальные URL туннелей и ключи
- содержимое личного vault
