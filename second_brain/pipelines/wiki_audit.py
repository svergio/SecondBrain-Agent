"""Post-hoc anti-hallucination audit for wiki pages with empty/marker Web sections."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from ..llm import extract_message_text, make_chat_openai

from .. import config
from ..link_verify import extract_urls, filter_web_snippets, verify_links
from ..pidlock import PidLock, _pid_alive
from ..tools import (
    WebSearchUnavailable,
    assert_web_usable,
    clear_search_down,
    searx_healthcheck,
    set_search_down,
    tool_obsidian_get,
    tool_obsidian_put,
    tool_web_search,
)
from ..wiki_schema import provenance_report
from .wiki import load_state, page_rel, save_state, write_one_hybrid

EMPTY_WEB_MARKERS = (
    "нет проверенного url",
    "нет проверенного URL",
    "no verified url",
)
AUDIT_COMMENT_RE = re.compile(
    r"<!--\s*second-brain-audit:\s*(pass|needs_fix|reject)\b[^>]*-->",
    re.IGNORECASE,
)
WEB_SECTION_RE = re.compile(
    r"(###\s*Web[^\n]*\n?)(.*?)(?=\n###\s|\Z)",
    re.S | re.IGNORECASE,
)


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def write_is_running(vault: Path) -> bool:
    path = vault / "Wiki" / "_machine" / "wiki-write.pid"
    if not path.exists():
        return False
    try:
        pid = int(path.read_text(encoding="utf-8").strip() or "0")
    except ValueError:
        return False
    return _pid_alive(pid)


def _strip_obsidian_prefix(body: str) -> str:
    if body.startswith("http="):
        return body.split("\n", 1)[-1]
    return body


def read_page(vault: Path, page_path: str) -> str:
    try:
        raw = tool_obsidian_get(page_path)
        text = _strip_obsidian_prefix(raw)
        if text.strip():
            return text
    except Exception as exc:  # noqa: BLE001
        logging.warning("obsidian_get %s failed: %s", page_path, exc)
    path = vault / page_path
    if path.exists():
        return path.read_text(encoding="utf-8", errors="replace")
    return ""


def web_section_body(md: str) -> str:
    m = WEB_SECTION_RE.search(md or "")
    if not m:
        return ""
    return (m.group(2) or "").strip()


def needs_web_audit(md: str) -> bool:
    if "### Web" not in (md or ""):
        return True
    body = web_section_body(md)
    if not body:
        return True
    low = body.casefold()
    if any(m.casefold() in low for m in EMPTY_WEB_MARKERS):
        return True
    if not re.search(r"https?://", body):
        return True
    return False


def build_queue(
    vault: Path,
    state: dict[str, Any],
    *,
    only_empty_web: bool = True,
) -> list[dict[str, Any]]:
    items = state.get("items") or {}
    queue: list[dict[str, Any]] = []
    for key, item in items.items():
        if not isinstance(item, dict):
            continue
        if item.get("status") not in ("written", "failed"):
            continue
        page = item.get("page_path") or page_rel(item)
        if not page or not str(page).startswith("Wiki/"):
            continue
        if "Важно" in page or "Экспорты" in page:
            continue
        md = read_page(vault, page)
        audit_st = str(item.get("audit_status") or "")
        if audit_st == "reject":
            continue
        empty_web = needs_web_audit(md)
        if only_empty_web and not empty_web:
            continue
        if not only_empty_web and audit_st == "pass" and not empty_web:
            continue
        queue.append(
            {
                "id": key,
                "name": item.get("name"),
                "kind": item.get("kind") or "term",
                "page_path": page,
                "source_paths": list(item.get("source_paths") or []),
                "status": item.get("status"),
            }
        )
    queue.sort(key=lambda r: str(r.get("name") or "").casefold())
    return queue


def _set_audit_comment(md: str, verdict: str) -> str:
    stamp = now_utc()
    comment = f"<!-- second-brain-audit: {verdict} at {stamp} -->"
    if AUDIT_COMMENT_RE.search(md):
        return AUDIT_COMMENT_RE.sub(comment, md, count=1)
    lines = md.splitlines()
    if lines and lines[0].startswith("#"):
        lines.insert(1, comment)
        return "\n".join(lines) + ("\n" if md.endswith("\n") else "")
    return comment + "\n" + md


def _fill_web_section(md: str, links: list[str]) -> str:
    if not links:
        return md
    from .. import config as _cfg

    labels = _cfg.wiki_locale_labels()
    sources_h2 = labels["sources_h2"]
    vault_h3 = labels["sources_vault"]
    web_h3 = labels["sources_web"]
    block = "\n".join(f"- {u}" for u in links[:8]) + "\n"
    if not re.search(r"###\s*Web\b", md, re.IGNORECASE):
        if sources_h2 in md:
            return md.replace(
                sources_h2,
                f"{sources_h2}\n\n{vault_h3}\n\n{web_h3}\n" + block,
                1,
            )
        return md.rstrip() + f"\n\n{sources_h2}\n\n{vault_h3}\n\n{web_h3}\n" + block

    def repl(m: re.Match[str]) -> str:
        existing = (m.group(2) or "").strip()
        if existing and re.search(r"https?://", existing):
            return m.group(0)
        # normalize heading to ### Web\n
        return "### Web\n" + block

    new_md, n = WEB_SECTION_RE.subn(repl, md, count=1)
    if n:
        return new_md
    # heading present but regex missed (e.g. EOF without newline) — append links after heading
    return re.sub(
        r"(###\s*Web\b[^\n]*)",
        r"### Web\n" + block.rstrip("\n"),
        md,
        count=1,
        flags=re.IGNORECASE,
    )


def _parse_urls_from_web_blob(web: str) -> list[str]:
    return extract_urls(web or "")


def judge_claims(
    *,
    name: str,
    kind: str,
    page_md: str,
    web: str,
    source_paths: list[str],
    model: str,
    max_tokens: int,
) -> dict[str, Any]:
    system = (
        "You are an anti-hallucination auditor for a personal wiki. "
        "Return ONLY compact JSON with keys: verdict, reasons, suspicious_claims. "
        "verdict must be one of: pass, needs_fix, reject_junk. "
        "pass = page content is consistent with WEB RESULTS and/or vault source paths; minor gaps ok. "
        "needs_fix = important claims unsupported or wrong vs WEB; page should be rewritten with sources. "
        "reject_junk = page is noise/medicine-only/meta dump, not a useful wiki atom. "
        "Do not invent URLs."
    )
    user = (
        f"name={name!r} kind={kind!r}\n"
        f"SOURCE_PATHS={json.dumps(source_paths[:12], ensure_ascii=False)}\n\n"
        f"WEB RESULTS:\n{web[:5000]}\n\n"
        f"PAGE:\n{page_md[:7000]}\n"
    )
    llm = make_chat_openai(
        model,
        temperature=0.1,
        max_tokens=max(400, min(max_tokens, 900)),
    )
    resp = llm.invoke([SystemMessage(content=system), HumanMessage(content=user)])
    content = extract_message_text(resp).strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        # fallback: look for verdict token
        low = content.casefold()
        verdict = "needs_fix"
        if "reject_junk" in low or '"reject"' in low:
            verdict = "reject_junk"
        elif re.search(r"\bpass\b", low):
            verdict = "pass"
        data = {"verdict": verdict, "reasons": ["unparseable_json"], "raw": content[:500]}
    verdict = str(data.get("verdict") or "needs_fix").strip().casefold()
    if verdict not in ("pass", "needs_fix", "reject_junk"):
        verdict = "needs_fix"
    data["verdict"] = verdict
    return data


def append_audit_report(vault: Path, row: dict[str, Any]) -> None:
    path = vault / "Wiki" / "_machine" / "audit-report.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _gather_web(name: str, kind: str, md: str) -> tuple[str, dict[str, Any]]:
    try:
        web = tool_web_search(f"{name} official documentation", max_results=5)
        web = assert_web_usable(web)
        # second query for kind context
        try:
            web2 = tool_web_search(f"{name} {kind}", max_results=3)
            if web2 and web2.strip() not in ("No results",):
                web = web + "\n" + web2
        except Exception:  # noqa: BLE001
            pass
    except WebSearchUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise WebSearchUnavailable(str(exc)) from exc

    web = filter_web_snippets(name, web)
    prev_http = os.environ.get("LINK_HTTP_CHECK")
    os.environ["LINK_HTTP_CHECK"] = "1"
    try:
        links = verify_links(name=name, kind=kind, draft_md=md, web_snippets=web)
    finally:
        if prev_http is None:
            os.environ.pop("LINK_HTTP_CHECK", None)
        else:
            os.environ["LINK_HTTP_CHECK"] = prev_http
    return web, links


def audit_one(
    vault: Path,
    item: dict[str, Any],
    state_item: dict[str, Any],
    *,
    model: str,
    max_tokens: int,
    dry_run: bool,
) -> dict[str, Any]:
    started = time.time()
    name = str(item.get("name") or "")
    kind = str(item.get("kind") or "term")
    page = str(item.get("page_path") or "")
    md = read_page(vault, page)
    if not md.strip():
        if not dry_run:
            state_item["audit_status"] = "reject"
            state_item["audit_at"] = now_utc()
            append_audit_report(
                vault,
                {
                    "ts": now_utc(),
                    "name": name,
                    "page": page,
                    "verdict": "reject_junk",
                    "reasons": ["missing_page"],
                },
            )
        return {"ok": False, "verdict": "reject_junk", "reason": "missing_page", "page": page}

    provenance = provenance_report(md)
    low_provenance = provenance.ratio < config.wiki_provenance_min_ratio()
    if low_provenance:
        web, links = "", {}
        judge = {
            "verdict": "needs_fix",
            "reasons": ["provenance_low"],
            "suspicious_claims": [],
        }
    else:
        web, links = _gather_web(name, kind, md)
        judge = judge_claims(
            name=name,
            kind=kind,
            page_md=md,
            web=web,
            source_paths=list(item.get("source_paths") or []),
            model=model,
            max_tokens=max_tokens,
        )
    verdict = judge.get("verdict") or "needs_fix"
    web_urls = _parse_urls_from_web_blob(web)
    # drop URLs that failed link verify if they appear in page
    bad = set(links.get("bad_urls") or [])
    good_urls = [u for u in web_urls if u not in bad]

    result: dict[str, Any] = {
        "ok": True,
        "verdict": verdict,
        "page": page,
        "name": name,
        "reasons": judge.get("reasons"),
        "suspicious_claims": judge.get("suspicious_claims"),
        "bad_urls": list(bad)[:10],
        "web_urls": good_urls[:8],
        "latency_sec": round(time.time() - started, 2),
        "dry_run": dry_run,
    }
    if low_provenance:
        result["reason"] = "provenance_low"
        result["provenance"] = {
            "total_claims": provenance.total_claims,
            "cited_claims": provenance.cited_claims,
            "ratio": round(provenance.ratio, 3),
        }

    if dry_run:
        return result

    if verdict == "pass":
        new_md = _fill_web_section(md, good_urls)
        new_md = _set_audit_comment(new_md, "pass")
        tool_obsidian_put(page, new_md)
        state_item["audit_status"] = "pass"
        state_item["audit_at"] = now_utc()
    elif verdict == "reject_junk":
        new_md = _set_audit_comment(md, "reject")
        tool_obsidian_put(page, new_md)
        state_item["audit_status"] = "reject"
        state_item["audit_at"] = now_utc()
        rejects = int(state_item.get("audit_rejects") or 0) + 1
        state_item["audit_rejects"] = rejects
        # One requeue so a bad draft is not marked written forever; second reject stays failed.
        state_item["status"] = "pending" if rejects < 2 else "failed"
        state_item["attempts"] = 0 if rejects < 2 else int(state_item.get("attempts") or 0)
        append_audit_report(
            vault,
            {
                "ts": now_utc(),
                "name": name,
                "page": page,
                "verdict": "reject_junk",
                "reasons": judge.get("reasons"),
            },
        )
    else:  # needs_fix
        # Reuse hybrid writer path with live web via write_one_hybrid-like draft
        state_item["status"] = "pending"
        state_item["attempts"] = 0
        out = write_one_hybrid(vault, state_item, model=model, max_tokens=max_tokens)
        result["rewrite"] = {
            "ok": out.get("ok"),
            "status": out.get("status"),
            "reason": out.get("reason"),
            "page": out.get("page"),
        }
        if out.get("search_down"):
            result["search_down"] = True
            result["ok"] = False
            return result
        if out.get("ok"):
            rewritten = read_page(vault, out.get("page") or page)
            rewritten = _set_audit_comment(rewritten, "needs_fix")
            # after successful rewrite comment as pass if web filled
            if not needs_web_audit(rewritten):
                rewritten = _set_audit_comment(rewritten, "pass")
                state_item["audit_status"] = "pass"
            else:
                rewritten = _fill_web_section(rewritten, good_urls)
                rewritten = _set_audit_comment(rewritten, "pass")
                state_item["audit_status"] = "pass"
            tool_obsidian_put(out.get("page") or page, rewritten)
            state_item["status"] = "written"
            state_item["page_path"] = out.get("page") or page
            state_item["audit_at"] = now_utc()
            result["verdict"] = "rewritten"
        else:
            state_item["audit_status"] = "needs_fix"
            state_item["audit_at"] = now_utc()
            append_audit_report(
                vault,
                {
                    "ts": now_utc(),
                    "name": name,
                    "page": page,
                    "verdict": "needs_fix_failed",
                    "reasons": [out.get("reason"), judge.get("reasons")],
                },
            )
            result["ok"] = False

    return result


def run_wiki_audit(
    vault: Path,
    *,
    model: str,
    max_items: int = 20,
    max_tokens: int = 1600,
    pause_ms: int = 1500,
    loop: bool = False,
    sleep_seconds: int = 15,
    dry_run: bool = False,
    only_empty_web: bool = True,
) -> dict[str, Any]:
    machine = vault / "Wiki" / "_machine"
    if write_is_running(vault):
        raise RuntimeError(
            "wiki-write holds Wiki/_machine/wiki-write.pid; refuse wiki-audit (one GPU)"
        )

    lock = PidLock(machine / "wiki-audit.pid")
    with lock:
        audit_stats = {
            "pass": 0,
            "needs_fix": 0,
            "rewritten": 0,
            "reject_junk": 0,
            "failed": 0,
            "skipped": 0,
        }
        while True:
            ok_searx, searx_reason = searx_healthcheck()
            if not ok_searx:
                set_search_down(vault, searx_reason)
                logging.error("SEARCH_DOWN wiki-audit PAUSED searx=%s", searx_reason)
                if not loop:
                    raise RuntimeError(f"SEARCH_DOWN: {searx_reason}")
                time.sleep(max(5, sleep_seconds))
                continue
            clear_search_down(vault)

            state = load_state(vault)
            queue = build_queue(vault, state, only_empty_web=only_empty_web)
            if max_items > 0:
                batch = queue[:max_items]
            else:
                batch = queue
            logging.info("Wiki audit queued=%s/%s searx=%s dry_run=%s", len(batch), len(queue), searx_reason, dry_run)
            if not batch:
                state.setdefault("audit", {})
                state["audit"].update({"updated_at": now_utc(), "stats": audit_stats, "remaining": 0})
                save_state(vault, state)
                return {"remaining": 0, **audit_stats}

            for row in batch:
                key = row["id"]
                item = (state.get("items") or {}).get(key)
                if not isinstance(item, dict):
                    audit_stats["skipped"] += 1
                    continue
                try:
                    out = audit_one(
                        vault,
                        row,
                        item,
                        model=model,
                        max_tokens=max_tokens,
                        dry_run=dry_run,
                    )
                    if out.get("search_down"):
                        set_search_down(vault, "web_search failed mid-audit")
                        logging.error("SEARCH_DOWN mid-audit")
                        break
                    v = out.get("verdict") or "failed"
                    if v == "rewritten":
                        audit_stats["rewritten"] += 1
                    elif v in audit_stats:
                        audit_stats[v] += 1
                    elif out.get("ok"):
                        audit_stats["pass"] += 1
                    else:
                        audit_stats["failed"] += 1
                    logging.info(
                        "Audit %s -> %s verdict=%s latency=%ss",
                        row.get("name"),
                        row.get("page_path"),
                        out.get("verdict"),
                        out.get("latency_sec"),
                    )
                    append_audit_report(
                        vault,
                        {
                            "ts": now_utc(),
                            "name": row.get("name"),
                            "page": row.get("page_path"),
                            "verdict": out.get("verdict"),
                            "ok": out.get("ok"),
                            "dry_run": dry_run,
                            "reasons": out.get("reasons"),
                        },
                    )
                except WebSearchUnavailable as exc:
                    set_search_down(vault, str(exc))
                    logging.error("SEARCH_DOWN during audit item: %s", exc)
                    break
                except Exception as exc:  # noqa: BLE001
                    audit_stats["failed"] += 1
                    logging.exception("Audit exception %s: %s", row.get("name"), exc)
                    append_audit_report(
                        vault,
                        {
                            "ts": now_utc(),
                            "name": row.get("name"),
                            "page": row.get("page_path"),
                            "verdict": "error",
                            "error": str(exc),
                        },
                    )
                state.setdefault("audit", {})
                state["audit"]["stats"] = dict(audit_stats)
                state["audit"]["updated_at"] = now_utc()
                save_state(vault, state)
                if pause_ms:
                    time.sleep(pause_ms / 1000.0)

            state = load_state(vault)
            remaining = len(build_queue(vault, state, only_empty_web=only_empty_web))
            state.setdefault("audit", {})
            state["audit"].update({"updated_at": now_utc(), "stats": audit_stats, "remaining": remaining})
            save_state(vault, state)
            if not loop or remaining == 0:
                return {"remaining": remaining, **audit_stats}
            logging.info("wiki-audit loop sleep %ss remaining=%s", sleep_seconds, remaining)
            time.sleep(max(5, sleep_seconds))
