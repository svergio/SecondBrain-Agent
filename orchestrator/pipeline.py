from __future__ import annotations

import json
import logging
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from agents.cleaner.executor import run_execute
from agents.jury.ingest import run_evaluate
from agents.secondbrain.ingest import run_ingest
from agents.system.ingest import run_scan
from agents.wiki_engineer.ingest import run_refactor
from rag.config import load_config as load_rag_config
from rag.smart_connections.sync import ensure_index_ready, take_snapshot, wait_for_reindex


LOGGER = logging.getLogger(__name__)


def _run_stage(name: str, func: Callable[[], Any]) -> dict[str, object]:
    started = datetime.now(timezone.utc)
    try:
        result = func()
        status = "ok"
        error = ""
    except Exception as exc:
        LOGGER.exception("Pipeline stage failed: %s", name)
        result = {"error": str(exc)}
        status = "failed"
        error = str(exc)
    if is_dataclass(result):
        result = asdict(result)
    finished = datetime.now(timezone.utc)
    return {
        "name": name,
        "status": status,
        "result": result,
        "error": error,
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
    }


def run_autonomous_cycle(*, log_dir: Path, reindex: bool = True) -> dict[str, object]:
    log_dir.mkdir(parents=True, exist_ok=True)
    rag_cfg = load_rag_config()
    rag_baseline = take_snapshot(rag_cfg)
    stages = [
        _run_stage("system_scan", lambda: run_scan()),
        _run_stage("secondbrain_ingest", lambda: run_ingest()),
        _run_stage("secondbrain_research_ingest", lambda: run_ingest(research_only=True)),
        _run_stage("wiki_engineer_refactor", lambda: run_refactor()),
        _run_stage(
            "smart_connections_sync",
            lambda: wait_for_reindex(rag_cfg, baseline=rag_baseline) if reindex else ensure_index_ready(rag_cfg),
        ),
    ]
    state = {
        "started_by": "autonomous_pipeline",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "stages": stages,
    }
    state_path = log_dir / "run-state.json"
    history_path = log_dir / f"run-state-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.json"
    payload = json.dumps(state, ensure_ascii=False, indent=2)
    state_path.write_text(payload + "\n", encoding="utf-8")
    history_path.write_text(payload + "\n", encoding="utf-8")
    return state


def run_health_check(*, log_dir: Path, dry_run: bool = False) -> dict[str, object]:
    log_dir.mkdir(parents=True, exist_ok=True)
    jury_report_path = run_evaluate()
    cleaner_result = run_execute(report_path=jury_report_path, dry_run=dry_run)
    state = {
        "started_by": "health_check_pipeline",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "jury_report": str(jury_report_path),
        "cleaner": cleaner_result,
    }
    state_path = log_dir / "health-check-state.json"
    history_path = log_dir / f"health-check-state-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.json"
    payload = json.dumps(state, ensure_ascii=False, indent=2)
    state_path.write_text(payload + "\n", encoding="utf-8")
    history_path.write_text(payload + "\n", encoding="utf-8")
    return state
