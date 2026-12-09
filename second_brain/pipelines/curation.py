"""Curation & Decision Pipeline: decision model (synthesis) -> tools model (stage/executor).

1. Scans Raw/ candidates in a single large context window (up to 200k tokens).
2. Decision model decides:
   - which Raw files are noise/test-pings/duplicates -> DELETE from Raw/ (archive remains in Экспорты чатов/)
   - which Raw files belong to the same topic/project -> GROUP & MERGE (N -> 1 Obsidian note)
   - which Raw files are standalone deep topics -> WRITE SINGLE (1 -> 1 Obsidian note)
3. Hands off execution tasks to the tools model (deletes junk, gathers vault RAG / Wiki links).
4. Decision model synthesizes the final Obsidian Flavored Markdown notes (with YAML Properties, Callouts, Wikilinks)
   and drains the consumed Raw files.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from .. import config
from ..gpu_lock import acquire_gpu
from ..harness import CONTINUE_AFTER_OUTPUT_LIMIT, run_agent_loop
from ..llm import extract_message_text, finish_reason_of, make_chat_openai
from ..llm_usage import configure_usage_log
from ..mainw_forensics import set_call_context
from ..model_broker import (
    ModelBroker,
    decide_token_budget_with_inkling,
    heuristic_token_budget,
)
from ..obsidian_format import ensure_frontmatter, extract_h1_title, sanitize_obsidian_note
from ..safety import assert_obsidian_writable
from ..skills import WRITE_PRELOAD_DEFAULT, with_skills
from ..thought_parse import URL_RE, extract_code_blocks, extract_sys_meta, parse_export
from ..thought_schema import verify_thought_markdown
from ..tools import tool_obsidian_put, tool_vault_delete_safe
from ..wiki_junk import filter_required_links
from .incoming_convert import maybe_convert_incoming
from .intake import slugify_title
from .thought import (
    _drop_disallowed_urls,
    _inject_required_links,
    _strip_prompt_echo,
    delete_raw_source,
    load_thought_state,
    research_related,
    save_thought_state,
)

SMOKE_TEST_PATTERNS = re.compile(
    r"(?i)(ce[-_]test|runlist\d*|smoke[-_]copilot|reply[-_]ok|simple[-_]acknowledgment|"
    r"ping[-_]runlist|cdt[-_]probe|cdt[-_]14|force[-_]a[-_]chosen[-_]title|"
    r"x[-_]post[-_]id[-_]fetch[-_]test|file[-_]focused[-_]reply[-_]ok)",
)


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def curation_state_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "curation-state.json"


def load_curation_state(vault: Path) -> dict[str, Any]:
    path = curation_state_path(vault)
    default = {
        "version": 1,
        "deleted": [],
        "groups": [],
        "singles": [],
        "failed_attempts": {},
        "updated_at": None,
    }
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("failed_attempts", {})
            return data
        return default
    except Exception:  # noqa: BLE001
        return default


def save_curation_state(vault: Path, state: dict[str, Any]) -> None:
    path = curation_state_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = now_utc()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def record_curation_failure(
    state: dict[str, Any],
    rel: str,
    reason: str | list[str] = "",
    *,
    dest_rel: str | None = None,
) -> int:
    failed_map = state.setdefault("failed_attempts", {})
    if not isinstance(failed_map, dict):
        failed_map = {}
        state["failed_attempts"] = failed_map
    rk = str(rel)
    prev = failed_map.get(rk) if isinstance(failed_map.get(rk), dict) else {}
    cnt = int(prev.get("count") or 0) + 1
    probs = [reason] if isinstance(reason, str) and reason else (list(reason) if isinstance(reason, list) else [])
    failed_map[rk] = {
        "count": cnt,
        "dest_rel": dest_rel,
        "problems": probs,
        "updated_at": now_utc(),
    }
    return cnt


def _include_cursor_exports(prefixes: list[str] | None) -> bool:
    """Raw/cursor is densest; excluded by default. Opt-in via env or explicit prefix."""
    if prefixes and any(
        p.rstrip("/").endswith("cursor") or "Raw/cursor" in p or p == "cursor" for p in prefixes
    ):
        return True
    return os.environ.get("SECOND_BRAIN_CURATE_INCLUDE_CURSOR", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def iter_curation_candidates(
    vault: Path,
    *,
    prefixes: list[str] | None = None,
    max_files: int = 30,
    retry_failed: bool = False,
) -> list[Path]:
    """Prefer flat Raw/{platform}-*.md (bots). Skip Raw/cursor/ unless explicitly allowed."""
    raw_root = vault / "Raw"
    if not raw_root.is_dir():
        return []
    include_cursor = _include_cursor_exports(prefixes)
    allow_retry = retry_failed or os.environ.get(
        "SECOND_BRAIN_CURATE_RETRY_FAILED", "0"
    ).strip().lower() in {"1", "true", "yes", "on"}
    failed_map: dict[str, Any] = {}
    if not allow_retry:
        cstate = load_curation_state(vault)
        raw_failed = cstate.get("failed_attempts")
        if isinstance(raw_failed, dict):
            failed_map = raw_failed
    max_strikes = int(os.environ.get("SECOND_BRAIN_CURATE_MAX_STRIKES", "2") or "2")
    flat: list[Path] = []
    nested: list[Path] = []
    for path in raw_root.rglob("*.md"):
        if not path.is_file() or path.name.startswith("_"):
            continue
        rel = path.relative_to(vault).as_posix()
        if "/_machine/" in f"/{rel}/" or rel.startswith("Raw/_machine/"):
            continue
        if rel.startswith("Raw/скрины/") or rel.startswith("Raw/Health/"):
            continue
        if rel.startswith("Raw/cursor/") and not include_cursor:
            continue
        if not allow_retry and failed_map:
            f_entry = failed_map.get(rel)
            if isinstance(f_entry, dict) and int(f_entry.get("count") or 0) >= max_strikes:
                continue
        if prefixes:
            if not any(
                rel.startswith(p.rstrip("/") + "/")
                or rel.startswith(p)
                or path.name.lower().startswith(p.lower())
                for p in prefixes
            ):
                continue
        # flat Raw/*.md first (bots); nested last
        if rel.count("/") == 1:
            flat.append(path)
        else:
            nested.append(path)
    candidates = sorted(flat, key=lambda p: p.name.lower()) + sorted(
        nested, key=lambda p: p.relative_to(vault).as_posix().lower()
    )
    if max_files and max_files > 0:
        return candidates[:max_files]
    return candidates


def summarize_raw_candidate(vault: Path, path: Path) -> dict[str, Any]:
    rel = path.relative_to(vault).as_posix()
    raw = path.read_text(encoding="utf-8", errors="replace")
    meta = extract_sys_meta(raw)
    parsed = parse_export(raw)
    turns = parsed.get("turns") or []
    user_texts = [
        str(t.get("text_clean") or "")[:350]
        for t in turns
        if t.get("role") == "user" and str(t.get("text_clean") or "").strip()
    ]
    asst_texts = [
        str(t.get("text_clean") or "")[:450]
        for t in turns
        if t.get("role") in ("assistant", "document") and str(t.get("text_clean") or "").strip()
    ]
    is_smoke = bool(SMOKE_TEST_PATTERNS.search(path.name)) or (
        len(raw) < 650 and SMOKE_TEST_PATTERNS.search(raw[:500])
    )
    return {
        "rel": rel,
        "name": path.name,
        "chars": len(raw),
        "title": meta.get("title") or path.stem,
        "platform": meta.get("platform") or path.name.split("-")[0],
        "turns_count": len(turns),
        "urls_count": len(parsed.get("urls") or []),
        "is_smoke_hint": is_smoke,
        "user_preview": " | ".join(user_texts[:3])[:600],
        "assistant_preview": (asst_texts[0][:600] if asst_texts else raw[:500]),
    }


def _curate_decide_tools() -> frozenset[str]:
    return config.pipeline_tools("curate_decide")


def _curate_write_tools() -> frozenset[str]:
    return config.pipeline_tools("curate_write")


def _curate_stage_tools() -> frozenset[str]:
    return config.pipeline_tools("curate_stage")


# Backward-compatible aliases (resolved at import from YAML/code defaults).
CURATE_DECIDE_TOOLS = _curate_decide_tools()
CURATE_WRITE_TOOLS = _curate_write_tools()


def _parse_json_object(text: str) -> dict[str, Any]:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", cleaned)
        if m:
            return json.loads(m.group(0))
        raise


def _strip_md_fences(text: str) -> str:
    body = (text or "").strip()
    if body.startswith("```"):
        body = re.sub(r"^```(?:markdown|md|json)?\s*", "", body)
        body = re.sub(r"\s*```$", "", body)
    return body.strip()


def _curate_allow_delegate() -> bool:
    return config.allow_delegate_default()


def _oneshot_text(
    *,
    model: str,
    system: str,
    user: str,
    max_tokens: int,
    phase: str,
    temperature: float = 0.1,
    timeout: int | None = None,
    max_continuations: int = 2,
) -> str:
    to = int(timeout) if timeout is not None else config.provider_timeout_sec()
    llm = make_chat_openai(
        model,
        thinking=False,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=to,
        max_retries=1,
    )
    msgs: list[Any] = [SystemMessage(content=system), HumanMessage(content=user)]
    resp = llm.invoke(msgs)
    text = extract_message_text(resp, model=model, phase=phase, command="curate-raw")
    chunks = [text]
    working = msgs + [resp]
    for _ in range(max(0, int(max_continuations))):
        if finish_reason_of(resp) not in {"length", "max_tokens", "max_length"}:
            break
        logging.info("[curation] output-limit continuation for phase=%s", phase)
        cont = working + [HumanMessage(content=CONTINUE_AFTER_OUTPUT_LIMIT)]
        try:
            resp = llm.invoke(cont)
        except Exception as exc:  # noqa: BLE001
            logging.warning("[curation] continuation failed: %s", exc)
            break
        piece = extract_message_text(resp, model=model, phase=phase, command="curate-raw")
        if not piece:
            break
        chunks.append(piece)
        working = cont + [resp]
    return "".join(chunks)


def decide_curation_plan(
    vault: Path,
    summaries: list[dict[str, Any]],
    *,
    decision_model: str = "",
) -> dict[str, Any]:
    """Stage 1: decision model analyzes the batch and decides delete vs group-merge vs single."""
    dmodel = (decision_model or config.decision_model()).strip()
    families = config.vault_families()
    fallback_system = (
        f"You are the Strategic Curation Architect (`{dmodel}`) for the Obsidian Second Brain.\n"
        "Analyze the batch of raw candidates from `Raw/` and assign EVERY file to exactly one of 3 categories:\n"
        "1. `delete`: smoke tests (`ce-test`, `runlist`, `smoke`, `ping`, `Reply_OK`, `Simple_acknowledgment`), "
        "empty throwaway fragments, or exact duplicates.\n"
        "2. `groups`: merge 2..N files covering the SAME topic, project, or technology stack into ONE canonical note.\n"
        "3. `singles`: standalone high-value chats that warrant 1 dedicated note.\n\n"
        "You may check existing vault structure via `vault_rag`, `vault_grep`, `obsidian_search`, `obsidian_list`, "
        "or `obsidian_get` before answering. Do not run multi-step web search loops in Phase 1.\n"
        f"Allowed families (`family`): {', '.join(families)}.\n"
        f"Titles (`title`): concrete topical titles in note language ({config.note_language()}); "
        "no dates or bot prefixes.\n"
        "When finished, return ONLY valid JSON matching the schema (no tool calls):\n"
        "{\n"
        '  "delete": [{"rel": "Raw/...", "reason": "smoke test / ping / duplicate"}],\n'
        '  "groups": [\n'
        "    {\n"
        '      "title": "Topical title of merged note",\n'
        '      "family": "Startups",\n'
        '      "rels": ["Raw/file1.md", "Raw/file2.md"],\n'
        '      "tags": ["chat-export", "gtm"],\n'
        '      "reason": "why these files are merged into one note"\n'
        "    }\n"
        "  ],\n"
        '  "singles": [\n'
        "    {\n"
        '      "title": "Topical title of standalone note",\n'
        '      "family": "Work-Dev",\n'
        '      "rel": "Raw/file3.md",\n'
        '      "tags": ["superset"],\n'
        '      "reason": "standalone technical analysis"\n'
        "    }\n"
        "  ]\n"
        "}"
    )
    system = config.load_prompt("curate_decide.md", fallback_system)
    compact_rows = [
        {
            "rel": s["rel"],
            "chars": s["chars"],
            "turns": s["turns_count"],
            "is_smoke_hint": s["is_smoke_hint"],
            "title": s["title"],
            "user": s["user_preview"][:300],
            "assistant": s["assistant_preview"][:300],
        }
        for s in summaries
    ]
    user = (
        f"Total candidates: {len(compact_rows)}.\n"
        "Group related chats into `groups` (N -> 1 note), send smoke/test noise to `delete`, "
        "and place standalone valuable topics into `singles`.\n"
        "You may inspect the vault via vault_rag or obsidian_search to check duplicates and family fit, "
        "then return ONLY valid JSON without tool calls.\n\n"
        f"CANDIDATES_JSON:\n{json.dumps(compact_rows, ensure_ascii=False, indent=2)}"
    )
    set_call_context(phase="curate-decide", command="curate-raw", decision_model=dmodel)
    sid = f"curate-decide-{dt.date.today().isoformat()}"
    text = ""
    try:
        loop_res = run_agent_loop(
            user,
            model=dmodel,
            max_steps=config.pipeline_max_steps("curate_decide", default=6),
            max_tokens=config.pipeline_max_tokens("curate_decide", default=3200),
            system_prompt=system,
            include_tools=set(_curate_decide_tools()),
            agent_name="curate-decide",
            session_id=sid,
            enable_history=True,
            enable_grounding=True,
            enable_delegate=False,
        )
        if loop_res.get("ok"):
            text = str(loop_res.get("answer") or "")
        else:
            logging.warning("[curate-decide] agent loop failed: %s", loop_res.get("error"))
    except Exception as exc:  # noqa: BLE001
        logging.warning("[curate-decide] agent loop error: %s", exc)
    if not text.strip():
        text = _oneshot_text(
            model=dmodel,
            system=system,
            user=user,
            max_tokens=config.pipeline_max_tokens("curate_decide", default=3200),
            phase="curate-decide",
        )
    try:
        plan = _parse_json_object(text)
    except Exception as exc:  # noqa: BLE001
        logging.warning("[curate-decide] JSON parse failed, oneshot retry: %s", exc)
        text = _oneshot_text(
            model=dmodel,
            system=system,
            user=user + "\n\nВерни ТОЛЬКО JSON, без пояснений.",
            max_tokens=config.pipeline_max_tokens("curate_decide", default=3200),
            phase="curate-decide",
        )
        plan = _parse_json_object(text)
    _ = vault  # kept for API symmetry / future FS checks
    return {
        "decision_model": dmodel,
        "delete": list(plan.get("delete") or []),
        "groups": list(plan.get("groups") or []),
        "singles": list(plan.get("singles") or []),
    }


def _task_metrics(vault: Path, rels: list[str], related: list[dict[str, Any]]) -> dict[str, Any]:
    total_chars = 0
    code_blocks = 0
    code_lines = 0
    urls_count = 0
    for rel in rels:
        p = vault / rel
        if not p.is_file():
            continue
        raw = p.read_text(encoding="utf-8", errors="replace")
        total_chars += len(raw)
        parsed = parse_export(raw)
        urls_count += len(parsed.get("urls") or [])
        blocks = extract_code_blocks(raw)
        code_blocks += len(blocks)
        code_lines += sum(len(b.splitlines()) for b in blocks)
    return {
        "source_count": len(rels),
        "total_chars": total_chars,
        "code_blocks_count": code_blocks,
        "code_lines_total": code_lines,
        "urls_count": urls_count,
        "rag_hits_count": len(related),
    }


def execute_inkling_stage_prep(
    vault: Path,
    *,
    delete_items: list[dict[str, Any]],
    write_tasks: list[dict[str, Any]],
    executor_model: str = "",
    use_agent_loop: bool = False,
    broker: ModelBroker | None = None,
) -> dict[str, Any]:
    """Stage 2: inkling deletes noise, gathers RAG, and decides max_tokens per note."""
    emodel = (executor_model or config.agent_model()).strip()
    deleted_ok: list[dict[str, str]] = []
    delete_errors: list[str] = []

    for row in delete_items:
        rel = str(row.get("rel") or "").strip().lstrip("/")
        reason = str(row.get("reason") or "curated_noise")
        if not rel or not (vault / rel).is_file():
            continue
        try:
            res = tool_vault_delete_safe(rel)
            deleted_ok.append({"rel": rel, "reason": reason, "result": res})
            logging.info("[curation:inkling] deleted noise %s (%s)", rel, reason)
        except Exception as exc:  # noqa: BLE001
            delete_errors.append(f"{rel}: {exc}")

    enriched_tasks: list[dict[str, Any]] = []
    for task in write_tasks:
        title = str(task.get("title") or "").strip()
        family = str(task.get("family") or "Ideas").strip()
        if family not in config.vault_families():
            family = config.discover_or_register_family(family, vault=vault)
        rels = [str(r).strip().lstrip("/") for r in (task.get("rels") or []) if str(r).strip()]
        if not rels and task.get("rel"):
            rels = [str(task["rel"]).strip().lstrip("/")]
        rels = [r for r in rels if (vault / r).is_file()]
        if not rels:
            continue

        combined_text = "\n\n".join(
            (vault / r).read_text(encoding="utf-8", errors="replace")[:15_000] for r in rels
        )
        queries = [title, *(Path(r).stem.replace("_", " ") for r in rels[:3])]
        related, _errs = research_related(vault, queries, combined_text)
        required_links = filter_required_links(
            [
                hit["path"]
                for hit in related
                if hit.get("why") == "wiki-title-in-source"
            ]
        )[:6]
        metrics = _task_metrics(vault, rels, related)
        budget = decide_token_budget_with_inkling(metrics, model=emodel, broker=broker)
        dest_rel = f"{family}/{slugify_title(title)}.md"
        enriched_tasks.append(
            {
                **task,
                "family": family,
                "title": title,
                "rels": rels,
                "dest_rel": dest_rel,
                "related": related,
                "required_links": required_links,
                "metrics": metrics,
                "recommended_max_tokens": budget["recommended_max_tokens"],
                "token_budget_reason": budget.get("reason"),
                "token_budget_source": budget.get("source"),
            }
        )
        logging.info(
            "[curation:inkling] max_tokens=%s for %s (%s)",
            budget["recommended_max_tokens"],
            dest_rel,
            budget.get("reason"),
        )

    inkling_agent_summary = None
    # Default on: inkling stage prep is a real agent loop (vault_rag / grep / web recon).
    agent_loop_env = (config.env("CURATION_INKLING_AGENT_LOOP", "1") or "1").strip().lower()
    agent_loop_on = use_agent_loop and agent_loop_env not in {"0", "false", "off", "no"}
    if agent_loop_on and enriched_tasks:
        task_list_preview = [
            {
                "title": t["title"],
                "family": t["family"],
                "dest_rel": t["dest_rel"],
                "sources": t["rels"],
                "recommended_max_tokens": t.get("recommended_max_tokens"),
            }
            for t in enriched_tasks[:6]
        ]
        dmodel = config.decision_model()
        stage_system = config.load_prompt(
            "inkling_vault_hands.md",
            (
                f"You are the Vault & Web Reconnaissance Hands (`{emodel}`) for curator `{dmodel}`. "
                "Iterate freely across vault_rag, vault_grep, obsidian_search, obsidian_get, load_skill, "
                "and web tools to map overlaps, canonical wikilinks, and domain context for the planned notes."
            ),
        )
        agent_prompt = (
            f"You are the reconnaissance and execution agent `{emodel}` working in tandem with curator `{dmodel}`.\n"
            f"Planned curation tasks:\n{json.dumps(task_list_preview, ensure_ascii=False, indent=2)}\n\n"
            "Run thorough vault and web reconnaissance across the planned topics (using `vault_rag`, `vault_grep`, "
            "`obsidian_search`, `obsidian_get`, `load_skill`, and web tools when external verification is needed) "
            "to identify existing overlapping notes, canonical `[[wikilinks]]`, and key domain facts.\n"
            'Return a structured JSON report: {"status": "ready", "existing_overlaps": [...], "dossier_notes": [...]}.'
        )
        try:
            import datetime as _dt

            curate_sid = f"curate-inkling-{_dt.date.today().isoformat()}"
            loop_res = run_agent_loop(
                agent_prompt,
                model=emodel,
                max_steps=config.pipeline_max_steps("curate_stage", default=16),
                max_tokens=config.pipeline_max_tokens("curate_stage", default=8192),
                system_prompt=stage_system,
                include_tools=set(_curate_stage_tools()) - {"obsidian_put", "obsidian_patch", "obsidian_append"},
                agent_name="inkling-stage-executor",
                session_id=curate_sid,
                enable_history=True,
                enable_grounding=True,
                enable_delegate=False,
            )
            stage_answer = str(loop_res.get("answer") or "")[:24000]
            inkling_agent_summary = {
                "ok": loop_res.get("ok"),
                "model": emodel,
                "steps": loop_res.get("steps"),
                "answer": stage_answer,
            }
            if stage_answer:
                for t in enriched_tasks:
                    t.setdefault("stage_dossier", stage_answer)
        except Exception as exc:  # noqa: BLE001
            logging.warning("[curation:inkling] agent loop skipped: %s", exc)
            inkling_agent_summary = {"ok": False, "model": emodel, "error": str(exc)}
    else:
        inkling_agent_summary = {
            "ok": True,
            "model": emodel,
            "skipped": "agent_loop_off",
        }

    return {
        "executor_model": emodel,
        "deleted": deleted_ok,
        "delete_errors": delete_errors,
        "tasks": enriched_tasks,
        "inkling_agent": inkling_agent_summary,
    }


def repair_missing_sections(
    vault: Path,
    draft: str,
    task: dict[str, Any],
    *,
    writer_model: str = "",
    problems: list[str] | None = None,
    all_urls: list[str] | None = None,
    broker: ModelBroker | None = None,
) -> str:
    """Ask decision model to append only missing final sections (Ход / Источники)."""
    missing = [p for p in (problems or []) if p.startswith("missing:## ") or p.startswith("thin:## ")]
    if not missing:
        return draft
    wmodel = (writer_model or config.decision_model()).strip()
    title = str(task.get("title") or "")
    family = str(task.get("family") or "")
    required_links = filter_required_links(list(task.get("required_links") or []))
    urls = list(all_urls or [])
    h2, h3 = config.required_thought_headings()
    system = (
        "You append missing final sections of a second-brain note.\n"
        "You may check the vault via vault_rag / obsidian_get / load_skill before answering.\n"
        "Keep already-written text. Return ONLY the missing markdown sections "
        f"(starting from later H2 such as `{h2[-2] if len(h2) >= 2 else h2[-1]}` "
        f"and/or `{h2[-1]}` with `{h3[0]}` and `{h3[1]}`).\n"
        f"Do not repeat the H1 or earlier sections like `{h2[0]}`, `{h2[1]}`, `{h2[2]}`.\n"
        f"{config.note_language_instruction()}"
    )
    user = (
        f"TITLE: {title}\n"
        f"FAMILY: {family}\n"
        f"MISSING: {missing}\n"
        f"REQUIRED_LINKS: {required_links}\n"
        f"ALLOWED_URLS: {urls[:30]}\n\n"
        f"EXISTING_DRAFT:\n{draft[-16000:]}"
    )
    set_call_context(phase="curate-repair", command="curate-raw", title=title)
    want_delegate = _curate_allow_delegate() and broker is not None
    tools = set(_curate_write_tools()) - {"obsidian_put", "obsidian_patch", "obsidian_append"}
    if not want_delegate:
        tools.discard("delegate_to_inkling")
    sid = f"curate-write-{(family or 'vault').lower()}-{dt.date.today().isoformat()}"
    addon = ""
    try:
        loop_res = run_agent_loop(
            user,
            model=wmodel,
            max_steps=min(3, config.pipeline_max_steps("curate_write", default=3)),
            max_tokens=8192,
            system_prompt=system,
            include_tools=tools,
            agent_name="curate-repair",
            session_id=sid,
            enable_history=True,
            enable_grounding=True,
            enable_delegate=want_delegate,
            broker=broker if want_delegate else None,
        )
        if loop_res.get("ok"):
            addon = str(loop_res.get("answer") or "")
    except Exception as exc:  # noqa: BLE001
        logging.warning("[curate-repair] agent loop error: %s", exc)
    if not addon.strip():
        addon = _oneshot_text(
            model=wmodel,
            system=system,
            user=user,
            max_tokens=8192,
            phase="curate-repair",
            timeout=240,
        )
    addon = _strip_md_fences(addon)
    if not addon.strip():
        return draft
    body = draft.rstrip() + "\n\n" + addon.strip() + "\n"
    body = _inject_required_links(body, required_links)
    body = _drop_disallowed_urls(body, urls)
    _ = vault
    return body


def synthesize_curated_note(
    vault: Path,
    task: dict[str, Any],
    *,
    writer_model: str = "",
    max_tokens: int = 0,
    broker: ModelBroker | None = None,
) -> dict[str, Any]:
    """Stage 3: decision model synthesizes 1 rich Obsidian note from 1..N grouped Raw files and drains Raw."""
    wmodel = (writer_model or config.decision_model()).strip()
    title = str(task["title"])
    family = str(task["family"])
    dest_rel = str(task["dest_rel"])
    rels: list[str] = list(task["rels"])
    related: list[dict[str, str]] = list(task.get("related") or [])
    required_links: list[str] = filter_required_links(list(task.get("required_links") or []))
    tags: list[str] = [str(t) for t in (task.get("tags") or []) if str(t).strip()]
    budget = int(max_tokens or task.get("recommended_max_tokens") or 0)
    if budget <= 0:
        metrics = task.get("metrics") or _task_metrics(vault, rels, related)
        budget = heuristic_token_budget(
            source_count=int(metrics.get("source_count") or len(rels) or 1),
            total_chars=int(metrics.get("total_chars") or 0),
            code_blocks_count=int(metrics.get("code_blocks_count") or 0),
            code_lines_total=int(metrics.get("code_lines_total") or 0),
            urls_count=int(metrics.get("urls_count") or 0),
            rag_hits_count=int(metrics.get("rag_hits_count") or 0),
        )

    assert_obsidian_writable(dest_rel)

    source_blobs: list[str] = []
    all_urls: list[str] = []
    seen_urls: set[str] = set()
    export_archives: list[str] = []

    for rel in rels:
        p = vault / rel
        if not p.is_file():
            continue
        raw = p.read_text(encoding="utf-8", errors="replace")
        parsed = parse_export(raw)
        for u in parsed.get("urls") or []:
            if u not in seen_urls:
                seen_urls.add(u)
                all_urls.append(u)
        for u in URL_RE.findall(raw):
            u_clean = u.rstrip(".,;:")
            if u_clean not in seen_urls:
                seen_urls.add(u_clean)
                all_urls.append(u_clean)

        exp_cand = vault.parent / "Экспорты чатов" / p.name
        if exp_cand.is_file():
            export_archives.append(f"Экспорты чатов/{p.name}")

        # Include generous cleaned turns (200k context allows full multi-chat synthesis)
        per_file_budget = max(8_000, min(35_000, 90_000 // max(1, len(rels))))
        excerpt = raw[:per_file_budget]
        source_blobs.append(f"=== ИСТОЧНИК {rel} ===\n{excerpt}")

    stage_dossier_txt = str(task.get("stage_dossier") or "")
    if stage_dossier_txt:
        for u in URL_RE.findall(stage_dossier_txt):
            u_clean = u.rstrip(".,;:")
            if u_clean not in seen_urls:
                seen_urls.add(u_clean)
                all_urls.append(u_clean)

    related_blobs: list[str] = []
    for hit in related[:5]:
        rpath = str(hit.get("path") or "")
        rp = vault / rpath
        if rp.is_file():
            related_blobs.append(f"### {rpath}\n{rp.read_text(encoding='utf-8', errors='replace')[:800]}")

    dossier_meta = {
        "title": title,
        "family": family,
        "target_path": dest_rel,
        "mode": "group-merge" if len(rels) > 1 else "single",
        "merged_sources_count": len(rels),
        "reason": task.get("reason"),
        "tags": tags,
        "required_links": required_links,
        "related_notes": [r.get("path") for r in related],
        "allowed_urls": all_urls[:50],
        "export_archives": export_archives,
        "stage_dossier": task.get("stage_dossier"),
    }

    system = with_skills(config.load_prompt("thought_write.md"), WRITE_PRELOAD_DEFAULT)
    system = (
        system.rstrip()
        + "\n\nYou are the MoE synthesis author inside the vault. Anchor on the domain terminology "
        "in CURATION_DOSSIER, SOURCES, and RELATED_VAULT_NOTES to activate your domain experts. "
        "Before the final answer you may use `load_skill(obsidian-markdown)`, "
        "`vault_rag` / `vault_grep` / `obsidian_get` on `{Family}/_HOME` and neighboring notes, "
        "or `delegate_to_inkling` if critical external facts are missing. "
        "Final answer: ONLY the markdown note (no tool calls)."
    )
    group_hint = (
        f"GROUP SYNTHESIS (N -> 1): merge all knowledge, architectural decisions, conclusions, comparisons, "
        f"CLI/config snippets, and code from all {len(rels)} source chats into one exhaustive, unabridged "
        "long-form engineering reference note without losing technical detail."
        if len(rels) > 1
        else (
            "Write an exhaustive, unabridged long-form technical/domain reference note from the source chat: "
            "preserve every code block, SQL/CLI command, configuration snippet, comparison table, mathematical "
            "or architectural derivation, and operational edge case in full detail."
        )
    )
    user = f"""\
Synthesize one deep second-brain note (Obsidian Flavored Markdown per `obsidian-markdown` skill).
{group_hint}

CURATION_DOSSIER:
{json.dumps(dossier_meta, ensure_ascii=False, indent=2)}

SOURCES ({len(rels)} files):
{chr(10).join(source_blobs)}

RELATED_VAULT_NOTES:
{chr(10).join(related_blobs) if related_blobs else "(none)"}

{config.note_language_instruction()}
Return ONLY document markdown with YAML frontmatter (`---`), `# {{title}}`, callout `> [!abstract]`, and required sections:
{config.thought_headings_block()}
"""
    set_call_context(
        phase="curate-write",
        command="curate-raw",
        title=title,
        dest_rel=dest_rel,
        source_count=len(rels),
        max_tokens=budget,
    )
    want_delegate = _curate_allow_delegate() and broker is not None
    tools = set(_curate_write_tools()) - {"obsidian_put", "obsidian_patch", "obsidian_append"}
    if want_delegate:
        tools.add("delegate_to_inkling")
        tools.discard("web_search")
        tools.discard("fetch_url")
        tools.discard("scrape_site")
    else:
        tools.discard("delegate_to_inkling")
    sid = f"curate-write-{family.lower()}-{dt.date.today().isoformat()}"
    dest_path = vault / dest_rel
    pre_mtime = dest_path.stat().st_mtime if dest_path.is_file() else 0.0
    draft = ""
    try:
        loop_res = run_agent_loop(
            user,
            model=wmodel,
            max_steps=config.pipeline_max_steps("curate_write", default=3),
            max_tokens=budget,
            system_prompt=system,
            include_tools=tools,
            agent_name="curate-write",
            session_id=sid,
            enable_history=True,
            enable_grounding=True,
            enable_delegate=want_delegate,
            broker=broker if want_delegate else None,
        )
        if loop_res.get("ok"):
            draft = str(loop_res.get("answer") or "")
        else:
            logging.warning("[curate-write] agent loop failed for %s: %s", dest_rel, loop_res.get("error"))
    except Exception as exc:  # noqa: BLE001
        logging.warning("[curate-write] agent loop error for %s: %s", dest_rel, exc)
    if (len(draft.strip()) < 200 or "# " not in draft) and dest_path.is_file():
        try:
            if dest_path.stat().st_mtime >= pre_mtime and pre_mtime > 0:
                disk_text = dest_path.read_text(encoding="utf-8", errors="replace")
                if len(disk_text.strip()) > len(draft.strip()):
                    draft = disk_text
        except OSError:
            pass
    if not draft.strip():
        draft = _oneshot_text(
            model=wmodel,
            system=system,
            user=user,
            max_tokens=budget,
            phase="curate-write",
            temperature=0.2,
            timeout=420,
        )
    draft = _strip_md_fences(draft)
    draft = _strip_prompt_echo(draft)
    draft = _inject_required_links(draft, required_links)
    if related and "### Заметки" in draft:
        home_link = f"[[{family}/_HOME]]"
        if "[[" not in draft.split("### Заметки", 1)[-1]:
            draft = draft.replace("### Заметки", f"### Заметки\n- {home_link}", 1)
    draft = _drop_disallowed_urls(draft, all_urls)
    draft = sanitize_obsidian_note(draft, note_rel=dest_rel, vault_root=str(vault))
    draft = _drop_disallowed_urls(draft, all_urls)
    draft = sanitize_obsidian_note(draft, note_rel=dest_rel, vault_root=str(vault))
    draft = ensure_frontmatter(
        draft,
        title=extract_h1_title(draft, title),
        family=family,
        note_type="merged-thought" if len(rels) > 1 else "thought",
        status="active",
        tags=[family.lower(), *tags],
        sources=export_archives or None,
    )
    problems = verify_thought_markdown(
        draft,
        code_blocks=[],
        allowed_urls=all_urls,
        required_links=required_links,
    )
    repaired = False
    if any(p.startswith("missing:## ") or p.startswith("thin:## ") for p in problems):
        logging.warning("curation repairing sections for %s: %s", dest_rel, problems)
        draft = repair_missing_sections(
            vault,
            draft,
            task,
            writer_model=wmodel,
            problems=problems,
            all_urls=all_urls,
            broker=broker,
        )
        draft = _drop_disallowed_urls(draft, all_urls)
        draft = sanitize_obsidian_note(draft, note_rel=dest_rel, vault_root=str(vault))
        draft = _drop_disallowed_urls(draft, all_urls)
        draft = sanitize_obsidian_note(draft, note_rel=dest_rel, vault_root=str(vault))
        draft = ensure_frontmatter(
            draft,
            title=extract_h1_title(draft, title),
            family=family,
            note_type="merged-thought" if len(rels) > 1 else "thought",
            status="active",
            tags=[family.lower(), *tags],
            sources=export_archives or None,
        )
        problems = verify_thought_markdown(
            draft,
            code_blocks=[],
            allowed_urls=all_urls,
            required_links=required_links,
        )
        repaired = True
    # Soft problems: don't block write for empty_markdown_link or residual url_not_in_source after sanitize
    hard = [
        p
        for p in problems
        if p != "empty_markdown_link" and not p.startswith("url_not_in_source:")
    ]
    if hard:
        logging.warning("curation verify problems for %s: %s", dest_rel, hard)
        return {
            "ok": False,
            "dest_rel": dest_rel,
            "rels": rels,
            "problems": hard,
            "max_tokens": budget,
            "repaired": repaired,
        }
    if problems:
        logging.warning("curation soft verify ignored for %s: %s", dest_rel, problems)

    try:
        from ..revisions import snapshot_before_write

        snapshot_before_write(vault, dest_rel, op="overwrite", command="curate-raw")
    except Exception as exc:  # noqa: BLE001
        logging.warning("curate revision snapshot failed for %s: %s", dest_rel, exc)
    put_res = tool_obsidian_put(dest_rel, draft if draft.endswith("\n") else draft + "\n")
    if "http=2" not in put_res:
        return {"ok": False, "dest_rel": dest_rel, "rels": rels, "error": put_res}

    deleted_raws: list[str] = []
    tstate = load_thought_state(vault)
    for idx, rel in enumerate(rels):
        if delete_raw_source(vault, rel):
            deleted_raws.append(rel)
        tstate.setdefault("items", {})[rel] = {
            "status": "written",
            "family": family,
            "target_path": dest_rel,
            "target_mode": "group-merge" if len(rels) > 1 else "create",
            "merged_into": dest_rel if len(rels) > 1 else None,
            "merge_primary": rels[0] if idx > 0 else None,
            "write_backend": f"curation-{wmodel}",
            "raw_deleted": rel in deleted_raws,
            "error": None,
            "updated_at": now_utc(),
        }
    save_thought_state(vault, tstate)
    logging.info(
        "[curation] wrote %s (merged=%d sources, deleted_raw=%d)",
        dest_rel,
        len(rels),
        len(deleted_raws),
    )
    return {
        "ok": True,
        "dest_rel": dest_rel,
        "family": family,
        "title": title,
        "mode": "group-merge" if len(rels) > 1 else "single",
        "sources": rels,
        "deleted_raws": deleted_raws,
        "max_tokens": budget,
        "repaired": repaired,
        "token_budget_source": task.get("token_budget_source"),
    }


def run_curate_raw(
    vault: Path,
    *,
    prefixes: list[str] | None = None,
    max_files: int = 20,
    max_write_tasks: int = 5,
    dry_run: bool = False,
    use_inkling_agent: bool = True,
) -> dict[str, Any]:
    """Full curation via ModelBroker queues: qwen4 decide -> inkling prep/budget -> qwen4 synthesize."""
    configure_usage_log(vault)
    lock = acquire_gpu(vault, "curate-raw")
    broker = ModelBroker(vault)
    decision = config.decision_model()
    executor = config.agent_model()
    try:
        incoming_stats = maybe_convert_incoming(vault)
        if incoming_stats is not None:
            logging.info(
                "[curate-raw] incoming-convert converted=%s skipped_empty=%s errors=%s",
                incoming_stats.get("converted"),
                incoming_stats.get("skipped_empty"),
                len(incoming_stats.get("errors") or []),
            )
        candidates = iter_curation_candidates(vault, prefixes=prefixes, max_files=max_files)
        if not candidates:
            return {"ok": True, "candidates": 0, "deleted": [], "written": []}

        summaries = [summarize_raw_candidate(vault, p) for p in candidates]

        # Phase 1: ALL decision work on qwen4, then rotate to inkling
        logging.info("[curate-raw] PHASE1 rotate/drain decision=%s", decision)
        broker.enqueue(decision, "decide-curation-plan", {"candidates": len(summaries)})
        plan_holder: dict[str, Any] = {}

        def _phase1_handler(_job: dict[str, Any]) -> dict[str, Any]:
            plan_holder["plan"] = decide_curation_plan(vault, summaries, decision_model=decision)
            return {"ok": True}

        broker.drain_model_queue(decision, _phase1_handler, skip_lock=True)
        plan = plan_holder.get("plan") or {
            "decision_model": decision,
            "delete": [],
            "groups": [],
            "singles": [],
        }

        delete_map: dict[str, str] = {}
        for d in plan.get("delete") or []:
            r = str(d.get("rel") or "").strip()
            if r:
                delete_map[r] = str(d.get("reason") or "llm_delete")
        for s in summaries:
            if s["is_smoke_hint"] and s["rel"] not in delete_map:
                delete_map[s["rel"]] = "smoke_test_pattern"

        delete_items = [{"rel": r, "reason": reason} for r, reason in delete_map.items()]
        write_tasks: list[dict[str, Any]] = []
        for g in plan.get("groups") or []:
            clean_rels = [r for r in (g.get("rels") or []) if r not in delete_map]
            if len(clean_rels) >= 2:
                write_tasks.append({**g, "rels": clean_rels, "kind": "group"})
            elif len(clean_rels) == 1:
                write_tasks.append({**g, "rel": clean_rels[0], "rels": clean_rels, "kind": "single"})
        for s in plan.get("singles") or []:
            r = str(s.get("rel") or "").strip()
            if r and r not in delete_map:
                write_tasks.append({**s, "rels": [r], "kind": "single"})

        if max_write_tasks > 0:
            write_tasks = write_tasks[:max_write_tasks]

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "decision_model": plan.get("decision_model", decision),
                "candidates": len(candidates),
                "broker": {"active_model": broker._state.get("active_model")},
                "plan_delete": delete_items,
                "plan_groups": [t for t in write_tasks if len(t.get("rels") or []) > 1],
                "plan_singles": [t for t in write_tasks if len(t.get("rels") or []) == 1],
            }

        # Phase 2: rotate once to inkling, drain entire prep batch (no mid-phase swap)
        logging.info("[curate-raw] PHASE2 rotate/drain executor=%s", executor)
        broker.enqueue(
            executor,
            "inkling-stage-prep",
            {"delete_count": len(delete_items), "write_count": len(write_tasks)},
        )
        stage2_holder: dict[str, Any] = {}

        def _phase2_handler(_job: dict[str, Any]) -> dict[str, Any]:
            stage2_holder["stage2"] = execute_inkling_stage_prep(
                vault,
                delete_items=delete_items,
                write_tasks=write_tasks,
                executor_model=executor,
                use_agent_loop=use_inkling_agent,
                broker=broker,
            )
            return {"ok": True}

        broker.drain_model_queue(executor, _phase2_handler, skip_lock=True)
        stage2 = stage2_holder.get("stage2") or {
            "executor_model": executor,
            "deleted": [],
            "tasks": [],
            "inkling_agent": None,
        }

        # Phase 3: rotate back to qwen4 once, synthesize entire batch warm
        logging.info("[curate-raw] PHASE3 rotate/drain decision=%s writes=%d", decision, len(stage2.get("tasks") or []))
        written: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for task in stage2.get("tasks") or []:
            broker.enqueue(
                decision,
                "synthesize-note",
                {
                    "dest_rel": task.get("dest_rel"),
                    "recommended_max_tokens": task.get("recommended_max_tokens"),
                },
            )

        def _phase3_handler(job: dict[str, Any]) -> dict[str, Any]:
            dest = str((job.get("payload") or {}).get("dest_rel") or "")
            task = next((t for t in stage2.get("tasks") or [] if t.get("dest_rel") == dest), None)
            if not task:
                return {"ok": False, "error": f"missing task for {dest}"}
            res = synthesize_curated_note(
                vault,
                task,
                writer_model=decision,
                max_tokens=int(task.get("recommended_max_tokens") or 0),
                broker=broker,
            )
            if res.get("ok"):
                written.append(res)
            else:
                failed.append(res)
            return res

        broker.drain_model_queue(decision, _phase3_handler, skip_lock=True)

        cstate = load_curation_state(vault)
        cstate.setdefault("deleted", []).extend(stage2.get("deleted") or [])
        failed_map = cstate.setdefault("failed_attempts", {})
        if not isinstance(failed_map, dict):
            failed_map = {}
            cstate["failed_attempts"] = failed_map
        for w in written:
            for r in w.get("sources") or []:
                failed_map.pop(str(r), None)
            if w.get("mode") == "group-merge":
                cstate.setdefault("groups", []).append(w)
            else:
                cstate.setdefault("singles", []).append(w)
        for f in failed:
            probs = f.get("problems") or ([f.get("error")] if f.get("error") else [])
            for r in f.get("rels") or []:
                rk = str(r)
                cnt = record_curation_failure(
                    cstate, rk, probs, dest_rel=f.get("dest_rel")
                )
                if cnt >= 2:
                    logging.warning(
                        "[curate-raw] quarantined %s after %d failed attempts (dest=%s problems=%s)",
                        rk,
                        cnt,
                        f.get("dest_rel"),
                        probs,
                    )
        save_curation_state(vault, cstate)

        return {
            "ok": len(failed) == 0,
            "decision_model": plan.get("decision_model", decision),
            "executor_model": stage2.get("executor_model", executor),
            "candidates_scanned": len(candidates),
            "deleted_noise": stage2.get("deleted") or [],
            "inkling_agent": stage2.get("inkling_agent"),
            "token_budgets": [
                {
                    "dest_rel": t.get("dest_rel"),
                    "recommended_max_tokens": t.get("recommended_max_tokens"),
                    "reason": t.get("token_budget_reason"),
                    "source": t.get("token_budget_source"),
                }
                for t in stage2.get("tasks") or []
            ],
            "broker_active_model": broker._state.get("active_model"),
            "written": written,
            "failed": failed,
        }
    finally:
        lock.release()
