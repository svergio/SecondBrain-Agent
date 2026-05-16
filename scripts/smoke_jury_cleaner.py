from __future__ import annotations

import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agents.cleaner.config import CleanerConfig
from agents.cleaner.executor import run_execute
from agents.jury.config import JuryConfig
from agents.jury.ingest import run_evaluate
from shared.rag_context import load_rag_context_options


def _write_note(path: Path, title: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        (
            "---\n"
            f"title: {title}\n"
            "tags:\n"
            "  - smoke\n"
            "---\n\n"
            f"{body}\n"
        ),
        encoding="utf-8",
    )


def _set_mtime(path: Path, days_ago: int) -> None:
    ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).timestamp()
    path.touch()
    import os as os_mod

    os_mod.utime(path, (ts, ts))


def main() -> int:
    use_llm = os.getenv("SMOKE_JURY_CLEANER_LLM", "0").strip().lower() in {"1", "true", "yes"}
    from shared.workspace import agent_log_dir, repo_root, rules_path as agent_rules_path

    root = agent_log_dir() / "jury-cleaner-smoke"
    if root.exists():
        shutil.rmtree(root)
    (root / "vault/wiki").mkdir(parents=True, exist_ok=True)
    (root / "vault/MOCs").mkdir(parents=True, exist_ok=True)
    (root / "vault/Projects").mkdir(parents=True, exist_ok=True)
    (root / "vault/System").mkdir(parents=True, exist_ok=True)
    (root / "vault/Research").mkdir(parents=True, exist_ok=True)
    (root / "raw").mkdir(parents=True, exist_ok=True)
    (root / "reports").mkdir(parents=True, exist_ok=True)

    for idx in range(1, 6):
        _write_note(
            root / "vault/wiki" / f"orphan-{idx}.md",
            f"Orphan {idx}",
            "Короткая заметка без wikilinks и без полезной структуры.",
        )

    stale_a = root / "vault/wiki" / "stale-a.md"
    stale_b = root / "vault/Research" / "stale-b.md"
    _write_note(stale_a, "Stale A", "Устаревший черновик без актуальных фактов.")
    _write_note(stale_b, "Stale B", "Старая заметка с [[live-note]].")
    _set_mtime(stale_a, 400)
    _set_mtime(stale_b, 400)

    _write_note(root / "vault/wiki" / "dup-1.md", "Duplicate Topic", "Версия 1.")
    _write_note(root / "vault/wiki" / "dup-2.md", "Duplicate Topic", "Версия 2.")
    _write_note(root / "vault/wiki" / "live-note.md", "Live Note", "Ссылка на [[orphan-1]].")

    rules = agent_rules_path("AGENT_RULES_Jury.md")
    cleaner_rules = agent_rules_path("AGENT_RULES_Cleaner.md")
    rag_off = load_rag_context_options({"rag_context_enabled": False})
    jury_cfg = JuryConfig(
        vault_dirs=(
            root / "vault/wiki",
            root / "vault/MOCs",
            root / "vault/Projects",
            root / "vault/System",
            root / "vault/Research",
        ),
        output_dir=root / "reports",
        rules_path=rules,
        ollama_model="deepseek-r1:14b",
        ollama_host="http://localhost:11434",
        llm_provider="ollama",
        temperature=0.1,
        stale_days=180,
        orphan_threshold=0.8,
        max_actions_per_run=100,
        max_candidates_per_run=100,
        max_notes_per_llm_batch=8,
        max_note_body_chars=6000,
        use_llm=use_llm,
        fallback_to_heuristics=True,
        rag_enabled=False,
        rag_config_path=None,
        rag_probe_queries=(),
        rag_top_k_per_query=6,
        rag_probe_distance_max=0.55,
        rag_index_full_pass=False,
        rag_full_pass_max_notes=0,
        rag_context=rag_off,
    )
    report_path = run_evaluate(jury_cfg)
    report_data = json.loads(report_path.read_text(encoding="utf-8"))
    print(f"jury_report={report_path}")
    print(f"jury_mode={report_data.get('summary', {}).get('mode')}")
    print(f"jury_findings={len(report_data.get('findings', []))}")
    print(f"jury_actions={len(report_data.get('actions', []))}")

    cleaner_cfg = CleanerConfig(
        raw_dir=root / "raw",
        jury_reports_dir=root / "reports",
        archive_root=root / "vault/Archive",
        allowed_roots=(
            root / "vault/wiki",
            root / "vault/MOCs",
            root / "vault/Projects",
            root / "vault/System",
            root / "vault/Research",
        ),
        blocked_roots=(),
        log_dir=root / "logs",
        rules_path=cleaner_rules,
        ollama_model="deepseek-r1:14b",
        ollama_host="http://localhost:11434",
        llm_provider="ollama",
        temperature=0.05,
        max_actions_per_llm_batch=6,
        max_note_body_chars=8000,
        use_llm=use_llm,
        passthrough_without_llm=True,
        rag_context=rag_off,
    )
    dry_run_result = run_execute(report_path=report_path, dry_run=True, config=cleaner_cfg)
    real_result = run_execute(report_path=report_path, dry_run=False, config=cleaner_cfg)
    print(f"cleaner_dry_run_results={len(dry_run_result['results'])}")
    print(f"cleaner_execute_results={len(real_result['results'])}")
    print(f"cleaner_audit={real_result['audit_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
