from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langchain_core.tools import tool

from .. import config
from ..gpu_lock import acquire_gpu
from ..harness import health_status, run_agent_loop
from ..vault_rag import rebuild_vec_index, reindex, status as rag_status
from .curate_repair import run_curate_repair
from .graph_lint import _run_graph_lint_unlocked
from .maintain import (
    _maintain_quarantine_body,
    _maintain_restore_body,
    _maintain_revisions_body,
    _maintain_rollback_body,
    run_maintain_quarantine,
    run_maintain_restore,
    run_maintain_rollback,
)

log = logging.getLogger(__name__)

_MAINTAINER_READ_TOOLS = frozenset(
    {"vault_rag", "obsidian_get", "obsidian_list", "sequentialthinking", "vault_grep"}
)


@dataclass(frozen=True)
class ActionSpec:
    name: str
    summary: str
    writes: bool
    run: Callable[[Path, dict[str, Any], bool], dict[str, Any]]


@dataclass(frozen=True)
class PlannedAction:
    name: str
    params: dict[str, Any]
    preview: dict[str, Any]


@dataclass
class MaintainPlan:
    request: str
    answer: str
    actions: list[PlannedAction] = field(default_factory=list)


def _run_status(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    _ = vault, apply, params
    h = health_status()
    subset = {
        k: h.get(k)
        for k in (
            "api_base",
            "omlx",
            "obsidian_rest",
            "obsidian_base",
            "vault",
            "headroom",
        )
    }
    return {"ok": True, "health": subset, "rag": rag_status()}


def _run_rag_status(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    _ = vault, apply, params
    return {"ok": True, **rag_status()}


def _run_revisions(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    _ = apply
    return _maintain_revisions_body(
        vault,
        rel=params.get("rel") or None,
        since=params.get("since") or None,
        limit=int(params.get("limit") or 50),
    )


def _run_curate_repair_report(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    _ = apply, params
    return run_curate_repair(vault, apply=False)


def _run_graph_lint(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    _ = apply, params
    return _run_graph_lint_unlocked(vault, enqueue=False, persist=False)


def _run_quarantine_list(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    _ = apply
    limit = int(params.get("limit") or 40)
    return _maintain_quarantine_body(vault, action="list", apply=False, limit=limit)


def _run_restore(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    if apply:
        return run_maintain_restore(
            vault,
            rev_id=params.get("rev_id") or params.get("id") or None,
            rel=params.get("rel") or None,
            apply=True,
        )
    return _maintain_restore_body(
        vault,
        rev_id=params.get("rev_id") or params.get("id") or None,
        rel=params.get("rel") or None,
        apply=False,
    )


def _run_rollback(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    since = str(params.get("since") or "").strip()
    command = params.get("command") or params.get("command_filter")
    if apply:
        return run_maintain_rollback(vault, since=since, command=command, apply=True)
    return _maintain_rollback_body(vault, since=since, command=command, apply=False)


def _run_quarantine(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    limit = int(params.get("limit") or 40)
    if apply:
        return run_maintain_quarantine(vault, action="quarantine", apply=True, limit=limit)
    return _maintain_quarantine_body(vault, action="quarantine", apply=False, limit=limit)


def _run_quarantine_restore(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    limit = int(params.get("limit") or 40)
    if apply:
        return run_maintain_quarantine(vault, action="restore", apply=True, limit=limit)
    return _maintain_quarantine_body(vault, action="restore", apply=False, limit=limit)


def _run_rag_reindex(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    force = bool(params.get("force"))
    limit = int(params.get("limit") or 0)
    if not apply:
        st = rag_status()
        return {
            "ok": True,
            "dry_run": True,
            "action": "rag_reindex",
            "force": force,
            "limit": limit,
            "rag_status": st,
            "message": "Would reindex vault corpus into RAG DB",
        }
    stats = reindex(vault, force=force, limit=limit)
    return {"ok": int(stats.get("failed") or 0) == 0, **stats}


def _run_rag_rebuild_vec(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    _ = vault, params
    if not apply:
        st = rag_status()
        return {
            "ok": True,
            "dry_run": True,
            "action": "rag_rebuild_vec",
            "rag_status": st,
            "message": "Would rebuild vector index from embeddings table",
        }
    return rebuild_vec_index()


def _run_curate_repair(vault: Path, params: dict[str, Any], apply: bool) -> dict[str, Any]:
    prefixes = params.get("revert_prefixes") or params.get("revert_revisions")
    rev_list = list(prefixes) if prefixes else None
    if not apply:
        return run_curate_repair(vault, apply=False, revert_prefixes=rev_list)
    return run_curate_repair(vault, apply=True, revert_prefixes=rev_list)


ACTIONS: dict[str, ActionSpec] = {
    "status": ActionSpec("status", "Health and RAG summary", False, _run_status),
    "rag_status": ActionSpec("rag_status", "RAG index stats", False, _run_rag_status),
    "revisions": ActionSpec("revisions", "List note revision snapshots", False, _run_revisions),
    "curate_repair_report": ActionSpec(
        "curate_repair_report", "Dry-run curate-repair damage report", False, _run_curate_repair_report
    ),
    "graph_lint": ActionSpec("graph_lint", "Orphans, stubs, broken wikilinks", False, _run_graph_lint),
    "quarantine_list": ActionSpec("quarantine_list", "List quarantined wiki pages", False, _run_quarantine_list),
    "restore": ActionSpec("restore", "Restore a note from revision id or rel", True, _run_restore),
    "rollback": ActionSpec("rollback", "Rollback notes changed since timestamp", True, _run_rollback),
    "quarantine": ActionSpec("quarantine", "Move schema-broken wiki pages to quarantine", True, _run_quarantine),
    "quarantine_restore": ActionSpec(
        "quarantine_restore", "Restore notes from quarantine folder", True, _run_quarantine_restore
    ),
    "rag_reindex": ActionSpec("rag_reindex", "Reindex vault into RAG database", True, _run_rag_reindex),
    "rag_rebuild_vec": ActionSpec(
        "rag_rebuild_vec", "Rebuild FAISS/bruteforce vector index", True, _run_rag_rebuild_vec
    ),
    "curate_repair": ActionSpec("curate_repair", "Apply curate-repair fixes", True, _run_curate_repair),
}


class _PlanCollector:
    def __init__(self, actions: list[PlannedAction]) -> None:
        self._actions = actions

    def add(self, name: str, params: dict[str, Any], preview: dict[str, Any]) -> None:
        clean = {k: v for k, v in params.items() if v is not None and v != ""}
        for i, existing in enumerate(self._actions):
            if existing.name == name and existing.params == clean:
                return
            same_note = name == "restore" and existing.name == name and existing.preview.get("rel") == preview.get("rel")
            if same_note:
                # A second restore of one note would apply the pre-restore snapshot and undo the first.
                if clean.get("rev_id") and not existing.params.get("rev_id"):
                    self._actions[i] = PlannedAction(name=name, params=clean, preview=preview)
                return
        self._actions.append(PlannedAction(name=name, params=clean, preview=preview))


def _json_out(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def build_maintainer_extra_tools(vault: Path, collector: _PlanCollector) -> list[Any]:
    tools: list[Any] = []

    @tool
    def maintainer_status() -> str:
        """Vault health summary and RAG status."""
        return _json_out(ACTIONS["status"].run(vault, {}, False))

    @tool
    def maintainer_rag_status() -> str:
        """RAG database statistics."""
        return _json_out(ACTIONS["rag_status"].run(vault, {}, False))

    @tool
    def maintainer_revisions(
        rel: str = "",
        since: str = "",
        limit: int = 50,
    ) -> str:
        """List revision snapshots; use ids from here for restore. rel filters one note; since is YYYYMMDDTHHMMSSZ."""
        params = {"rel": rel or None, "since": since or None, "limit": limit}
        return _json_out(ACTIONS["revisions"].run(vault, params, False))

    @tool
    def maintainer_curate_repair_report() -> str:
        """Dry-run report of notes damaged by bad curation runs."""
        return _json_out(ACTIONS["curate_repair_report"].run(vault, {}, False))

    @tool
    def maintainer_graph_lint() -> str:
        """Scan graph for orphan notes, stubs, and broken wikilinks."""
        return _json_out(ACTIONS["graph_lint"].run(vault, {}, False))

    @tool
    def maintainer_quarantine_list(limit: int = 40) -> str:
        """List wiki pages currently in quarantine."""
        return _json_out(ACTIONS["quarantine_list"].run(vault, {"limit": limit}, False))

    @tool
    def maintainer_restore(rev_id: str = "", rel: str = "") -> str:
        """Plan restore of a note from revision id (preferred) or latest revision for rel."""
        params = {"rev_id": rev_id or None, "rel": rel or None}
        preview = ACTIONS["restore"].run(vault, params, False)
        collector.add("restore", params, preview)
        return _json_out(
            {
                **preview,
                "planned": True,
                "operator_confirm_required": True,
            }
        )

    @tool
    def maintainer_rollback(since: str, command: str = "") -> str:
        """Plan rollback to oldest snapshot per note since timestamp YYYYMMDDTHHMMSSZ; optional command filter."""
        params = {"since": since, "command": command or None}
        preview = ACTIONS["rollback"].run(vault, params, False)
        collector.add("rollback", params, preview)
        return _json_out({**preview, "planned": True, "operator_confirm_required": True})

    @tool
    def maintainer_quarantine(limit: int = 40) -> str:
        """Plan moving schema-broken wiki pages into quarantine."""
        params = {"limit": limit}
        preview = ACTIONS["quarantine"].run(vault, params, False)
        collector.add("quarantine", params, preview)
        return _json_out({**preview, "planned": True, "operator_confirm_required": True})

    @tool
    def maintainer_quarantine_restore(limit: int = 40) -> str:
        """Plan restoring all notes listed in quarantine back to the vault."""
        params = {"limit": limit}
        preview = ACTIONS["quarantine_restore"].run(vault, params, False)
        collector.add("quarantine_restore", params, preview)
        return _json_out({**preview, "planned": True, "operator_confirm_required": True})

    @tool
    def maintainer_rag_reindex(force: bool = False, limit: int = 0) -> str:
        """Plan full vault RAG reindex."""
        params = {"force": force, "limit": limit}
        preview = ACTIONS["rag_reindex"].run(vault, params, False)
        collector.add("rag_reindex", params, preview)
        return _json_out({**preview, "planned": True, "operator_confirm_required": True})

    @tool
    def maintainer_rag_rebuild_vec() -> str:
        """Plan rebuild of vector search index."""
        params: dict[str, Any] = {}
        preview = ACTIONS["rag_rebuild_vec"].run(vault, params, False)
        collector.add("rag_rebuild_vec", params, preview)
        return _json_out({**preview, "planned": True, "operator_confirm_required": True})

    @tool
    def maintainer_curate_repair(revert_prefixes: str = "") -> str:
        """Plan curate-repair apply; revert_prefixes comma-separated revision ts prefixes."""
        prefixes = [p.strip() for p in revert_prefixes.split(",") if p.strip()] if revert_prefixes else []
        params = {"revert_prefixes": prefixes or None}
        preview = ACTIONS["curate_repair"].run(vault, params, False)
        collector.add("curate_repair", params, preview)
        return _json_out({**preview, "planned": True, "operator_confirm_required": True})

    for fn in (
        maintainer_status,
        maintainer_rag_status,
        maintainer_revisions,
        maintainer_curate_repair_report,
        maintainer_graph_lint,
        maintainer_quarantine_list,
        maintainer_restore,
        maintainer_rollback,
        maintainer_quarantine,
        maintainer_quarantine_restore,
        maintainer_rag_reindex,
        maintainer_rag_rebuild_vec,
        maintainer_curate_repair,
    ):
        tools.append(fn)
    return tools


def run_maintainer(
    vault: Path,
    request: str,
    *,
    model: str = "",
    on_step: Callable[[dict[str, Any]], None] | None = None,
    max_steps: int = 12,
) -> MaintainPlan:
    request = (request or "").strip()
    if not request:
        raise ValueError("maintain requires a request phrase")

    planned: list[PlannedAction] = []
    collector = _PlanCollector(planned)
    extra = build_maintainer_extra_tools(vault, collector)
    include = set(config.pipeline_tools("maintainer", _MAINTAINER_READ_TOOLS))
    dropped = include - _MAINTAINER_READ_TOOLS
    include &= _MAINTAINER_READ_TOOLS
    if dropped:
        log.warning("maintainer dropped non-read tools: %s", ", ".join(sorted(dropped)))
    chosen = (model or config.maintainer_model()).strip()
    system = config.load_prompt("maintainer.md")
    task = f"""User maintenance request:
<data source="user">
{request}
</data>

Inspect the vault, then propose minimal fix actions using maintainer_* tools. Write tools only plan changes."""
    step_budget = max(int(max_steps or 12), config.pipeline_max_steps("maintainer", default=12))
    lock = acquire_gpu(vault, "maintainer")
    try:
        result = run_agent_loop(
            task,
            model=chosen,
            max_steps=step_budget,
            max_tokens=2000,
            system_prompt=system,
            agent_name="maintainer",
            include_tools=include,
            extra_tools=extra,
            on_step=on_step,
            enable_history=False,
        )
    finally:
        lock.release()
    answer = str(result.get("answer") or result.get("error") or "")
    return MaintainPlan(request=request, answer=answer, actions=list(planned))


def apply_plan(vault: Path, plan: MaintainPlan) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for action in plan.actions:
        spec = ACTIONS.get(action.name)
        if not spec or not spec.writes:
            continue
        try:
            res = spec.run(vault, dict(action.params), True)
            out.append({"name": action.name, "params": action.params, "ok": bool(res.get("ok", True)), "result": res})
        except Exception as exc:  # noqa: BLE001
            out.append(
                {"name": action.name, "params": action.params, "ok": False, "error": str(exc)},
            )
    return out