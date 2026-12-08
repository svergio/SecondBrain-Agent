# Configuration

Environment variables (also loadable from repo `.env` via CLI):

## MainW / models

| Variable | Default / notes |
|---|---|
| `OMLX_BASE_URL` | MainW OpenAI `/v1` base |
| `OMLX_BASE_URL_FALLBACK` | Optional fallback URL |
| `LOCAL_DECISION_MODEL` | `qwen4-35b-iq2` |
| `LOCAL_TOOLS_MODEL` | `inkling-2-mini` |
| `LOCAL_VISION_MODEL` / `LOCAL_VLM_MODEL` | `qwen25-vl-7b` |
| `LOCAL_VISION_VALIDATOR_MODEL` | `qwen4-35b-iq2` |

## Vault / Obsidian

| Variable | Notes |
|---|---|
| `SECOND_BRAIN_VAULT_ROOT` | Absolute vault path |
| `OBSIDIAN_API_URL` | Local REST base |
| `OBSIDIAN_API_KEY` | Plugin key |
| `VAULT_RAG_DB` | SQLite path for hybrid index |
| `VAULT_RAG_EMBED_BACKEND` | `st` \| `omlx` \| `auto` |
| `VAULT_RAG_EMBED_MODEL` | MiniLM by default |

## Harness / hybrid

| Variable | Notes |
|---|---|
| `HEADROOM_OFFLINE` | `1` disables Headroom compress |
| `HYBRID_MAX_CYCLES` | Planner loop cap |
| `HYBRID_MAX_FILES` / `HYBRID_MAX_ITEMS` | Batch sizes |
| `HYBRID_PLANNER_AGENT_STEPS` | Planner agent-loop steps |
| `SECOND_BRAIN_INCOMING_CONVERT` | `1` = auto convert at curate/hybrid start |
| `JEV_ENABLED` | `1` enables TypeSafe JEV gate on wiki |

## Incoming PDF/DOCX

| Variable | Default | Notes |
|---|---|---|
| `INCOMING_PDF_USE_VLM` | `1` | VLM fallback when text weak |
| `INCOMING_PDF_FORCE_VLM` | `0` | Skip pymupdf4llm |
| `INCOMING_PDF_VISION_MIN_CHARS` | `50` | Per-page strength threshold |
| `INCOMING_PDF_VISION_MODEL` | MainW VL id | Override vision model |
| `INCOMING_PDF_WRITE_IMAGES` | `0` | Dump page images under `Raw/.incoming_pdf_images/` |
| `INCOMING_PDF_PAGE_CHUNKS` | `0` | pymupdf4llm page_chunks |

See `.env.example` for a starter set.
