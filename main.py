from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from dotenv import load_dotenv

from agents.cleaner.executor import run_execute
from agents.jury.ingest import run_evaluate
from agents.secondbrain.config import load_config as load_secondbrain_config
from agents.secondbrain.ingest import run_ingest
from agents.system.ingest import run_scan
from agents.wiki_engineer.ingest import run_refactor
from orchestrator.pipeline import run_autonomous_cycle, run_health_check
from rag.indexer import index_vault
from rag.retriever import retrieve_context
from shared.incoming_convert import convert_incoming
from shared.logging_config import setup_logging
from shared.workspace import agent_log_dir


LOGGER = logging.getLogger(__name__)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local agents for Second Brain.")
    parser.add_argument(
        "--agent",
        required=True,
        choices=("secondbrain", "system", "wiki-engineer", "rag", "jury", "cleaner", "pipeline"),
    )
    parser.add_argument("--mode", required=False)
    parser.add_argument("--file", required=False, help="Specific file path for secondbrain ingest.")
    parser.add_argument(
        "--with-prepare",
        action="store_true",
        help="Convert files from raw\\incoming before secondbrain ingest.",
    )
    parser.add_argument("--query", required=False, help="Query text for RAG retrieval.")
    parser.add_argument("--top-k", type=int, required=False, help="Number of RAG chunks to return.")
    parser.add_argument("--reindex", action="store_true", help="Reset and rebuild the RAG index.")
    parser.add_argument("--report", required=False, help="Path to jury report JSON for cleaner.")
    parser.add_argument("--dry-run", action="store_true", help="Enable dry-run mode for cleaner/pipeline.")
    return parser.parse_args()


def validate_args(args: argparse.Namespace) -> tuple[str, str]:
    if args.agent == "secondbrain":
        mode = args.mode or "ingest"
        if mode not in {"ingest", "prepare"}:
            raise ValueError("Agent 'secondbrain' supports --mode ingest or --mode prepare.")
        if mode == "prepare" and args.file:
            raise ValueError("--file is not supported for --agent secondbrain --mode prepare.")
        return args.agent, mode

    if args.file and args.agent != "secondbrain":
        raise ValueError("--file is only allowed for --agent secondbrain.")
    if args.with_prepare and (args.agent != "secondbrain" or args.mode not in {None, "ingest"}):
        raise ValueError("--with-prepare is only allowed for --agent secondbrain --mode ingest.")

    if args.agent == "system":
        mode = args.mode or "scan"
        if mode != "scan":
            raise ValueError("Agent 'system' supports only --mode scan.")
        return args.agent, mode

    if args.agent == "wiki-engineer":
        mode = args.mode or "refactor"
        if mode != "refactor":
            raise ValueError("Agent 'wiki-engineer' supports only --mode refactor.")
        return args.agent, mode

    if args.agent == "rag":
        mode = args.mode or "query"
        if mode not in {"index", "query"}:
            raise ValueError("Agent 'rag' supports only --mode index or --mode query.")
        if mode == "query" and not args.query:
            raise ValueError("--query is required for --agent rag --mode query.")
        return args.agent, mode

    if args.agent == "pipeline":
        mode = args.mode or "run"
        if mode not in {"run", "health-check"}:
            raise ValueError("Agent 'pipeline' supports --mode run or --mode health-check.")
        return args.agent, mode

    if args.agent == "jury":
        mode = args.mode or "evaluate"
        if mode != "evaluate":
            raise ValueError("Agent 'jury' supports only --mode evaluate.")
        return args.agent, mode

    if args.agent == "cleaner":
        mode = args.mode or "execute"
        if mode != "execute":
            raise ValueError("Agent 'cleaner' supports only --mode execute.")
        return args.agent, mode

    return args.agent, mode


def main() -> int:
    project_root = Path(__file__).resolve().parent
    load_dotenv(project_root / ".env")
    log_dir = agent_log_dir()
    setup_logging(log_dir)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    try:
        args = parse_args()
        agent, mode = validate_args(args)
    except ValueError as exc:
        LOGGER.error(str(exc))
        print(f"Argument error: {exc}", file=sys.stderr)
        return 2

    try:
        if agent == "secondbrain" and mode == "prepare":
            cfg = load_secondbrain_config()
            converted = convert_incoming(cfg)
            print(f"SecondBrain incoming converted files: {converted}")
            return 0

        if agent == "secondbrain" and mode == "ingest":
            cfg = load_secondbrain_config()
            if args.with_prepare:
                converted = convert_incoming(cfg)
                print(f"SecondBrain incoming converted files: {converted}")
            target_file = Path(args.file).expanduser() if args.file else None
            processed = run_ingest(file_path=target_file, config=cfg)
            print(f"SecondBrain processed files: {processed}")
            return 0

        if agent == "system" and mode == "scan":
            produced = run_scan()
            if isinstance(produced, dict):
                notes = produced.get("notes_written", 0)
                files = produced.get("files_scanned", 0)
                print(f"System scan notes: {notes}; files scanned: {files}")
            else:
                print(f"System produced notes: {produced}")
            return 0

        if agent == "wiki-engineer" and mode == "refactor":
            changed = run_refactor()
            print(f"Wiki Engineer changed or reviewed items: {changed}")
            return 0

        if agent == "rag" and mode == "index":
            indexed = index_vault(reset=args.reindex)
            print(f"Smart Connections indexed sources: {indexed}")
            return 0

        if agent == "rag" and mode == "query":
            results = retrieve_context(args.query, top_k=args.top_k)
            for index, item in enumerate(results, start=1):
                print(f"\n[{index}] {item.note_title} | {item.source_path}")
                if item.headings_path:
                    print(f"Headings: {item.headings_path}")
                if item.distance is not None:
                    print(f"Distance: {item.distance:.4f}")
                print(item.text)
            return 0

        if agent == "pipeline" and mode == "run":
            state = run_autonomous_cycle(log_dir=log_dir, reindex=args.reindex)
            print(f"Pipeline stages: {len(state['stages'])}")
            return 0

        if agent == "pipeline" and mode == "health-check":
            state = run_health_check(log_dir=log_dir, dry_run=args.dry_run)
            print(f"Health-check report: {state['jury_report']}")
            return 0

        if agent == "jury" and mode == "evaluate":
            report_path = run_evaluate()
            print(f"Jury report created: {report_path}")
            return 0

        if agent == "cleaner" and mode == "execute":
            report_path = Path(args.report).expanduser() if args.report else None
            result = run_execute(report_path=report_path, dry_run=args.dry_run)
            print(f"Cleaner audit: {result['audit_path']}")
            return 0
    except Exception as exc:
        LOGGER.exception("Agent execution failed: %s", exc)
        print(f"Execution error: {exc}", file=sys.stderr)
        return 1

    print("Unsupported agent or mode combination.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
