"""Find wiki terms across the brain and stage them into the existing wiki queue.

Does not write wiki pages. Refuses to touch wiki state while wiki-write is running.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from ..llm import extract_message_text, make_chat_openai

from .. import config
from ..pidlock import PidLock, _pid_alive
from ..wiki_triage import infer_kind, decisions_triage_candidates, local_skip_reason
from .wiki import (
    SKIP_DIR_NAMES,
    _parse_json_answer,
    load_state,
    normalize_key,
    now_utc,
    save_state,
    scan_families,
    upsert_extract_item,
    write_inventory,
)


def brain_families() -> list[str]:
    # Never LLM-scan Raw/ chat dumps or Wiki cards themselves during wiki-search.
    return [name for name in scan_families() if name not in {"Wiki", "Raw"}]


BRAIN_FAMILIES = brain_families()
SEARCH_CHAR_CAP = 12000


def writer_lock_path(vault: Path) -> Path:
    return vault / "Wiki" / "_machine" / "wiki-write.pid"


def search_lock_path(vault: Path) -> Path:
    return vault / "Wiki" / "_machine" / "wiki-search.pid"


def writer_is_running(vault: Path) -> bool:
    path = writer_lock_path(vault)
    if not path.exists():
        return False
    try:
        pid = int(path.read_text(encoding="utf-8").strip() or "0")
    except ValueError:
        return False
    return _pid_alive(pid)


def iter_brain_files(vault: Path) -> list[Path]:
    out: list[Path] = []
    for family in brain_families():
        root = vault / family
        if not root.exists():
            continue
        for path in root.rglob("*.md"):
            if any(part in SKIP_DIR_NAMES for part in path.parts):
                continue
            if path.name.startswith("_"):
                continue
            if "Экспорты чатов" in path.parts or "Важно" in path.parts:
                continue
            out.append(path)
    return sorted(out)


def known_keys(state: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    for item in (state.get("items") or {}).values():
        name = normalize_key(str(item.get("name") or ""))
        if name:
            keys.add(name)
        for alias in item.get("aliases") or []:
            key = normalize_key(str(alias))
            if key:
                keys.add(key)
    return keys


def screen_candidate(raw: dict[str, Any], known: set[str], source_rel: str) -> tuple[dict[str, Any] | None, str | None]:
    name = str(raw.get("name") or "").strip()
    if not name:
        return None, "empty_name"
    item = {
        "name": name,
        "kind": str(raw.get("kind") or "term"),
        "aliases": raw.get("aliases") or [],
        "domain_hint": raw.get("domain_hint"),
        "why_seen": raw.get("why_seen"),
        "source_paths": [source_rel],
    }
    reason = local_skip_reason(item)
    if reason:
        return None, reason
    key = normalize_key(name)
    if not key or key in known:
        return None, "duplicate"
    for alias in item["aliases"]:
        if normalize_key(str(alias)) in known:
            return None, "duplicate_alias"
    item["kind"] = infer_kind(item)
    return item, None


def stage_candidates(state: dict[str, Any], raw_items: list[dict[str, Any]], source_rel: str) -> list[dict[str, Any]]:
    """Add new terms to an in-memory wiki state. Does not write markdown."""
    known = known_keys(state)
    staged: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        item, _reason = screen_candidate(raw, known, source_rel)
        if not item:
            continue
        staged.append(item)
    if staged:
        skipped = decisions_triage_candidates(staged, force=False)
        if skipped:
            logging.info("wiki-search decisions skipped %s candidates from %s", len(skipped), source_rel)
        keep: list[dict[str, Any]] = []
        for item in staged:
            if item.get("decision_skip"):
                continue
            upsert_extract_item(state, item, source_rel)
            known.add(normalize_key(item["name"]))
            keep.append(item)
        return keep
    return staged


def propose_terms(text: str, *, model: str, max_tokens: int) -> list[dict[str, Any]]:
    system = config.load_prompt("wiki_extract.md")
    clipped = text
    if len(clipped) > SEARCH_CHAR_CAP:
        clipped = clipped[:SEARCH_CHAR_CAP] + "\n\n[middle omitted for local context]\n\n" + clipped[-2000:]
    llm = make_chat_openai(
        model,
        temperature=0.1,
        max_tokens=max_tokens,
        timeout=90,
        max_retries=1,
    )
    resp = llm.invoke(
        [
            SystemMessage(content=system),
            HumanMessage(content="Извлеки wiki candidates. Верни только JSON {\"items\":[...]}.\n\n" + clipped),
        ]
    )
    answer = extract_message_text(resp)
    try:
        payload = _parse_json_answer(answer)
    except json.JSONDecodeError as exc:
        logging.warning("wiki-search JSON parse failed: %s; answer_head=%r", exc, answer[:240])
        return []
    items = payload.get("items") or []
    return [row for row in items if isinstance(row, dict)]


def _resume_after(files: list[Path], vault: Path, last_rel: str | None) -> tuple[list[Path], int]:
    """Skip files already processed through last_rel (inclusive). Returns (remaining, start_index)."""
    if not last_rel:
        return files, 0
    wanted = last_rel.replace("\\", "/").lstrip("/")
    for idx, path in enumerate(files):
        if path.relative_to(vault).as_posix() == wanted:
            return files[idx + 1 :], idx + 1
    return files, 0


def _stop_writer(vault: Path) -> None:
    path = writer_lock_path(vault)
    if not path.exists():
        return
    try:
        pid = int(path.read_text(encoding="utf-8").strip() or "0")
    except ValueError:
        pid = 0
    if pid and _pid_alive(pid):
        import os
        import signal
        import time

        logging.warning("wiki-search stopping writer pid=%s (search owns GPU)", pid)
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        time.sleep(1)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    path.unlink(missing_ok=True)


def run_wiki_search(
    vault: Path,
    *,
    model: str,
    rel: str | None = None,
    max_files: int = 1,
    max_tokens: int = 1200,
    force: bool = False,
) -> dict[str, Any]:
    # User/ops order: finish full-brain search before write. Env lets the owner daemon preempt writers.
    import os

    search_owns = os.environ.get("SECOND_BRAIN_SEARCH_OWNS", "").strip() in {"1", "true", "yes"}
    if writer_is_running(vault):
        if search_owns:
            _stop_writer(vault)
        else:
            raise RuntimeError("wiki-write is running; wiki-search will not write state.json or call the local model")
    all_files = [p for p in iter_brain_files(vault) if p.is_file()]
    files = list(all_files)
    if rel:
        wanted = rel.replace("\\", "/").lstrip("/")
        files = [path for path in files if path.relative_to(vault).as_posix() == wanted]
        if not files:
            # Deleted Raw/ or family notes must not crash inventory / --rel probes.
            logging.warning("wiki-search missing --rel skip %s", wanted)
            return {"files": 0, "staged": 0, "skipped_missing": wanted}
    prior_staged = 0
    prior_scanned = 0
    # Full scans (max_files==0) resume after last_rel when previous run died mid-pass.
    # Always keep total_files = len(all_files); never report remaining-only totals.
    if not rel and max_files == 0 and not force:
        prior = load_state(vault).get("search") or {}
        if str(prior.get("status") or "") == "partial":
            last_rel = str(prior.get("last_rel") or "") or None
            remaining, start_index = _resume_after(all_files, vault, last_rel)
            if last_rel and start_index == 0 and remaining is all_files:
                logging.warning("wiki-search last_rel not found, restarting from 0: %s", last_rel)
            prior_staged = int(prior.get("staged") or 0)
            prior_scanned = start_index
            logging.info(
                "wiki-search RESUME after %s start_index=%s remaining=%s total=%s prior_status=%s",
                last_rel,
                start_index,
                len(remaining),
                len(all_files),
                prior.get("status"),
            )
            files = remaining
    if max_files > 0:
        files = files[:max_files]
    total_files = len(files) if (rel or max_files > 0) else len(all_files)
    lock = PidLock(search_lock_path(vault))
    lock.acquire(steal=search_owns)
    try:
        if writer_is_running(vault):
            if search_owns:
                _stop_writer(vault)
            else:
                raise RuntimeError("wiki-write grabbed the lock before search could stage")
        state = load_state(vault)
        staged_total = prior_staged
        scanned = prior_scanned
        logging.info(
            "wiki-search START scanned=%s remaining=%s total=%s model=%s",
            scanned,
            len(files),
            total_files,
            model,
        )
        for path in files:
            source_rel = path.relative_to(vault).as_posix()
            if not path.is_file():
                logging.warning("wiki-search missing file skip %s", source_rel)
                scanned += 1
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except (FileNotFoundError, OSError) as exc:
                logging.warning("wiki-search read skip %s: %s", source_rel, exc)
                scanned += 1
                continue
            try:
                raw_items = propose_terms(text, model=model, max_tokens=max_tokens)
            except Exception as exc:  # noqa: BLE001
                logging.warning("wiki-search skip %s: %s", source_rel, exc)
                scanned += 1
                # Still checkpoint progress so a flaky model does not rewind the resume cursor.
                state["search"] = {
                    "status": "partial" if scanned < total_files else "completed",
                    "files": scanned,
                    "total_files": total_files,
                    "staged": staged_total,
                    "updated_at": now_utc(),
                    "backend": "langchain-chatopenai",
                    "last_rel": source_rel,
                }
                save_state(vault, state)
                continue
            staged = stage_candidates(state, raw_items, source_rel)
            staged_total += len(staged)
            scanned += 1
            logging.info("wiki-search %s staged=%s", source_rel, [item["name"] for item in staged])
            # Persist after each file so a hang/kill does not drop staged terms.
            state["search"] = {
                "status": "partial" if scanned < total_files else "completed",
                "files": scanned,
                "total_files": total_files,
                "staged": staged_total,
                "updated_at": now_utc(),
                "backend": "langchain-chatopenai",
                "last_rel": source_rel,
            }
            save_state(vault, state)
            if scanned % 5 == 0 or staged:
                write_inventory(vault, state)
        state["search"] = {
            "status": "completed",
            "files": scanned,
            "total_files": total_files,
            "staged": staged_total,
            "updated_at": now_utc(),
            "backend": "langchain-chatopenai",
        }
        save_state(vault, state)
        write_inventory(vault, state)
        logging.info("wiki-search COMPLETED files=%s/%s staged=%s", scanned, total_files, staged_total)
        return {"files": scanned, "staged": staged_total, "total_files": total_files, "status": "completed"}
    finally:
        lock.release()
