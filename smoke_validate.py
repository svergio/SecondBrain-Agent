from __future__ import annotations

import argparse
import sys

from rag.retriever import retrieve_context
from shared.vault_metrics import collect_vault_metrics


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Smoke validation for SecondBrain-Agent.")
    parser.add_argument("--query", default="", help="Optional RAG query to validate retrieval.")
    parser.add_argument("--top-k", type=int, default=3)
    parser.add_argument("--skip-rag", action="store_true")
    return parser.parse_args()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args()
    metrics = collect_vault_metrics()
    print(f"notes={metrics.note_count}")
    print(f"orphans={metrics.orphan_count}")
    print(f"average_links_per_note={metrics.average_links_per_note:.2f}")
    print(f"duplicate_titles={metrics.duplicate_title_count}")

    if args.skip_rag:
        return 0
    if not args.query:
        print("rag=skipped (pass --query to validate retrieval)")
        return 0

    results = retrieve_context(args.query, top_k=args.top_k)
    print(f"rag_results={len(results)}")
    for index, item in enumerate(results, start=1):
        print(f"{index}. {item.note_title} | {item.source_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
