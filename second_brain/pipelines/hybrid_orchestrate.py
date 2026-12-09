"""Inkling planner → one whitelisted pipeline step → repeat."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from .. import config
from ..gpu_lock import lock_path, wait_until_mainw_free, _held
from ..harness import run_agent_loop
from ..llm import make_planner_chat_openai
from ..model_broker import ModelBroker
from ..omlx_models import fetch_running_models, list_available_models
from ..provider_health import wait_provider_or_stop
from ..stop_flag import install_stop_handlers, request_stop, stop_requested
from ..tools import tool_vault_rag

from .planner_context import build_planner_context, slim_metrics
from .planner_vision import run_planner_vision_peek
from .query import run_query
from .web_research import run_web_research
from .chat_clean import run_chat_clean
from .chat_distill import iter_cleaned_sources, load_state as load_distill_state, run_chat_distill
from .curation import run_curate_raw
from .graph_lint import run_graph_lint
from .hubs import run_hubs_update
from .intake import run_intake
from .maintain import run_contradict_scan
from .orchestrate import status_snapshot
from .promote import run_promote, run_promote_enqueue, run_promote_queued
from .raw_drain import run_raw_drain
from .thought import run_thought_batch
from .vlm_ingest import inbox_dir, run_vlm_ingest
from .wiki import run_wiki_extract, run_wiki_write
from .wiki_audit import run_wiki_audit
from .wiki_link import run_wiki_link
from .wiki_search import run_wiki_search

HYBRID_PIPELINE_COMMANDS = frozenset(
    {
        "curate-raw",
        "chat-clean",
        "chat-distill",
        "intake",
        "thought-batch",
        "raw-drain",
        "wiki-search",
        "wiki-extract",
        "wiki-write",
        "wiki-link",
        "wiki-audit",
        "graph-lint",
        "hubs-update",
        "contradict-scan",
        "promote-queued",
        "promote-pick",
        "vlm-ingest",
        "status",
    }
)

HYBRID_LIGHT_COMMANDS = frozenset(
    {
        "vault-rag-search",
        "web-research",
        "vision-peek",
        "query",
    }
)

HYBRID_COMMANDS = HYBRID_PIPELINE_COMMANDS | HYBRID_LIGHT_COMMANDS

PLANNER_AGENT_TOOLS = frozenset(
    {
        "sequentialthinking",
        "vault_rag",
        "vault_grep",
        "calendar_now",
        "obsidian_status",
        "obsidian_list",
        "obsidian_get",
        "obsidian_search",
        "obsidian_append",
        "obsidian_patch",
        "obsidian_put",
        "vault_delete_safe",
        "web_search",
        "fetch_url",
        "scrape_site",
        "list_skills",
        "load_skill",
    }
)

SELF_BROKERED_COMMANDS = frozenset({"curate-raw", "wiki-write"})

BUSY_LOCKS = (
    "intake",
    "chat-distill",
    "wiki-write",
    "wiki-search",
    "wiki-audit",
    "orchestrator",
    "vlm-ingest",
)


def _is_mainw_blip_text(err: str) -> bool:
    low = (err or "").lower()
    return any(
        n in low
        for n in (
            "mainw unreachable",
            "get /running failed",
            "remote end closed",
            "ngrok_offline",
            "ngrok offline",
            "error code: 404",
            "http error 404",
            "503",
            "502",
        )
    )


def _enter_provider_dormant(broker: ModelBroker) -> bool:
    """Burst then dormant rare pings. True = resume hybrid; False = stop requested."""
    return wait_provider_or_stop(note_blip=lambda hit: broker.note_blip(hit=bool(hit)))


@dataclass
class HybridPlan:
    action: str
    command: str
    reason: str
    max_files: int
    max_items: int
    source: str  # inkling | fallback | stop_idle
    q: str = ""
    url: str = ""
    web: bool = False
    wiki_scope: str = "batch"  # batch | full — full only with reason token full_wiki
    paths: list[str] = field(default_factory=list)  # vault-relative .md or wiki term names


def _hybrid_max_files() -> int:
    raw = config.env("HYBRID_MAX_FILES", "5")
    try:
        return max(1, min(50, int(raw)))
    except ValueError:
        return 5


def _hybrid_max_items() -> int:
    raw = config.env("HYBRID_MAX_ITEMS", "8")
    try:
        return max(1, min(50, int(raw)))
    except ValueError:
        return 8


def _hybrid_promote_max() -> int:
    raw = config.env("HYBRID_PROMOTE_MAX", "10")
    try:
        return max(1, min(25, int(raw)))
    except ValueError:
        return 10


def _hybrid_promote_full_max() -> int:
    raw = config.env("HYBRID_PROMOTE_FULL_MAX", "25")
    try:
        return max(_hybrid_promote_max(), min(50, int(raw)))
    except ValueError:
        return 25


def _hybrid_wiki_batch_max() -> int:
    raw = config.env("HYBRID_WIKI_BATCH_MAX", "8")
    try:
        return max(1, min(20, int(raw)))
    except ValueError:
        return 8


def _hybrid_wiki_full_max() -> int:
    raw = config.env("HYBRID_WIKI_FULL_MAX", "30")
    try:
        return max(_hybrid_wiki_batch_max(), min(80, int(raw)))
    except ValueError:
        return 30


def _plan_wants_full_wiki(plan: HybridPlan) -> bool:
    scope = (plan.wiki_scope or "batch").strip().lower()
    reason = (plan.reason or "").lower()
    return scope == "full" or "full_wiki" in reason


def _plan_wants_full_promote(plan: HybridPlan) -> bool:
    scope = (plan.wiki_scope or "batch").strip().lower()
    reason = (plan.reason or "").lower()
    return scope == "full" or "full_promote" in reason


def _parse_plan_paths(data: dict[str, Any]) -> list[str]:
    raw = data.get("paths")
    if not raw:
        raw = data.get("targets")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for p in raw:
        s = str(p or "").strip().lstrip("/")
        if s:
            out.append(s)
    return out[:25]


def _clamp_plan_paths(plan: HybridPlan) -> HybridPlan:
    if not plan.paths:
        return plan
    cap = _hybrid_promote_max()
    if plan.command in ("wiki-write", "wiki-search", "wiki-extract"):
        cap = _hybrid_wiki_full_max() if _plan_wants_full_wiki(plan) else _hybrid_wiki_batch_max()
    elif plan.command == "promote-queued":
        cap = _hybrid_promote_full_max() if _plan_wants_full_promote(plan) else _hybrid_promote_max()
    elif plan.command == "promote-pick":
        cap = _hybrid_promote_max()
    plan.paths = plan.paths[:cap]
    if plan.paths:
        plan.max_items = max(1, min(plan.max_items or len(plan.paths), len(plan.paths), cap))
    return plan


def _clamp_plan_batches(plan: HybridPlan) -> HybridPlan:
    """Enforce: promote ≤~10; wiki-write batch unless explicit full_wiki in reason/scope."""
    if plan.action != "run":
        return plan
    if plan.command == "promote-queued":
        cap = _hybrid_promote_full_max() if _plan_wants_full_promote(plan) else _hybrid_promote_max()
        plan.max_items = max(1, min(plan.max_items or cap, cap))
    elif plan.command == "wiki-write":
        cap = _hybrid_wiki_full_max() if _plan_wants_full_wiki(plan) else _hybrid_wiki_batch_max()
        plan.max_items = max(1, min(plan.max_items or cap, cap))
    elif plan.command in ("wiki-search", "wiki-extract", "wiki-audit"):
        cap = _hybrid_wiki_full_max() if _plan_wants_full_wiki(plan) else _hybrid_wiki_batch_max()
        plan.max_files = max(1, min(plan.max_files or cap, cap))
        if plan.command == "wiki-audit":
            plan.max_items = max(1, min(plan.max_items or cap, cap))
    return _clamp_plan_paths(plan)


def _idle_wiki_pending() -> int:
    raw = config.env("HYBRID_IDLE_WIKI_PENDING", "50")
    try:
        return max(0, int(raw))
    except ValueError:
        return 50


def _busy_map(vault: Path) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    for name in BUSY_LOCKS:
        out[name] = _held(lock_path(vault, name))
    return out


def _distill_backlog(vault: Path) -> int:
    state = load_distill_state(vault)
    try:
        sources = iter_cleaned_sources(vault, force=False, prefixes=None, state=state)
        return len(sources)
    except Exception:  # noqa: BLE001
        return 0


def _vlm_inbox_count(vault: Path) -> int:
    inbox = vault / "Raw" / "_machine" / "vlm-inbox"
    if not inbox.is_dir():
        return 0
    from .vlm_ingest import IMAGE_EXTS

    return len([p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS])


def enrich_snapshot(vault: Path) -> dict[str, Any]:
    snap = dict(status_snapshot(vault))
    meta = config.api_base_meta()
    snap["api_base"] = meta.get("active")
    snap["api_base_source"] = meta.get("source")
    snap["distill_backlog"] = _distill_backlog(vault)
    snap["busy"] = _busy_map(vault)
    raw = vault / "Raw"
    snap["root_bots"] = len(
        [p for p in raw.glob("*.md") if p.is_file() and not p.name.startswith("_")]
    ) if raw.is_dir() else 0
    snap["vlm_inbox_count"] = _vlm_inbox_count(vault)
    research = vault / "Raw" / "_machine" / "log" / "current" / "hybrid-research.jsonl"
    snap["has_research_log"] = research.is_file()
    return snap


def _log_dir(vault: Path) -> Path:
    path = vault / "Raw" / "_machine" / "log" / "current"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _append_jsonl(vault: Path, name: str, record: dict[str, Any]) -> None:
    line = json.dumps(record, ensure_ascii=False) + "\n"
    path = _log_dir(vault) / name
    try:
        with path.open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        logging.warning("hybrid log write failed: %s", path)


def _planner_agent_steps() -> int:
    raw = config.env("HYBRID_PLANNER_AGENT_STEPS", "")
    if raw:
        try:
            return max(0, min(24, int(raw)))
        except ValueError:
            return 10
    return max(0, min(24, config.pipeline_max_steps("hybrid_planner", default=10)))


def _wait_before_plan(vault: Path) -> None:
    timeout = float(config.env("HYBRID_SWAP_WAIT_SEC", "3600") or "3600")
    poll = float(config.env("HYBRID_SWAP_POLL_SEC", "5") or "5")
    freed = wait_until_mainw_free(vault, timeout_sec=timeout, poll_sec=poll)
    logging.info("[hybrid] phase=swap_wait mainw_free=%s", freed)


def _extract_json(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{[^{}]*\}", text, re.DOTALL)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                return None
    return None


def _cap_files(n: int) -> int:
    return max(0, min(n or _hybrid_max_files(), _hybrid_max_files()))


def _cap_items(n: int) -> int:
    return max(1, min(n or _hybrid_max_items(), _hybrid_max_items()))


def fallback_plan(snapshot: dict[str, Any]) -> HybridPlan:
    busy = snapshot.get("busy") or {}
    if any(busy.get(k) for k in ("intake", "chat-distill", "wiki-write")):
        return HybridPlan("wait", "", "gpu_busy", 0, 0, "fallback")

    wiki = snapshot.get("wiki_stats") or {}
    pending = int(wiki.get("pending") or 0)
    idle_thresh = _idle_wiki_pending()
    backlog = int(snapshot.get("distill_backlog") or 0)
    root_bots = int(snapshot.get("root_bots") or 0)
    promote_q = int(snapshot.get("promote_queued") or 0)
    searx_ok = snapshot.get("searx") == "ok"

    if pending <= idle_thresh and backlog == 0 and root_bots == 0 and promote_q == 0:
        raw_stats = snapshot.get("raw_stats") or {}
        failed = int(raw_stats.get("failed") or 0)
        if failed < 5:
            return HybridPlan("stop", "", "idle", 0, 0, "stop_idle")

    cap_f = _hybrid_max_files()
    cap_i = _hybrid_max_items()

    raw_stats = snapshot.get("raw_stats") or {}
    raw_flat = int(snapshot.get("raw_remaining_flat") or 0)
    raw_review = int(raw_stats.get("review") or 0)
    # Prefer 200k curate-raw (group/delete) over 1:1 thought-batch / intake when Raw has work
    if root_bots > 0 or raw_flat > 0 or raw_review > 0:
        return HybridPlan(
            "run",
            "curate-raw",
            "curate_and_group_raw",
            max(cap_f, 15),
            cap_i,
            "fallback",
        )
    if backlog > 0:
        return HybridPlan("run", "chat-distill", "distill_backlog", cap_f, cap_i, "fallback")
    if backlog == 0 and pending > idle_thresh:
        return HybridPlan("run", "intake", "raw_queue", cap_f, cap_i, "fallback")
    if searx_ok and pending > idle_thresh:
        return _clamp_plan_batches(
            HybridPlan(
                "run",
                "wiki-write",
                "wiki_pending batch",
                cap_f,
                min(cap_i, _hybrid_wiki_batch_max()),
                "fallback",
            )
        )
    if searx_ok:
        return _clamp_plan_batches(
            HybridPlan(
                "run",
                "wiki-search",
                "wiki_gaps batch",
                min(cap_f, _hybrid_wiki_batch_max()),
                cap_i,
                "fallback",
            )
        )
    if int(snapshot.get("raw_remaining_flat") or 0) > 0:
        return HybridPlan("run", "raw-drain", "flat_raw", cap_f, cap_i, "fallback")
    if promote_q > 0:
        return _clamp_plan_batches(
            HybridPlan(
                "run",
                "promote-queued",
                "promote_queue batch",
                cap_f,
                min(cap_i, _hybrid_promote_max()),
                "fallback",
            )
        )
    return HybridPlan("run", "status", "heartbeat", 0, 0, "fallback")


def _apply_circuit_breaker(
    plan: HybridPlan,
    snapshot: dict[str, Any],
    *,
    no_progress_curate_streak: int,
    flat_raw_unchanged_streak: int,
) -> HybridPlan:
    """Break out of curate-raw infinite loops when consecutive cycles make zero progress."""
    if plan.action != "run" or plan.command != "curate-raw":
        return plan
    if no_progress_curate_streak < 2 and flat_raw_unchanged_streak < 3:
        return plan
    logging.warning(
        "[hybrid] circuit-breaker tripped on curate-raw "
        "(no_progress_streak=%d flat_raw_unchanged_streak=%d) — pivoting away from curate-raw",
        no_progress_curate_streak,
        flat_raw_unchanged_streak,
    )
    wiki = snapshot.get("wiki_stats") or {}
    pending = int(wiki.get("pending") or 0)
    idle_thresh = _idle_wiki_pending()
    backlog = int(snapshot.get("distill_backlog") or 0)
    promote_q = int(snapshot.get("promote_queued") or 0)
    searx_ok = snapshot.get("searx") == "ok"
    cap_f = _hybrid_max_files()
    cap_i = _hybrid_max_items()
    reason = (
        f"circuit_breaker:curate-raw(no_progress={no_progress_curate_streak},"
        f"flat_unchanged={flat_raw_unchanged_streak})"
    )
    if searx_ok and pending > idle_thresh:
        return _clamp_plan_batches(
            HybridPlan(
                "run",
                "wiki-write",
                reason,
                cap_f,
                min(cap_i, _hybrid_wiki_batch_max()),
                "circuit_breaker",
            )
        )
    if searx_ok:
        return _clamp_plan_batches(
            HybridPlan(
                "run",
                "wiki-search",
                reason,
                min(cap_f, _hybrid_wiki_batch_max()),
                cap_i,
                "circuit_breaker",
            )
        )
    if backlog > 0:
        return HybridPlan("run", "chat-distill", reason, cap_f, cap_i, "circuit_breaker")
    if promote_q > 0:
        return _clamp_plan_batches(
            HybridPlan(
                "run",
                "promote-queued",
                reason,
                cap_f,
                min(cap_i, _hybrid_promote_max()),
                "circuit_breaker",
            )
        )
    return HybridPlan("stop", "", reason, 0, 0, "stop_idle")


def _planner_message_text(resp: Any) -> str:
    """Inkling often puts tokens in reasoning_content when content is empty."""
    raw = resp.content if isinstance(getattr(resp, "content", None), str) else str(getattr(resp, "content", "") or "")
    if raw.strip():
        return raw
    ak = getattr(resp, "additional_kwargs", None) or {}
    for key in ("reasoning_content", "reasoning"):
        v = ak.get(key)
        if v and str(v).strip():
            return str(v)
    rm = getattr(resp, "response_metadata", None) or {}
    body = rm.get("body") if isinstance(rm.get("body"), dict) else {}
    msg = (body.get("choices") or [{}])[0].get("message") or {}
    for key in ("content", "reasoning_content", "reasoning"):
        v = msg.get(key)
        if v and str(v).strip():
            return str(v)
    return raw


def _hybrid_plan_from_data(data: dict[str, Any], plan_src: str) -> HybridPlan | None:
    action = str(data.get("action") or "run").lower()
    cmd = str(data.get("command") or "").strip()
    q = str(data.get("q") or "").strip()
    url = str(data.get("url") or "").strip()
    web = bool(data.get("web")) or str(data.get("web") or "").lower() in {"1", "true", "yes"}
    wiki_scope = str(data.get("wiki_scope") or "batch").strip().lower()
    if wiki_scope not in ("batch", "full"):
        wiki_scope = "batch"
    if action == "stop":
        return HybridPlan("stop", cmd, str(data.get("reason") or "inkling_stop"), 0, 0, plan_src)
    if action == "wait":
        return HybridPlan("wait", cmd, str(data.get("reason") or "inkling_wait"), 0, 0, plan_src)
    if cmd not in HYBRID_COMMANDS:
        return None
    if cmd in HYBRID_LIGHT_COMMANDS and not (q or url) and cmd != "vision-peek":
        if cmd == "vault-rag-search" and not q:
            q = "pipeline backlog wiki pending"
    paths = _parse_plan_paths(data)
    plan = HybridPlan(
        action="run",
        command=cmd,
        reason=str(data.get("reason") or ""),
        max_files=_cap_files(int(data.get("max_files") or 0)),
        max_items=_cap_items(int(data.get("max_items") or 0)),
        source=plan_src,
        q=q,
        url=url,
        web=web,
        wiki_scope=wiki_scope,
        paths=paths,
    )
    return _clamp_plan_batches(plan)


def _oneshot_plan_llm(
    vault: Path,
    snapshot: dict[str, Any],
    *,
    model: str,
    pbase: str,
    plan_src: str,
) -> HybridPlan:
    mini = slim_metrics(snapshot)
    bundle = build_planner_context(vault, metrics=mini)
    system = config.load_prompt("orchestrate_plan.md", "Output JSON only.")
    user = f"## Metrics\n{json.dumps(mini, ensure_ascii=False, indent=2)}\n\n## Vault context\n{bundle}"
    planner_max_tokens = config.pipeline_max_tokens("hybrid_planner", default=2048)
    llm = make_planner_chat_openai(
        model,
        base_url=pbase,
        thinking=False,
        temperature=0.1,
        max_tokens=planner_max_tokens,
        timeout=240,
        max_retries=1,
    )
    resp = llm.invoke([SystemMessage(content=system), HumanMessage(content=user)])
    content = _planner_message_text(resp)
    data = _extract_json(content)
    if not data:
        raise ValueError("planner JSON parse failed")
    plan = _hybrid_plan_from_data(data, plan_src)
    if not plan:
        raise ValueError(f"illegal command {data.get('command')}")
    return plan


def _agent_plan_loop(
    vault: Path,
    snapshot: dict[str, Any],
    *,
    model: str,
    pbase: str,
    plan_src: str,
    max_steps: int,
    run_id: str = "",
) -> HybridPlan:
    mini = slim_metrics(snapshot)
    bundle = build_planner_context(vault, metrics=mini)
    tools_id = (config.agent_model() or "").strip().lower()
    is_inkling = "inkling" in (model or "").lower() or bool(tools_id and tools_id in (model or "").lower())
    base_plan_prompt = config.load_prompt("orchestrate_plan.md", "Output JSON only.")
    system = (
        config.load_prompt("inkling_orchestrator.md", base_plan_prompt)
        if is_inkling
        else base_plan_prompt
    )
    task = (
        f"## Metrics\n{json.dumps(mini, ensure_ascii=False, indent=2)}\n\n"
        f"## Vault context\n{bundle}\n\n"
        "Use tools (RAG, grep, Obsidian, SearX, scrape_site, safe vault edits) if the bundle is not enough. "
        "When done, reply with a single JSON object only: "
        "action, command, reason, paths[] (concrete vault .md or wiki term names), "
        "max_files, max_items; optional q, url, web; wiki_scope batch|full."
    )
    logging.info("[hybrid] phase=plan agent_loop steps=%s bundle_chars=%s", max_steps, len(bundle))
    sid = f"hybrid-planner-{run_id}" if run_id else "hybrid-planner"
    planner_max_tokens = config.pipeline_max_tokens("hybrid_planner", default=2048)
    result = run_agent_loop(
        task,
        model=model,
        base_url=pbase,
        api_key=config.planner_api_key(),
        max_steps=max_steps,
        max_tokens=planner_max_tokens,
        system_prompt=system,
        include_tools=PLANNER_AGENT_TOOLS,
        agent_name="hybrid-planner",
        session_id=sid,
        run_id=run_id,
        enable_history=True,
        enable_grounding=True,
        enable_delegate=False,
    )
    _append_jsonl(
        vault,
        "hybrid-planner-trace.jsonl",
        {
            "phase": "plan",
            "ok": result.get("ok"),
            "steps": result.get("steps"),
            "trace": result.get("trace"),
            "model": model,
        },
    )
    if not result.get("ok"):
        raise RuntimeError(result.get("error") or "planner agent failed")
    content = str(result.get("answer") or "")
    data = _extract_json(content)
    if not data:
        try:
            pto = float(config.env("HYBRID_PLANNER_TIMEOUT_SEC", "600") or "600")
        except ValueError:
            pto = 600.0
        retry = make_planner_chat_openai(
            model,
            base_url=pbase,
            temperature=0.0,
            max_tokens=512,
            timeout=pto,
            max_retries=0,
        )
        resp = retry.invoke(
            [
                SystemMessage(content="Emit the final hybrid plan JSON only. No tools."),
                HumanMessage(content=f"Prior answer:\n{content[:4000]}\n\nJSON only."),
            ]
        )
        data = _extract_json(_planner_message_text(resp))
    if not data:
        raise ValueError("agent plan JSON parse failed")
    plan = _hybrid_plan_from_data(data, plan_src)
    if not plan:
        raise ValueError(f"illegal command {data.get('command')}")
    return plan


def _run_promote_pick(vault: Path, paths: list[str], *, max_items: int) -> dict[str, Any]:
    if not paths:
        return {"ok": False, "error": "promote-pick requires paths[] from planner"}
    results: list[dict[str, Any]] = []
    for rel in paths[:max_items]:
        rel = rel.strip().lstrip("/")
        try:
            run_promote_enqueue(vault, rel, reason="planner-pick")
        except Exception as exc:  # noqa: BLE001
            logging.info("promote-pick enqueue skip %s: %s", rel, exc)
        try:
            results.append(run_promote(vault, rel))
        except Exception as exc:  # noqa: BLE001
            results.append({"ok": False, "rel": rel, "error": str(exc)})
    ok_n = sum(1 for r in results if r.get("ok"))
    return {"ok": True, "promoted_ok": ok_n, "paths": paths[:max_items], "items": results}


def plan_next(
    vault: Path,
    snapshot: dict[str, Any],
    *,
    planner_model: str = "",
    planner_base: str = "",
    run_id: str = "",
) -> HybridPlan:
    if planner_model and planner_base:
        model, pbase = planner_model.strip(), planner_base.strip()
        plan_src = "inkling" if "inkling" in model.lower() else "configured"
    else:
        model, plan_src, pbase = config.resolve_planner_model()
        if plan_src == "configured":
            plan_src = "planner_llm"
    agent_steps = _planner_agent_steps()
    try:
        if agent_steps > 0:
            return _agent_plan_loop(
                vault,
                snapshot,
                model=model,
                pbase=pbase,
                plan_src=plan_src,
                max_steps=agent_steps,
                run_id=run_id,
            )
        return _oneshot_plan_llm(vault, snapshot, model=model, pbase=pbase, plan_src=plan_src)
    except Exception as exc:  # noqa: BLE001
        logging.warning("hybrid planner failed (%s @ %s): %s; fallback", model, pbase, exc)
        return fallback_plan(snapshot)


def _run_step(
    vault: Path,
    plan: HybridPlan,
    *,
    hubs_apply: bool,
) -> dict[str, Any]:
    cmd = plan.command
    model = config.model_for_command(cmd.replace("_", "-"))
    mf = plan.max_files or _hybrid_max_files()
    mi = plan.max_items or _hybrid_max_items()

    if cmd == "curate-raw":
        return run_curate_raw(vault, max_files=max(mf, 15), max_write_tasks=mi)
    if cmd == "chat-clean":
        return run_chat_clean(vault, max_files=mf)
    if cmd == "chat-distill":
        return run_chat_distill(vault, model=model, max_files=mf, max_tokens=1600)
    if cmd == "intake":
        return run_intake(
            vault, model=model, max_files=mf, max_steps=12, max_tokens=1600, pause_ms=400, loop=False
        )
    if cmd == "thought-batch":
        return run_thought_batch(vault, model=model, max_items=mi, max_tokens=1800, pause_ms=200)
    if cmd == "raw-drain":
        return run_raw_drain(vault, dry_run=False, force=False)
    if cmd == "wiki-search":
        return run_wiki_search(vault, model=model, max_files=mf, max_tokens=1200)
    if cmd == "wiki-extract":
        return run_wiki_extract(vault, model=model, max_files=mf, max_tokens=1400)
    if cmd == "wiki-write":
        return run_wiki_write(
            vault,
            model=model,
            max_items=mi,
            loop=False,
            pick_names=plan.paths or None,
        )
    if cmd == "wiki-link":
        return run_wiki_link(vault, max_files=mf or 20)
    if cmd == "wiki-audit":
        return run_wiki_audit(
            vault, model=model, max_items=mi, dry_run=False, only_empty_web=True, loop=False
        )
    if cmd == "graph-lint":
        return run_graph_lint(vault, enqueue=True)
    if cmd == "hubs-update":
        return run_hubs_update(vault, apply=hubs_apply)
    if cmd == "contradict-scan":
        return run_contradict_scan(vault, max_pairs=20)
    if cmd == "promote-queued":
        return run_promote_queued(vault, max_items=mi, only_sources=plan.paths or None)
    if cmd == "promote-pick":
        return _run_promote_pick(vault, plan.paths, max_items=mi)
    if cmd == "vlm-ingest":
        inbox = inbox_dir(vault)
        return run_vlm_ingest(vault, inbox, max_items=min(mi, 20))
    if cmd == "status":
        return enrich_snapshot(vault)
    if cmd == "vault-rag-search":
        q = plan.q or "pipeline backlog"
        text = tool_vault_rag(q, k=min(12, plan.max_items or 8))
        _append_jsonl(vault, "hybrid-research.jsonl", {"command": cmd, "q": q, "chars": len(text)})
        return {"ok": True, "q": q, "text": text}
    if cmd == "web-research":
        out = run_web_research(vault, url=plan.url, query=plan.q)
        _append_jsonl(
            vault,
            "hybrid-research.jsonl",
            {"command": cmd, "url": plan.url, "q": plan.q, "ok": out.get("ok"), "chars": out.get("chars")},
        )
        return out
    if cmd == "vision-peek":
        return run_planner_vision_peek(vault, image_rel=plan.q)
    if cmd == "query":
        if not plan.q:
            return {"ok": False, "error": "query requires field q"}
        q_model = config.agent_model()
        return run_query(vault, plan.q, model=q_model, max_steps=16, web=plan.web)
    return {"ok": False, "error": f"unknown command {cmd}"}


def run_hybrid_orchestrate(
    vault: Path,
    *,
    planner_model: str = "",
    max_cycles: int = 0,
    once: bool = False,
    sleep_seconds: int = 15,
    hubs_apply: bool = False,
) -> dict[str, Any]:
    from datetime import datetime, timezone

    from ..llm_usage import configure_usage_log, totals_snapshot
    from ..mainw_forensics import configure_forensics, set_call_context

    config.invalidate_api_base_cache()
    config.invalidate_planner_cache()
    try:
        from .incoming_convert import maybe_convert_incoming

        _incoming = maybe_convert_incoming(vault)
        if _incoming is not None:
            logging.info(
                "[hybrid] incoming-convert converted=%s errors=%s",
                _incoming.get("converted"),
                len(_incoming.get("errors") or []),
            )
    except Exception as exc:  # noqa: BLE001
        logging.warning("[hybrid] incoming-convert skipped: %s", exc)
    explicit = (planner_model or "").strip()
    if explicit:
        resolved_model, resolved_src, resolved_base = explicit, "cli_override", (
            config.planner_api_base() or config.api_base()
        )
    else:
        resolved_model, resolved_src, resolved_base = config.resolve_planner_model(force_refresh=True)
    max_c = max_cycles if max_cycles > 0 else int(config.env("HYBRID_MAX_CYCLES", "500") or "500")
    cycles: list[dict[str, Any]] = []
    n = 0
    run_id = datetime.now(timezone.utc).strftime("hybrid-%Y%m%dT%H%M%SZ")
    configure_usage_log(vault, run_id=run_id)
    configure_forensics(vault, run_id=run_id)
    set_call_context(phase="hybrid", command="orchestrate-hybrid")
    broker = ModelBroker(vault, swap_cooldown_sec=20.0)
    install_stop_handlers()
    no_progress_curate_streak = 0
    flat_raw_unchanged_streak = 0
    prev_raw_flat: int | None = None

    while n < max_c:
        if stop_requested():
            logging.warning("[hybrid] stop requested before cycle %s — exit clean", n + 1)
            cycles.append({"cycle": n + 1, "stopped": True, "reason": "signal"})
            break
        n += 1
        snap = enrich_snapshot(vault)
        snap["planner_base"] = resolved_base
        snap["planner_model"] = resolved_model
        snap["running"] = fetch_running_models().get("ready") or []
        _wait_before_plan(vault)
        # PHASE decision: ensure planner in VRAM before reading logs / choosing next command
        try:
            plan_rot = broker.rotate_to(resolved_model, skip_lock=True)
            logging.info("[hybrid] phase=plan rotate %s", {k: plan_rot.get(k) for k in ("ok", "switched", "via", "model")})
        except Exception as exc:  # noqa: BLE001
            logging.error("[hybrid] plan rotate failed: %s", exc)
            if _is_mainw_blip_text(str(exc)):
                streak = broker.note_blip(hit=True)
                if streak >= config.outage_fail_streak_to_dormant():
                    logging.error("[hybrid] provider outage after plan_rotate — dormant")
                    cycles.append(
                        {
                            "cycle": n,
                            "error": f"plan_rotate: {exc}",
                            "dormant": True,
                            "reason": "provider_outage",
                            "blip_streak": streak,
                        }
                    )
                    if not _enter_provider_dormant(broker):
                        cycles[-1]["stopped"] = True
                        break
                continue
            cycles.append({"cycle": n, "error": f"plan_rotate: {exc}", "stopped": True})
            break
        logging.info("[hybrid] phase=plan planner=%s @ %s running=%s", resolved_model, resolved_base, snap.get("running"))
        plan = _clamp_plan_batches(
            plan_next(
                vault,
                snap,
                planner_model=resolved_model,
                planner_base=resolved_base,
                run_id=run_id,
            )
        )
        plan = _apply_circuit_breaker(
            plan,
            snap,
            no_progress_curate_streak=no_progress_curate_streak,
            flat_raw_unchanged_streak=flat_raw_unchanged_streak,
        )
        meta = config.api_base_meta()
        logging.info(
            "[hybrid] cycle=%s plan source=%s action=%s command=%s reason=%s wiki_scope=%s "
            "planner=%s @ %s vault_llm=%s",
            n,
            plan.source,
            plan.action,
            plan.command,
            plan.reason,
            plan.wiki_scope,
            resolved_model,
            resolved_base,
            meta.get("source"),
        )
        cycle_rec: dict[str, Any] = {
            "cycle": n,
            "plan": {
                "action": plan.action,
                "command": plan.command,
                "reason": plan.reason,
                "source": plan.source,
                "max_files": plan.max_files,
                "max_items": plan.max_items,
                "q": plan.q,
                "url": plan.url,
                "web": plan.web,
                "wiki_scope": plan.wiki_scope,
                "paths": plan.paths,
            },
            "snapshot_summary": {
                "wiki_pending": (snap.get("wiki_stats") or {}).get("pending"),
                "distill_backlog": snap.get("distill_backlog"),
                "root_bots": snap.get("root_bots"),
            },
        }

        if plan.action == "stop" or plan.source == "stop_idle":
            cycle_rec["stopped"] = True
            cycles.append(cycle_rec)
            break
        if plan.action == "wait":
            cycle_rec["wait"] = True
            cycles.append(cycle_rec)
            time.sleep(max(5, sleep_seconds))
            continue

        searx_ok = snap.get("searx") == "ok"
        if plan.command in ("wiki-search", "wiki-extract", "wiki-write", "wiki-audit") and not searx_ok:
            cycle_rec["skipped"] = "SEARCH_DOWN"
            cycles.append(cycle_rec)
            time.sleep(max(3, sleep_seconds))
            continue

        exec_model = config.model_for_command(plan.command)
        # PHASE execute: one rotate to worker model, unless command manages its own ModelBroker phases
        if plan.command in SELF_BROKERED_COMMANDS:
            handoff = {
                "ok": True,
                "switched": False,
                "model": exec_model or resolved_model,
                "via": "managed_by_pipeline_broker",
            }
        elif (exec_model or "").strip() and exec_model.strip() != resolved_model.strip():
            try:
                handoff = broker.rotate_to(exec_model, skip_lock=True)
            except Exception as exc:  # noqa: BLE001
                cycle_rec["result"] = {"ok": False, "error": f"exec_rotate: {exc}"}
                cycles.append(cycle_rec)
                if _is_mainw_blip_text(str(exc)):
                    streak = broker.note_blip(hit=True)
                    if streak >= config.outage_fail_streak_to_dormant():
                        logging.error("[hybrid] provider outage after exec_rotate — dormant")
                        cycle_rec["dormant"] = True
                        cycle_rec["reason"] = "provider_outage"
                        cycle_rec["blip_streak"] = streak
                        if not _enter_provider_dormant(broker):
                            cycle_rec["stopped"] = True
                            break
                        continue
                    continue
                break
        else:
            handoff = {"ok": True, "switched": False, "model": exec_model or resolved_model, "via": "same_as_planner"}
        cycle_rec["handoff"] = {
            k: handoff.get(k) for k in ("ok", "switched", "model", "from", "via", "attempts")
        }
        cycle_rec["running_before_exec"] = fetch_running_models().get("ready") or []
        logging.info("[hybrid] phase=execute_rotate %s running=%s", cycle_rec["handoff"], cycle_rec["running_before_exec"])
        _wait_before_plan(vault)
        logging.info(
            "[hybrid] phase=execute command=%s exec_model=%s max_files=%s max_items=%s q=%s",
            plan.command,
            exec_model,
            plan.max_files,
            plan.max_items,
            (plan.q or "")[:80],
        )
        try:
            cycle_rec["result"] = _run_step(vault, plan, hubs_apply=hubs_apply)
        except Exception as exc:  # noqa: BLE001
            logging.exception("hybrid step %s failed", plan.command)
            cycle_rec["result"] = {"ok": False, "error": str(exc)}
        if plan.command == "curate-raw":
            res_dict = cycle_rec.get("result") or {}
            written_n = len(res_dict.get("written") or [])
            deleted_n = len(res_dict.get("deleted_noise") or [])
            before_flat = int(snap.get("raw_remaining_flat") or 0)
            after_flat = int(res_dict.get("raw_remaining_flat", before_flat) or 0)
            if written_n == 0 and deleted_n == 0:
                no_progress_curate_streak += 1
            else:
                no_progress_curate_streak = 0
            ref_flat = prev_raw_flat if prev_raw_flat is not None else before_flat
            if after_flat >= ref_flat and deleted_n == 0:
                flat_raw_unchanged_streak += 1
            else:
                flat_raw_unchanged_streak = 0
            prev_raw_flat = after_flat
        else:
            no_progress_curate_streak = 0
            flat_raw_unchanged_streak = 0
        cycles.append(cycle_rec)
        err_txt = str((cycle_rec.get("result") or {}).get("error") or "")
        if err_txt and _is_mainw_blip_text(err_txt):
            streak = broker.note_blip(hit=True)
            logging.warning(
                "[hybrid] MainW blip after %s streak=%s — burst/dormant",
                plan.command,
                streak,
            )
            if streak >= config.outage_fail_streak_to_dormant():
                logging.error("[hybrid] provider outage after %s — dormant", plan.command)
                cycle_rec["dormant"] = True
                cycle_rec["reason"] = "provider_outage"
                cycle_rec["blip_streak"] = streak
                if not _enter_provider_dormant(broker):
                    cycle_rec["stopped"] = True
                    break
        elif (cycle_rec.get("result") or {}).get("ok"):
            broker.note_blip(hit=False)
        _wait_before_plan(vault)

        if once:
            break
        if stop_requested():
            logging.warning("[hybrid] stop requested after cycle %s — exit clean", n)
            break
        # Between cycles: shared-context GC (queues, sessions, todos, snapshots)
        try:
            broker.gc_shared_context()
        except Exception:  # noqa: BLE001
            broker.gc_queues()
        time.sleep(max(3, sleep_seconds))

    return {
        "ok": True,
        "cycles_run": len(cycles),
        "stopped": stop_requested(),
        "planner_model": resolved_model,
        "planner_base": resolved_base,
        "planner_resolve_source": resolved_src,
        "api_base_source": config.api_base_meta().get("source"),
        "run_id": run_id,
        "llm_usage": totals_snapshot(),
        "cycles": cycles,
    }