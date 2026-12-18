# Vault RAG

Гибридный поиск по vault: `second_brain.vault_rag` (+ `vault_rag_faiss`). Агенту доступен как тул `vault_rag`.

Словарь: **chunk** = кусок заметки с заголовком секции; **FTS-список** = ранжирование SQLite FTS5; **vec-список** = ранжирование по косинусу эмбеддингов; **RRF** = Reciprocal Rank Fusion двух списков.

## Корпус

`iter_corpus` обходит vault по allowlist:

| Источник | Правило |
|---|---|
| Тематические разделы (`vault.families`) | `*.md` рекурсивно; файлы с `_` в начале пропускаются, кроме `_HOME.md`; скрытые пути пропускаются |
| `Wiki/` | `*.md` рекурсивно; `_machine/` и файлы с `_` в начале пропускаются, включая `Wiki/_HOME.md` |
| `Raw/*.md` | только плоский уровень, файлы с `_` пропускаются |
| `Raw/_machine/raw-index.md` | добавляется явно |
| `Raw/_machine/distilled/` | `*.md` рекурсивно, файлы с `_` пропускаются |

## Индекс

Хранилище: SQLite (WAL). Путь: `VAULT_RAG_DB`, по умолчанию `data/vault-rag.db` в корне репозитория.

- `documents` (путь, sha1, mtime), `chunks` (путь, индекс, заголовок, текст), `embeddings` (float32 BLOB, dim, модель), `meta`.
- `chunks_fts` = внешний FTS5 по `chunks.text`, синхронизируется триггерами.

`chunk_markdown` режет текст по заголовкам `#`..`######`. Секция до 3200 символов остаётся одним chunk. Длиннее: окна по 3200 с перекрытием 400, разрез по пустой строке, если она дальше трети окна.

`upsert_path` пропускает файл с тем же sha1 (если не `force`). Иначе удаляет старые chunks, считает эмбеддинги пакетом и пишет заново. Тулы записи (`obsidian_put` и аналоги) вызывают `upsert_path(force=True)` best-effort, ошибки глотаются.

## Эмбеддинги

`embed_backend()`: env `VAULT_RAG_EMBED_BACKEND`, иначе `models.embeddings.backend`, иначе `st`.

| Backend | Что делает |
|---|---|
| `st` (default) | sentence-transformers, нормализованные векторы |
| `omlx` | `POST {base}/embeddings`; ошибка пробрасывается |
| `auto` | сначала `omlx`, при ошибке `st` |

Другое значение (в том числе `openai`) отдельной ветки не имеет и идёт по пути `st`. Если имя модели без `/` и без `MiniLM`, для `st` подставляется `sentence-transformers/all-MiniLM-L6-v2`. Модель по умолчанию: `models.embeddings.model` или `VAULT_RAG_EMBED_MODEL`. В таблицу пишется `st:<имя>` или `omlx:<имя>`.

## Поиск и слияние

`search(vault, query, k)`: `k` ограничен 1..20. Два канала работают всегда оба:

1. FTS: до 12 токенов запроса (длина больше 1, латиница и кириллица) через `OR`, `ORDER BY rank`, `fetch_n * 3` строк.
2. Vector: эмбеддинг запроса, затем top `fetch_n * 3` по косинусу; порог score больше 0.15. Если эмбеддинг запроса упал, vec-список пуст, остаётся FTS.

Слияние по рангам, не по весам: `_rrf([fts_ids, vec_ids], k=60)`, вклад chunk = `1 / (60 + позиция + 1)` в каждом списке, вклады суммируются. Chunk из обоих списков поднимается выше. Режима "сначала лексика, плотный как запасной" в коде нет.

В ответе: `path`, `heading`, `chunk_index`, `snippet` (до 500 символов), `score` (RRF), `source` (`fts`, `vec` или `fts+vec`). `fetch_n` = `k`, либо `2k`, когда включён Decisions-реранк.

## Векторный индекс

| Режим | Поведение |
|---|---|
| `bruteforce` (default) | читает все эмбеддинги из SQLite и считает косинус в Python |
| `faiss_ivf` | `IndexIVFFlat` (inner product) по L2-нормализованным векторам; центроиды сферическим e-means (`NumpyEmeans`, 5 эпох) |

Выбор: `VAULT_RAG_VEC_INDEX` или `vault.rag.vec_index`. Файл индекса лежит рядом с БД: `*.faiss` и `*.faiss.meta.json`. `nlist` авто: корень из числа векторов в диапазоне 16..256 (явное значение зажато в 2..256). `nprobe` авто: не больше 32 и не больше `nlist`.

Откат на brute-force происходит, если: пакет `faiss` не установлен; индекс не найден или пуст и векторов меньше `faiss_min_vectors`; поиск по индексу бросил исключение. Если индекса нет, а векторов достаточно, он строится лениво при первом поиске.

Индекс пересобирается в конце `reindex` и командой `vault-rag-rebuild-vec`. `upsert_path` FAISS-индекс не трогает: новые chunks видны в нём только после пересборки. Устаревшие id из индекса при выдаче отбрасываются, если chunk уже удалён.

## Decisions-реранк

`decisions_rerank_rag_hits` работает, если `DECISIONS_RERANK` / `decisions.rerank_enabled` включён (default `true`), Decisions доступен и не вытеснит рабочую модель. Первые 16 кандидатов получают оценку 0..3, итоговый `score` = RRF + 0.5 * оценка. Оценка 0 отбрасывается, если не все нули. Сортировка по оценке, затем по score; остаётся `k`. При ошибке Decisions возвращается `hits[:k]`.

Наблюдение: если реранк включён, но Decisions недоступен или занят, функция возвращает список как есть, то есть до `2k` хитов.

## Точки входа

| Вход | Что делает |
|---|---|
| `second_brainctl.py vault-rag-reindex` | `reindex`: `--force`, `--max-files`; удаляет из индекса документы, которых нет среди просмотренных файлов (при `--max-files` это и все файлы за лимитом) |
| `vault-rag-rebuild-vec` | пересборка FAISS (только при `faiss_ivf`) |
| `vault-rag-search --q ... --k` | `search` |
| `vault-rag-status` | `status`: БД, backend, модель, число документов/chunks/эмбеддингов, состояние FAISS |
| MCP `vault_rag_search` / `reindex` / `status` | обёртки над теми же функциями |

## Конфиг

| Ключ | Назначение |
|---|---|
| `VAULT_RAG_DB` | путь к SQLite |
| `VAULT_RAG_EMBED_BACKEND`, `VAULT_RAG_EMBED_MODEL` | backend и модель эмбеддингов |
| `VAULT_RAG_EMBED_URL`, `OMLX_LOCAL_URL` | база для `omlx`-эмбеддингов |
| `VAULT_RAG_EMBED_API_KEY`, `OMLX_LOCAL_API_KEY` | ключ для `omlx` |
| `VAULT_RAG_VEC_INDEX` / `vault.rag.vec_index` | `bruteforce` или `faiss_ivf` |
| `VAULT_RAG_FAISS_NLIST` / `vault.rag.faiss_nlist` | число ячеек IVF, 0 = авто |
| `VAULT_RAG_FAISS_NPROBE` / `vault.rag.faiss_nprobe` | число проверяемых ячеек, 0 = авто |
| `VAULT_RAG_FAISS_MIN_VECTORS` / `vault.rag.faiss_min_vectors` | минимум векторов для IVF, default 512 |
| `DECISIONS_RERANK` / `decisions.rerank_enabled` | Decisions-реранк |

## Related

- [architecture.md](architecture.md) - слои и поиск в общей схеме
- [configuration.md](configuration.md) - env и YAML
- [wiki-navigation.md](wiki-navigation.md) - навигация по Wiki без RAG
