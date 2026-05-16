from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agents.jury.config import JuryConfig, load_config
from agents.jury.graph import build_note_graph
from agents.jury.heuristics import collect_review_candidates, evaluate_graph_heuristic
from agents.jury.llm_evaluate import evaluate_with_llm


LOGGER = logging.getLogger(__name__)


def _render_markdown(report: dict[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        "# Jury Report",
        "",
        f"- run_id: `{report['run_id']}`",
        f"- mode: {summary.get('mode', 'unknown')}",
        f"- total_notes: {summary['total_notes']}",
        f"- candidates_reviewed: {summary.get('candidates_reviewed', 0)}",
        f"- rag_probe_hits: {summary.get('rag_probe_hits', 0)}",
        f"- rag_index_catalog: {summary.get('rag_index_catalog', 0)}",
        f"- orphans: {summary['orphans']}",
        f"- stale: {summary['stale']}",
        f"- duplicates: {summary['duplicates']}",
        f"- actions: {summary['actions']}",
        "",
        "## Content findings",
    ]
    findings = report.get("findings", [])
    if not findings:
        lines.append("- none")
    else:
        for item in findings[:50]:
            lines.append(
                f"- `{item.get('path')}` — {item.get('verdict')} / "
                f"{item.get('content_quality')} / {item.get('atomicity')}: {item.get('summary', '')}"
            )
    lines.extend(["", "## Proposed actions"])
    for item in report.get("actions", []):
        lines.append(f"- `{item['action']}` — `{item['path']}` ({item['reason']})")
    if not report.get("actions"):
        lines.append("- no actions")
    return "\n".join(lines).rstrip() + "\n"


def _write_report(config: JuryConfig, report: dict[str, Any]) -> Path:
    config.output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    base_name = f"jury-report-{stamp}"
    json_path = config.output_dir / f"{base_name}.json"
    md_path = config.output_dir / f"{base_name}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(_render_markdown(report), encoding="utf-8")
    return json_path


def run_evaluate(config: JuryConfig | None = None) -> Path:
    cfg = config or load_config()
    graph = build_note_graph(cfg.vault_dirs)
    candidates, rag_stats = collect_review_candidates(graph, cfg)
    run_id = datetime.now(timezone.utc).isoformat()

    if cfg.use_llm and candidates:
        try:
            scored = evaluate_with_llm(graph, candidates, cfg)
            scored["summary"]["rag_probe_hits"] = rag_stats.get("probe_hits", 0)
            scored["summary"]["rag_index_catalog"] = rag_stats.get("index_catalog", 0)
            scored["summary"]["rag_queries_run"] = rag_stats.get("queries_run", 0)
        except Exception as exc:
            LOGGER.exception("Jury LLM evaluation failed: %s", exc)
            if not cfg.fallback_to_heuristics:
                raise
            scored = evaluate_graph_heuristic(graph, cfg)
    elif cfg.use_llm and not candidates:
        scored = {
            "summary": {
                "orphans": 0,
                "stale": 0,
                "duplicates": 0,
                "total_notes": len(graph.notes),
                "actions": 0,
                "mode": "llm",
                "candidates_reviewed": 0,
                "rag_probe_hits": rag_stats.get("probe_hits", 0),
                "rag_index_catalog": rag_stats.get("index_catalog", 0),
                "rag_queries_run": rag_stats.get("queries_run", 0),
            },
            "findings": [],
            "actions": [],
        }
    else:
        scored = evaluate_graph_heuristic(graph, cfg)

    report: dict[str, Any] = {
        "run_id": run_id,
        "summary": scored["summary"],
        "findings": scored.get("findings", []),
        "actions": scored.get("actions", []),
    }
    return _write_report(cfg, report)
