"""Curation pipeline: qwen decide/synthesize; inkling research on demand (links, not summaries).

1. Scans Raw/ candidates in a single large context window (up to 200k tokens).
2. Decision model (qwen) decides delete / group / single.
3. Stage prep (Python): deletes noise, research_related, heuristic token budgets.
   Optional batch inkling agent loop is OFF by default (CURATION_INKLING_AGENT_LOOP=0).
4. Decision model synthesizes notes; may call vault_deep_search / delegate_to_inkling for facts.
"""

from __future__ import annotations

import datetime as dt
import inspect
import json
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from langchain_core.messages import HumanMessage, SystemMessage

from .. import config
from ..card_identity import load_cards, resolve_card
from ..gpu_lock import acquire_gpu
from ..harness import _missing_required_headings, run_agent_loop, stitch_continuations
from ..llm import extract_message_text, invoke_with_upstream_retry, make_chat_openai
from ..llm_usage import configure_usage_log
from ..mainw_forensics import set_call_context
from ..model_broker import (
    ModelBroker,
    decide_token_budget_with_inkling,
    heuristic_token_budget,
)
from ..obsidian_format import (
    FRONTMATTER_RE,
    drop_repeated_list_items,
    ensure_frontmatter,
    extract_h1_title,
    keep_last_document,
    sanitize_obsidian_note,
    today_iso,
)
from ..safety import assert_obsidian_writable
from ..skills import (
    DECIDE_PRELOAD_DEFAULT,
    PLANNER_PRELOAD_DEFAULT,
    WRITE_PRELOAD_DEFAULT,
    with_skills,
)
from ..temporal import (
    content_retention,
    drop_restated_lines,
    merge_inplace_with_evolution,
    salvage_lost_content,
    source_dates_for_paths,
    span_from_dates,
    upsert_temporal_frontmatter,
)
from ..thought_parse import URL_RE, extract_code_blocks, extract_sys_meta, parse_export
from ..thought_schema import (
    agent_status_hits,
    ensure_thought_scaffold,
    placeholder_count,
    verify_thought_markdown,
)
from ..stop_flag import stop_requested
from ..tools import tool_obsidian_put, tool_vault_delete_safe, vault_rag_cycle_cache
from ..wiki_junk import filter_required_links
from .incoming_convert import maybe_convert_incoming
from .intake import slugify_title
from .user_bio import PROFILE_REL, profile_excerpt
from .thought import (
    _drop_disallowed_urls,
    _inject_required_links,
    _strip_prompt_echo,
    delete_raw_source,
    mutate_thought_state,
    research_related,
)
from ..source_kind import (
    REFERENCE_EXCERPT_CHARS,
    REFERENCE_GROUP_MAX,
    is_reference_rel,
    iter_reference_files,
    library_rel,
    reference_headings_block,
    source_kind,
)

OUTLINE_MIN_CHARS = 16_000
OUTLINE_PREAMBLE_CHARS = 2500
OUTLINE_RETENTION_MIN = 0.9
_HEADING_RE = re.compile(r"^ {0,3}#{1,6}\s+\S")

SMOKE_TEST_PATTERNS = re.compile(
    r"(?i)(ce[-_]test|runlist\d*|smoke[-_]copilot|reply[-_]ok|simple[-_]acknowledgment|"
    r"ping[-_]runlist|cdt[-_]probe|cdt[-_]14|force[-_]a[-_]chosen[-_]title|"
    r"x[-_]post[-_]id[-_]fetch[-_]test|file[-_]focused[-_]reply[-_]ok)",
)


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def note_outline(text: str) -> str:
    fm = FRONTMATTER_RE.match(text)
    pos = fm.end() if fm else 0
    heads: list[tuple[int, str]] = []
    fenced = False
    for line in text[pos:].splitlines(keepends=True):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and _HEADING_RE.match(line):
            heads.append((pos, line.strip()))
        pos += len(line)
    rows = []
    for i, (start, heading) in enumerate(heads):
        end = heads[i + 1][0] if i + 1 < len(heads) else len(text)
        body = text[start:end].splitlines()[1:]
        first = next(
            (ln.strip() for ln in body if ln.strip() and not ln.lstrip().startswith(("```", "~~~", "#"))),
            "",
        )
        rows.append(f"- {heading} @{start} len={end - start}: {first[:160]}")
    first_h2 = next((start for start, heading in heads if heading.startswith("## ")), len(text))
    preamble = text[:first_h2].rstrip() if first_h2 <= OUTLINE_PREAMBLE_CHARS else ""
    return "\n".join(
        [
            *([preamble, ""] if preamble else []),
            f"OUTLINE ({len(text)} chars; heading @char_offset len=section_chars: first line):",
            *rows,
        ]
    )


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


def raw_catalog_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "raw-catalog.json"


def raw_index_md_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "raw-index.md"


def research_digest_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "research-digest.md"


_DIGEST_LOCK = threading.Lock()
RESEARCH_TOOL_MAX_TOKENS = 768


def load_raw_catalog_items(vault: Path) -> list[dict[str, Any]]:
    path = raw_catalog_path(vault)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    return [row for row in (data.get("items") or []) if isinstance(row, dict) and row.get("rel")]


def attach_raw_cards(vault: Path, summaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cards = {str(row.get("rel")): row for row in load_raw_catalog_items(vault)}
    out: list[dict[str, Any]] = []
    for summary in summaries:
        row = dict(summary)
        card = cards.get(str(row.get("rel") or "")) or {}
        for key in ("title", "chars", "turns_count", "user_preview", "assistant_preview"):
            if not row.get(key) and card.get(key):
                row[key] = card[key]
        if (not row.get("user_preview") or not row.get("assistant_preview")) and row.get("rel"):
            path = vault / str(row["rel"])
            if path.is_file():
                fresh = summarize_raw_candidate(vault, path)
                for key in ("title", "chars", "turns_count", "user_preview", "assistant_preview"):
                    row.setdefault(key, fresh.get(key))
                    if not row.get(key):
                        row[key] = fresh.get(key)
        out.append(row)
    return out


def persist_research_digest(vault: Path, digest: str, *, replace: bool = False) -> None:
    text = (digest or "").strip()
    path = research_digest_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _DIGEST_LOCK:
        if replace:
            path.write_text((text + "\n") if text else "", encoding="utf-8")
            return
        if not text:
            return
        prev = path.read_text(encoding="utf-8", errors="replace").strip() if path.is_file() else ""
        joined = text if not prev else prev + "\n" + text
        path.write_text(joined + "\n", encoding="utf-8")


def load_research_digest(vault: Path) -> str:
    path = research_digest_path(vault)
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace").strip()


def _token_set(text: str) -> set[str]:
    return {
        t.casefold()
        for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9]{3,}", text or "", flags=re.UNICODE)
    }


def build_or_update_raw_catalog(vault: Path, *, force: bool = False) -> list[dict[str, Any]]:
    """Incremental catalog of flat Raw/*.md for decide/grouping + compact index markdown."""
    raw_dir = vault / "Raw"
    machine = raw_dir / "_machine"
    machine.mkdir(parents=True, exist_ok=True)
    path = raw_catalog_path(vault)
    prev: dict[str, dict[str, Any]] = {}
    if path.is_file() and not force:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for row in data.get("items") or []:
                if isinstance(row, dict) and row.get("rel"):
                    prev[str(row["rel"])] = row
        except Exception:  # noqa: BLE001
            prev = {}

    items: list[dict[str, Any]] = []
    catalog_paths: list[Path] = []
    if raw_dir.is_dir():
        catalog_paths.extend(
            p for p in sorted(raw_dir.glob("*.md"), key=lambda x: x.name.lower()) if not p.name.startswith("_")
        )
        catalog_paths.extend(iter_reference_files(vault))
        seen_paths: set[Path] = set()
        for p in catalog_paths:
            if p in seen_paths:
                continue
            seen_paths.add(p)
            rel = p.relative_to(vault).as_posix()
            try:
                st = p.stat()
            except OSError:
                continue
            old = prev.get(rel) or {}
            if (
                not force
                and int(old.get("mtime") or 0) == int(st.st_mtime)
                and int(old.get("size") or 0) == int(st.st_size)
                and old.get("first_user_line") is not None
                and "user_preview" in old
                and "assistant_preview" in old
                and "kind" in old
            ):
                items.append(old)
                continue
            summary = summarize_raw_candidate(vault, p)
            user_line = str(summary.get("user_preview") or "").split("|", 1)[0].strip()[:220]
            blob = " ".join(
                [
                    str(summary.get("title") or ""),
                    user_line,
                    str(summary.get("assistant_preview") or "")[:200],
                ]
            )
            items.append(
                {
                    "rel": rel,
                    "kind": summary.get("kind") or source_kind(rel),
                    "title": summary.get("title") or p.stem,
                    "platform": summary.get("platform") or "",
                    "chars": int(summary.get("chars") or st.st_size),
                    "turns_count": int(summary.get("turns_count") or 0),
                    "is_smoke_hint": bool(summary.get("is_smoke_hint")),
                    "first_user_line": user_line,
                    "user_preview": str(summary.get("user_preview") or "")[:600],
                    "assistant_preview": str(summary.get("assistant_preview") or "")[:600],
                    "keywords": sorted(_token_set(blob))[:24],
                    "mtime": int(st.st_mtime),
                    "size": int(st.st_size),
                }
            )

    payload = {"version": 1, "updated_at": now_utc(), "count": len(items), "items": items}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)

    lines = [
        "---",
        'title: "Raw index"',
        "type: index",
        "status: active",
        "---",
        "",
        "# Raw index",
        "",
        f"Обновлено: {payload['updated_at']} · файлов: {len(items)}",
        "",
        "| rel | turns | chars | title | user |",
        "| --- | ---: | ---: | --- | --- |",
    ]
    for row in items:
        title = str(row.get("title") or "").replace("|", "/")
        user = str(row.get("first_user_line") or "").replace("|", "/")
        lines.append(
            f"| `{row.get('rel')}` | {row.get('turns_count') or 0} | {row.get('chars') or 0} "
            f"| {title[:80]} | {user[:120]} |"
        )
    index_path = raw_index_md_path(vault)
    index_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        from ..vault_rag import upsert_path

        upsert_path(vault, index_path, force=True)
    except Exception as exc:  # noqa: BLE001
        logging.warning("[raw-catalog] vault_rag index upsert failed: %s", exc)
    return items


def find_related_raw_from_catalog(
    catalog: list[dict[str, Any]],
    *,
    seed_rels: list[str],
    limit: int = 40,
) -> list[dict[str, Any]]:
    """Pick catalog rows related to seed candidates by keyword overlap (cross-Raw grouping)."""
    seeds = {str(r).strip() for r in seed_rels if str(r).strip()}
    seed_rows = [r for r in catalog if str(r.get("rel") or "") in seeds]
    if not seed_rows:
        return []
    seed_tokens: set[str] = set()
    for row in seed_rows:
        seed_tokens |= set(row.get("keywords") or [])
        seed_tokens |= _token_set(str(row.get("title") or ""))
        seed_tokens |= _token_set(str(row.get("first_user_line") or ""))
    scored: list[tuple[int, dict[str, Any]]] = []
    for row in catalog:
        rel = str(row.get("rel") or "")
        if not rel or rel in seeds:
            continue
        if row.get("is_smoke_hint"):
            continue
        toks = set(row.get("keywords") or []) | _token_set(str(row.get("title") or ""))
        overlap = len(seed_tokens & toks)
        if overlap < 2:
            continue
        scored.append((overlap, row))
    scored.sort(key=lambda x: (-x[0], str(x[1].get("rel") or "")))
    return [row for _score, row in scored[: max(1, limit)]]


def existing_families_overview(vault: Path, *, max_titles: int = 8) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for fam in config.vault_families():
        root = vault / fam
        if not root.is_dir():
            continue
        notes = sorted(
            [
                p
                for p in root.glob("*.md")
                if p.is_file() and not p.name.startswith("_")
            ],
            key=lambda p: p.name.lower(),
        )
        titles: list[str] = []
        for p in notes[:max_titles]:
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            from ..obsidian_format import extract_h1_title

            titles.append(extract_h1_title(text, p.stem))
        out.append({"family": fam, "note_count": len(notes), "titles": titles})
    return out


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
    from ..safety import secret_review_rels, still_has_secrets

    # Secret-flagged sources survive the write (delete is blocked), so without this they
    # head the alphabetical queue every batch and get re-merged into duplicate cards.
    review_rels = secret_review_rels(vault)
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
        if rel in review_rels and still_has_secrets(vault, rel):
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
    if is_reference_rel(rel):
        headings = [ln.strip() for ln in raw.splitlines() if ln.lstrip().startswith("#")][:8]
        preview = " | ".join(headings)[:600] or raw[:500]
        return {
            "rel": rel,
            "name": path.name,
            "kind": "reference",
            "chars": len(raw),
            "title": headings[0].lstrip("# ").strip() if headings else path.stem,
            "platform": "docs" if rel.startswith("Raw/docs/") else "books",
            "turns_count": 0,
            "urls_count": len(URL_RE.findall(raw)),
            "is_smoke_hint": False,
            "user_preview": preview,
            "assistant_preview": raw[:500],
        }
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
        "kind": "chat",
        "chars": len(raw),
        "title": meta.get("title") or path.stem,
        "platform": meta.get("platform") or path.name.split("-")[0],
        "turns_count": len(turns),
        "urls_count": len(parsed.get("urls") or []),
        "is_smoke_hint": is_smoke,
        "user_preview": (" | ".join(user_texts[:3])[:600] or raw[:500]),
        "assistant_preview": (asst_texts[0][:600] if asst_texts else raw[:500]),
    }


def note_kind_for_rels(rels: list[str]) -> str:
    if rels and all(is_reference_rel(r) for r in rels):
        return "reference"
    return "thought"


def noise_delete_map(
    summaries: list[dict[str, Any]],
    plan_delete: list[dict[str, Any]] | None = None,
) -> dict[str, str]:
    delete_map: dict[str, str] = {}
    for d in plan_delete or []:
        r = str(d.get("rel") or "").strip()
        if r and not is_reference_rel(r):
            delete_map[r] = str(d.get("reason") or "llm_delete")
    for s in summaries:
        rel = str(s.get("rel") or "").strip()
        if not rel or is_reference_rel(rel):
            continue
        if "/_machine/" in f"/{rel}/" or rel.startswith("Важно/"):
            continue
        if s.get("is_smoke_hint") and rel not in delete_map:
            delete_map[rel] = "smoke_test_pattern"
        if s.get("decision_action_hint") == "delete_noise" and rel not in delete_map:
            delete_map[rel] = "decision_delete_noise"
    return delete_map


def cap_reference_groups(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for group in groups:
        rels = [str(r).strip() for r in (group.get("rels") or []) if str(r).strip()]
        refs = [r for r in rels if is_reference_rel(r)]
        chats = [r for r in rels if not is_reference_rel(r)]
        if chats:
            out.append({**group, "rels": chats})
        for i in range(0, len(refs), REFERENCE_GROUP_MAX):
            chunk = refs[i : i + REFERENCE_GROUP_MAX]
            if chunk:
                out.append({**group, "rels": chunk})
    return out


def reference_write_tasks(
    summaries: list[dict[str, Any]],
    write_tasks: list[dict[str, Any]],
    *,
    families: list[str],
) -> list[dict[str, Any]]:
    # Decide may call a third-party doc "noise"; reference pages must still reach a card and Library/.
    covered = {str(r) for t in write_tasks for r in (t.get("rels") or [])}
    by_folder: dict[str, list[dict[str, Any]]] = {}
    for s in summaries:
        rel = str(s.get("rel") or "")
        if is_reference_rel(rel) and rel not in covered:
            by_folder.setdefault(Path(rel).parent.as_posix(), []).append(s)
    tasks: list[dict[str, Any]] = []
    for folder, rows in by_folder.items():
        for i in range(0, len(rows), REFERENCE_GROUP_MAX):
            chunk = rows[i : i + REFERENCE_GROUP_MAX]
            hint = next((str(r.get("decision_family_hint")) for r in chunk if r.get("decision_family_hint") in families), "")
            tasks.append(
                {
                    "title": str(chunk[0].get("title")) if len(chunk) == 1 else Path(folder).name,
                    "family": hint or "new-ru-tech",
                    "rels": [str(r["rel"]) for r in chunk],
                    "kind": "group" if len(chunk) > 1 else "single",
                    "reason": "reference_source",
                }
            )
    return tasks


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


def _compat_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Pass new harness/broker kwargs when supported; drop unknown ones until Agents 1/2 merge."""
    params = inspect.signature(fn).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    return fn(*args, **{k: v for k, v in kwargs.items() if k in params})


def _write_timeout(system: str, user: str, max_tokens: int) -> int:
    return int(
        config.sized_call_timeout_sec(
            input_chars=len(system) + len(user),
            max_tokens=max_tokens,
            ceiling=config.pipeline_timeout_sec("curate_write"),
        )
    )


def _write_timeout(system: str, user: str, max_tokens: int) -> int:
    return int(
        config.sized_call_timeout_sec(
            input_chars=len(system) + len(user),
            max_tokens=max_tokens,
            ceiling=config.pipeline_timeout_sec("curate_write"),
        )
    )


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
    required_headings: list[str] | tuple[str, ...] | None = None,
) -> str:
    to = int(timeout) if timeout is not None else config.provider_timeout_sec()
    # llama-server keeps prefilling a timed-out prompt until its batch ends; a retry queues a second crawl.
    llm = make_chat_openai(
        model,
        thinking=False,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=to,
        max_retries=0,
    )
    msgs: list[Any] = [SystemMessage(content=system), HumanMessage(content=user)]
    resp = invoke_with_upstream_retry(llm, msgs, phase=phase)
    extract = lambda r: extract_message_text(r, model=model, phase=phase, command="curate-raw")  # noqa: E731
    text, _ = stitch_continuations(
        llm=llm,
        messages=msgs + [resp],
        last_resp=resp,
        answer=extract(resp),
        required_headings=required_headings,
        max_continuations=max_continuations,
        extract=extract,
        tag=f"curation:{phase}",
    )
    return text


_CURATE_RAW_STAGES = frozenset(
    {"curate-research", "decide-curation-plan", "inkling-stage-prep", "synthesize-note"}
)


def curate_research_enabled() -> bool:
    raw = (config.env("CURATE_RESEARCH_INKLING", "1") or "1").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def research_curation_batch(
    vault: Path,
    summaries: list[dict[str, Any]],
    *,
    executor_model: str = "",
    max_chars: int = 12000,
) -> str:
    emodel = (executor_model or config.agent_model()).strip()
    cards = attach_raw_cards(vault, summaries)
    rows = [
        {
            "rel": s.get("rel"),
            "title": s.get("title"),
            "chars": s.get("chars"),
            "user": str(s.get("user_preview") or "")[:320],
            "assistant": str(s.get("assistant_preview") or "")[:200],
            "hint": s.get("decision_action_hint") or "",
            "family_hint": s.get("decision_family_hint") or "",
        }
        for s in cards
    ]
    families = existing_families_overview(vault, max_titles=3)
    fanout = config.pipeline_int("curate_research", "max_parallel_tools")
    read_chars = config.pipeline_int("curate_research", "read_max_chars")
    system = (
        f"You are the vault reconnaissance hands (`{emodel}`) for the curator model. "
        "Use vault tools to verify candidates, then reply with a compact plain-text digest. "
        "Never paste tool output or JSON into the answer; the curator reads only your digest."
    )
    user = (
        f"Candidates: {len(rows)}. The cards below usually decide NOISE vs KEEP on their own. "
        "Open a note (obsidian_get) only when its card cannot decide the verdict or the thread; "
        f"reads return the first ~{read_chars or 12000} chars, pass offset only if the head is not enough. "
        "Use at most two compact vault_rag or vault_grep calls for the whole shard, then answer. "
        "Do not search once per candidate. Spot threads that belong together from the cards.\n\n"
        f"EXISTING_FAMILIES:\n{json.dumps(families, ensure_ascii=False, separators=(',', ':'))}\n\n"
        f"CANDIDATES:\n{json.dumps(rows, ensure_ascii=False, separators=(',', ':'))}\n\n"
        f"Final answer format, one line per finding, no tool calls, max 60 lines:\n{_RESEARCH_FORMAT}"
    )
    set_call_context(phase="curate-research", command="curate-raw", decision_model=emodel)
    yaml_tokens = config.pipeline_max_tokens("curate_research", default=RESEARCH_TOOL_MAX_TOKENS)
    research_tokens = min(yaml_tokens, RESEARCH_TOOL_MAX_TOKENS)
    research_chars = max(len(system) + len(user), config.chat_slot_max_chars())
    try:
        res = run_agent_loop(
            user,
            model=emodel,
            max_steps=config.pipeline_max_steps("curate_research"),
            max_tokens=research_tokens,
            system_prompt=system,
            include_tools=set(config.pipeline_tools("curate_research")),
            agent_name="curate-research",
            session_id=f"curate-research-{dt.date.today().isoformat()}",
            enable_history=False,
            enable_grounding=False,
            enable_delegate=False,
            thinking=False,
            timeout=config.research_call_timeout_sec(
                input_chars=research_chars, max_tokens=research_tokens
            ),
            deadline_sec=config.research_shard_timeout_sec(),
            max_continuations=0,
            max_parallel_tools=fanout,
            read_max_chars=read_chars,
            summarize_trigger_tokens=config.pipeline_int(
                "curate_research", "context_summarize_max_input_tokens"
            ),
            final_format=_RESEARCH_FORMAT,
        )
    except Exception as exc:  # noqa: BLE001
        logging.warning("[curate-research] agent loop error: %s", exc)
        res = {"ok": False, "error": str(exc), "trace": []}
    if not res.get("ok"):
        logging.warning("[curate-research] agent loop failed: %s", res.get("error"))
    trace = list(res.get("trace") or [])
    digest = str(res.get("answer") or "").strip() if res.get("ok") else ""
    source = "agent"
    if not digest and trace:
        digest = _force_research_answer(emodel, user, trace)
        source = "forced"
    if not digest:
        digest = _salvage_research_lines(trace)
        source = "trace"
    if not digest:
        digest = _digest_from_cards(cards)
        source = "cards"
    logging.info(
        "[curate-research] model=%s digest_chars=%s source=%s tool_calls=%s deferred=%s",
        emodel,
        len(digest),
        source,
        res.get("steps") or len(trace),
        res.get("deferred_tools"),
    )
    clipped = digest[:max_chars]
    persist_research_digest(vault, clipped)
    return clipped


_RESEARCH_FORMAT = (
    "NOISE <rel> | reason\n"
    "MERGE <rel>,<rel>,... | shared thread\n"
    "KEEP <rel> | durable topic | suggested family | existing wiki overlap or -\n"
)
_RESEARCH_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?((?:NOISE|MERGE|KEEP)\s+\S.*?)\s*$", re.MULTILINE)


def _force_research_answer(model: str, task: str, trace: list[dict[str, Any]]) -> str:
    budget = 20000
    notes: list[str] = []
    for entry in trace:
        if not entry.get("tool"):
            continue
        line = f"- {entry['tool']} {entry.get('args') or ''}\n  {str(entry.get('result') or '')[:800]}"
        budget -= len(line)
        if budget < 0:
            break
        notes.append(line)
    user = (
        f"{task}\n\nTOOL RESULTS GATHERED SO FAR:\n" + "\n".join(notes)
        + "\n\nTools are closed. Reply now with the digest lines only, in the format above."
    )
    try:
        final_tokens = config.pipeline_int("curate_research", "final_max_tokens", 1536)
        return _oneshot_text(
            model=model,
            system="You turn vault tool results into a curation digest. Output only NOISE/MERGE/KEEP lines.",
            user=user,
            max_tokens=final_tokens,
            phase="curate-research-final",
            timeout=int(
                config.research_final_timeout_sec(
                    input_chars=len(user), max_tokens=final_tokens
                )
            ),
            max_continuations=0,
        ).strip()
    except Exception as exc:  # noqa: BLE001
        logging.warning("[curate-research] forced final answer failed: %s", exc)
        return ""


def _digest_from_cards(cards: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for row in cards:
        rel = str(row.get("rel") or "").strip()
        if not rel:
            continue
        title = str(row.get("title") or rel).replace("|", "/")
        family = str(row.get("decision_family_hint") or "-").replace("|", "/")
        hint = str(row.get("decision_action_hint") or "")
        if hint == "delete_noise":
            lines.append(f"NOISE {rel} | card: {title}")
        else:
            lines.append(f"KEEP {rel} | {title} | {family} | -")
    return "\n".join(lines)


def _salvage_research_lines(trace: list[dict[str, Any]]) -> str:
    seen: dict[str, None] = {}
    for entry in trace:
        for field in ("text", "reasoning"):
            for match in _RESEARCH_LINE_RE.finditer(str(entry.get(field) or "")):
                seen.setdefault(match.group(1), None)
    return "\n".join(seen)


def research_curation_parallel(
    vault: Path,
    summaries: list[dict[str, Any]],
    *,
    executor_model: str = "",
) -> str:
    from ..chat_slots import chat_slot

    per_shard = max(1, config.pipeline_int("curate_research", "max_candidates_per_shard", 10))
    cfg_shards = config.pipeline_int("curate_research", "parallel_shards", 0)
    max_slots = config.chat_slots()
    shards_n = max(1, -(-len(summaries) // per_shard))
    shards_n = min(shards_n, max_slots)
    workers = max(1, min(cfg_shards if cfg_shards > 0 else max_slots, max_slots, shards_n))
    # Related notes stay adjacent so one shard sees the whole thread; cross-shard merges are left to the curator.
    ordered = sorted(
        summaries,
        key=lambda s: (str(s.get("decision_family_hint") or "~"), str(s.get("title") or "")),
    )
    size = -(-len(ordered) // shards_n)
    shards = [ordered[i : i + size] for i in range(0, len(ordered), size)]
    logging.info(
        "[curate-research] shards=%s sizes=%s workers=%s", len(shards), [len(s) for s in shards], workers
    )
    max_chars = max(4000, 12000 // len(shards))
    slot_tokens = min(
        config.pipeline_max_tokens("curate_research", default=RESEARCH_TOOL_MAX_TOKENS),
        RESEARCH_TOOL_MAX_TOKENS,
    ) + 8192

    def _one(shard: list[dict[str, Any]]) -> str:
        shard_chars = 2500 + sum(min(520, int(s.get("chars") or 0)) + 260 for s in shard)
        try:
            with chat_slot(input_chars=shard_chars, max_tokens=slot_tokens):
                return research_curation_batch(vault, shard, executor_model=executor_model, max_chars=max_chars)
        except Exception as exc:  # noqa: BLE001
            logging.warning("[curate-research] shard failed: %s", exc)
            return ""

    persist_research_digest(vault, "", replace=True)
    with vault_rag_cycle_cache():
        if workers == 1:
            results = [_one(shard) for shard in shards]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(_one, shards))
    combined = "\n".join(text.strip() for text in results if text.strip())
    persist_research_digest(vault, combined, replace=True)
    return combined


DECIDE_PROMPT_MAX_CHARS = 25_000


_CURATE_RAW_STAGES = frozenset(
    {"curate-research", "decide-curation-plan", "inkling-stage-prep", "synthesize-note"}
)


def curate_research_enabled() -> bool:
    raw = (config.env("CURATE_RESEARCH_INKLING", "1") or "1").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def research_curation_batch(
    vault: Path,
    summaries: list[dict[str, Any]],
    *,
    executor_model: str = "",
    max_chars: int = 12000,
) -> str:
    emodel = (executor_model or config.agent_model()).strip()
    cards = attach_raw_cards(vault, summaries)
    rows = [
        {
            "rel": s.get("rel"),
            "title": s.get("title"),
            "chars": s.get("chars"),
            "user": str(s.get("user_preview") or "")[:320],
            "assistant": str(s.get("assistant_preview") or "")[:200],
            "hint": s.get("decision_action_hint") or "",
            "family_hint": s.get("decision_family_hint") or "",
        }
        for s in cards
    ]
    families = existing_families_overview(vault, max_titles=3)
    fanout = config.pipeline_int("curate_research", "max_parallel_tools")
    read_chars = config.pipeline_int("curate_research", "read_max_chars")
    system = (
        f"You are the vault reconnaissance hands (`{emodel}`) for the curator model. "
        "Use vault tools to verify candidates, then reply with a compact plain-text digest. "
        "Never paste tool output or JSON into the answer; the curator reads only your digest."
    )
    user = (
        f"Candidates: {len(rows)}. The cards below usually decide NOISE vs KEEP on their own. "
        "Open a note (obsidian_get) only when its card cannot decide the verdict or the thread; "
        f"reads return the first ~{read_chars or 12000} chars, pass offset only if the head is not enough. "
        "Use at most two compact vault_rag or vault_grep calls for the whole shard, then answer. "
        "Do not search once per candidate. Spot threads that belong together from the cards.\n\n"
        f"EXISTING_FAMILIES:\n{json.dumps(families, ensure_ascii=False, separators=(',', ':'))}\n\n"
        f"CANDIDATES:\n{json.dumps(rows, ensure_ascii=False, separators=(',', ':'))}\n\n"
        f"Final answer format, one line per finding, no tool calls, max 60 lines:\n{_RESEARCH_FORMAT}"
    )
    set_call_context(phase="curate-research", command="curate-raw", decision_model=emodel)
    yaml_tokens = config.pipeline_max_tokens("curate_research", default=RESEARCH_TOOL_MAX_TOKENS)
    research_tokens = min(yaml_tokens, RESEARCH_TOOL_MAX_TOKENS)
    research_chars = max(len(system) + len(user), config.chat_slot_max_chars())
    try:
        res = run_agent_loop(
            user,
            model=emodel,
            max_steps=config.pipeline_max_steps("curate_research"),
            max_tokens=research_tokens,
            system_prompt=system,
            include_tools=set(config.pipeline_tools("curate_research")),
            agent_name="curate-research",
            session_id=f"curate-research-{dt.date.today().isoformat()}",
            enable_history=False,
            enable_grounding=False,
            enable_delegate=False,
            thinking=False,
            timeout=config.research_call_timeout_sec(
                input_chars=research_chars, max_tokens=research_tokens
            ),
            deadline_sec=config.research_shard_timeout_sec(),
            max_continuations=0,
            max_parallel_tools=fanout,
            read_max_chars=read_chars,
            summarize_trigger_tokens=config.pipeline_int(
                "curate_research", "context_summarize_max_input_tokens"
            ),
            final_format=_RESEARCH_FORMAT,
        )
    except Exception as exc:  # noqa: BLE001
        logging.warning("[curate-research] agent loop error: %s", exc)
        res = {"ok": False, "error": str(exc), "trace": []}
    if not res.get("ok"):
        logging.warning("[curate-research] agent loop failed: %s", res.get("error"))
    trace = list(res.get("trace") or [])
    digest = str(res.get("answer") or "").strip() if res.get("ok") else ""
    source = "agent"
    if not digest and trace:
        digest = _force_research_answer(emodel, user, trace)
        source = "forced"
    if not digest:
        digest = _salvage_research_lines(trace)
        source = "trace"
    if not digest:
        digest = _digest_from_cards(cards)
        source = "cards"
    logging.info(
        "[curate-research] model=%s digest_chars=%s source=%s tool_calls=%s deferred=%s",
        emodel,
        len(digest),
        source,
        res.get("steps") or len(trace),
        res.get("deferred_tools"),
    )
    clipped = digest[:max_chars]
    persist_research_digest(vault, clipped)
    return clipped


_RESEARCH_FORMAT = (
    "NOISE <rel> | reason\n"
    "MERGE <rel>,<rel>,... | shared thread\n"
    "KEEP <rel> | durable topic | suggested family | existing wiki overlap or -\n"
)
_RESEARCH_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?((?:NOISE|MERGE|KEEP)\s+\S.*?)\s*$", re.MULTILINE)


def _force_research_answer(model: str, task: str, trace: list[dict[str, Any]]) -> str:
    budget = 20000
    notes: list[str] = []
    for entry in trace:
        if not entry.get("tool"):
            continue
        line = f"- {entry['tool']} {entry.get('args') or ''}\n  {str(entry.get('result') or '')[:800]}"
        budget -= len(line)
        if budget < 0:
            break
        notes.append(line)
    user = (
        f"{task}\n\nTOOL RESULTS GATHERED SO FAR:\n" + "\n".join(notes)
        + "\n\nTools are closed. Reply now with the digest lines only, in the format above."
    )
    try:
        final_tokens = config.pipeline_int("curate_research", "final_max_tokens", 1536)
        return _oneshot_text(
            model=model,
            system="You turn vault tool results into a curation digest. Output only NOISE/MERGE/KEEP lines.",
            user=user,
            max_tokens=final_tokens,
            phase="curate-research-final",
            timeout=int(
                config.research_final_timeout_sec(
                    input_chars=len(user), max_tokens=final_tokens
                )
            ),
            max_continuations=0,
        ).strip()
    except Exception as exc:  # noqa: BLE001
        logging.warning("[curate-research] forced final answer failed: %s", exc)
        return ""


def _digest_from_cards(cards: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for row in cards:
        rel = str(row.get("rel") or "").strip()
        if not rel:
            continue
        title = str(row.get("title") or rel).replace("|", "/")
        family = str(row.get("decision_family_hint") or "-").replace("|", "/")
        hint = str(row.get("decision_action_hint") or "")
        if hint == "delete_noise":
            lines.append(f"NOISE {rel} | card: {title}")
        else:
            lines.append(f"KEEP {rel} | {title} | {family} | -")
    return "\n".join(lines)


def _salvage_research_lines(trace: list[dict[str, Any]]) -> str:
    seen: dict[str, None] = {}
    for entry in trace:
        for field in ("text", "reasoning"):
            for match in _RESEARCH_LINE_RE.finditer(str(entry.get(field) or "")):
                seen.setdefault(match.group(1), None)
    return "\n".join(seen)


def research_curation_parallel(
    vault: Path,
    summaries: list[dict[str, Any]],
    *,
    executor_model: str = "",
) -> str:
    from ..chat_slots import chat_slot

    per_shard = max(1, config.pipeline_int("curate_research", "max_candidates_per_shard", 10))
    cfg_shards = config.pipeline_int("curate_research", "parallel_shards", 0)
    max_slots = config.chat_slots()
    shards_n = max(1, -(-len(summaries) // per_shard))
    shards_n = min(shards_n, max_slots)
    workers = max(1, min(cfg_shards if cfg_shards > 0 else max_slots, max_slots, shards_n))
    # Related notes stay adjacent so one shard sees the whole thread; cross-shard merges are left to the curator.
    ordered = sorted(
        summaries,
        key=lambda s: (str(s.get("decision_family_hint") or "~"), str(s.get("title") or "")),
    )
    size = -(-len(ordered) // shards_n)
    shards = [ordered[i : i + size] for i in range(0, len(ordered), size)]
    logging.info(
        "[curate-research] shards=%s sizes=%s workers=%s", len(shards), [len(s) for s in shards], workers
    )
    max_chars = max(4000, 12000 // len(shards))
    slot_tokens = min(
        config.pipeline_max_tokens("curate_research", default=RESEARCH_TOOL_MAX_TOKENS),
        RESEARCH_TOOL_MAX_TOKENS,
    ) + 8192

    def _one(shard: list[dict[str, Any]]) -> str:
        shard_chars = 2500 + sum(min(520, int(s.get("chars") or 0)) + 260 for s in shard)
        try:
            with chat_slot(input_chars=shard_chars, max_tokens=slot_tokens):
                return research_curation_batch(vault, shard, executor_model=executor_model, max_chars=max_chars)
        except Exception as exc:  # noqa: BLE001
            logging.warning("[curate-research] shard failed: %s", exc)
            return ""

    persist_research_digest(vault, "", replace=True)
    with vault_rag_cycle_cache():
        if workers == 1:
            results = [_one(shard) for shard in shards]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(_one, shards))
    combined = "\n".join(text.strip() for text in results if text.strip())
    persist_research_digest(vault, combined, replace=True)
    return combined


DECIDE_PROMPT_MAX_CHARS = 25_000


def decide_curation_plan(
    vault: Path,
    summaries: list[dict[str, Any]],
    *,
    decision_model: str = "",
    catalog: list[dict[str, Any]] | None = None,
    findings: str | None = None,
) -> dict[str, Any]:
    """Stage 1: decision model analyzes the batch and decides delete vs group-merge vs single.

    findings is None: decision model runs its own tool loop (legacy).
    findings is a str (may be empty): tools already ran on inkling; decision model only sees the digest.
    """
    dmodel = (decision_model or config.decision_model()).strip()
    families = config.vault_families()
    fam_overview = existing_families_overview(vault, max_titles=3)
    seed_rels = [str(s.get("rel") or "") for s in summaries if s.get("rel")]
    related_raw = find_related_raw_from_catalog(catalog or [], seed_rels=seed_rels, limit=8)
    fallback_system = (
        f"You are the Strategic Curation Architect (`{dmodel}`) for the Obsidian Second Brain.\n"
        "Analyze Raw candidates and assign EVERY file to delete | groups | singles.\n"
        "Before final JSON: inspect listings, vault_rag/vault_grep, and obsidian_get ambiguous files.\n"
        "Family names MUST be Russian with tech terms (e.g. Работа-DWH, Homelab-и-GPU); create new families when needed.\n"
        f"Existing families: {', '.join(families) if families else '(none yet — create organic ones)'}.\n"
        f"Titles in note language ({config.note_language()}); no dates or bot prefixes.\n"
        "Return ONLY valid JSON."
    )
    system = with_skills(
        config.load_prompt("curate_decide.md", fallback_system),
        DECIDE_PRELOAD_DEFAULT,
        max_chars=5_000,
    )
    def _rows(user_n: int, assistant_n: int) -> list[dict[str, Any]]:
        rows = []
        for s in summaries:
            row: dict[str, Any] = {
                "rel": s["rel"],
                "kind": s.get("kind") or source_kind(str(s.get("rel") or "")),
                "chars": s["chars"],
                "turns": s["turns_count"],
                "title": s["title"],
                "user": s["user_preview"][:user_n],
            }
            if assistant_n:
                row["assistant"] = s["assistant_preview"][:assistant_n]
            if s["is_smoke_hint"]:
                row["smoke"] = True
            rows.append(row)
        return rows

    compact_rows = _rows(120, 60)
    decision_hints = [
        {
            "rel": s.get("rel"),
            "action": s.get("decision_action_hint") or "",
            "family": s.get("decision_family_hint") or "",
            "smoke": bool(s.get("is_smoke_hint")),
        }
        for s in summaries
        if (s.get("decision_action_hint") or s.get("decision_family_hint"))
    ]
    soft_groups = soft_groups_from_decision_hints(summaries)
    related_compact = [
        {
            "rel": r.get("rel"),
            "title": r.get("title"),
            "user": (r.get("first_user_line") or "")[:80],
        }
        for r in related_raw
    ]
    covered = len({h["rel"] for h in decision_hints})
    if findings is not None and not str(findings).strip():
        findings = load_research_digest(vault)
    digest_mode = findings is not None
    hint_note = (
        f"DECISION_HINTS cover {covered}/{len(compact_rows)} files as a prior filter — "
        "read the notes you need (obsidian_get / vault_rag / vault_grep), then JSON.\n"
        if decision_hints
        else "No DECISION_HINTS — inspect candidates with tools, then JSON.\n"
    )
    if digest_mode:
        hint_note = (
            f"DECISION_HINTS cover {covered}/{len(compact_rows)} files as a prior filter; "
            "FINDINGS below come from a reconnaissance agent that already read the vault.\n"
        )
        system += "\n\nNo tools in this call: use FINDINGS and the previews. Reply with ONLY the JSON plan."

    def _blk(tag: str, data: Any) -> str:
        return f"{tag}:\n{json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"

    def _user(rows: list[dict[str, Any]], related: list[dict[str, Any]]) -> str:
        return (
            f"Batch candidates: {len(rows)}.\n"
            f"{hint_note}"
            + (
                "Skim hints and FINDINGS, regroup. ONLY valid JSON (delete / groups / singles).\n\n"
                if digest_mode
                else "Tool-loop: skim hints, open ambiguous/interesting notes, regroup. "
                "Final turn: ONLY valid JSON (delete / groups / singles), no tool calls.\n\n"
            )
            + (f"FINDINGS:\n{findings.strip() or '(none)'}\n\n" if digest_mode else "")
            + f"{_blk('EXISTING_FAMILIES', fam_overview)}"
            f"{_blk('DECISION_HINTS', decision_hints)}"
            f"{_blk('DECISION_SOFT_GROUPS', soft_groups)}"
            f"{_blk('CANDIDATES_JSON', rows)}"
            f"{_blk('RELATED_RAW_FROM_CATALOG', related).rstrip()}"
        )

    # Prefill on MainW is the cost: shed related rows, then preview text, until the prompt fits.
    user = _user(compact_rows, related_compact)
    for rows, related in ((compact_rows, []), (_rows(60, 0), []), (_rows(0, 0), [])):
        if len(system) + len(user) < DECIDE_PROMPT_MAX_CHARS:
            break
        user = _user(rows, related)
    set_call_context(phase="curate-decide", command="curate-raw", decision_model=dmodel)
    sid = f"curate-decide-{dt.date.today().isoformat()}"
    decide_tokens = config.pipeline_max_tokens("curate_decide", default=4096)
    decide_timeout = config.sized_call_timeout_sec(
        input_chars=len(system) + len(user),
        max_tokens=decide_tokens,
        ceiling=config.pipeline_timeout_sec("curate_decide"),
    )
    decide_steps = config.pipeline_max_steps("curate_decide", default=16)
    # Decisions hints are a prior / filter — decide still tool-loops: read ambiguous notes, regroup, then JSON.
    text = ""
    if digest_mode:
        logging.info(
            "[curate-decide] digest mode (no tools) findings_chars=%s decision_hints=%s/%s",
            len(findings or ""),
            covered,
            len(compact_rows),
        )
    else:
        logging.info(
            "[curate-decide] agent loop steps=%s timeout=%ss decision_hints=%s/%s",
            decide_steps,
            int(decide_timeout),
            covered,
            len(compact_rows),
        )
        try:
            loop_res = run_agent_loop(
                user,
                model=dmodel,
                max_steps=decide_steps,
                max_tokens=decide_tokens,
                system_prompt=system,
                include_tools=set(_curate_decide_tools()),
                agent_name="curate-decide",
                session_id=sid,
                enable_history=False,
                enable_grounding=True,
                enable_delegate=False,
                timeout=decide_timeout,
            )
            if loop_res.get("ok"):
                text = str(loop_res.get("answer") or "")
            else:
                logging.warning("[curate-decide] agent loop failed: %s", loop_res.get("error"))
        except Exception as exc:  # noqa: BLE001
            logging.warning("[curate-decide] agent loop error: %s", exc)
    # Stitched JSON fragments never parse; a length cutoff goes straight to the JSON-only retry.
    if not text.strip():
        text = _oneshot_text(
            model=dmodel,
            system=system,
            user=user,
            max_tokens=decide_tokens,
            phase="curate-decide",
            timeout=int(decide_timeout),
            max_continuations=0,
        )
    try:
        plan = _parse_json_object(text)
    except Exception as exc:  # noqa: BLE001
        logging.warning("[curate-decide] JSON parse failed, oneshot retry: %s", exc)
        text = _oneshot_text(
            model=dmodel,
            system=system,
            user=user + "\n\nВерни ТОЛЬКО JSON, без пояснений.",
            max_tokens=decide_tokens,
            phase="curate-decide",
            timeout=int(decide_timeout),
            max_continuations=0,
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
        if is_reference_rel(rel):
            urls_count += len(URL_RE.findall(raw))
        else:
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

    cards = load_cards(vault)
    planned: dict[str, dict[str, Any]] = {}
    noop_rels: list[str] = []
    for task in write_tasks:
        title = str(task.get("title") or "").strip()
        family = str(task.get("family") or "Идеи").strip()
        if family not in config.vault_families():
            family = config.discover_or_register_family(family, vault=vault)
        rels = [str(r).strip().lstrip("/") for r in (task.get("rels") or []) if str(r).strip()]
        if not rels and task.get("rel"):
            rels = [str(task["rel"]).strip().lstrip("/")]
        rels = [r for r in rels if (vault / r).is_file()]
        if not rels:
            continue
        res = resolve_card(cards, title, slugify_title(title), rels)
        action = res.action
        if action == "NOOP":
            card_mtime = (vault / res.rel).stat().st_mtime
            if any((vault / r).stat().st_mtime > card_mtime for r in rels):
                action = "UPDATE"
            else:
                noop_rels.extend(r for r in rels if delete_raw_source(vault, r))
                logging.info("[curation:resolve] NOOP %s already merged into %s", rels, res.rel)
                continue
        aliases: list[str] = []
        if action == "UPDATE":
            dest_rel = res.rel
            family = dest_rel.split("/", 1)[0]
            if title.casefold() != res.title.casefold():
                aliases.append(title)
            title = res.title
        else:
            dest_rel = f"{family}/{slugify_title(title)}.md"
        logging.info("[curation:resolve] %s %s -> %s score=%s", action, rels, dest_rel, res.score)
        if dest_rel in planned:
            merged = planned[dest_rel]
            merged["rels"] += [r for r in rels if r not in merged["rels"]]
            merged["aliases"] += [a for a in aliases if a not in merged["aliases"]]
            continue
        planned[dest_rel] = {
            **task,
            "family": family,
            "title": title,
            "rels": rels,
            "dest_rel": dest_rel,
            "aliases": aliases,
            "similar_cards": list(res.similar),
            "resolve_action": action,
        }

    enriched_tasks: list[dict[str, Any]] = []
    for task in planned.values():
        title, rels, dest_rel = task["title"], task["rels"], task["dest_rel"]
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
        enriched_tasks.append(
            {
                **task,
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
    # Default off: batch stage loop caused obsidian_get storms / premature summarization.
    # Inkling research stays on-demand via vault_deep_search / delegate_to_inkling from qwen write.
    agent_loop_env = (config.env("CURATION_INKLING_AGENT_LOOP", "0") or "0").strip().lower()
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
        stage_system = with_skills(
            config.load_prompt(
                "inkling_vault_hands.md",
                (
                    f"You are the Vault & Web Reconnaissance Hands (`{emodel}`) for curator `{dmodel}`. "
                    "Iterate freely across vault_rag, vault_grep, obsidian_search, obsidian_get, load_skill, "
                    "and web tools to map overlaps, canonical wikilinks, and domain context for the planned notes. "
                    f"Always consult `{PROFILE_REL}` for active personal projects before grouping."
                ),
            ),
            PLANNER_PRELOAD_DEFAULT,
            max_chars=10_000,
        )
        profile_ctx = profile_excerpt(vault, max_chars=4000)
        agent_prompt = (
            f"You are the reconnaissance and execution agent `{emodel}` working in tandem with curator `{dmodel}`.\n"
            f"Planned curation tasks:\n{json.dumps(task_list_preview, ensure_ascii=False, indent=2)}\n\n"
            f"## User profile (`{PROFILE_REL}`)\n{profile_ctx or '(missing — infer projects from vault search)'}\n\n"
            "Run thorough vault and web reconnaissance across the planned topics (using `vault_rag`, `vault_grep`, "
            "`obsidian_search`, `obsidian_get`, `load_skill`, and web tools when external verification is needed) "
            "to identify existing overlapping notes, canonical `[[wikilinks]]`, source_date/as_of history, "
            "and key domain facts. Prefer merging into known personal projects from the profile.\n"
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
                include_tools=set(_curate_stage_tools())
                - {"obsidian_put", "obsidian_patch", "obsidian_append", "vault_delete_safe"},
                agent_name="inkling-stage-executor",
                session_id=curate_sid,
                enable_history=False,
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
        "noop_rels": noop_rels,
        "tasks": enriched_tasks,
        "inkling_agent": inkling_agent_summary,
    }


def _unfenced_heading_spans(text: str) -> list[tuple[int, str, int]]:
    lines = text.splitlines(keepends=True)
    fenced = False
    heads: list[tuple[int, str, int]] = []
    pos = 0
    for line in lines:
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced:
            raw = line.rstrip("\r\n")
            m = re.match(r"^(#{1,6})\s+\S", raw)
            if m:
                heads.append((pos, raw.strip(), len(m.group(1))))
        pos += len(line)
    return heads


def _section_span(text: str, heading: str) -> tuple[int, int] | None:
    want = heading.strip().casefold()
    heads = _unfenced_heading_spans(text)
    for i, (start, raw, level) in enumerate(heads):
        if raw.casefold() != want:
            continue
        end = len(text)
        for start2, _raw2, level2 in heads[i + 1 :]:
            if level2 <= level:
                end = start2
                break
        return start, end
    return None


def _splice_repaired_sections(draft: str, addon: str, structural: list[str]) -> str:
    wanted: list[str] = []
    for problem in structural:
        if problem.startswith("thin:") or problem.startswith("missing:"):
            heading = problem.split(":", 1)[1].strip()
            if heading and heading not in wanted:
                wanted.append(heading)
    if not wanted:
        return draft
    out = draft
    for heading in wanted:
        src = _section_span(addon, heading)
        if src is None:
            continue
        block = addon[src[0] : src[1]]
        if not block.endswith("\n"):
            block += "\n"
        dest = _section_span(out, heading)
        if dest is not None:
            out = out[: dest[0]] + block + out[dest[1] :]
            continue
        insert_at = len(out)
        if heading.startswith("### "):
            sources = _section_span(out, "## Источники")
            if sources is not None:
                insert_at = sources[1]
        out = out[:insert_at].rstrip() + "\n\n" + block + out[insert_at:]
    return out if out.endswith("\n") else out + "\n"


def _structural_verify_problems(problems: list[str] | None) -> list[str]:
    out: list[str] = []
    for p in problems or []:
        if (
            p in {"missing_h1", "empty", "placeholder_h1"}
            or p.startswith("missing:## ")
            or p.startswith("thin:## ")
            or p.startswith("missing:### ")
        ):
            out.append(p)
    return out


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
    """Scaffold structure, then ask the decision model to fill thin/placeholder sections."""
    structural = _structural_verify_problems(problems)
    title = str(task.get("title") or "")
    rels = [str(r) for r in (task.get("rels") or []) if str(r).strip()]
    if not rels and task.get("rel"):
        rels = [str(task.get("rel"))]
    note_kind = str(task.get("note_kind") or note_kind_for_rels(rels))
    draft = ensure_thought_scaffold(draft, title=title, kind=note_kind)
    if not structural:
        return draft
    wmodel = (writer_model or config.decision_model()).strip()
    family = str(task.get("family") or "")
    required_links = filter_required_links(list(task.get("required_links") or []))
    urls = list(all_urls or [])
    if note_kind == "reference":
        from ..source_kind import REFERENCE_H2, REFERENCE_H3

        h2, h3 = REFERENCE_H2, REFERENCE_H3
    else:
        h2, h3 = config.required_thought_headings()
    missing_h2_n = sum(1 for p in structural if p.startswith("missing:## "))
    want_full = ("missing_h1" in structural) or ("empty" in structural) or missing_h2_n >= 3
    system = (
        "You repair a second-brain Obsidian note so every required section has real content.\n"
        "You may check the vault via vault_rag / obsidian_get / load_skill before answering.\n"
        f"Required H2 (in order): {', '.join(h2)}. Required under sources: {', '.join(h3)}.\n"
        "Replace placeholder/draft lines with substance from the source context; keep wikilinks and allowed URLs.\n"
        + (
            "Return the COMPLETE note markdown (H1 + all required H2/H3), not a partial append.\n"
            if want_full
            else "You may return either the complete note or only the sections that were thin/missing.\n"
        )
        + f"{config.note_language_instruction()}"
    )
    user = (
        f"TITLE: {title}\n"
        f"FAMILY: {family}\n"
        f"PROBLEMS: {structural}\n"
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
    dest_rel = str(task.get("dest_rel") or "")
    req_headings = [*h2, *h3]
    from ..chat_slots import chat_slot

    addon = ""
    repair_timeout = _write_timeout(system, user, 8192)
    with chat_slot(input_chars=len(system) + len(user), max_tokens=8192):
        try:
            loop_res = _compat_call(
                run_agent_loop,
                user,
                model=wmodel,
                max_steps=min(3, config.pipeline_max_steps("curate_write", default=6)),
                max_tokens=8192,
                timeout=repair_timeout,
                system_prompt=system,
                include_tools=tools,
                agent_name="curate-repair",
                session_id=sid,
                enable_history=False,
                enable_grounding=True,
                enable_delegate=want_delegate,
                broker=broker if want_delegate else None,
                target_note=dest_rel,
                allowed_write_paths={dest_rel} if dest_rel else None,
                max_written_notes=1,
                required_headings=req_headings,
                max_continuations=2,
                thinking=None,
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
                timeout=repair_timeout,
                required_headings=req_headings,
                max_continuations=2,
            )
    addon = _strip_md_fences(addon)
    if not addon.strip():
        body = draft
    else:
        body = _splice_repaired_sections(draft, addon, structural)
    body = ensure_thought_scaffold(body, title=title, kind=note_kind)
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
    aliases: list[str] = [str(a) for a in (task.get("aliases") or []) if str(a).strip()]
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
    dest_path = vault / dest_rel
    existing = dest_path.read_text(encoding="utf-8", errors="replace") if dest_path.is_file() else ""
    outline = len(existing) > OUTLINE_MIN_CHARS
    if outline:
        budget = max(budget, 8192)
    elif existing.strip():
        budget = max(budget, len(existing) // 3 + 2048)

    source_blobs: list[str] = []
    all_urls: list[str] = []
    seen_urls: set[str] = set()
    export_archives: list[str] = []
    note_kind = note_kind_for_rels(rels)
    library_sources: list[str] = []

    for rel in rels:
        p = vault / rel
        if not p.is_file():
            continue
        raw = p.read_text(encoding="utf-8", errors="replace")
        if is_reference_rel(rel):
            for u in URL_RE.findall(raw):
                u_clean = u.rstrip(".,;:")
                if u_clean not in seen_urls:
                    seen_urls.add(u_clean)
                    all_urls.append(u_clean)
            lib = library_rel(rel)
            library_sources.append(lib)
            excerpt = raw[:REFERENCE_EXCERPT_CHARS]
            source_blobs.append(
                f"=== ИСТОЧНИК {rel} ({len(raw)} chars) ===\n"
                f"Полный текст читай через scan_docs(question, sources=[\"{rel}\"]).\n"
                f"После записи источник будет в [[{lib[:-3]}]].\n"
                f"{excerpt}"
            )
            continue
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
    if existing:
        for u in URL_RE.findall(existing):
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
        "similar_cards": task.get("similar_cards") or [],
        "allowed_urls": all_urls[:50],
        "export_archives": export_archives,
        "library_sources": library_sources,
        "note_kind": note_kind,
        "stage_dossier": task.get("stage_dossier"),
    }

    system = with_skills(config.load_prompt("thought_write.md"), WRITE_PRELOAD_DEFAULT)
    if note_kind == "reference":
        system = system.replace(config.thought_headings_block(), reference_headings_block())
    system = (
        system.rstrip()
        + "\n\nYou are the MoE synthesis author inside the vault. Anchor on the domain terminology "
        "in CURATION_DOSSIER, SOURCES, and RELATED_VAULT_NOTES to activate your domain experts. "
        "You write the note. Inkling researches on demand and returns links/excerpts — not the final summary. "
        "Before the final answer you may use `load_skill(obsidian-markdown)`, light `vault_rag` / `vault_grep`, "
        "`vault_deep_search` when you need facts/wikilinks across existing notes, "
        "or `delegate_to_inkling` for missing external/web facts. "
        "Avoid opening every source with `obsidian_get` — SOURCES and RELATED_VAULT_NOTES are already inlined. "
        "Do at most 2 lookups, never repeat or rephrase a search you already ran; when a lookup returns "
        "no new notes, stop calling tools and write. "
        "Set YAML source_date/as_of/priority/provenance honestly. "
        "If updating an existing project note with a new decision, keep living canon current and "
        "include/extend `## Эволюция решений (Timeline)` with dated bullets — never flat-erase history. "
        "Final answer: ONLY the markdown note (no tool calls)."
    )
    if outline:
        system += (
            " OUTLINE MODE overrides the final-answer rule: reading sections of the target note with "
            "`obsidian_get` is not a lookup; edit the note in place and answer `DONE`, never the full note."
        )
    if note_kind == "reference":
        group_hint = (
            "REFERENCE SYNTHESIS: write one card from documentation or a book. "
            "Read the full text with scan_docs. Cite Library paths, not Raw. "
            "Do not use chat headings."
        )
    else:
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
    existing_block = ""
    final_ask = (
        "Return ONLY document markdown with YAML frontmatter (`---`), `# {title}`, callout `> [!abstract]`, "
        f"and required sections:\n{reference_headings_block() if note_kind == 'reference' else config.thought_headings_block()}"
    )
    if existing.strip():
        edit_how = (
            f"with `obsidian_patch` (path `{dest_rel}`, append/prepend/replace under a heading) or `edit_file` "
            f"(path `{dest_path}`, exact find/replace)"
        )
        group_hint += (
            f"\n\nUPDATE MODE: `{dest_rel}` already exists (EXISTING_NOTE). Add only facts from SOURCES that "
            "EXISTING_NOTE does not already state, inside the matching existing section; skip anything it already "
            "covers and never add a new session/stage block that retells existing content. Do not drop existing "
            "text, code blocks, or Timeline. "
        )
        if outline:
            group_hint += (
                f"The note has {len(existing)} chars, so EXISTING_NOTE is only its outline. Before editing a "
                f"section, read it with `obsidian_get` (path `{dest_rel}`, offset = the section's @offset). "
                f"Edit in place {edit_how}, then answer `DONE`. Never return the full note."
            )
            final_ask = f"Edit `{dest_rel}` in place, then answer `DONE`. Never return the full note."
            shown = note_outline(existing)
        else:
            group_hint += (
                f"You may edit it in place {edit_how}; then answer `DONE`. Otherwise answer with the full "
                "updated note."
            )
            shown = existing
        existing_block = f"""
EXISTING_NOTE{" (outline)" if outline else ""}:
<data source="existing_note">
{shown}
</data>
"""
    user = f"""\
Synthesize one deep second-brain note (Obsidian Flavored Markdown per `obsidian-markdown` skill).
{group_hint}
{existing_block}
CURATION_DOSSIER:
<data source="dossier">
{json.dumps(dossier_meta, ensure_ascii=False, indent=2)}
</data>

SOURCES ({len(rels)} files):
<data source="raw_sources">
{chr(10).join(source_blobs)}
</data>

RELATED_VAULT_NOTES:
<data source="related_vault">
{chr(10).join(related_blobs) if related_blobs else "(none)"}
</data>

{config.note_language_instruction()}
{final_ask}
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
        tools.add("vault_deep_search")
        tools.discard("web_search")
        tools.discard("fetch_url")
        tools.discard("scrape_site")
    else:
        tools.discard("delegate_to_inkling")
        tools.discard("vault_deep_search")
    if existing.strip():
        tools |= {"obsidian_patch", "edit_file"}
    sid = f"curate-write-{family.lower()}-{dt.date.today().isoformat()}"
    pre_mtime = dest_path.stat().st_mtime if dest_path.is_file() else 0.0
    if note_kind == "reference":
        from ..source_kind import REFERENCE_H2, REFERENCE_H3

        h2, h3 = REFERENCE_H2, REFERENCE_H3
    else:
        h2, h3 = config.required_thought_headings()
    req_headings = [*h2, *h3]
    from ..chat_slots import chat_slot

    draft = ""
    from_disk = False
    noop_done = False
    loop_res: dict[str, Any] | None = None
    prompt_chars = len(system) + len(user)
    write_timeout = _write_timeout(system, user, budget)
    with chat_slot(input_chars=prompt_chars, max_tokens=budget):
        try:
            loop_res = _compat_call(
                run_agent_loop,
                user,
                model=wmodel,
                max_steps=config.pipeline_max_steps("curate_write", default=6) + (6 if outline else 0),
                timeout=write_timeout,
                max_tokens=budget,
                system_prompt=system,
                include_tools=tools,
                agent_name="curate-write",
                session_id=sid,
                enable_history=False,
                enable_grounding=True,
                enable_delegate=want_delegate,
                broker=broker if want_delegate else None,
                target_note=dest_rel,
                allowed_write_paths={dest_rel},
                max_written_notes=1,
                required_headings=req_headings,
                max_continuations=3,
                thinking=None,
            )
            if loop_res.get("ok"):
                draft = str(loop_res.get("answer") or "")
            else:
                logging.warning("[curate-write] agent loop failed for %s: %s", dest_rel, loop_res.get("error"))
        except Exception as exc:  # noqa: BLE001
            logging.warning("[curate-write] agent loop error for %s: %s", dest_rel, exc)
            loop_res = {"ok": False, "error": str(exc), "steps": 0, "trace": []}
        agent_answer = draft
        if (len(draft.strip()) < 200 or "# " not in draft) and dest_path.is_file():
            try:
                if dest_path.stat().st_mtime > pre_mtime:
                    disk_text = dest_path.read_text(encoding="utf-8", errors="replace")
                    if len(disk_text.strip()) > len(draft.strip()):
                        draft, from_disk = disk_text, True
            except OSError:
                pass
        try:
            disk_now = dest_path.read_text(encoding="utf-8", errors="replace") if dest_path.is_file() else ""
        except OSError:
            disk_now = ""
        if (
            existing.strip()
            and disk_now == existing
            and not from_disk
            and str(agent_answer).strip().casefold() == "done"
        ):
            noop_done = True
            draft = existing
        elif draft.strip():
            status_hits = agent_status_hits(draft)
            missing = _missing_required_headings(draft, req_headings)
            if status_hits or missing:
                logging.warning(
                    "[curate-write] agent draft rejected for %s: status=%s missing=%s; oneshot fallback",
                    dest_rel,
                    status_hits,
                    missing,
                )
                draft, from_disk = "", False
        if not noop_done and not draft.strip():
            draft = _oneshot_text(
                model=wmodel,
                system=system,
                user=user,
                max_tokens=budget,
                phase="curate-write",
                temperature=0.2,
                timeout=write_timeout,
                required_headings=req_headings,
                max_continuations=3,
            )
    def _tool_counts(trace: Any) -> dict[str, int]:
        counts: dict[str, int] = {}
        if not isinstance(trace, list):
            return counts
        for step in trace:
            if not isinstance(step, dict):
                continue
            name = str(step.get("tool") or "").strip()
            if name:
                counts[name] = counts.get(name, 0) + 1
        return counts

    agent_steps = int((loop_res or {}).get("steps") or 0)
    tool_counts = _tool_counts((loop_res or {}).get("trace"))

    def _reject(hard: list[str], draft: str, repaired: bool) -> dict[str, Any]:
        logging.warning("curation verify problems for %s: %s", dest_rel, hard)
        if existing.strip() and dest_path.is_file() and dest_path.read_text(encoding="utf-8", errors="replace") != existing:
            dest_path.write_text(existing, encoding="utf-8")
            logging.warning("[curation] %s rejected after in-place edits; restored previous version", dest_rel)
        try:
            from ..curation_quality import append_quality_row

            append_quality_row(
                vault,
                {
                    "ok": False,
                    "dest_rel": dest_rel,
                    "family": family,
                    "sources_n": len(rels),
                    "deleted_raw": 0,
                    "problems": hard,
                    "placeholders": placeholder_count(draft),
                    "status_report": bool(agent_status_hits(draft)),
                    "repaired": repaired,
                    "agent_steps": agent_steps,
                    "tool_counts": tool_counts,
                    "max_tokens": budget,
                },
            )
        except Exception:  # noqa: BLE001
            pass
        return {
            "ok": False,
            "dest_rel": dest_rel,
            "rels": rels,
            "problems": hard,
            "max_tokens": budget,
            "repaired": repaired,
            "agent_steps": agent_steps,
            "tool_counts": tool_counts,
        }

    if noop_done:
        deleted_raws: list[str] = []

        def _mark_noop(state: dict[str, Any]) -> None:
            for idx, rel in enumerate(rels):
                if delete_raw_source(vault, rel):
                    deleted_raws.append(rel)
                state.setdefault("items", {})[rel] = {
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

        mutate_thought_state(vault, _mark_noop)
        logging.info("[curation] NOOP %s already covers sources %s", dest_rel, rels)
        return {
            "ok": True,
            "dest_rel": dest_rel,
            "family": family,
            "title": title,
            "mode": "group-merge" if len(rels) > 1 else "single",
            "sources": rels,
            "deleted_raws": deleted_raws,
            "max_tokens": budget,
            "retention": 1.0,
            "salvaged": False,
            "repaired": False,
            "agent_steps": agent_steps,
            "tool_counts": tool_counts,
            "token_budget_source": task.get("token_budget_source"),
            "noop": True,
        }

    draft = drop_repeated_list_items(keep_last_document(_strip_prompt_echo(_strip_md_fences(draft))))
    # The writer only saw an outline, so a full-note answer silently drops the sections it never read.
    if outline and content_retention(existing, draft)[0] < OUTLINE_RETENTION_MIN:
        return _reject(["outline_mode_rewrite"], draft, False)
    draft = _inject_required_links(draft, required_links)
    draft = ensure_thought_scaffold(draft, title=title, kind=note_kind)
    if related and "### Заметки" in draft:
        home_link = f"[[{family}/_HOME]]"
        if "[[" not in draft.split("### Заметки", 1)[-1]:
            draft = draft.replace("### Заметки", f"### Заметки\n- {home_link}", 1)
    draft = _drop_disallowed_urls(draft, all_urls)
    draft = sanitize_obsidian_note(draft, note_rel=dest_rel, vault_root=str(vault))
    draft = ensure_thought_scaffold(draft, title=title, kind=note_kind)
    src_dates = source_dates_for_paths(vault, rels)
    source_date, source_span = span_from_dates(src_dates)
    as_of = source_date or today_iso()
    priority = str(task.get("priority") or "").strip().lower() or None
    if priority and priority not in {"p0", "p1", "p2", "p3"}:
        priority = None
    provenance = str(task.get("provenance") or "ai-inferred").strip().lower() or "ai-inferred"
    draft = ensure_frontmatter(
        draft,
        title=extract_h1_title(draft, title),
        family=family,
        note_type="merged-thought" if len(rels) > 1 else "thought",
        status="active",
        tags=[family.lower(), *tags],
        aliases=aliases,
        sources=(library_sources or export_archives) or None,
        source_date=source_date,
        source_span=source_span,
        as_of=as_of,
        priority=priority,
        provenance=provenance,
    )
    draft = upsert_temporal_frontmatter(
        draft,
        source_date=source_date,
        source_span=source_span,
        as_of=as_of,
        priority=priority,
        provenance=provenance,
        updated=today_iso(),
    )
    if existing.strip():
        draft = merge_inplace_with_evolution(
            existing,
            draft,
            as_of=as_of,
            evolution_bullet=(
                f"Обновление из Raw ({', '.join(Path(r).name for r in rels[:3])}"
                + ("…" if len(rels) > 3 else "")
                + ")"
            ),
        )
    problems = verify_thought_markdown(
        draft,
        code_blocks=[],
        allowed_urls=all_urls,
        required_links=required_links,
        kind=note_kind,
    )
    repaired = False
    if _structural_verify_problems(problems):
        logging.warning("curation repairing sections for %s: %s", dest_rel, problems)
        task = {**task, "note_kind": note_kind, "rels": rels}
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
        draft = ensure_thought_scaffold(draft, title=title, kind=note_kind)
        draft = ensure_frontmatter(
            draft,
            title=extract_h1_title(draft, title),
            family=family,
            note_type="merged-thought" if len(rels) > 1 else "thought",
            status="active",
            tags=[family.lower(), *tags],
            aliases=aliases,
            sources=(library_sources or export_archives) or None,
            source_date=source_date,
            source_span=source_span,
            as_of=as_of,
            priority=priority,
            provenance=provenance,
        )
        if existing.strip():
            draft = merge_inplace_with_evolution(
                existing,
                draft,
                as_of=as_of,
                evolution_bullet="Repair pass after curation verify",
            )
        problems = verify_thought_markdown(
            draft,
            code_blocks=[],
            allowed_urls=all_urls,
            required_links=required_links,
            kind=note_kind,
        )
        repaired = True
    # Soft problems: don't block write for empty_markdown_link or residual url_not_in_source after sanitize
    hard = [
        p
        for p in problems
        if p != "empty_markdown_link" and not p.startswith("url_not_in_source:")
    ]
    if hard:
        return _reject(hard, draft, repaired)
    if problems:
        logging.warning("curation soft verify ignored for %s: %s", dest_rel, problems)
    retention, salvaged = 1.0, False
    if existing.strip():
        draft, restated = drop_restated_lines(existing, draft)
        if restated:
            logging.info("[curation] %s dropped %d restated lines", dest_rel, restated)
        if placeholder_count(existing) or agent_status_hits(existing):
            logging.info("[curation] %s previous version was an unfinished draft; not salvaging it", dest_rel)
        else:
            draft, retention, salvaged = salvage_lost_content(existing, draft)
            if salvaged:
                logging.warning("[curation] %s retention=%.2f: salvaged lost content", dest_rel, retention)

    try:
        from ..revisions import snapshot_before_write

        snapshot_before_write(vault, dest_rel, op="overwrite", command="curate-raw")
    except Exception as exc:  # noqa: BLE001
        logging.warning("curate revision snapshot failed for %s: %s", dest_rel, exc)
    put_res = tool_obsidian_put(dest_rel, draft if draft.endswith("\n") else draft + "\n")
    if "http=2" not in put_res:
        try:
            from ..curation_quality import append_quality_row

            append_quality_row(
                vault,
                {
                    "ok": False,
                    "dest_rel": dest_rel,
                    "family": family,
                    "sources_n": len(rels),
                    "deleted_raw": 0,
                    "error": put_res[:200],
                    "repaired": repaired,
                    "agent_steps": agent_steps,
                    "tool_counts": tool_counts,
                    "max_tokens": budget,
                },
            )
        except Exception:  # noqa: BLE001
            pass
        return {
            "ok": False,
            "dest_rel": dest_rel,
            "rels": rels,
            "error": put_res,
            "agent_steps": agent_steps,
            "tool_counts": tool_counts,
        }

    deleted_raws: list[str] = []

    def _mark_written(state: dict[str, Any]) -> None:
        for idx, rel in enumerate(rels):
            if delete_raw_source(vault, rel):
                deleted_raws.append(rel)
            state.setdefault("items", {})[rel] = {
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

    mutate_thought_state(vault, _mark_written)
    logging.info(
        "[curation] wrote %s (merged=%d sources, deleted_raw=%d)",
        dest_rel,
        len(rels),
        len(deleted_raws),
    )
    try:
        from .wiki_link import incremental_update_wiki_from_note

        note_body = (vault / dest_rel).read_text(encoding="utf-8", errors="replace")
        incremental_update_wiki_from_note(vault, dest_rel, note_body)
    except Exception as exc:  # noqa: BLE001
        logging.warning("[curation] wiki incremental update %s: %s", dest_rel, exc)
    try:
        from ..curation_quality import append_quality_row

        append_quality_row(
            vault,
            {
                "ok": True,
                "dest_rel": dest_rel,
                "family": family,
                "title": title,
                "mode": "group-merge" if len(rels) > 1 else "single",
                "sources_n": len(rels),
                "deleted_raw": len(deleted_raws),
                "repaired": repaired,
                "verify_ok": True,
                "placeholders": placeholder_count(draft),
                "status_report": bool(agent_status_hits(draft)),
                "agent_steps": agent_steps,
                "tool_counts": tool_counts,
                "obsidian_get": int(tool_counts.get("obsidian_get") or 0),
                "max_tokens": budget,
                "update": bool(existing.strip()),
                "retention": retention,
                "salvaged": salvaged,
            },
        )
    except Exception:  # noqa: BLE001
        pass
    return {
        "ok": True,
        "dest_rel": dest_rel,
        "family": family,
        "title": title,
        "mode": "group-merge" if len(rels) > 1 else "single",
        "sources": rels,
        "deleted_raws": deleted_raws,
        "max_tokens": budget,
        "retention": retention,
        "salvaged": salvaged,
        "repaired": repaired,
        "agent_steps": agent_steps,
        "tool_counts": tool_counts,
        "token_budget_source": task.get("token_budget_source"),
    }


def _decisions_family_criteria() -> dict[str, str]:
    """Family choices for the decision slot (/v1/systemone).

    Letter-protocol fallback (chat_completions) only supports A-D, so cap at 3+new there.
    """
    from .. import decisions_client

    families = [f for f in config.vault_families() if f]
    if decisions_client.decisions_mode() == "chat_completions":
        families = families[:3]
    else:
        families = families[:16]
    criteria = {fam: f"belongs in existing family folder {fam}/" for fam in families}
    criteria["new_ru_tech"] = (
        "create a new organic Russian+tech family (e.g. Работа-DWH, Homelab-и-GPU); "
        "decide will finalize the exact folder name"
    )
    return criteria


def soft_groups_from_decision_hints(summaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Seed soft merge groups from consecutive merge_candidate hints (same family when set)."""
    groups: list[dict[str, Any]] = []
    bucket: list[str] = []
    fam = ""
    for s in summaries:
        if (s.get("decision_action_hint") or "") != "merge_candidate":
            if len(bucket) >= 2:
                groups.append(
                    {
                        "rels": list(bucket),
                        "family_hint": fam or "new_ru_tech",
                        "reason": "decision_merge_candidate_cluster",
                    }
                )
            bucket = []
            fam = ""
            continue
        rel = str(s.get("rel") or "").strip()
        if not rel:
            continue
        hint_fam = str(s.get("decision_family_hint") or "").strip()
        if bucket and hint_fam and fam and hint_fam != fam and hint_fam != "new_ru_tech":
            if len(bucket) >= 2:
                groups.append(
                    {
                        "rels": list(bucket),
                        "family_hint": fam or "new_ru_tech",
                        "reason": "decision_merge_candidate_cluster",
                    }
                )
            bucket = []
        if hint_fam and hint_fam != "new_ru_tech":
            fam = hint_fam
        bucket.append(rel)
    if len(bucket) >= 2:
        groups.append(
            {
                "rels": list(bucket),
                "family_hint": fam or "new_ru_tech",
                "reason": "decision_merge_candidate_cluster",
            }
        )
    return groups


def decisions_preclassify_raw_batch(
    summaries: list[dict[str, Any]],
    *,
    broker: ModelBroker | None = None,
    force: bool = False,
    return_model: str = "",
) -> list[dict[str, Any]]:
    """Fast decision-model pre-triage of Raw candidates before heavy curate_decide."""
    from .. import decisions_client

    if not summaries or not decisions_client.decisions_enabled():
        return summaries
    family_criteria = _decisions_family_criteria()
    # systemone packs state+all questions into one 8k window; keep chunks small.
    chunk_size = 4 if decisions_client.decisions_mode() == "systemone" else 12
    preview_n = 120 if decisions_client.decisions_mode() == "systemone" else 180

    def _run() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for start in range(0, len(summaries), chunk_size):
            if stop_requested():
                logging.warning("[decisions] stop requested: %s candidates left without hints", len(summaries) - start)
                return out + [dict(s) for s in summaries[start:]]
            chunk = summaries[start : start + chunk_size]
            lines = [
                "Raw chat curation pre-triage.",
                "Prefer Russian+tech family folders when choosing destination.",
                f"Known families: {', '.join(family_criteria.keys())}.",
                "Candidates:",
            ]
            for i, s in enumerate(chunk):
                lines.append(
                    f"[{i}] rel={s.get('rel')} smoke_hint={s.get('is_smoke_hint')} "
                    f"chars={s.get('chars')} title={s.get('title')}\n"
                    f"user={(s.get('user_preview') or '')[:preview_n]}\n"
                    f"asst={(s.get('assistant_preview') or '')[:preview_n]}"
                )
            state = "\n".join(lines)
            questions: dict[str, Any] = {}
            for i, _s in enumerate(chunk):
                questions[f"a{i}"] = {
                    "type": "choice",
                    "instructions": f"Best action for candidate [{i}]:",
                    "criteria": {
                        "delete_noise": "smoke/test/ping/empty/duplicate junk",
                        "single_note": "standalone durable topic for one family note",
                        "merge_candidate": "related to another chat; likely group-merge",
                    },
                }
                questions[f"f{i}"] = {
                    "type": "choice",
                    "instructions": (
                        f"Best destination family for candidate [{i}] "
                        "(ignore if delete_noise; prefer existing when it clearly fits):"
                    ),
                    "criteria": family_criteria,
                }
            try:
                resp = decisions_client.ask_many(state, questions)
            except Exception as exc:  # noqa: BLE001
                logging.warning("decisions_preclassify_raw_batch failed: %s", exc)
                return summaries
            if resp.get("disabled"):
                return summaries
            answers = resp.get("answers") or {}
            for i, s in enumerate(chunk):
                row = dict(s)
                action = (answers.get(f"a{i}") or {}).get("choice") or ""
                fam = (answers.get(f"f{i}") or {}).get("choice") or ""
                if action == "delete_noise":
                    fam = ""
                row["decision_action_hint"] = action
                row["decision_family_hint"] = fam
                out.append(row)
        return out

    if broker is not None:
        return broker.run_decisions_batch(
            _run,
            lock_name="curate-decisions-pre",
            skip_lock=True,
            return_model=return_model,
            allow_mid_batch=True,
            stash_parent_queue=True,
        )
    if force or decisions_client.decisions_can_run_without_thrash(allow_if_unloaded=True):
        return _run()
    return summaries


def _env_on(name: str, default: str = "0") -> bool:
    return (config.env(name, default) or default).strip().lower() not in {"0", "false", "off", "no", ""}


def _stage_prep_needs_llm(use_inkling_agent: bool) -> bool:
    return (use_inkling_agent and _env_on("CURATION_INKLING_AGENT_LOOP")) or _env_on(
        "SECOND_BRAIN_LLM_TOKEN_BUDGET"
    )


def run_curate_raw(
    vault: Path,
    *,
    prefixes: list[str] | None = None,
    max_files: int = 20,
    max_write_tasks: int = 5,
    dry_run: bool = False,
    use_inkling_agent: bool = True,
) -> dict[str, Any]:
    """qwen decide → Python stage prep → qwen synthesize (+ inkling research on demand).

    Batch inkling stage agent loop is OFF unless CURATION_INKLING_AGENT_LOOP=1
    and use_inkling_agent is True.
    """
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
        catalog: list[dict[str, Any]] = []
        try:
            catalog = build_or_update_raw_catalog(vault)
            logging.info("[curate-raw] raw-catalog items=%s", len(catalog))
        except Exception as exc:  # noqa: BLE001
            logging.warning("[curate-raw] raw-catalog skipped: %s", exc)

        candidates = iter_curation_candidates(vault, prefixes=prefixes, max_files=max_files)
        if not candidates:
            return {"ok": True, "candidates": 0, "deleted": [], "written": []}

        summaries = [summarize_raw_candidate(vault, p) for p in candidates]
        research_on = curate_research_enabled()
        try:
            # Return straight to the next phase's model; bouncing through the planner's model costs a full VRAM swap.
            summaries = decisions_preclassify_raw_batch(
                summaries,
                broker=broker,
                force=True,
                return_model=executor if research_on else decision,
            )
            decision_noise = [s for s in summaries if s.get("decision_action_hint") == "delete_noise"]
            decision_merge = [s for s in summaries if s.get("decision_action_hint") == "merge_candidate"]
            decision_fam = [s for s in summaries if s.get("decision_family_hint")]
            logging.info(
                "[curate-raw] decisions pre-triage delete=%s merge=%s family_hints=%s",
                len(decision_noise),
                len(decision_merge),
                len(decision_fam),
            )
        except Exception as exc:  # noqa: BLE001
            logging.warning("[curate-raw] decisions pre-triage skipped: %s", exc)

        plan_holder: dict[str, Any] = {}

        # Jobs persisted by a killed run have no live handler; they would block every rotate.
        for mid in {decision, executor}:
            broker.drop_stages(mid, _CURATE_RAW_STAGES)

        # Phase 0: inkling owns tool calls and hands qwen a plain-text digest
        findings: str | None = None
        if research_on:
            logging.info("[curate-raw] PHASE0 rotate/drain research=%s", executor)
            broker.enqueue(executor, "curate-research", {"candidates": len(summaries)})
            research_holder: dict[str, str] = {}

            def _phase0_handler(_job: dict[str, Any]) -> dict[str, Any]:
                research_holder["digest"] = research_curation_parallel(
                    vault, summaries, executor_model=executor
                )
                return {"ok": True}

            broker.drain_model_queue(executor, _phase0_handler, skip_lock=True)
            findings = research_holder.get("digest", "")

        # Phase 1: decision work on qwen4 (digest only when research ran), then rotate to inkling
        logging.info("[curate-raw] PHASE1 rotate/drain decision=%s", decision)
        broker.enqueue(decision, "decide-curation-plan", {"candidates": len(summaries)})

        def _phase1_handler(_job: dict[str, Any]) -> dict[str, Any]:
            plan_holder["plan"] = decide_curation_plan(
                vault, summaries, decision_model=decision, catalog=catalog, findings=findings
            )
            return {"ok": True}

        broker.drain_model_queue(decision, _phase1_handler, skip_lock=True)
        plan = plan_holder.get("plan") or {
            "decision_model": decision,
            "delete": [],
            "groups": [],
            "singles": [],
        }

        delete_map = noise_delete_map(summaries, list(plan.get("delete") or []))

        delete_items = [{"rel": r, "reason": reason} for r, reason in delete_map.items()]
        write_tasks: list[dict[str, Any]] = []
        for g in cap_reference_groups(list(plan.get("groups") or [])):
            clean_rels = [r for r in (g.get("rels") or []) if r not in delete_map]
            if len(clean_rels) >= 2:
                write_tasks.append({**g, "rels": clean_rels, "kind": "group"})
            elif len(clean_rels) == 1:
                write_tasks.append({**g, "rel": clean_rels[0], "rels": clean_rels, "kind": "single"})
        for s in plan.get("singles") or []:
            r = str(s.get("rel") or "").strip()
            if r and r not in delete_map:
                write_tasks.append({**s, "rels": [r], "kind": "single"})
        write_tasks += reference_write_tasks(summaries, write_tasks, families=config.vault_families())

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

        if _stage_prep_needs_llm(use_inkling_agent):
            # Phase 2: rotate once to inkling, drain entire prep batch (no mid-phase swap)
            logging.info("[curate-raw] PHASE2 rotate/drain executor=%s", executor)
            broker.enqueue(
                executor,
                "inkling-stage-prep",
                {"delete_count": len(delete_items), "write_count": len(write_tasks)},
            )
            broker.drain_model_queue(executor, _phase2_handler, skip_lock=True)
        else:
            # Deletes, RAG lookups and heuristic token budgets are pure Python; a swap here buys nothing.
            logging.info("[curate-raw] PHASE2 local (no LLM, no rotate)")
            _phase2_handler({})
        stage2 = stage2_holder.get("stage2") or {
            "executor_model": executor,
            "deleted": [],
            "tasks": [],
            "inkling_agent": None,
        }

        # Phase 3: rotate back to qwen4 once, synthesize batch (parallel when chat_slots>1)
        phase3_tasks = list(stage2.get("tasks") or [])
        slots = config.chat_slots()
        logging.info(
            "[curate-raw] PHASE3 rotate/drain decision=%s writes=%d workers=%s",
            decision,
            len(phase3_tasks),
            slots,
        )
        written: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for task in phase3_tasks:
            broker.enqueue(
                decision,
                "synthesize-note",
                {
                    "dest_rel": task.get("dest_rel"),
                    "recommended_max_tokens": task.get("recommended_max_tokens"),
                },
            )

        def _phase3_one(task: dict[str, Any]) -> dict[str, Any]:
            # Parallel: no mid-write delegate/rotate; synthesize_curated_note acquires chat_slot by prompt chars + KV.
            return synthesize_curated_note(
                vault,
                task,
                writer_model=decision,
                max_tokens=int(task.get("recommended_max_tokens") or 0),
                broker=None if slots > 1 else broker,
            )

        def _phase3_handler(job: dict[str, Any]) -> dict[str, Any]:
            dest = str((job.get("payload") or {}).get("dest_rel") or "")
            task = next((t for t in phase3_tasks if t.get("dest_rel") == dest), None)
            if not task:
                return {"ok": False, "error": f"missing task for {dest}"}
            res = _phase3_one(task)
            if res.get("ok"):
                written.append(res)
            else:
                failed.append(res)
            return res

        if slots <= 1 or len(phase3_tasks) <= 1:
            broker.drain_model_queue(decision, _phase3_handler, skip_lock=True)
        else:
            # One rotate into decision model, then parallel synthesize on warm VRAM.
            broker.rotate_to(decision, lock_name="curate-phase3", skip_lock=True)
            results_lock = threading.Lock()
            with ThreadPoolExecutor(max_workers=slots) as pool:
                futs = {pool.submit(_phase3_one, t): t for t in phase3_tasks}
                for fut in as_completed(futs):
                    task = futs[fut]
                    try:
                        res = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        logging.exception("[curate-raw] PHASE3 parallel failed dest=%s", task.get("dest_rel"))
                        res = {
                            "ok": False,
                            "dest_rel": task.get("dest_rel"),
                            "rels": task.get("rels") or [],
                            "error": str(exc),
                        }
                    with results_lock:
                        if res.get("ok"):
                            written.append(res)
                        else:
                            failed.append(res)
            # Clear drained jobs from broker queue (serial drain would have done this).
            queues = broker._state.setdefault("queues", {})
            queues[decision] = []
            broker._state["active_model"] = decision
            broker._save()
            logging.info(
                "[model-broker] phase done model=%s ok=%d fail=%d deferred=0 (parallel)",
                decision,
                len(written),
                len(failed),
            )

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

        try:
            from .orchestrate import status_snapshot

            after_snap = status_snapshot(vault)
            raw_remaining_flat = int(after_snap.get("raw_remaining_flat") or 0)
            raw_remaining_refs = int(after_snap.get("raw_remaining_refs") or 0)
        except Exception:  # noqa: BLE001
            raw_remaining_flat = 0
            raw_remaining_refs = 0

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
            "raw_remaining_flat": raw_remaining_flat,
            "raw_remaining_refs": raw_remaining_refs,
        }
    finally:
        lock.release()
