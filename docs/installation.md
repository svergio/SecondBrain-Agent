# Installation

## Python

Python 3.11+ recommended.

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Core deps: LangGraph / LangChain OpenAI client, httpx, sentence-transformers, headroom-ai, python-docx, pymupdf, pymupdf4llm.

## MainW / llama-swap

Point `OMLX_BASE_URL` at an OpenAI-compatible endpoint that can load:

- `qwen4-35b-iq2`
- `inkling-2-mini`
- `qwen25-vl-7b`

Optional: `OMLX_BASE_URL_FALLBACK` for ngrok belt-and-suspenders.

## Obsidian

1. Install **Local REST API** plugin; enable HTTPS or HTTP as you prefer.
2. Set `OBSIDIAN_API_URL` and `OBSIDIAN_API_KEY` in `.env`.
3. Open the vault that matches `SECOND_BRAIN_VAULT_ROOT`.

## Verify

```bash
python scripts/second_brainctl.py status
PYTHONPATH=. python -c "from second_brain.pipelines.incoming_convert import convert_incoming; print('ok')"
```

Unit tests (from repo root, with venv):

```bash
PYTHONPATH=. pytest second_brain/tests/test_incoming_convert.py second_brain/tests/test_agent_pipelines.py -q
```
