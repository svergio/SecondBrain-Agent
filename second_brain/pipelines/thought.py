"""Prepare a full-chat dossier and apply a Cursor/local-LLM thought document."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

import datetime as dt

from langchain_core.messages import HumanMessage, SystemMessage
from ..llm import extract_message_text, make_chat_openai

from .. import config
from ..harness import run_agent_loop
from ..obsidian_format import ensure_frontmatter, extract_h1_title, sanitize_obsidian_note, strip_frontmatter
from ..safety import assert_obsidian_writable
from ..skills import WRITE_PRELOAD_DEFAULT, with_skills
from ..thought_parse import URL_RE, parse_export
from ..thought_schema import is_full_thought, is_thin_intake, verify_thought_markdown
from ..tools import tool_obsidian_put, tool_obsidian_search, tool_vault_rag
from .intake import live_families, load_state as load_intake_state
from .intake import sha1_text, slugify_title

WIKI_DIRS = ("Technologies", "Terms", "Concepts")

def _thought_write_tools() -> frozenset[str]:
    return config.pipeline_tools("thought_write")


def _compat_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    params = inspect.signature(fn).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    return fn(*args, **{k: v for k, v in kwargs.items() if k in params})


THOUGHT_WRITE_TOOLS = _thought_write_tools()

# Raw taxonomy folder (under Raw/) → family note root
# Raw taxonomy folder (under Raw/) → preferred family note root (resolved against live vault_families).
RAW_FOLDER_TO_FAMILY: dict[str, str] = {
    "AI": "AI-Lab",
    "Data": "Работа-DWH",
    "Career": "Карьера-и-Переписка",
    "Dev": "Проекты-и-код",
    "Homelab": "Homelab",
    "Games": "Entertainment",
    "Media": "Entertainment",
    "Writing": "Creative",
    "Business": "Проекты-и-код",
    "Life": "Life",
    "Food": "Life",
    "Shopping": "Life",
    "Finance": "Life",
    "Health": "Здоровье-и-Фарма",
    "Society": "Life",
    "Security": "Сеть-и-VPN",
    "Unsorted": "Life",
    "Queues": "Life",
}

EXPORT_CITE_MIN_CHARS = 15_000
EXPORT_CITE_MIN_TURNS = 12


def now_utc() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def thought_state_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "thought-state.json"


def inbox_dir(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "thoughts" / "inbox"


def exports_dir(vault: Path) -> Path:
    """Sibling of the Obsidian vault: Bibloiteka/Экспорты чатов."""
    return vault.parent / "Экспорты чатов"


_THOUGHT_STATE_LOCK = threading.Lock()


def load_thought_state(vault: Path) -> dict[str, Any]:
    path = thought_state_path(vault)
    if not path.exists():
        return {"version": 1, "items": {}, "stats": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def save_thought_state(vault: Path, state: dict[str, Any]) -> None:
    counts: dict[str, int] = {}
    for item in state.get("items", {}).values():
        st = str(item.get("status") or "pending")
        counts[st] = counts.get(st, 0) + 1
    state["stats"] = counts
    state["updated_at"] = now_utc()
    path = thought_state_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def mutate_thought_state(vault: Path, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    with _THOUGHT_STATE_LOCK:
        state = load_thought_state(vault)
        mutator(state)
        save_thought_state(vault, state)
        return state


def patch_thought_item(vault: Path, rel: str, patch: dict[str, Any]) -> dict[str, Any]:
    def _apply(state: dict[str, Any]) -> None:
        item = state.setdefault("items", {}).setdefault(rel, {})
        item.update(patch)

    state = mutate_thought_state(vault, _apply)
    return (state.get("items") or {}).get(rel) or {}


def dossier_id(rel: str) -> str:
    return hashlib.sha1(rel.encode("utf-8")).hexdigest()[:16]


def _family_from_rel(rel: str) -> str | None:
    parts = rel.replace("\\", "/").split("/")
    if len(parts) < 2 or parts[0] != "Raw":
        return None
    folder = parts[1]
    live = list(live_families())
    live_cf = {f.casefold(): f for f in live}
    if folder in live:
        return folder
    mapped = RAW_FOLDER_TO_FAMILY.get(folder)
    if not mapped:
        return None
    return live_cf.get(mapped.casefold()) or (mapped if mapped in live else None)


def _resolve_export_source(vault: Path, rel: str) -> str | None:
    name = Path(rel).name
    if not name:
        return None
    candidate = exports_dir(vault) / name
    if candidate.is_file():
        return f"Экспорты чатов/{name}"
    return None


def _export_cite(text: str, turns: list[Any]) -> bool:
    return len(text) >= EXPORT_CITE_MIN_CHARS or len(turns) >= EXPORT_CITE_MIN_TURNS


def _suggested_target(family: str | None, intake: dict[str, Any], rel: str) -> str | None:
    if not family or family not in live_families():
        return None
    title = str(intake.get("title") or "").strip()
    if not title:
        stem = Path(rel).stem
        stem = re.sub(r"^(grok|cursor|chatgpt)-", "", stem, flags=re.IGNORECASE)
        stem = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", stem)
        title = stem.replace("_", " ").strip() or Path(rel).stem
    return f"{family}/{slugify_title(title)}.md"


def delete_raw_source(vault: Path, rel: str) -> bool:
    """Consume a Raw source. Chats are deleted. Docs and books move to Library/."""
    rel = rel.replace("\\", "/").lstrip("/")
    if not rel.startswith("Raw/") or "/_machine/" in f"/{rel}/" or rel.startswith("Raw/_machine/"):
        return False
    path = vault / rel
    if not path.is_file():
        return False
    from ..revisions import snapshot_before_write
    from ..safety import raw_delete_blocked
    from ..source_kind import is_reference_rel, library_rel

    if raw_delete_blocked(vault, rel):
        return False
    if snapshot_before_write(vault, rel, op="delete", command="delete_raw_source") is None:
        logging.warning("thought kept Raw source %s: revision snapshot failed", rel)
        return False
    from ..tools import best_effort_vault_rag_drop

    if is_reference_rel(rel):
        dest_rel = library_rel(rel)
        dest = vault / dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            logging.warning("thought kept Raw source %s: %s already exists", rel, dest_rel)
            return False
        path.replace(dest)
        best_effort_vault_rag_drop(rel)
        try:
            from ..vault_rag import upsert_path

            upsert_path(vault, dest, force=True)
        except Exception as exc:  # noqa: BLE001
            logging.warning("library rag upsert failed for %s: %s", dest_rel, exc)
        logging.info("thought moved reference source %s -> %s", rel, dest_rel)
        return True
    path.unlink()
    best_effort_vault_rag_drop(rel)
    logging.info("thought deleted Raw source %s", rel)
    return True


def _usable_artifact(artifact: str | None) -> str | None:
    if not artifact or artifact.startswith("Raw/_machine/"):
        return None
    if artifact.startswith("Важно/") or "/Важно/" in artifact:
        return None
    return artifact


def classify_target(text: str) -> str:
    if is_full_thought(text):
        return "keep-existing"
    if is_thin_intake(text):
        return "replace-thin"
    if text.strip():
        return "keep-existing"
    return "create"


def _paths_from_search(raw: str) -> list[str]:
    body = raw.split("\n", 1)[-1] if raw.startswith("http=") else raw
    paths: list[str] = []
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        data = None
    rows: list[Any] = []
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        rows = list(data.get("results") or data.get("hits") or data.get("matches") or [])
    for row in rows:
        if not isinstance(row, dict):
            continue
        path = row.get("filename") or row.get("path") or row.get("file") or ""
        if isinstance(path, str) and path.endswith(".md"):
            paths.append(path.lstrip("/"))
    if not paths:
        paths.extend(re.findall(r"`([^`]+\.md)`", body))
        paths.extend(re.findall(r"[^\s\"'`]+\.md", body))
    out: list[str] = []
    for p in paths:
        norm = str(p).strip().strip("`").lstrip("/")
        if norm.endswith(".md") and norm not in out:
            out.append(norm)
    return out


def _keep_related(path: str) -> bool:
    norm = path.replace("\\", "/").lstrip("/")
    if not norm.endswith(".md"):
        return False
    if norm.startswith("Важно/") or "/Важно/" in f"/{norm}":
        return False
    if norm.startswith("Экспорты чатов/") or "_machine/" in norm:
        return False
    if norm.startswith("_") or "/_" in norm:
        return False
    return True


def wiki_mentions(vault: Path, text: str, *, limit: int = 8) -> list[dict[str, str]]:
    found: list[tuple[int, str]] = []
    for folder in WIKI_DIRS:
        root = vault / "Wiki" / folder
        if not root.exists():
            continue
        for path in root.glob("*.md"):
            if path.name.startswith("_"):
                continue
            stem = path.stem
            if len(stem) < 6:
                continue
            if re.search(rf"(?<![\w-]){re.escape(stem)}(?![\w-])", text, re.IGNORECASE):
                rel = path.relative_to(vault).as_posix()
                found.append((len(stem), rel))
    found.sort(key=lambda item: item[0], reverse=True)
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for _, rel in found:
        if rel in seen:
            continue
        seen.add(rel)
        out.append({"path": rel, "why": "wiki-title-in-source"})
        if len(out) >= limit:
            break
    return out


def research_related(vault: Path, queries: list[str], source_text: str) -> tuple[list[dict[str, str]], list[str]]:
    related: list[dict[str, str]] = []
    errors: list[str] = []
    seen: set[str] = set()
    for hit in wiki_mentions(vault, source_text):
        seen.add(hit["path"])
        related.append(hit)
    for query in queries:
        q = (query or "").strip()
        if len(q) < 3:
            continue
        # Prefer hybrid vault RAG; fall back to Obsidian keyword search.
        raw = ""
        try:
            raw = tool_vault_rag(q[:180], k=8)
            why_prefix = "vault_rag"
        except Exception as exc:  # noqa: BLE001
            errors.append(f"vault_rag:{q[:80]}: {exc}")
            try:
                raw = tool_obsidian_search(q[:180], max_results=8)
                why_prefix = "obsidian_search"
            except Exception as exc2:  # noqa: BLE001
                errors.append(f"{q[:80]}: {exc2}")
                continue
        for path in _paths_from_search(raw):
            if not _keep_related(path) or path in seen:
                continue
            seen.add(path)
            related.append({"path": path, "why": f"{why_prefix}:{q[:80]}"})
            if len(related) >= 8:
                return related, errors
    return related[:8], errors


def _queries(rel: str, intake_item: dict[str, Any], parsed: dict[str, Any]) -> list[str]:
    queries: list[str] = []
    title = str(intake_item.get("title") or "").strip()
    if title:
        queries.append(title)
    stem = Path(rel).stem
    stem = re.sub(r"^(grok|cursor|chatgpt)-", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", stem)
    stem = stem.replace("_", " ").strip()
    if stem:
        queries.append(stem[:180])
    for turn in parsed["turns"]:
        if turn["role"] == "user" and turn["hint"] in {"goal", "followup", "constraint"}:
            queries.append(turn["text_clean"][:180])
            break
    return queries


def prepare_one(vault: Path, rel: str) -> dict[str, Any]:
    rel = rel.replace("\\", "/").lstrip("/")
    path = vault / rel
    if not path.exists():
        raise FileNotFoundError(rel)
    if rel.startswith("Важно/") or rel.startswith("Экспорты чатов/"):
        raise PermissionError(f"Not a thought source: {rel}")
    text = path.read_text(encoding="utf-8", errors="replace")
    parsed = parse_export(text)
    intake = load_intake_state(vault).get("items", {}).get(rel) or {}
    family = intake.get("family") if intake.get("family") in live_families() else _family_from_rel(rel)
    artifact = _usable_artifact(intake.get("artifact"))
    existing_text = ""
    target_mode = "create"
    if artifact:
        existing_path = vault / artifact
        if existing_path.exists():
            existing_text = existing_path.read_text(encoding="utf-8", errors="replace")
            target_mode = classify_target(existing_text)
        else:
            artifact = None
    suggested = artifact or _suggested_target(family, intake, rel)
    export_source = _resolve_export_source(vault, rel)
    export_cite = bool(export_source) and _export_cite(text, list(parsed.get("turns") or []))
    related, errors = research_related(vault, _queries(rel, intake, parsed), text)
    # Do not require Raw/… in the finished thought — Raw will be deleted after apply.
    required: list[str] = []
    for hit in related:
        if hit["why"] == "wiki-title-in-source" and len(required) < 6:
            required.append(hit["path"])
    dossier = {
        "id": dossier_id(rel),
        "source_rel": rel,
        "sha1": sha1_text(text),
        "family": family,
        "intake": {
            "status": intake.get("status"),
            "title": intake.get("title"),
            "artifact": intake.get("artifact"),
            "family": intake.get("family"),
        },
        "target_path": suggested,
        "target_mode": target_mode,
        "existing_note": {"path": artifact, "text": existing_text} if existing_text else None,
        "export_source": export_source,
        "export_cite": export_cite,
        "turns": parsed["turns"],
        "urls": parsed["urls"],
        "code_blocks": parsed["code_blocks"],
        "related": related,
        "required_links": required,
        "search_errors": errors,
        "prompt": "second_brain/prompts/thought_write.md",
        "prepared_at": now_utc(),
    }
    inbox = inbox_dir(vault) / f"{dossier['id']}.json"
    inbox.parent.mkdir(parents=True, exist_ok=True)
    inbox.write_text(json.dumps(dossier, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    item = {
        "status": target_mode if target_mode == "keep-existing" else "prepared",
        "sha1": dossier["sha1"],
        "family": family,
        "target_path": suggested,
        "target_mode": target_mode,
        "dossier": inbox.relative_to(vault).as_posix(),
        "export_source": export_source,
        "export_cite": export_cite,
        "raw_deleted": False,
        "updated_at": now_utc(),
        "error": None,
    }
    # Full existing thought: do not rewrite; drop Raw immediately.
    if target_mode == "keep-existing" and is_full_thought(existing_text):
        item["raw_deleted"] = delete_raw_source(vault, rel)

    def _store_prepared(state: dict[str, Any]) -> None:
        state.setdefault("items", {})[rel] = item

    mutate_thought_state(vault, _store_prepared)
    logging.info(
        "thought-prepare %s mode=%s family=%s turns=%s urls=%s related=%s export_cite=%s",
        rel,
        target_mode,
        family,
        len(parsed["turns"]),
        len(parsed["urls"]),
        len(related),
        export_cite,
    )
    return dossier


def load_dossier(vault: Path, rel: str) -> dict[str, Any]:
    rel = rel.replace("\\", "/").lstrip("/")
    state = load_thought_state(vault)
    item = (state.get("items") or {}).get(rel) or {}
    pointer = item.get("dossier")
    path = vault / pointer if pointer else inbox_dir(vault) / f"{dossier_id(rel)}.json"
    if not path.exists():
        raise FileNotFoundError(f"dossier missing for {rel}")
    return json.loads(path.read_text(encoding="utf-8"))


def _inject_required_links(draft: str, required_links: list[str]) -> str:
    out = draft
    missing: list[str] = []
    for rel in required_links:
        stem = rel[:-3] if rel.endswith(".md") else rel
        if stem in out or rel in out:
            continue
        missing.append(f"- [[{stem}]]")
    if not missing:
        return out
    labels = config.thought_locale_labels()
    marker = labels["notes_sub"]
    sources_h2 = labels["sources_h2"]
    web_sub = labels["web_sub"]
    block = "\n".join(missing)
    if marker in out:
        idx = out.find(marker) + len(marker)
        return out[:idx] + "\n" + block + out[idx:]
    if sources_h2 in out:
        idx = out.find(sources_h2) + len(sources_h2)
        return out[:idx] + f"\n{marker}\n{block}\n" + out[idx:]
    return out.rstrip() + f"\n\n{sources_h2}\n{marker}\n{block}\n{web_sub}\n"


def _norm_url(url: str) -> str:
    url = url.rstrip(".,;:")
    if url.endswith("/") and url.count("/") > 2:
        url = url[:-1]
    return url


def _allowed_urls_for(dossier: dict[str, Any], vault: Path) -> list[str]:
    allowed = [str(u) for u in (dossier.get("urls") or [])]
    for extra_key in ("inkling_dossier", "web_context", "stage_dossier"):
        extra_txt = str(dossier.get(extra_key) or "")
        if extra_txt:
            allowed.extend(URL_RE.findall(extra_txt))
    source_rel = str(dossier.get("source_rel") or "")
    src = vault / source_rel
    if src.is_file():
        text = src.read_text(encoding="utf-8", errors="replace")
        allowed.extend(URL_RE.findall(text))
    # de-dupe preserving order
    seen: set[str] = set()
    out: list[str] = []
    for u in allowed:
        if u in seen:
            continue
        seen.add(u)
        out.append(u)
    return out


def _drop_disallowed_urls(draft: str, allowed_urls: list[str]) -> str:
    allowed = {_norm_url(u) for u in allowed_urls}

    def repl(match: re.Match[str]) -> str:
        url = _norm_url(match.group(0))
        return match.group(0) if url in allowed else ""

    return URL_RE.sub(repl, draft)


def apply_merge(
    vault: Path,
    primary_rel: str,
    draft_path: Path,
    dest_rel: str,
    extra_rels: list[str] | None = None,
) -> dict[str, Any]:
    """Write one thought and delete primary + extra Raw sources after verify."""
    primary_rel = primary_rel.replace("\\", "/").lstrip("/")
    all_rels = [primary_rel] + [
        r.replace("\\", "/").lstrip("/") for r in (extra_rels or []) if r.replace("\\", "/").lstrip("/") != primary_rel
    ]
    # Union URLs/code from every source so verify does not reject sibling-chat links.
    dossier = load_dossier(vault, primary_rel)
    union_urls: list[str] = list(dossier.get("urls") or [])
    for rel in all_rels:
        src = vault / rel
        if not src.is_file():
            continue
        text = src.read_text(encoding="utf-8", errors="replace")
        union_urls.extend(URL_RE.findall(text))
    seen_u: set[str] = set()
    urls_out: list[str] = []
    for u in union_urls:
        if u in seen_u:
            continue
        seen_u.add(u)
        urls_out.append(u)
    dossier["urls"] = urls_out
    dossier["code_blocks"] = []
    dossier["required_links"] = []
    dossier["target_mode"] = "create"
    dossier["target_path"] = dest_rel
    inbox = inbox_dir(vault) / f"{dossier['id']}.json"
    inbox.write_text(json.dumps(dossier, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    result = apply_one(vault, primary_rel, draft_path, dest_rel)
    if not result.get("ok"):
        return result
    deleted = [primary_rel] if result.get("raw_deleted") else []
    extras: list[str] = []
    for rel in all_rels[1:]:
        if delete_raw_source(vault, rel):
            deleted.append(rel)
            extras.append(rel)
            def _mark_merged(state: dict[str, Any], extra_rel: str = rel) -> None:
                item = state.setdefault("items", {}).setdefault(extra_rel, {})
                item.update(
                    {
                        "status": "written",
                        "target_path": dest_rel,
                        "target_mode": "merge",
                        "merged_into": dest_rel,
                        "merge_primary": primary_rel,
                        "write_backend": "cursor-merge",
                        "raw_deleted": True,
                        "error": None,
                        "updated_at": now_utc(),
                    }
                )

            mutate_thought_state(vault, _mark_merged)
    result["merged_raw_deleted"] = deleted
    result["extra_deleted"] = extras
    return result


def apply_one(
    vault: Path,
    rel: str,
    draft_path: Path,
    dest_rel: str | None = None,
    *,
    write_backend: str = "cursor",
) -> dict[str, Any]:
    rel = rel.replace("\\", "/").lstrip("/")
    dossier = load_dossier(vault, rel)
    mode = dossier.get("target_mode")
    if mode == "keep-existing":
        raise PermissionError(f"keep-existing, not overwriting {dossier.get('target_path')}")
    dest = (dest_rel or dossier.get("target_path") or "").replace("\\", "/").lstrip("/")
    if not dest:
        raise ValueError("destination path is required when intake has no family note")
    assert_obsidian_writable(dest)
    if not dest.startswith(tuple(f"{fam}/" for fam in live_families())):
        raise PermissionError(f"thought destination must be a family note: {dest}")
    draft = draft_path.read_text(encoding="utf-8")
    required = list(dossier.get("required_links") or [])
    draft = _inject_required_links(draft, required)
    # Code blocks are prompted into the draft but not hard-gated: local models
    # often paraphrase fences and would fail forever on missing_code_block.
    code_blocks: list[str] = []
    allowed_urls = _allowed_urls_for(dossier, vault)
    draft = _drop_disallowed_urls(draft, allowed_urls)
    fam = str(dossier.get("family") or dest.split("/")[0] or "Ideas")
    export_src = str(dossier.get("export_source") or "")
    draft = sanitize_obsidian_note(draft, note_rel=dest, vault_root=str(vault))
    draft = _drop_disallowed_urls(draft, allowed_urls)
    draft = sanitize_obsidian_note(draft, note_rel=dest, vault_root=str(vault))
    draft = ensure_frontmatter(
        draft,
        title=extract_h1_title(draft, Path(dest).stem),
        family=fam,
        note_type="thought",
        status="active",
        tags=[fam.lower(), "thought"],
        sources=[export_src] if export_src and dossier.get("export_cite") else None,
    )
    problems = verify_thought_markdown(
        draft,
        code_blocks=code_blocks,
        allowed_urls=allowed_urls,
        required_links=required,
    )
    if problems:
        item = patch_thought_item(
            vault,
            rel,
            {
                "status": "failed",
                "error": "; ".join(problems[:12]),
                "target_path": dest,
                "updated_at": now_utc(),
            },
        )
        logging.error("thought-apply rejected %s: %s", rel, item["error"])
        return {"ok": False, "problems": problems, "path": dest}
    try:
        from ..revisions import snapshot_before_write

        snapshot_before_write(vault, dest, op="overwrite", command="thought-write")
    except Exception as exc:  # noqa: BLE001
        logging.warning("thought revision snapshot failed for %s: %s", dest, exc)
    result = tool_obsidian_put(dest, draft if draft.endswith("\n") else draft + "\n")
    if "http=2" not in result:
        patch_thought_item(
            vault,
            rel,
            {"status": "failed", "error": result[:300], "target_path": dest, "updated_at": now_utc()},
        )
        return {"ok": False, "problems": [result], "path": dest}
    written = vault / dest
    if written.exists():
        disk_problems = verify_thought_markdown(
            written.read_text(encoding="utf-8", errors="replace"),
            code_blocks=code_blocks,
            allowed_urls=allowed_urls,
            required_links=required,
        )
        if disk_problems:
            patch_thought_item(
                vault,
                rel,
                {
                    "status": "failed",
                    "error": "post-verify: " + "; ".join(disk_problems[:8]),
                    "target_path": dest,
                    "updated_at": now_utc(),
                },
            )
            return {"ok": False, "problems": disk_problems, "path": dest}
    raw_deleted = delete_raw_source(vault, rel)
    patch_thought_item(
        vault,
        rel,
        {
            "status": "written",
            "sha1": dossier.get("sha1"),
            "family": dossier.get("family"),
            "target_path": dest,
            "target_mode": mode,
            "write_backend": write_backend,
            "export_source": dossier.get("export_source"),
            "export_cite": dossier.get("export_cite"),
            "raw_deleted": raw_deleted,
            "error": None,
            "updated_at": now_utc(),
        },
    )
    logging.info("thought-apply wrote %s -> %s raw_deleted=%s backend=%s", rel, dest, raw_deleted, write_backend)
    return {"ok": True, "problems": [], "path": dest, "raw_deleted": raw_deleted}


def _draft_dir(vault: Path) -> Path:
    path = vault / "Raw" / "_machine" / "thoughts" / "drafts"
    path.mkdir(parents=True, exist_ok=True)
    return path


def draft_thought_llm(
    vault: Path,
    dossier: dict[str, Any],
    *,
    model: str,
    max_tokens: int,
    broker: Any | None = None,
) -> str:
    """Local-model draft following thought_write.md (same shape as Cursor writer)."""
    want_delegate = config.allow_delegate_default() and broker is not None
    system = with_skills(config.load_prompt("thought_write.md"), WRITE_PRELOAD_DEFAULT)
    delegate_hint = (
        " If external web lookup is strictly needed, use `delegate_to_inkling`."
        if want_delegate
        else ""
    )
    system = (
        system.rstrip()
        + "\n\nYou are the MoE synthesis author inside the vault. Synthesize the evergreen thought note "
        "from SOURCE_CHAT, DOSSIER_JSON, and RELATED_NOTES. Before the final answer you may use "
        "vault_rag / vault_grep / obsidian_get / load_skill / calendar_now to verify [[wikilinks]] "
        f"against real vault paths.{delegate_hint} "
        "Final answer: ONLY the markdown note (no tool calls)."
    )
    source_rel = str(dossier.get("source_rel") or "")
    source_text = ""
    src = vault / source_rel
    if src.is_file():
        source_text = src.read_text(encoding="utf-8", errors="replace")
    # Cap giant exports for context; dossier already has structured turns.
    if len(source_text) > 14_000:
        source_text = source_text[:10_000] + "\n\n[middle omitted]\n\n" + source_text[-2_500:]
    related_blobs: list[str] = []
    for hit in (dossier.get("related") or [])[:3]:
        path = str(hit.get("path") or "")
        p = vault / path
        if not p.is_file():
            continue
        body = p.read_text(encoding="utf-8", errors="replace")
        related_blobs.append(f"### {path}\n{body[:800]}")
    code_blocks = list(dossier.get("code_blocks") or [])
    # Only force short blocks into the prompt / verify surface.
    compact_codes = [b for b in code_blocks if 0 < len(b) <= 1200][:4]
    family = str(dossier.get("family") or "vault")
    dossier_slim = {
        "family": dossier.get("family"),
        "target_path": dossier.get("target_path"),
        "target_mode": dossier.get("target_mode"),
        "export_cite": dossier.get("export_cite"),
        "export_source": dossier.get("export_source"),
        "required_links": dossier.get("required_links"),
        "related": dossier.get("related"),
        "urls": (dossier.get("urls") or [])[:40],
        "turns": (dossier.get("turns") or [])[:40],
        "code_blocks": compact_codes,
    }
    headings = config.thought_headings_block()
    h2, h3 = config.required_thought_headings()
    req_headings = [*h2, *h3]
    target_path = str(dossier.get("target_path") or "")
    user = f"""\
Assemble the full thought document.

DOSSIER_JSON:
{json.dumps(dossier_slim, ensure_ascii=False, indent=2)}

SOURCE_CHAT ({source_rel}):
{source_text}

RELATED_NOTES:
{chr(10).join(related_blobs) if related_blobs else "(none)"}

{config.note_language_instruction()}
Return ONLY document markdown (no fences), with required headings exactly:
{headings}
"""
    sid = f"thought-write-{family.lower()}-{dt.date.today().isoformat()}"
    content = ""
    tools = set(_thought_write_tools()) - {"obsidian_put", "obsidian_patch", "obsidian_append"}
    tools.discard("web_search")
    tools.discard("fetch_url")
    tools.discard("scrape_site")
    if want_delegate:
        tools.add("delegate_to_inkling")
    else:
        tools.discard("delegate_to_inkling")
    try:
        loop_res = _compat_call(
            run_agent_loop,
            user,
            model=model,
            max_steps=config.pipeline_max_steps("thought_write", default=4),
            max_tokens=max_tokens,
            system_prompt=system,
            include_tools=tools,
            agent_name="thought-write",
            session_id=sid,
            enable_history=False,
            enable_grounding=True,
            enable_delegate=want_delegate,
            broker=broker if want_delegate else None,
            target_note=target_path,
            allowed_write_paths={target_path} if target_path else None,
            max_written_notes=1,
            required_headings=req_headings,
            max_continuations=2,
            thinking=True,
        )
        if loop_res.get("ok"):
            content = str(loop_res.get("answer") or "").strip()
    except Exception as exc:  # noqa: BLE001
        logging.warning("[thought-write] agent loop error: %s", exc)
    if not content.strip():
        llm = make_chat_openai(
            model,
            temperature=0.2,
            max_tokens=max_tokens,
            timeout=config.pipeline_timeout_sec("thought_write"),
            max_retries=1,
        )
        resp = llm.invoke([SystemMessage(content=system), HumanMessage(content=user)])
        content = extract_message_text(resp).strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:markdown|md)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
    content = _strip_prompt_echo(content)
    return content


def _strip_prompt_echo(text: str) -> str:
    """If the model echoed the schema then wrote a real H1, keep from the last real H1."""
    from ..thought_schema import PLACEHOLDER_H1_RE, prompt_leak_hits

    body = (text or "").strip()
    if not body:
        return body
    # Drop fenced schema blocks that are only the template.
    body = re.sub(
        r"^```[^\n]*\n#\s*<[^>]+>[\s\S]*?```\s*",
        "",
        body,
        count=1,
    ).strip()
    if prompt_leak_hits(body):
        # Mask fenced code blocks so `# comment` inside bash/python is never treated as H1
        masked = re.sub(r"```[\s\S]*?```", lambda m: " " * len(m.group(0)), body)
        h1s = list(re.finditer(r"(?m)^#\s+\S.*$", masked))
        if len(h1s) >= 2:
            for m in reversed(h1s):
                title = body[m.start() : m.end()]
                if PLACEHOLDER_H1_RE.match(title):
                    continue
                if "смысловой заголовок" in title.casefold():
                    continue
                candidate = body[m.start() :].strip()
                if not prompt_leak_hits(candidate) or len(prompt_leak_hits(candidate)) < len(
                    prompt_leak_hits(body)
                ):
                    body = candidate
                    break
    # Single doc still full of leaks: strip known instructional lines.
    if prompt_leak_hits(body):
        lines = []
        for ln in body.splitlines():
            if any(marker in ln for marker in (
                "Бриф на конец чата",
                "Куски кода из чата вставь",
                "Ссылки на заметки vault/Wiki из досье",
                "Только адреса из досье",
                "Не пиши в Важно/",
                "Не требуй и не выдумывай ссылку на `Raw/",
                "Запросы поиска не выдумывай",
                "Короткая лента ходов и противоречия",
                "Собранное исследование: варианты",
                "Ответ сразу. Если чат не сошёлся",
                "документ нужен только как черновик",
            )):
                continue
            lines.append(ln)
        body = "\n".join(lines).strip()
        body = re.sub(r"\n{3,}", "\n\n", body)
    return body


_THOUGHT_SKIP_EXPORT_DIRS = ("Raw/cursor/",)
_THOUGHT_SKIP_CHATBOT_PREFIXES = (
    "chatgpt-",
    "claude-",
    "deepseek-",
    "grok-",
    "grok-x-",
    "copilot-",
    "perplexity-",
    "vibecoding-",
    "chat-export-promo-",
)


def _is_raw_export_dump(rel: str, name: str) -> bool:
    if any(rel.startswith(p) for p in _THOUGHT_SKIP_EXPORT_DIRS):
        return True
    if rel.count("/") == 1 and rel.startswith("Raw/"):
        lower = name.lower()
        return any(lower.startswith(p) for p in _THOUGHT_SKIP_CHATBOT_PREFIXES)
    return False


def iter_raw_chat_files(vault: Path, prefixes: list[str] | None = None) -> list[Path]:
    root = vault / "Raw"
    if not root.exists():
        return []
    files: list[Path] = []
    for path in sorted(root.rglob("*.md")):
        if not path.is_file() or path.name.startswith("_"):
            continue
        rel = path.relative_to(vault).as_posix()
        from ..source_kind import is_reference_rel

        if is_reference_rel(rel):
            continue
        if _is_raw_export_dump(rel, path.name):
            continue
        # Skip most _machine; keep chat-distill knowledge cards.
        if "/_machine/" in f"/{rel}/" or rel.startswith("Raw/_"):
            if not rel.startswith("Raw/_machine/distilled/"):
                continue
        if prefixes:
            if not any(rel.startswith(p.rstrip("/") + "/") or rel == p.rstrip("/") for p in prefixes):
                continue
        files.append(path)
    return files


def _should_skip_health(rel: str) -> bool:
    return rel.startswith("Raw/Health/")


def run_thought_write(
    vault: Path,
    rel: str,
    *,
    model: str,
    max_tokens: int = 2200,
    max_attempts: int = 2,
) -> dict[str, Any]:
    """prepare → local draft → verify/apply with retries (one Raw note)."""
    from ..gpu_lock import acquire_gpu

    rel = rel.replace("\\", "/").lstrip("/")
    lock = acquire_gpu(vault, "thought-write")
    try:
        last: dict[str, Any] = {"ok": False}
        for attempt in range(1, max_attempts + 1):
            dossier = prepare_one(vault, rel)
            if dossier.get("target_mode") == "keep-existing":
                return {"ok": False, "skipped": True, "reason": "keep-existing", "path": dossier.get("target_path")}
            dest = str(dossier.get("target_path") or "")
            if not dest:
                return {"ok": False, "error": "no_target_path"}
            md = draft_thought_llm(vault, dossier, model=model, max_tokens=max_tokens)
            draft_path = _draft_dir(vault) / f"{dossier['id']}.md"
            draft_path.write_text(md if md.endswith("\n") else md + "\n", encoding="utf-8")
            soft = dict(dossier)
            soft["code_blocks"] = []
            inbox = inbox_dir(vault) / f"{dossier['id']}.json"
            inbox.write_text(json.dumps(soft, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            last = apply_one(vault, rel, draft_path, dest, write_backend="local-llm")
            last["attempt"] = attempt
            if last.get("ok"):
                return last
            logging.warning("thought-write retry %s attempt=%s problems=%s", rel, attempt, last.get("problems"))
        return last
    finally:
        lock.release()


def run_thought_batch(
    vault: Path,
    *,
    model: str,
    prefixes: list[str] | None = None,
    max_items: int = 20,
    max_tokens: int = 2200,
    pause_ms: int = 500,
) -> dict[str, Any]:
    """prepare → local draft → apply → delete Raw. Skips keep-existing / already written."""
    from ..gpu_lock import acquire_gpu

    lock = acquire_gpu(vault, "thought-write")
    try:
        return _run_thought_batch_locked(
            vault,
            model=model,
            prefixes=prefixes,
            max_items=max_items,
            max_tokens=max_tokens,
            pause_ms=pause_ms,
        )
    finally:
        lock.release()


def _run_thought_batch_locked(
    vault: Path,
    *,
    model: str,
    prefixes: list[str] | None = None,
    max_items: int = 20,
    max_tokens: int = 2200,
    pause_ms: int = 500,
) -> dict[str, Any]:
    state = load_thought_state(vault)
    items = state.setdefault("items", {})
    done = 0
    written = 0
    skipped = 0
    failed = 0
    files = iter_raw_chat_files(vault, prefixes)
    for path in files:
        if max_items > 0 and done >= max_items:
            break
        rel = path.relative_to(vault).as_posix()
        prev = items.get(rel) or {}
        if prev.get("status") in {"written", "skipped"} and (
            prev.get("raw_deleted") or prev.get("status") == "skipped"
        ):
            continue
        if prev.get("status") == "keep-existing" and prev.get("raw_deleted"):
            continue
        # Don't spin forever on the same failing chat.
        if prev.get("status") == "failed" and int(prev.get("attempts") or 0) >= 2:
            continue
        if _should_skip_health(rel):
            patch_thought_item(
                vault,
                rel,
                {
                    "status": "skipped",
                    "skip_reason": "health_medicine",
                    "raw_deleted": False,
                    "updated_at": now_utc(),
                },
            )
            skipped += 1
            done += 1
            continue
        attempts = int(prev.get("attempts") or 0) + 1
        try:
            dossier = prepare_one(vault, rel)
        except Exception as exc:  # noqa: BLE001
            patch_thought_item(
                vault,
                rel,
                {
                    "status": "failed",
                    "error": f"prepare:{exc}",
                    "attempts": attempts,
                    "updated_at": now_utc(),
                },
            )
            failed += 1
            done += 1
            continue
        if dossier.get("target_mode") == "keep-existing":
            skipped += 1
            done += 1
            continue
        dest = str(dossier.get("target_path") or "")
        if not dest:
            patch_thought_item(
                vault,
                rel,
                {
                    "status": "failed",
                    "error": "no_target_path",
                    "attempts": attempts,
                    "updated_at": now_utc(),
                },
            )
            failed += 1
            done += 1
            continue
        try:
            md = draft_thought_llm(vault, dossier, model=model, max_tokens=max_tokens)
            draft_path = _draft_dir(vault) / f"{dossier['id']}.md"
            draft_path.write_text(md if md.endswith("\n") else md + "\n", encoding="utf-8")
            soft = dict(dossier)
            soft["code_blocks"] = []
            inbox = inbox_dir(vault) / f"{dossier['id']}.json"
            inbox.write_text(json.dumps(soft, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            result = apply_one(vault, rel, draft_path, dest, write_backend="local-llm")
        except Exception as exc:  # noqa: BLE001
            patch_thought_item(
                vault,
                rel,
                {
                    "status": "failed",
                    "error": f"draft_or_apply:{exc}",
                    "attempts": attempts,
                    "updated_at": now_utc(),
                },
            )
            failed += 1
            done += 1
            logging.exception("thought-batch failed %s", rel)
            continue
        patch_thought_item(vault, rel, {"attempts": attempts})
        state = load_thought_state(vault)
        items = state.setdefault("items", {})
        if result.get("ok"):
            written += 1
        else:
            failed += 1
        done += 1
        if pause_ms > 0:
            time.sleep(pause_ms / 1000)
    state = load_thought_state(vault)
    return {
        "done": done,
        "written": written,
        "skipped": skipped,
        "failed": failed,
        "stats": state.get("stats") or {},
    }
