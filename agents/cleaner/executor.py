from __future__ import annotations

import json
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agents.cleaner.audit import write_audit
from agents.cleaner.config import CleanerConfig, load_config
from agents.cleaner.llm_review import resolve_actions_with_llm
from shared.paths import is_relative_to, slugify


LOGGER = logging.getLogger(__name__)


def _unique_path(directory: Path, stem: str, suffix: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / f"{stem}{suffix}"
    if not candidate.exists():
        return candidate
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return directory / f"{stem}-{stamp}{suffix}"


def _latest_report_path(config: CleanerConfig) -> Path:
    reports = sorted(config.jury_reports_dir.glob("jury-report-*.json"))
    if not reports:
        raise FileNotFoundError(f"No jury reports found in {config.jury_reports_dir}")
    return reports[-1]


def _load_report(report_path: Path) -> dict[str, Any]:
    data = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Jury report must be a JSON object.")
    data.setdefault("actions", [])
    data.setdefault("findings", [])
    return data


def _path_allowed(path: Path, config: CleanerConfig) -> bool:
    in_allowed = any(is_relative_to(path, root) for root in config.allowed_roots)
    in_blocked = any(is_relative_to(path, root) for root in config.blocked_roots)
    return in_allowed and not in_blocked


def _move_to_raw(path: Path, config: CleanerConfig, dry_run: bool) -> str:
    target = _unique_path(config.raw_dir, slugify(path.stem), path.suffix)
    if not dry_run:
        shutil.move(str(path), str(target))
    return str(target)


def _move_to_archive(path: Path, config: CleanerConfig, dry_run: bool) -> str:
    stamp = datetime.now(timezone.utc)
    target_dir = config.archive_root / stamp.strftime("%Y") / stamp.strftime("%m")
    target = _unique_path(target_dir, path.stem, path.suffix)
    if not dry_run:
        shutil.move(str(path), str(target))
    return str(target)


def _delete(path: Path, reason: str, dry_run: bool) -> str:
    if "duplicate" not in reason.lower():
        raise ValueError("Delete action is allowed only for duplicate reasons.")
    if not dry_run:
        path.unlink(missing_ok=True)
    return "deleted"


def run_execute(
    *,
    report_path: Path | None = None,
    dry_run: bool = True,
    config: CleanerConfig | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    source_report = report_path or _latest_report_path(cfg)
    report = _load_report(source_report)
    jury_actions = report.get("actions", [])
    if not isinstance(jury_actions, list):
        raise ValueError("actions field must be an array.")

    decisions: list[dict[str, Any]] = []
    if cfg.use_llm and jury_actions:
        try:
            decisions = resolve_actions_with_llm(report, jury_actions, cfg)
        except Exception as exc:
            LOGGER.exception("Cleaner LLM review failed: %s", exc)
            if not cfg.passthrough_without_llm:
                raise
            decisions = [
                {
                    "path": str(item.get("path", "")),
                    "jury_action": str(item.get("action", "")),
                    "final_action": str(item.get("action", "")),
                    "execute": str(item.get("action", "")) in {"move_to_raw", "move_to_archive", "delete"},
                    "reason": "passthrough after llm failure",
                }
                for item in jury_actions
                if isinstance(item, dict)
            ]
    elif not cfg.use_llm:
        decisions = [
            {
                "path": str(item.get("path", "")),
                "jury_action": str(item.get("action", "")),
                "final_action": str(item.get("action", "")),
                "execute": str(item.get("action", "")) in {"move_to_raw", "move_to_archive", "delete"},
                "reason": "passthrough (use_llm=false)",
            }
            for item in jury_actions
            if isinstance(item, dict)
        ]

    results: list[dict[str, str]] = []
    for decision in decisions:
        if not decision.get("execute"):
            results.append(
                {
                    "path": str(decision.get("path", "")),
                    "action": str(decision.get("final_action", "skip")),
                    "status": "skipped_llm",
                    "reason": str(decision.get("reason", "")),
                }
            )
            continue

        action = str(decision.get("final_action", "")).strip()
        raw_path = str(decision.get("path", "")).strip()
        reason = str(decision.get("reason", "")).strip()
        if not action or not raw_path:
            continue
        path = Path(raw_path)
        if not path.exists():
            results.append({"path": raw_path, "action": action, "status": "skipped_missing"})
            continue
        if not _path_allowed(path, cfg):
            results.append({"path": raw_path, "action": action, "status": "skipped_policy"})
            continue
        try:
            if action == "move_to_raw":
                target = _move_to_raw(path, cfg, dry_run)
                results.append({"path": raw_path, "action": action, "status": "ok", "target": target})
            elif action == "move_to_archive":
                target = _move_to_archive(path, cfg, dry_run)
                results.append({"path": raw_path, "action": action, "status": "ok", "target": target})
            elif action == "delete":
                status = _delete(path, reason, dry_run)
                results.append({"path": raw_path, "action": action, "status": status})
            else:
                results.append({"path": raw_path, "action": action, "status": "skipped_unsupported"})
        except Exception as exc:
            results.append(
                {
                    "path": raw_path,
                    "action": action,
                    "status": "error",
                    "error": str(exc),
                }
            )

    payload: dict[str, Any] = {
        "run_id": datetime.now(timezone.utc).isoformat(),
        "source_report": str(source_report),
        "dry_run": dry_run,
        "llm_reviewed": cfg.use_llm,
        "decisions": decisions,
        "results": results,
    }
    audit_path = write_audit(cfg.log_dir, payload)
    payload["audit_path"] = str(audit_path)
    return payload
