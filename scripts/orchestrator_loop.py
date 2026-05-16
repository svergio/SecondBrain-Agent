from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agents.secondbrain.config import load_config as load_secondbrain_config
from orchestrator.pipeline import run_autonomous_cycle, run_health_check
from shared.incoming_convert import convert_incoming
from shared.logging_config import setup_logging
from shared.paths import is_relative_to
from shared.workspace import agent_log_dir


LOGGER = logging.getLogger(__name__)


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return default


def _count_ingest_candidates(root: Path, cfg) -> int:
    if not root.exists():
        return 0
    count = 0
    for candidate in root.rglob("*"):
        if not candidate.is_file():
            continue
        if candidate.suffix.lower() not in cfg.file_extensions:
            continue
        if is_relative_to(candidate, cfg.processed_dir):
            continue
        if is_relative_to(candidate, cfg.incoming_dir):
            continue
        if is_relative_to(candidate, cfg.raw_dir / "system-scan"):
            continue
        if candidate.suffix.lower() == ".jsonl":
            continue
        count += 1
    return count


def _count_large_candidates(root: Path, cfg, threshold_chars: int) -> int:
    if threshold_chars <= 0:
        return 0
    if not root.exists():
        return 0
    count = 0
    for candidate in root.rglob("*"):
        if not candidate.is_file():
            continue
        if candidate.suffix.lower() not in cfg.file_extensions:
            continue
        if is_relative_to(candidate, cfg.processed_dir):
            continue
        if is_relative_to(candidate, cfg.incoming_dir):
            continue
        if is_relative_to(candidate, cfg.raw_dir / "system-scan"):
            continue
        if candidate.suffix.lower() == ".jsonl":
            continue
        try:
            if len(candidate.read_text(encoding="utf-8", errors="replace")) >= threshold_chars:
                count += 1
        except OSError:
            continue
    return count


def parse_args() -> argparse.Namespace:
    default_hours = _env_float("ORCHESTRATOR_LOOP_HOURS", 5.0)
    default_interval = _env_float("ORCHESTRATOR_LOOP_INTERVAL_MIN", 20.0)
    default_with_health_check = _env_bool("ORCHESTRATOR_LOOP_HEALTH_CHECK", True)
    default_health_check_execute = _env_bool("ORCHESTRATOR_LOOP_HEALTH_CHECK_EXECUTE", False)
    default_large_threshold = int(_env_float("ORCHESTRATOR_LOOP_LARGE_FILE_THRESHOLD", 50_000))

    parser = argparse.ArgumentParser(description="Loop SecondBrain pipeline for a wall-clock duration.")
    parser.add_argument("--hours", type=float, default=default_hours, help="Total runtime in hours.")
    parser.add_argument(
        "--interval-min",
        type=float,
        default=default_interval,
        help="Sleep between cycles (minutes).",
    )
    parser.add_argument(
        "--reindex",
        action="store_true",
        help="Pass reset=True to RAG index each cycle (heavy). Default: incremental only.",
    )
    parser.add_argument(
        "--with-health-check",
        action="store_true",
        dest="with_health_check",
        help="Run jury+cleaner after each main cycle.",
    )
    parser.add_argument(
        "--without-health-check",
        action="store_false",
        dest="with_health_check",
        help="Disable jury+cleaner after each main cycle.",
    )
    parser.add_argument(
        "--health-check-execute",
        action="store_true",
        default=default_health_check_execute,
        help="If set with health-check enabled, cleaner runs for real (moves files). Default is dry-run.",
    )
    parser.add_argument(
        "--large-file-threshold",
        type=int,
        default=max(0, default_large_threshold),
        help="Character threshold used for large-file heartbeat counters.",
    )
    parser.set_defaults(with_health_check=default_with_health_check)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_dotenv(PROJECT_ROOT / ".env")
    log_dir = agent_log_dir()
    setup_logging(log_dir)

    duration_sec = max(60.0, args.hours * 3600.0)
    interval_sec = max(30.0, args.interval_min * 60.0)
    deadline = time.monotonic() + duration_sec
    heartbeat_path = log_dir / "orchestrator-loop-heartbeat.json"

    cycle = 0
    total_research_processed = 0
    LOGGER.info(
        "Orchestrator loop start: hours=%s interval_min=%s reindex=%s with_health_check=%s",
        args.hours,
        args.interval_min,
        args.reindex,
        args.with_health_check,
    )

    while time.monotonic() < deadline:
        cycle += 1
        started = datetime.now(timezone.utc).isoformat()
        cfg = load_secondbrain_config()
        converted = 0
        research_dir = cfg.raw_dir / "research"
        research_pending_before = _count_ingest_candidates(research_dir, cfg)
        large_pending_before = _count_large_candidates(cfg.raw_dir, cfg, max(0, args.large_file_threshold))
        try:
            converted = convert_incoming(cfg)
        except Exception as exc:
            LOGGER.exception("convert_incoming failed: %s", exc)

        try:
            state = run_autonomous_cycle(log_dir=log_dir, reindex=args.reindex)
        except Exception as exc:
            LOGGER.exception("run_autonomous_cycle failed: %s", exc)
            state = {"error": str(exc)}

        health: dict | None = None
        if args.with_health_check:
            try:
                health = run_health_check(
                    log_dir=log_dir,
                    dry_run=not args.health_check_execute,
                )
            except Exception as exc:
                LOGGER.exception("run_health_check failed: %s", exc)
                health = {"error": str(exc)}

        research_pending_after = _count_ingest_candidates(research_dir, cfg)
        large_pending_after = _count_large_candidates(cfg.raw_dir, cfg, max(0, args.large_file_threshold))
        research_processed_estimate = max(0, research_pending_before - research_pending_after)
        total_research_processed += research_processed_estimate

        remaining = max(0.0, deadline - time.monotonic())
        heartbeat = {
            "cycle": cycle,
            "started_at": started,
            "converted_incoming": converted,
            "research_pending_before": research_pending_before,
            "research_pending_after": research_pending_after,
            "research_processed_estimate": research_processed_estimate,
            "research_processed_total_estimate": total_research_processed,
            "large_files_pending_before": large_pending_before,
            "large_files_pending_after": large_pending_after,
            "large_file_threshold_chars": max(0, args.large_file_threshold),
            "pipeline": state,
            "health_check": health,
            "with_health_check": bool(args.with_health_check),
            "remaining_sec": round(remaining, 1),
        }
        heartbeat_path.write_text(json.dumps(heartbeat, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        LOGGER.info(
            "Cycle %s done: incoming=%s research_processed=%s remaining_sec=%.0f",
            cycle,
            converted,
            research_processed_estimate,
            remaining,
        )

        if remaining <= 0:
            break
        sleep_for = min(interval_sec, remaining)
        time.sleep(sleep_for)

    LOGGER.info("Orchestrator loop finished after %s cycles.", cycle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
