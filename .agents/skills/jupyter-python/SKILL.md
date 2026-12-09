---
name: jupyter-python
description: Use when exact Python calculations, algorithm/regex verification, scientific/wave/ML math checks, or short script prototypes are needed before writing results into vault notes. Prefer jupyter_exec over mental arithmetic.
---

# Jupyter Python Compute

## When this applies

The agent needs reproducible Python execution: formulas, regex checks, numerical verification, small ETL snippets, or algorithm prototypes before synthesizing a vault note.

## Tool

`jupyter_exec(code="...", timeout_sec=30)` runs code in the live Jupyter MCP kernel (`127.0.0.1:4040/mcp`) with a local `python -c` fallback when the container is offline.

## Workflow

1. Keep snippets short and self-contained; print final results explicitly.
2. Prefer stdlib + already-available scientific stack; avoid interactive plots unless writing files.
3. Capture exact numbers/strings in the printed output and cite them in the note/dossier.
4. For tabular SQL work, prefer `duckdb_query` (see `duckdb-analytics` skill).

## Safety

- Do not execute destructive shell deletes or touch `Важно/`.
- Cap runtime with `timeout_sec`; break long jobs into smaller cells.
- Avoid holding a DuckDB write lock while the DuckDB MCP tool also writes the same DB file.

## Anti-patterns

- Hand-waving floating-point or regex results in prose.
- Pasting multi-thousand-line scripts into a single `jupyter_exec` call.
- Using Jupyter as a substitute for vault RAG / web research.
