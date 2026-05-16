from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agents.secondbrain.config import load_config
from agents.secondbrain.ingest import process_file
from shared.logging_config import setup_logging
from shared.workspace import agent_log_dir


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Ingest one raw vault file with optional large model.")
    parser.add_argument("--file", required=True, help="Path to .md/.txt/.json in raw (or subpath).")
    parser.add_argument(
        "--model",
        default="",
        help="Ollama model tag (e.g. deepseek-r1:70b, qwen3.6:35b-a3b, research-assistant:latest).",
    )
    parser.add_argument("--max-chars", type=int, default=100_000, help="Max source chars sent to LLM.")
    parser.add_argument("--num-ctx", type=int, default=65536, help="Ollama num_ctx option.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_dotenv(PROJECT_ROOT / ".env")
    setup_logging(agent_log_dir())

    source = Path(args.file).expanduser().resolve()
    if not source.exists():
        print(f"File not found: {source}", file=sys.stderr)
        return 2

    cfg = load_config()
    model = args.model.strip() or cfg.ollama_model
    cfg = replace(
        cfg,
        ollama_model=model,
        max_chars_per_call=max(1_000, args.max_chars),
        ollama_options=(("num_ctx", max(4096, args.num_ctx)),),
    )
    text_len = len(source.read_text(encoding="utf-8", errors="replace"))
    print(f"Model: {cfg.ollama_model}")
    print(f"Source: {source} ({text_len} chars, limit {cfg.max_chars_per_call})")
    note_paths = process_file(source, cfg)
    print(f"Done: {len(note_paths)} notes")
    for note_path in note_paths:
        print(f"- {note_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
