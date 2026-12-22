"""Persistent TG-style checkbox board for hybrid orchestrator cycles."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from . import config

STATUSES = frozenset({"pending", "in_progress", "done", "failed"})
_MARK = {
    "done": "[x]",
    "failed": "[!]",
    "in_progress": "[~]",
    "pending": "[ ]",
}


def checklist_path(vault: Path | None = None) -> Path:
    root = Path(vault) if vault is not None else config.vault_root()
    return root / "Raw" / "_machine" / "hybrid-checklist.json"


def empty_plan(*, task: str = "") -> dict[str, Any]:
    return {
        "plan_id": "",
        "task": (task or "").strip()[:2000],
        "steps": [],
        "active": False,
    }


def load_plan(vault: Path | None = None) -> dict[str, Any]:
    path = checklist_path(vault)
    if not path.is_file():
        return empty_plan()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty_plan()
    if not isinstance(data, dict):
        return empty_plan()
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list):
        raw_steps = []
    steps = []
    for i, raw in enumerate(raw_steps):
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or raw.get("content") or "").strip()
        if not title:
            continue
        st = str(raw.get("status") or "pending").strip().lower()
        if st not in STATUSES:
            st = "pending"
        rid = raw.get("id")
        if rid is None:
            step_id = i
        else:
            try:
                step_id = int(rid)
            except (TypeError, ValueError):
                step_id = i
        steps.append(
            {
                "id": step_id,
                "title": title[:200],
                "status": st,
                "evidence": str(raw.get("evidence") or "")[:500],
            }
        )
    return {
        "plan_id": str(data.get("plan_id") or ""),
        "task": str(data.get("task") or "")[:2000],
        "steps": steps,
        "active": bool(data.get("active")) and bool(steps),
    }


def save_plan(plan: dict[str, Any], vault: Path | None = None) -> dict[str, Any]:
    path = checklist_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = {
        "plan_id": str(plan.get("plan_id") or ""),
        "task": str(plan.get("task") or "")[:2000],
        "steps": list(plan.get("steps") or []),
        "active": bool(plan.get("active")) and bool(plan.get("steps")),
    }
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


def plan_write(steps: list[str], *, task: str = "", vault: Path | None = None) -> dict[str, Any]:
    cleaned: list[dict[str, Any]] = []
    for raw in steps or []:
        title = str(raw or "").strip()
        if not title:
            continue
        cleaned.append(
            {
                "id": len(cleaned),
                "title": title[:200],
                "status": "pending",
                "evidence": "",
            }
        )
    if not cleaned:
        raise ValueError("steps required")
    plan = {
        "plan_id": uuid.uuid4().hex[:12],
        "task": (task or "").strip()[:2000],
        "steps": cleaned,
        "active": True,
    }
    return save_plan(plan, vault)


def plan_update(
    step_id: int,
    status: str,
    *,
    evidence: str = "",
    vault: Path | None = None,
) -> dict[str, Any] | None:
    st = str(status or "").strip().lower()
    if st not in STATUSES:
        st = "pending"
    plan = load_plan(vault)
    steps = list(plan.get("steps") or [])
    if not steps:
        return None
    sid = int(step_id)
    if sid < 0 or sid >= len(steps):
        return None
    if st == "in_progress":
        for i, step in enumerate(steps):
            if step.get("status") == "in_progress" and i != sid:
                step["status"] = "pending"
    steps[sid]["status"] = st
    if evidence:
        steps[sid]["evidence"] = str(evidence)[:500]
    plan["steps"] = steps
    plan["active"] = True
    return save_plan(plan, vault)


def format_checklist(plan: dict[str, Any] | None = None, *, vault: Path | None = None) -> str:
    data = plan if plan is not None else load_plan(vault)
    steps = list((data or {}).get("steps") or [])
    if not steps:
        return "# Hybrid checklist\n\n(empty — call plan_write_ with 3-7 vault action steps)\n"
    lines = ["# Hybrid checklist"]
    task = str((data or {}).get("task") or "").strip()
    if task:
        lines.append(f"task: {task}")
    pid = str((data or {}).get("plan_id") or "").strip()
    if pid:
        lines.append(f"plan_id: {pid}")
    lines.append("")
    for step in steps:
        st = str(step.get("status") or "pending")
        mark = _MARK.get(st, "[ ]")
        sid = step.get("id")
        title = str(step.get("title") or "")
        evidence = str(step.get("evidence") or "").strip()
        line = f"- {mark} {sid}: {title}"
        if evidence:
            line += f" — {evidence[:120]}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def fingerprint(plan: dict[str, Any] | None = None, *, vault: Path | None = None) -> str:
    data = plan if plan is not None else load_plan(vault)
    parts = []
    for step in list((data or {}).get("steps") or []):
        parts.append(f"{step.get('id')}:{step.get('status')}")
    return "|".join(parts)


def in_progress_step(plan: dict[str, Any] | None = None, *, vault: Path | None = None) -> dict[str, Any] | None:
    data = plan if plan is not None else load_plan(vault)
    for step in list((data or {}).get("steps") or []):
        if step.get("status") == "in_progress":
            return dict(step)
    return None


def mark_in_progress_result(
    *,
    ok: bool,
    evidence: str = "",
    vault: Path | None = None,
) -> dict[str, Any] | None:
    plan = load_plan(vault)
    step = in_progress_step(plan)
    if not step:
        return None
    return plan_update(
        int(step["id"]),
        "done" if ok else "failed",
        evidence=evidence or ("ok" if ok else "failed"),
        vault=vault,
    )


def evidence_from_cycle_result(command: str, result: dict[str, Any] | None) -> str:
    res = result or {}
    err = str(res.get("error") or "").strip()
    if err:
        return f"{command}: error {err[:200]}"
    bits: list[str] = [command]
    if res.get("ok") is False:
        bits.append("ok=false")
    written = res.get("written")
    if isinstance(written, list):
        bits.append(f"wrote={len(written)}")
        sources_n = sum(len(w.get("sources") or []) for w in written if isinstance(w, dict))
        repaired_n = sum(1 for w in written if isinstance(w, dict) and w.get("repaired"))
        if sources_n:
            bits.append(f"sources={sources_n}")
        if repaired_n:
            bits.append(f"repaired={repaired_n}")
    deleted = res.get("deleted_noise")
    if isinstance(deleted, list):
        bits.append(f"deleted={len(deleted)}")
    failed = res.get("failed")
    if isinstance(failed, list) and failed:
        bits.append(f"failed={len(failed)}")
        verify_fail = sum(1 for f in failed if isinstance(f, dict) and f.get("problems"))
        if verify_fail:
            bits.append(f"verify_fail={verify_fail}")
        first = failed[0] if isinstance(failed[0], dict) else {}
        probs = first.get("problems") if isinstance(first, dict) else None
        if isinstance(probs, list) and probs:
            bits.append(f"problems={','.join(str(p) for p in probs[:4])}")
        elif isinstance(first, dict) and first.get("error"):
            bits.append(f"problems={str(first.get('error'))[:120]}")
    usage = res.get("llm_usage") if isinstance(res.get("llm_usage"), dict) else None
    if usage:
        tot = usage.get("totals") if isinstance(usage.get("totals"), dict) else usage
        tok = tot.get("total_tokens") if isinstance(tot, dict) else None
        if tok:
            bits.append(f"tokens≈{tok}")
    for key in ("processed", "created", "updated", "linked", "searched", "items"):
        val = res.get(key)
        if isinstance(val, list):
            bits.append(f"{key}={len(val)}")
        elif isinstance(val, (int, float)) and val:
            bits.append(f"{key}={val}")
    if len(bits) == 1 and res.get("ok"):
        bits.append("ok")
    return "; ".join(bits)[:500]


def parse_steps_arg(steps: list[str] | str) -> list[str]:
    if isinstance(steps, str):
        raw = steps.strip()
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            pass
        return [s.strip() for s in raw.split("\n") if s.strip()]
    return [str(x).strip() for x in (steps or []) if str(x).strip()]
