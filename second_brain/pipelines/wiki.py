from __future__ import annotations

import datetime as dt
import inspect
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from langchain_core.messages import HumanMessage, SystemMessage
from ..llm import extract_message_text, finish_reason_of, make_chat_openai

from .. import config
from ..harness import CONTINUE_AFTER_OUTPUT_LIMIT, run_agent_loop

try:
    from ..harness import build_continuation_prompt
except ImportError:  # Agent 1 not merged yet
    build_continuation_prompt = None  # type: ignore[assignment]
from ..decisions_judge import judge_wiki_draft
from ..link_verify import filter_web_snippets, verify_links
from ..model_broker import ModelBroker, run_inkling_delegate
from ..obsidian_format import ensure_frontmatter, sanitize_obsidian_note, strip_frontmatter
from ..pidlock import PidLock, _pid_alive
from ..skills import WRITE_PRELOAD_DEFAULT, with_skills
from ..tools import (
    WebSearchUnavailable,
    assert_web_usable,
    clear_search_down,
    searx_healthcheck,
    set_search_down,
    tool_obsidian_get,
    tool_obsidian_put,
    tool_obsidian_search,
    tool_vault_rag,
    tool_web_search,
)

def _wiki_extract_tools() -> frozenset[str]:
    return config.pipeline_tools("wiki_extract")


def _wiki_write_tools() -> frozenset[str]:
    return config.pipeline_tools("wiki_write")


def _wiki_allow_delegate() -> bool:
    return config.allow_delegate_default()


def _compat_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    params = inspect.signature(fn).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    return fn(*args, **{k: v for k, v in kwargs.items() if k in params})


def _missing_required_headings(text: str, required: list[str] | tuple[str, ...] | None) -> list[str]:
    if not required:
        return []
    blob = (text or "").casefold()
    missing: list[str] = []
    for raw in required:
        h = (raw or "").strip()
        if not h:
            continue
        needle = h.lstrip("#").strip().casefold()
        if needle and needle not in blob:
            missing.append(h)
    return missing


def _wiki_oneshot_continue(
    *,
    llm: Any,
    system: str,
    user: str,
    first_resp: Any,
    first_text: str,
    required: list[str],
    max_continuations: int = 2,
) -> str:
    chunks = [first_text]
    working: list[Any] = [
        SystemMessage(content=system),
        HumanMessage(content=user),
        first_resp,
    ]
    resp = first_resp
    for _ in range(max(0, int(max_continuations))):
        joined = "".join(chunks)
        reason = finish_reason_of(resp)
        unclosed = (joined.count("```") % 2) == 1
        missing = _missing_required_headings(joined, required)
        need = reason in {"length", "max_tokens", "max_length"} or unclosed or (
            bool(missing) and bool(re.search(r"(?m)^#\s+\S", joined))
        )
        if not need:
            break
        if build_continuation_prompt is not None:
            prompt = build_continuation_prompt(
                joined,
                missing_headings=missing or None,
                unclosed_fence=unclosed,
            )
        else:
            prompt = CONTINUE_AFTER_OUTPUT_LIMIT
        cont = working + [HumanMessage(content=prompt)]
        try:
            resp = llm.invoke(cont)
        except Exception as exc:  # noqa: BLE001
            logging.warning("[wiki-write] continuation failed: %s", exc)
            break
        piece = extract_message_text(resp).strip()
        if not piece:
            break
        chunks.append(piece)
        working = cont + [resp]
    return "".join(chunks)


WIKI_EXTRACT_TOOLS = _wiki_extract_tools()
WIKI_WRITE_TOOLS = _wiki_write_tools()
from ..wiki_schema import required_headings, verify_wiki_markdown
from ..wiki_triage import apply_kind, infer_kind, kind_after_schema_fail, local_skip_reason


def search_is_running(vault: Path) -> bool:
    """True when wiki-search holds its pid lock (one-GPU: write must not start)."""
    path = vault / "Wiki" / "_machine" / "wiki-search.pid"
    if not path.exists():
        return False
    try:
        pid = int(path.read_text(encoding="utf-8").strip() or "0")
    except ValueError:
        return False
    return _pid_alive(pid)

KIND_DIRS = {
    "technology": "Technologies",
    "term": "Terms",
    "concept": "Concepts",
}
def scan_families() -> list[str]:
    families = list(config.vault_families())
    for extra in ("Raw", "Wiki"):
        if extra not in families:
            families.append(extra)
    return families


# Backward-compatible alias used by wiki_search / imports.
SCAN_FAMILIES = scan_families()
SKIP_DIR_NAMES = {"_machine", ".obsidian", "Важно"}
MAX_ATTEMPTS = 2


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def slugify_title(value: str) -> str:
    value = re.sub(r"[\r\n\t]+", " ", value).strip()
    value = re.sub(r"[\\/:*?\"<>|#^]", "-", value)
    value = re.sub(r"\s+", " ", value)
    value = value.strip(" .-")
    return value[:120] or "Без названия"


def normalize_key(value: str) -> str:
    value = value.casefold()
    value = re.sub(r"[^0-9a-zа-яё]+", " ", value, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", value).strip()


def state_path(vault: Path) -> Path:
    return vault / "Wiki" / "_machine" / "state.json"


def inventory_path(vault: Path) -> Path:
    return vault / "Wiki" / "_INVENTORY.md"


def metrics_path(vault: Path) -> Path:
    return vault / "Wiki" / "_machine" / "write-metrics.jsonl"


def load_state(vault: Path) -> dict[str, Any]:
    path = state_path(vault)
    if not path.exists():
        return {"version": 1, "items": {}, "extract": {}, "stats": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def recompute_stats(state: dict[str, Any]) -> None:
    counts = {"pending": 0, "written": 0, "skipped": 0, "failed": 0}
    for item in state.get("items", {}).values():
        st = str(item.get("status") or "pending")
        counts[st] = counts.get(st, 0) + 1
    prev = state.get("stats") or {}
    keep = {
        k: prev[k]
        for k in ("search_down_skips",)
        if k in prev
    }
    state["stats"] = {k: counts.get(k, 0) for k in ("pending", "written", "skipped", "failed")}
    state["stats"].update(keep)
    state["updated_at"] = now_utc()


def save_state(vault: Path, state: dict[str, Any]) -> None:
    from ..file_lock import flock_exclusive

    recompute_stats(state)
    path = state_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    with flock_exclusive(path):
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)


def write_inventory(vault: Path, state: dict[str, Any]) -> None:
    lines = [
        "# Wiki inventory",
        "",
        f"updated_at: `{state.get('updated_at')}`",
        f"stats: `{json.dumps(state.get('stats') or {}, ensure_ascii=False)}`",
        "",
        "| status | kind | name | page | backend |",
        "|---|---|---|---|---|",
    ]
    items = sorted(
        state.get("items", {}).values(),
        key=lambda x: ((x.get("status") or "").casefold(), (x.get("name") or "").casefold()),
    )
    for item in items:
        lines.append(
            f"| {item.get('status')} | {item.get('kind')} | {item.get('name')} | "
            f"{item.get('page_path') or ''} | {item.get('write_backend') or ''} |"
        )
    inventory_path(vault).write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        write_wiki_home(vault, state)
    except Exception as exc:  # noqa: BLE001
        logging.warning("write_wiki_home failed: %s", exc)


def wiki_home_path(vault: Path) -> Path:
    return vault / "Wiki" / "_HOME.md"


def _first_sentence(text: str, *, max_chars: int = 160) -> str:
    blob = re.sub(r"\s+", " ", (text or "").strip())
    if not blob:
        return ""
    for sep in (". ", "! ", "? ", "。"):
        idx = blob.find(sep)
        if 20 <= idx <= max_chars:
            return blob[: idx + 1].strip()
    return blob[:max_chars].rstrip(" ,;") + ("…" if len(blob) > max_chars else "")


def _wiki_page_summary(vault: Path, page: str, *, why_seen: str = "") -> tuple[str, int, int]:
    """Return (one_line_summary, sources_n, outgoing_wiki_links_n)."""
    path = vault / page
    body = ""
    if path.is_file():
        try:
            body = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            body = ""
    plain = strip_frontmatter(body)
    summary = ""
    for marker in ("## Что это", "## What it is", "## Definition"):
        if marker in plain:
            chunk = plain.split(marker, 1)[1]
            chunk = re.split(r"\n##\s+", chunk, maxsplit=1)[0]
            chunk = re.sub(r"(?m)^>\s*\[!.+?\]\s*", "", chunk)
            chunk = re.sub(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]", r"\1", chunk)
            chunk = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", chunk)
            chunk = re.sub(r"[*`_#]", "", chunk)
            summary = _first_sentence(chunk)
            break
    if not summary:
        summary = _first_sentence(why_seen) or _first_sentence(
            re.sub(r"(?m)^#\s+.*$", "", plain).lstrip()
        )
    sources_n = 0
    fm = re.match(r"\A---\s*\n(.*?)\n---\s*\n", body, re.DOTALL)
    if fm and "sources:" in fm.group(1):
        src_block = fm.group(1).split("sources:", 1)[1]
        next_key = re.search(r"(?m)^[a-z_]+:\s*", src_block)
        if next_key:
            src_block = src_block[: next_key.start()]
        sources_n = len(re.findall(r"(?m)^\s*-\s+", src_block))
    outgoing = 0
    for m in re.findall(r"\[\[([^\]]+)\]\]", plain):
        target = m.split("|", 1)[0].replace("\\", "/").lstrip("/")
        if target.startswith("Wiki/") or any(
            f"/{folder}/" in f"/{target}/" for folder in KIND_DIRS.values()
        ):
            outgoing += 1
    return summary, sources_n, outgoing


def write_wiki_home(vault: Path, state: dict[str, Any] | None = None) -> Path:
    """Build navigable Wiki/_HOME.md master TOC (arXiv 2612.02851-style index)."""
    st = state if state is not None else load_state(vault)
    by_page: dict[str, dict[str, Any]] = {}
    for item in (st.get("items") or {}).values():
        if str(item.get("status") or "") != "written":
            continue
        page = str(item.get("page_path") or "").replace("\\", "/").lstrip("/")
        if not page.startswith("Wiki/") or page.startswith("Wiki/_"):
            continue
        by_page[page] = {
            "name": str(item.get("name") or Path(page).stem),
            "kind": str(item.get("kind") or "term"),
            "domain_hint": str(item.get("domain_hint") or "").strip(),
            "why_seen": str(item.get("why_seen") or "").strip(),
            "aliases": [str(a) for a in (item.get("aliases") or []) if str(a).strip()],
            "page": page,
        }
    for kind, folder in KIND_DIRS.items():
        root = vault / "Wiki" / folder
        if not root.is_dir():
            continue
        for path in sorted(root.glob("*.md")):
            if path.name.startswith("_"):
                continue
            rel = path.relative_to(vault).as_posix()
            if rel in by_page:
                continue
            by_page[rel] = {
                "name": path.stem,
                "kind": kind,
                "domain_hint": "",
                "why_seen": "",
                "aliases": [],
                "page": rel,
            }

    groups: dict[str, dict[str, list[dict[str, Any]]]] = {
        "technology": {},
        "concept": {},
        "term": {},
    }
    for row in by_page.values():
        kind = row["kind"] if row["kind"] in groups else "term"
        domain = row["domain_hint"] or "Общее"
        summary, sources_n, out_n = _wiki_page_summary(
            vault, row["page"], why_seen=row.get("why_seen") or ""
        )
        row = {**row, "summary": summary, "sources_n": sources_n, "outgoing_n": out_n}
        groups[kind].setdefault(domain, []).append(row)

    kind_titles = {
        "technology": "Technologies",
        "concept": "Concepts",
        "term": "Terms",
    }
    lines = [
        "# Wiki",
        "",
        "> [!abstract] Concept map",
        "> Start here for multi-hop answers: pick a concept page, follow `[[wikilinks]]` / sources,",
        "> then open family notes or chat exports when you need exact detail (RAG fallback).",
        "",
        f"updated_at: `{st.get('updated_at') or now_utc()}`",
        f"written: `{len(by_page)}`",
        "",
    ]
    for kind, title in kind_titles.items():
        domains = groups.get(kind) or {}
        if not domains:
            continue
        lines.append(f"## {title}")
        lines.append("")
        for domain in sorted(domains.keys(), key=lambda s: s.casefold()):
            rows = sorted(domains[domain], key=lambda r: str(r.get("name") or "").casefold())
            if domain != "Общее":
                lines.append(f"### {domain}")
                lines.append("")
            for row in rows:
                page = row["page"]
                target = page[:-3] if page.endswith(".md") else page
                name = row["name"]
                summary = row.get("summary") or ""
                src_n = int(row.get("sources_n") or 0)
                bullet = f"- [[{target}|{name}]]"
                if summary:
                    bullet += f" — {summary}"
                bullet += f" *(sources: {src_n})*"
                lines.append(bullet)
            lines.append("")

    out = wiki_home_path(vault)
    out.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(lines).rstrip() + "\n"
    out.write_text(text, encoding="utf-8")
    return out


def append_metric(vault: Path, row: dict[str, Any]) -> None:
    path = metrics_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def page_rel(item: dict[str, Any]) -> str:
    folder = KIND_DIRS.get(item.get("kind", "term"), "Terms")
    return f"Wiki/{folder}/{slugify_title(item['name'])}.md"


def page_body(page: str) -> str:
    try:
        body = tool_obsidian_get(page)
        if body.startswith("http=200"):
            return body.split("\n", 1)[-1]
    except Exception:  # noqa: BLE001
        return ""
    return ""


def iter_scan_files(vault: Path) -> list[Path]:
    out: list[Path] = []
    for family in scan_families():
        root = vault / family
        if not root.exists():
            continue
        for path in root.rglob("*.md"):
            if any(part in SKIP_DIR_NAMES for part in path.parts):
                continue
            if path.name.startswith("_"):
                continue
            out.append(path)
    return sorted(out)


def _loads_json_object(blob: str) -> dict[str, Any] | None:
    blob = (blob or "").strip()
    if not blob:
        return None
    variants = [blob, re.sub(r",\s*([}\]])", r"\1", blob)]
    decoder = json.JSONDecoder()
    for cand in variants:
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            try:
                obj, _end = decoder.raw_decode(cand)
            except json.JSONDecodeError:
                continue
        if isinstance(obj, dict):
            return obj
        if isinstance(obj, list):
            return {"items": obj}
    return None


def _salvage_items(text: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for match in re.finditer(r"\{[^{}]*\"name\"\s*:\s*\"(?:\\.|[^\"\\])+\"[^{}]*\}", text):
        try:
            row = json.loads(re.sub(r",\s*([}\]])", r"\1", match.group(0)))
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("name"):
            items.append(row)
    return items


def _parse_json_answer(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    if not text:
        return {"items": []}
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    candidates = [text]
    start = text.find("{")
    if start >= 0:
        candidates.append(text[start:])
        end = text.rfind("}")
        if end > start:
            candidates.append(text[start : end + 1])
    for cand in candidates:
        parsed = _loads_json_object(cand)
        if parsed is not None:
            return parsed
    salvaged = _salvage_items(text)
    if salvaged:
        return {"items": salvaged}
    raise json.JSONDecodeError("could not parse wiki extract JSON", text, 0)


def upsert_extract_item(state: dict[str, Any], raw: dict[str, Any], source_rel: str) -> None:
    name = str(raw.get("name") or "").strip()
    if not name:
        return
    key = normalize_key(name)
    if not key:
        return
    kind = str(raw.get("kind") or "term").strip().lower()
    if kind not in KIND_DIRS:
        kind = "term"
    items = state.setdefault("items", {})
    existing = items.get(key)
    if existing and existing.get("status") == "written":
        sources = list(existing.get("source_paths") or [])
        if source_rel not in sources:
            sources.append(source_rel)
        existing["source_paths"] = sources[:20]
        existing["updated_at"] = now_utc()
        return
    sources = list((existing or {}).get("source_paths") or [])
    if source_rel not in sources:
        sources.append(source_rel)
    prev_status = (existing or {}).get("status") or "pending"
    # Re-staging a failed card puts it back in the write queue.
    if prev_status == "failed":
        status = "pending"
        attempts = 0
    else:
        status = prev_status
        attempts = (existing or {}).get("attempts") or 0
    items[key] = {
        "id": key,
        "name": name,
        "kind": kind,
        "aliases": raw.get("aliases") or (existing or {}).get("aliases") or [],
        "domain_hint": raw.get("domain_hint") or (existing or {}).get("domain_hint"),
        "why_seen": raw.get("why_seen") or (existing or {}).get("why_seen"),
        "source_paths": sources[:20],
        "status": status,
        "page_path": (existing or {}).get("page_path"),
        "write_backend": (existing or {}).get("write_backend"),
        "skip_reason": None,
        "attempts": attempts,
        "updated_at": now_utc(),
    }


def run_wiki_extract(
    vault: Path,
    *,
    model: str,
    max_files: int = 0,
    batch_size: int = 2,
    max_steps: int = 8,
    max_tokens: int = 1400,
    pause_ms: int = 1500,
) -> dict[str, Any]:
    state = load_state(vault)
    files = iter_scan_files(vault)
    if max_files > 0:
        files = files[:max_files]
    logging.info("Wiki extract files=%s batch_size=%s steps=%s", len(files), batch_size, max_steps)
    system = (
        config.load_prompt("wiki_extract.md").rstrip()
        + "\n\nТы агент внутри vault: перед добавлением кандидата проверь vault_rag / "
        "obsidian_search / Wiki/, нет ли уже такой страницы. Финал — JSON {\"items\":[...]} без tool call."
    )
    sid = f"wiki-extract-{dt.date.today().isoformat()}"
    processed = 0
    for i in range(0, len(files), max(1, batch_size)):
        batch = files[i : i + max(1, batch_size)]
        blobs = []
        for path in batch:
            rel = path.relative_to(vault).as_posix()
            if not path.is_file():
                logging.warning("wiki extract missing file skip %s", rel)
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")[:3500]
            except (FileNotFoundError, OSError) as exc:
                logging.warning("wiki extract read skip %s: %s", rel, exc)
                continue
            blobs.append(f"### {rel}\n{text}\n")
        if not blobs:
            processed += len(batch)
            continue
        user = (
            "Извлеки wiki candidates. При сомнении вызови vault_rag / obsidian_search. "
            'Верни только JSON {"items":[...]}.\n\n' + "\n".join(blobs)
        )
        try:
            answer = ""
            loop_res = run_agent_loop(
                user,
                model=model,
                max_steps=max(2, min(int(max_steps), 10)),
                max_tokens=max_tokens,
                system_prompt=system,
                include_tools=set(_wiki_extract_tools()),
                agent_name="wiki-extract",
                session_id=sid,
                enable_history=True,
                enable_grounding=True,
                enable_delegate=False,
            )
            if loop_res.get("ok"):
                answer = str(loop_res.get("answer") or "")
            if not answer.strip():
                llm = make_chat_openai(model, temperature=0.1, max_tokens=max_tokens)
                resp = llm.invoke([SystemMessage(content=system), HumanMessage(content=user)])
                answer = extract_message_text(resp)
            payload = _parse_json_answer(answer)
            for raw in payload.get("items") or []:
                if not isinstance(raw, dict):
                    continue
                for path in batch:
                    upsert_extract_item(state, raw, path.relative_to(vault).as_posix())
        except Exception as exc:  # noqa: BLE001
            logging.error("extract batch failed: %s", exc)
        processed += len(batch)
        state["extract"] = {
            "status": "partial" if processed < len(files) else "completed",
            "processed_files": processed,
            "total_files": len(files),
            "updated_at": now_utc(),
            "backend": "agent-loop",
        }
        save_state(vault, state)
        write_inventory(vault, state)
        if pause_ms:
            time.sleep(pause_ms / 1000.0)
    state["extract"]["status"] = "completed"
    save_state(vault, state)
    write_inventory(vault, state)
    return state.get("stats") or {}


def _heading_block(kind: str) -> str:
    return "\n".join(required_headings(kind))


def _soft_web_seed(name: str) -> str:
    """Best-effort seed search. Empty niche queries are OK — inkling will research."""
    queries = [
        f"{name} official documentation OR wikipedia OR github",
        str(name),
    ]
    last_err: Exception | None = None
    for q in queries:
        try:
            web = tool_web_search(q, max_results=5)
        except WebSearchUnavailable as exc:
            raise exc
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            continue
        text = (web or "").strip()
        if not text or text == "No results":
            continue
        try:
            return assert_web_usable(text)
        except WebSearchUnavailable:
            continue
    if last_err is not None:
        raise WebSearchUnavailable(f"web_search error: {last_err}") from last_err
    return ""


def gather_context(
    item: dict[str, Any],
    *,
    broker: ModelBroker | None = None,
    parent_model: str = "",
    skip_rotate: bool = False,
) -> tuple[str, str]:
    """Fetch web + vault context.

    SearX down / transport errors still fail-closed. Empty results for a niche
    entity do not — inkling is asked to research with better queries.
    """
    name = item.get("name") or ""
    web = _soft_web_seed(str(name))
    # Decision model is a weak query writer -- inkling always owns web research when broker is on.
    if broker is not None and _wiki_allow_delegate():
        aliases = json.dumps(item.get("aliases") or [], ensure_ascii=False)
        domain_hint = item.get("domain_hint") or ""
        why_seen = item.get("why_seen") or ""
        inkling_web = _compat_call(
            run_inkling_delegate,
            broker,
            (
                f"Research Objective: Assemble a primary-source Research Dossier for wiki entity `{name}`.\n"
                f"entity={name}\n"
                f"kind={item.get('kind')}\n"
                f"aliases={aliases}\n"
                f"domain_hint={domain_hint}\n"
                f"why_seen={why_seen}\n"
                f"target_note_language={config.note_language()}\n\n"
                "Run unconstrained DeepSearch across primary sources (official documentation, "
                "specifications, GitHub repositories, architectural references) to verify facts, "
                "CLI/API details, and domain terminology. Return a structured Research Dossier "
                "with verified URLs and verbatim evidence."
            ),
            return_model=parent_model or config.decision_model(),
            max_steps=24,
            max_tokens=8192,
            target_note=page_rel(item),
            skip_rotate=skip_rotate,
        )
        if (inkling_web or "").startswith("TOOL_ERROR"):
            logging.warning(
                "[wiki-write] inkling web research failed for %s: %s",
                name,
                (inkling_web or "")[:240],
            )
        elif (inkling_web or "").strip().startswith("inkling_ok=True"):
            inkling_web = inkling_web.strip()
            # Count evidence body, not the inkling_ok=… header line.
            body = inkling_web.split("\n", 1)[-1] if "\n" in inkling_web else ""
            web = f"{web}\n\nINKLING_WEB:\n{inkling_web}".strip() if web else inkling_web
            logging.info(
                "[wiki-write] inkling web research ok for %s chars=%s body_chars=%s",
                name,
                len(inkling_web),
                len(body),
            )
        elif (inkling_web or "").strip():
            logging.warning(
                "[wiki-write] inkling web research ignored for %s (unexpected payload chars=%s): %s",
                name,
                len(inkling_web.strip()),
                (inkling_web or "")[:160],
            )

    try:
        rag_hits = tool_vault_rag(str(name), k=5)
    except Exception as exc:  # noqa: BLE001
        rag_hits = f"(vault_rag error: {exc})"
    try:
        vault_hits = tool_obsidian_search(str(name), max_results=5)
    except Exception as exc:  # noqa: BLE001
        vault_hits = f"(obsidian_search error: {exc})"
    sources = "\n".join(f"- {p}" for p in (item.get("source_paths") or [])[:8])
    return (
        web,
        f"SOURCE_PATHS:\n{sources}\n\nVAULT_RAG:\n{rag_hits}\n\nOBSIDIAN_SEARCH:\n{vault_hits}",
    )


def _bump_search_down_skips(state: dict[str, Any]) -> None:
    stats = state.setdefault("stats", {})
    stats["search_down_skips"] = int(stats.get("search_down_skips") or 0) + 1


def draft_wiki_page(
    item: dict[str, Any],
    model: str,
    max_tokens: int,
    web: str,
    vault_ctx: str,
    *,
    broker: ModelBroker | None = None,
) -> str:
    kind = item.get("kind", "term")
    name = item.get("name")
    max_tokens = config.calc_token_budget(
        total_chars=len(web) + len(vault_ctx),
        urls_count=web.count("http"),
        floor=max_tokens,
    )
    want_delegate = _wiki_allow_delegate() and broker is not None
    lang_instruction = config.note_language_instruction()
    labels = config.wiki_locale_labels()
    system = with_skills(
        config.load_prompt(
            "wiki_write.md",
            extra={"wiki_headings_block": _heading_block(kind)},
        ),
        WRITE_PRELOAD_DEFAULT,
    )
    if want_delegate:
        system = (
            system.rstrip()
            + "\n\nYou are the MoE synthesis author inside the vault. Inkling DeepSearch and Vault RAG "
            "have already assembled the Research Dossier below to prime your domain experts. "
            "Focus on expert synthesis from VAULT CONTEXT and WEB RESULTS / INKLING_WEB. "
            "Vault lookup tools if needed: vault_rag / vault_grep / obsidian_get / load_skill. "
            "External web goes only through `delegate_to_inkling` if critical evidence is still missing. "
            f"Final answer: ONLY the markdown wiki page. {lang_instruction}"
        )
        research_hint = (
            "Synthesize directly from the provided VAULT CONTEXT and WEB RESULTS dossier. "
            "Only call `delegate_to_inkling` if WEB RESULTS are completely empty or missing a critical primary fact."
        )
    else:
        system = (
            system.rstrip()
            + "\n\nYou are the MoE synthesis author inside the vault. Synthesize the wiki page from "
            "VAULT CONTEXT and WEB RESULTS. You may use vault_rag / vault_grep / obsidian_get / load_skill "
            "to verify internal vault links before the final answer. "
            f"Final answer: ONLY the markdown wiki page. {lang_instruction}"
        )
        research_hint = (
            "Synthesize the page from the provided VAULT CONTEXT and WEB RESULTS dossier."
        )
    user = f"""\
Build the wiki page.

kind={kind}
name={name}
aliases={json.dumps(item.get('aliases') or [], ensure_ascii=False)}
domain_hint={item.get('domain_hint')}
why_seen={item.get('why_seen')}

Required headings (exact ## strings — do not translate):
{_heading_block(kind)}

After {labels['sources_h2']} also include:
{labels['sources_vault']}
{labels['sources_web']}

{lang_instruction}
{research_hint}

VAULT CONTEXT:
{vault_ctx}

WEB RESULTS:
{web}
"""
    # Fresh session: old wiki-write history poisoned with web_search + vault_rag loops.
    sid = f"wiki-write-deleg-{dt.date.today().isoformat()}"
    page = page_rel(item)
    req_headings = required_headings(kind)
    content = ""
    tools = set(_wiki_write_tools()) - {"obsidian_put", "obsidian_patch", "obsidian_append"}
    if broker is not None:
        tools.discard("web_search")
        tools.discard("fetch_url")
        tools.discard("scrape_site")
    if want_delegate:
        tools.add("delegate_to_inkling")
    else:
        tools.discard("delegate_to_inkling")
    from ..chat_slots import chat_slot

    with chat_slot(input_chars=len(system) + len(user), max_tokens=max_tokens):
        try:
            loop_res = _compat_call(
                run_agent_loop,
                user,
                model=model,
                max_steps=config.pipeline_max_steps("wiki_write", default=4),
                max_tokens=max_tokens,
                system_prompt=system,
                include_tools=tools,
                agent_name="wiki-write",
                session_id=sid,
                enable_history=False,
                enable_grounding=True,
                enable_delegate=want_delegate,
                broker=broker if want_delegate else None,
                target_note=page,
                allowed_write_paths={page},
                max_written_notes=1,
                required_headings=req_headings,
                max_continuations=2,
                thinking=True,
            )
            if loop_res.get("ok"):
                content = str(loop_res.get("answer") or "").strip()
        except Exception as exc:  # noqa: BLE001
            logging.warning("[wiki-write] agent loop error for %s: %s", name, exc)
        if not content.strip():
            llm = make_chat_openai(model, temperature=0.25, max_tokens=max_tokens)
            resp = llm.invoke([SystemMessage(content=system), HumanMessage(content=user)])
            content = _wiki_oneshot_continue(
                llm=llm,
                system=system,
                user=user,
                first_resp=resp,
                first_text=extract_message_text(resp).strip(),
                required=req_headings,
                max_continuations=2,
            ).strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:markdown|md)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
    body_no_fm = strip_frontmatter(content).strip()
    first = body_no_fm.splitlines()[0] if body_no_fm else ""
    if not re.match(r"^#\s+[^#]", first or ""):
        body_no_fm = f"# {name}\n\n{body_no_fm}"
    dest_guess = page
    cleaned = sanitize_obsidian_note(body_no_fm, note_rel=dest_guess)
    content = ensure_frontmatter(
        cleaned,
        title=str(name or "Wiki"),
        family="Wiki",
        note_type=f"wiki-{kind}",
        status="active",
        tags=["wiki", str(kind)],
        aliases=[str(a) for a in (item.get("aliases") or []) if str(a).strip()],
        sources=[str(p) for p in (item.get("source_paths") or [])[:6] if str(p).strip()],
    )
    return content


def write_one_hybrid(
    vault: Path,
    item: dict[str, Any],
    *,
    model: str,
    max_tokens: int,
    broker: ModelBroker | None = None,
) -> dict[str, Any]:
    started = time.time()
    name = item.get("name")
    attempts = int(item.get("attempts") or 0) + 1
    item["attempts"] = attempts

    # 2) Local medicine/lifestyle / chat-noise skip (no Decisions key needed)
    skip = local_skip_reason(item)
    if skip:
        page = page_rel(item)
        logging.info("Skip %s (%s)", name, skip)
        return {
            "ok": False,
            "status": "skipped",
            "reason": skip,
            "page": page,
            "latency_sec": round(time.time() - started, 2),
            "schema_ok": True,
            "decisions": {"decision": "reject", "reasons": [skip], "disabled": True},
            "links": {},
        }

    # 3) Kind auto-fix before draft
    fixed = infer_kind(item)
    if apply_kind(item, fixed):
        logging.info("Kind fix %s: %s -> %s", name, item.get("kind_fixed_from"), fixed)

    kind = item.get("kind", "term")
    page = page_rel(item)

    try:
        web, vault_ctx = gather_context(item, broker=broker, parent_model=model)
    except WebSearchUnavailable as exc:
        # Do not burn attempts on search outage — stay pending for retry.
        item["attempts"] = max(0, attempts - 1)
        logging.error("SEARCH_DOWN skip write %s: %s", name, exc)
        return {
            "ok": False,
            "status": "pending",
            "reason": f"search_down:{exc}",
            "page": page,
            "latency_sec": round(time.time() - started, 2),
            "schema_ok": False,
            "decisions": {"decision": "pass", "reasons": ["search_down"], "disabled": True},
            "links": {},
            "search_down": True,
        }
    web = filter_web_snippets(str(name), web)
    draft = draft_wiki_page(item, model, max_tokens, web, vault_ctx, broker=broker)

    return _finish_wiki_from_draft(
        vault,
        item,
        model=model,
        max_tokens=max_tokens,
        web=web,
        vault_ctx=vault_ctx,
        draft=draft,
        broker=broker,
        started=started,
    )


def _finish_wiki_from_draft(
    vault: Path,
    item: dict[str, Any],
    *,
    model: str,
    max_tokens: int,
    web: str,
    vault_ctx: str,
    draft: str,
    broker: ModelBroker | None,
    started: float,
) -> dict[str, Any]:
    name = item.get("name")
    attempts = int(item.get("attempts") or 0)
    kind = item.get("kind", "term")
    page = page_rel(item)

    def _gates(md: str) -> tuple[list[str], dict[str, Any], dict[str, Any]]:
        schema_probs = verify_wiki_markdown(kind, str(name), md)
        links = verify_links(name=str(name), kind=str(kind), draft_md=md, web_snippets=web)
        j = judge_wiki_draft(kind=str(kind), name=str(name), draft_md=md, web_snippets=web)
        all_probs = list(schema_probs) + list(links.get("problems") or [])
        return all_probs, j, links

    # Run Decisions gates on classifier slot (one rotate for the batch of asks), then return to writer model.
    if broker is not None:
        problems, judge, links = broker.run_decisions_batch(
            lambda: _gates(draft),
            lock_name="wiki-jev-gate",
            skip_lock=True,
            return_model=model,
        )
    else:
        problems, judge, links = _gates(draft)

    # Apply Decisions/local kind suggestion when present
    suggested = judge.get("suggested_kind")
    if suggested in KIND_DIRS and suggested != kind:
        apply_kind(item, suggested)
        kind = item["kind"]
        page = page_rel(item)

    need_rewrite = bool(problems) or judge.get("decision") == "rewrite"
    if need_rewrite and attempts < MAX_ATTEMPTS:
        demote = kind_after_schema_fail(item, problems)
        if demote and apply_kind(item, demote):
            kind = item["kind"]
            page = page_rel(item)
            logging.info("Kind demote after schema fail %s -> %s problems=%s", name, demote, problems)

        logging.info(
            "Rewrite %s kind=%s schema/links=%s jev=%s bad_urls=%s",
            name,
            kind,
            problems,
            judge.get("reasons"),
            (links.get("bad_urls") or [])[:5],
        )
        cleaned = links.get("sanitized_md") or draft
        draft = draft_wiki_page(
            item,
            model,
            max_tokens,
            web,
            vault_ctx
            + "\n\nPREVIOUS_PROBLEMS:\n"
            + json.dumps(
                {
                    "schema_or_links": problems,
                    "bad_urls": links.get("bad_urls"),
                    "kind_now": kind,
                    "decisions": judge.get("reasons"),
                    "hint": (
                        "Do not invent URLs. Drop example.com/your-username/localhost. "
                        "Use only WEB RESULTS / delegate_to_inkling facts. "
                        "Match headings to current kind."
                    ),
                },
                ensure_ascii=False,
            )
            + "\n\nDRAFT_WITH_BAD_URLS_STRIPPED:\n"
            + cleaned[:4000],
            broker=broker if config.chat_slots() <= 1 else None,
        )
        if broker is not None:
            problems, judge, links = broker.run_decisions_batch(
                lambda: _gates(draft),
                lock_name="wiki-jev-gate-rewrite",
                skip_lock=True,
                return_model=model,
            )
        else:
            problems, judge, links = _gates(draft)

    if judge.get("decision") == "reject":
        return {
            "ok": False,
            "status": "skipped",
            "reason": f"jev_reject:{judge.get('reasons')}",
            "page": page,
            "latency_sec": round(time.time() - started, 2),
            "schema_ok": not problems,
            "decisions": judge,
            "links": links.get("report"),
        }

    if problems:
        schema_only = verify_wiki_markdown(kind, str(name), links.get("sanitized_md") or draft)
        link_probs = [p for p in problems if p.startswith(("bad_url:", "http_fail:", "jev_bad_url:", "jev_web_score"))]
        if not schema_only and link_probs and (links.get("sanitized_md") or "") != draft:
            draft = links["sanitized_md"]
            problems, judge, links = _gates(draft)
            if links.get("bad_urls"):
                draft = links.get("sanitized_md") or draft
                problems = list(verify_wiki_markdown(kind, str(name), draft)) + list(
                    verify_links(name=str(name), kind=str(kind), draft_md=draft, web_snippets=web).get("problems") or []
                )

    if problems:
        status = "pending" if attempts < MAX_ATTEMPTS else "failed"
        return {
            "ok": False,
            "status": status,
            "reason": f"schema_or_links:{problems}; jev:{judge.get('reasons')}",
            "page": page,
            "latency_sec": round(time.time() - started, 2),
            "schema_ok": False,
            "decisions": judge,
            "links": links.get("report"),
        }

    # Deterministic wikilinks to already-written cards (skip self / short aliases).
    # Lazy import: wiki_link imports KIND_DIRS/load_state from this module.
    try:
        from .wiki_link import link_markdown, wiki_index

        index = [
            entry
            for entry in wiki_index(vault)
            if str(entry.get("name") or "").casefold() != str(name or "").casefold()
            and str(entry.get("page") or "") != page
        ]
        draft, linked_names = link_markdown(draft, index)
        if linked_names:
            logging.info("Wiki page links %s -> %s", name, linked_names[:12])
    except Exception as exc:  # noqa: BLE001
        logging.warning("wiki self-link failed for %s: %s", name, exc)

    try:
        from ..revisions import snapshot_before_write

        snapshot_before_write(vault, page, op="overwrite", command="wiki-write")
    except Exception as exc:  # noqa: BLE001
        logging.warning("wiki revision snapshot failed for %s: %s", page, exc)
    tool_obsidian_put(page, draft)
    body = page_body(page)
    post_problems = verify_wiki_markdown(kind, str(name), body or draft)
    post_links = verify_links(name=str(name), kind=str(kind), draft_md=body or draft, web_snippets=web)
    if post_problems or post_links.get("problems"):
        status = "pending" if attempts < MAX_ATTEMPTS else "failed"
        return {
            "ok": False,
            "status": status,
            "reason": f"post_put:{post_problems + (post_links.get('problems') or [])}",
            "page": page,
            "latency_sec": round(time.time() - started, 2),
            "schema_ok": False,
            "decisions": judge,
            "links": post_links.get("report"),
        }

    return {
        "ok": True,
        "status": "written",
        "page": page,
        "latency_sec": round(time.time() - started, 2),
        "schema_ok": True,
        "decisions": judge,
        "links": links.get("report"),
        "backend": "hybrid-omlx-obsidian-jev",
    }


def _apply_wiki_write_result(
    vault: Path,
    state: dict[str, Any],
    item: dict[str, Any],
    out: dict[str, Any],
    *,
    pause_ms: int,
) -> bool:
    """Persist one write outcome. Returns True if SEARCH_DOWN should stop the batch."""
    from ..chat_slots import vault_write_lock

    if out.get("search_down"):
        set_search_down(vault, out.get("reason") or "web_search failed")
        _bump_search_down_skips(state)
        item["status"] = "pending"
        item["skip_reason"] = out.get("reason")
        item["updated_at"] = now_utc()
        with vault_write_lock():
            save_state(vault, state)
        logging.error(
            "SEARCH_DOWN mid-batch — pausing remaining writes (%s)",
            out.get("reason"),
        )
        return True
    item["status"] = out["status"]
    item["page_path"] = out.get("page")
    item["write_backend"] = out.get("backend") or item.get("write_backend")
    item["skip_reason"] = None if out.get("ok") else out.get("reason")
    item["decisions_verdict"] = (out.get("decisions") or {}).get("decision")
    item["updated_at"] = now_utc()
    link_rep = out.get("links") or {}
    append_metric(
        vault,
        {
            "ts": now_utc(),
            "name": item.get("name"),
            "ok": out.get("ok"),
            "status": out.get("status"),
            "latency_sec": out.get("latency_sec"),
            "schema_ok": out.get("schema_ok"),
            "decisions": (out.get("decisions") or {}).get("decision"),
            "bad_urls": len((link_rep.get("local_hits") or {}))
            + len((link_rep.get("decisions") or {}).get("bad") or []),
            "attempts": item.get("attempts"),
        },
    )
    if out.get("ok"):
        logging.info(
            "Wrote %s -> %s latency=%ss jev=%s",
            item.get("name"),
            out.get("page"),
            out.get("latency_sec"),
            (out.get("decisions") or {}).get("decision"),
        )
    else:
        logging.error("Write outcome %s: %s", item.get("name"), out.get("reason"))
    with vault_write_lock():
        save_state(vault, state)
        write_inventory(vault, state)
    if pause_ms:
        time.sleep(pause_ms / 1000.0)
    return False


def _run_wiki_write_parallel(
    vault: Path,
    state: dict[str, Any],
    pending_keys: list[str],
    *,
    model: str,
    max_tokens: int,
    broker: ModelBroker | None,
    slots: int,
    pause_ms: int,
) -> bool:
    """Serial inkling/context prep → parallel Qwen drafts → serial Decisions+put."""
    staged: list[tuple[str, dict[str, Any], float, int]] = []
    for key in pending_keys:
        item = state["items"][key]
        started = time.time()
        attempts = int(item.get("attempts") or 0) + 1
        item["attempts"] = attempts
        skip = local_skip_reason(item)
        if skip:
            page = page_rel(item)
            out = {
                "ok": False,
                "status": "skipped",
                "reason": skip,
                "page": page,
                "latency_sec": round(time.time() - started, 2),
                "schema_ok": True,
                "decisions": {"decision": "reject", "reasons": [skip], "disabled": True},
                "links": {},
            }
            if _apply_wiki_write_result(vault, state, item, out, pause_ms=0):
                return True
            continue
        fixed = infer_kind(item)
        if apply_kind(item, fixed):
            logging.info("Kind fix %s: %s -> %s", item.get("name"), item.get("kind_fixed_from"), fixed)
        staged.append((key, item, started, attempts))

    if not staged:
        return False

    batch_inkling = broker is not None and _wiki_allow_delegate() and len(staged) > 1
    ctx_map: dict[str, tuple[str, str]] = {}
    if batch_inkling:
        inkling_id = config.agent_model().strip()
        broker.rotate_to(inkling_id, lock_name="wiki-inkling-batch", allow_mid_batch=True, skip_lock=True)
        try:
            with ThreadPoolExecutor(max_workers=min(slots, len(staged))) as pool:
                futs = {
                    pool.submit(gather_context, item, broker=broker, parent_model=model, skip_rotate=True): (
                        key,
                        item,
                        started,
                        attempts,
                    )
                    for key, item, started, attempts in staged
                }
                for fut in as_completed(futs):
                    key, item, started, attempts = futs[fut]
                    try:
                        ctx_map[key] = fut.result()
                    except WebSearchUnavailable as exc:
                        item["attempts"] = max(0, attempts - 1)
                        out = {
                            "ok": False,
                            "status": "pending",
                            "reason": f"search_down:{exc}",
                            "page": page_rel(item),
                            "latency_sec": round(time.time() - started, 2),
                            "schema_ok": False,
                            "decisions": {"decision": "pass", "reasons": ["search_down"], "disabled": True},
                            "links": {},
                            "search_down": True,
                        }
                        return _apply_wiki_write_result(vault, state, item, out, pause_ms=0)
        finally:
            broker.rotate_to(model, lock_name="wiki-inkling-return", allow_mid_batch=True, skip_lock=True)

    prepped: list[dict[str, Any]] = []
    for key, item, started, attempts in staged:
        if key in ctx_map:
            web, vault_ctx = ctx_map[key]
        else:
            try:
                web, vault_ctx = gather_context(item, broker=broker, parent_model=model)
            except WebSearchUnavailable as exc:
                item["attempts"] = max(0, attempts - 1)
                out = {
                    "ok": False,
                    "status": "pending",
                    "reason": f"search_down:{exc}",
                    "page": page_rel(item),
                    "latency_sec": round(time.time() - started, 2),
                    "schema_ok": False,
                    "decisions": {"decision": "pass", "reasons": ["search_down"], "disabled": True},
                    "links": {},
                    "search_down": True,
                }
                return _apply_wiki_write_result(vault, state, item, out, pause_ms=0)
        web = filter_web_snippets(str(item.get("name") or ""), web)
        prepped.append(
            {
                "key": key,
                "item": item,
                "web": web,
                "vault_ctx": vault_ctx,
                "started": started,
            }
        )

    def _draft_row(row: dict[str, Any]) -> tuple[str, str]:
        draft = draft_wiki_page(
            row["item"],
            model,
            max_tokens,
            row["web"],
            row["vault_ctx"],
            broker=None,
        )
        return row["key"], draft

    drafts: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=slots) as pool:
        futs = [pool.submit(_draft_row, row) for row in prepped]
        for fut in as_completed(futs):
            key, draft = fut.result()
            drafts[key] = draft

    for row in prepped:
        item = row["item"]
        draft = drafts.get(row["key"]) or ""
        try:
            out = _finish_wiki_from_draft(
                vault,
                item,
                model=model,
                max_tokens=max_tokens,
                web=row["web"],
                vault_ctx=row["vault_ctx"],
                draft=draft,
                broker=broker,
                started=row["started"],
            )
            if _apply_wiki_write_result(vault, state, item, out, pause_ms=pause_ms):
                return True
        except Exception as exc:  # noqa: BLE001
            item["attempts"] = int(item.get("attempts") or 0) + 1
            item["status"] = "pending" if item["attempts"] < MAX_ATTEMPTS else "failed"
            item["skip_reason"] = str(exc)
            item["updated_at"] = now_utc()
            logging.exception("Exception %s: %s", item.get("name"), exc)
            from ..chat_slots import vault_write_lock

            with vault_write_lock():
                save_state(vault, state)
                write_inventory(vault, state)
    return False


def run_wiki_write(
    vault: Path,
    *,
    model: str,
    max_items: int = 20,
    max_steps: int = 10,
    max_tokens: int | None = None,
    pause_ms: int = 2000,
    loop: bool = False,
    sleep_seconds: int = 10,
    pick_names: list[str] | None = None,
) -> dict[str, Any]:
    del max_steps  # hybrid path does not use ReAct step budget
    if max_tokens is None:
        max_tokens = config.pipeline_max_tokens("wiki_write", default=12288)
    machine = vault / "Wiki" / "_machine"
    write_priority = machine / "WRITE_PRIORITY"
    search_priority = machine / "SEARCH_PRIORITY"
    # WRITE_PRIORITY wins: peer agents flip SEARCH_PRIORITY while draining pending.
    if write_priority.exists():
        search_priority.unlink(missing_ok=True)
    elif search_priority.exists():
        raise RuntimeError(
            f"SEARCH_PRIORITY active ({search_priority.name}); refuse wiki-write until brain scan completes"
        )
    if not write_priority.exists() and search_is_running(vault):
        # Search guardians SIGKILL writers; refuse cleanly instead of dying mid-item.
        raise RuntimeError(
            "wiki-search holds Wiki/_machine/wiki-search.pid; refuse wiki-write (one GPU)"
        )
    lock = PidLock(machine / "wiki-write.pid")
    with lock:
        if not write_priority.exists() and search_is_running(vault):
            raise RuntimeError(
                "wiki-search grabbed the lock before write could start (one GPU)"
            )
        broker: ModelBroker | None = None
        if _wiki_allow_delegate():
            broker = ModelBroker(vault)
        logging.info(
            "Wiki write hybrid backend=omlx+obsidian+jev_gate pid=%s delegate=%s",
            lock.path,
            bool(broker),
        )
        while True:
            ok_searx, searx_reason = searx_healthcheck()
            if not ok_searx:
                set_search_down(vault, searx_reason)
                logging.error(
                    "SEARCH_DOWN wiki-write PAUSED searx=%s — not writing blind hallucinations",
                    searx_reason,
                )
                state = load_state(vault)
                _bump_search_down_skips(state)
                save_state(vault, state)
                if not loop:
                    raise RuntimeError(f"SEARCH_DOWN: {searx_reason}")
                logging.info("wiki-write sleep %ss waiting for SearXNG", sleep_seconds)
                time.sleep(max(5, sleep_seconds))
                continue
            clear_search_down(vault)

            state = load_state(vault)
            pending_keys = [
                k
                for k, v in state.get("items", {}).items()
                if v.get("status") == "pending" and int(v.get("attempts") or 0) < MAX_ATTEMPTS
            ]
            # also retry failed with attempts < MAX
            pending_keys += [
                k
                for k, v in state.get("items", {}).items()
                if v.get("status") == "failed" and int(v.get("attempts") or 0) < MAX_ATTEMPTS and k not in pending_keys
            ]
            pending_keys.sort(key=lambda k: state["items"][k].get("name", "").casefold())
            if pick_names:
                unfiltered = list(pending_keys)
                want_keys = {normalize_key(n) for n in pick_names if (n or "").strip()}
                want_fold = {n.casefold() for n in pick_names if (n or "").strip()}
                want_stems = {Path(n).stem.casefold() for n in pick_names if (n or "").strip()}
                pending_keys = [
                    k
                    for k in pending_keys
                    if k in want_keys
                    or normalize_key(state["items"][k].get("name") or "") in want_keys
                    or (state["items"][k].get("name") or "").casefold() in want_fold
                    or (state["items"][k].get("name") or "").casefold() in want_stems
                ]
                if not pending_keys and unfiltered:
                    logging.warning(
                        "Wiki write pick_names matched 0/%s pending; falling back to unfiltered. pick_names=%s",
                        len(unfiltered),
                        pick_names,
                    )
                    pending_keys = unfiltered
            if max_items > 0:
                pending_keys = pending_keys[:max_items]
            logging.info(
                "Wiki write queued=%s pick=%s searx=%s",
                len(pending_keys),
                bool(pick_names),
                searx_reason,
            )
            if not pending_keys:
                return state.get("stats") or {}

            search_down_hit = False
            slots = config.chat_slots()
            if slots <= 1 or len(pending_keys) <= 1:
                for key in pending_keys:
                    item = state["items"][key]
                    try:
                        out = write_one_hybrid(
                            vault, item, model=model, max_tokens=max_tokens, broker=broker
                        )
                        search_down_hit = _apply_wiki_write_result(
                            vault, state, item, out, pause_ms=pause_ms
                        )
                        if search_down_hit:
                            break
                    except Exception as exc:  # noqa: BLE001
                        item["attempts"] = int(item.get("attempts") or 0) + 1
                        item["status"] = "pending" if item["attempts"] < MAX_ATTEMPTS else "failed"
                        item["skip_reason"] = str(exc)
                        item["updated_at"] = now_utc()
                        logging.exception("Exception %s: %s", item.get("name"), exc)
                        save_state(vault, state)
                        write_inventory(vault, state)
            else:
                logging.info(
                    "[wiki-write] parallel draft workers=%s items=%s",
                    slots,
                    len(pending_keys),
                )
                search_down_hit = _run_wiki_write_parallel(
                    vault,
                    state,
                    pending_keys,
                    model=model,
                    max_tokens=max_tokens,
                    broker=broker,
                    slots=slots,
                    pause_ms=pause_ms,
                )

            if search_down_hit:
                if not loop:
                    raise RuntimeError("SEARCH_DOWN during wiki-write batch")
                logging.info("wiki-write sleep %ss waiting for SearXNG after mid-batch fail", sleep_seconds)
                time.sleep(max(5, sleep_seconds))
                continue

            state = load_state(vault)
            pending = int((state.get("stats") or {}).get("pending") or 0)
            if not loop or pending == 0:
                return state.get("stats") or {}
            logging.info("wiki-write loop sleep %ss pending=%s", sleep_seconds, pending)
            time.sleep(sleep_seconds)
