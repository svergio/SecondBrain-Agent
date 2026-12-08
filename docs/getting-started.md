# Getting started

1. Install deps — see [installation.md](installation.md).
2. Copy `.env.example` → `.env` and set at least:
   - `OMLX_BASE_URL` (MainW OpenAI-compatible `/v1`)
   - `SECOND_BRAIN_VAULT_ROOT` (Obsidian vault path)
   - `OBSIDIAN_API_URL` / `OBSIDIAN_API_KEY`
3. Health check:

```bash
python scripts/second_brainctl.py status
```

4. Convert any PDF/DOCX waiting in `Raw/incoming/`:

```bash
python scripts/second_brainctl.py incoming-convert
```

5. Curate a small Raw batch:

```bash
python scripts/second_brainctl.py curate-raw --max-files 10 --max-items 3
```

6. One hybrid planner cycle:

```bash
python scripts/second_brainctl.py orchestrate-hybrid --once
```

## Common commands

| Command | Purpose |
|---|---|
| `status` / `monitor` | Locks, queues, MainW probe |
| `incoming-convert` | PDF/DOCX → Raw markdown |
| `curate-raw` | Decide + synthesize family notes |
| `vlm-ingest --path …` | Screenshot / image → Raw inbox |
| `thought-batch` / `thought-write` | Deep notes from Raw |
| `wiki-search` / `wiki-write` / `wiki-link` / `wiki-audit` | Wiki pipeline |
| `vault-rag-reindex` / `vault-rag-search` | Hybrid index |
| `orchestrate-hybrid` | Inkling plans one step per cycle |
| `orchestrate --apply` | Fixed ladder 0–16 |
| `promote` / `promote-queued` | High-confidence → `Promotion/` |

Pass `--vault-root /path` to override env. Use `--dry-run` where supported.
