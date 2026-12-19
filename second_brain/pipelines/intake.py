from __future__ import annotations

import datetime as dt
import hashlib
import inspect
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable

from .. import config
from ..harness import run_agent_loop
from ..decisions_judge import judge_intake_route
from ..tools import tool_obsidian_get, tool_obsidian_put, tool_vault_rag


def _compat_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    params = inspect.signature(fn).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    return fn(*args, **{k: v for k, v in kwargs.items() if k in params})


def live_families() -> list[str]:
    return list(config.vault_families())


# Backward-compatible snapshot for older imports.
FAMILIES = list(config.DEFAULT_VAULT_FAMILIES)


def _intake_tools() -> frozenset[str]:
    return config.pipeline_tools(
        "intake",
        frozenset(
            {
                "sequentialthinking",
                "obsidian_get",
                "vault_rag",
                "obsidian_search",
                "obsidian_list",
                "obsidian_put",
                "obsidian_patch",
                "obsidian_append",
                "list_skills",
                "load_skill",
            }
        ),
    )


INTAKE_TOOLS = _intake_tools()


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def slugify_title(value: str) -> str:
    value = re.sub(r"[\r\n\t]+", " ", value).strip()
    value = re.sub(r"[\\/:*?\"<>|#^]", "-", value)
    value = re.sub(r"\s+", " ", value)
    value = value.strip(" .-")
    return value[:120] or "Без названия"


def sha1_text(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def state_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "state.json"


def load_state(vault: Path) -> dict[str, Any]:
    path = state_path(vault)
    if not path.exists():
        return {"version": 1, "items": {}, "stats": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(vault: Path, state: dict[str, Any]) -> None:
    counts: dict[str, int] = {}
    for item in state.get("items", {}).values():
        st = str(item.get("status") or "pending")
        counts[st] = counts.get(st, 0) + 1
    state["stats"] = counts
    state["updated_at"] = now_utc()
    path = state_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _write_review_note(rel: str, text: str) -> str:
    return tool_obsidian_put(rel, text.rstrip() + "\n")


def write_last_run(vault: Path, text: str) -> None:
    rel = "Raw/_machine/last-run.md"
    tool_obsidian_put(rel, text.rstrip() + "\n")


# Raw chat-export dumps — only after chat-clean → chat-distill.
# Cursor stays in Raw/cursor/; other bots are flat Raw/{platform}-*.md
_RAW_EXPORT_DIR_PREFIXES = ("Raw/cursor/",)
_RAW_CHATBOT_FILENAME_PREFIXES = (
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


def _is_raw_chat_export(rel: str, name: str) -> bool:
    if any(rel.startswith(p) for p in _RAW_EXPORT_DIR_PREFIXES):
        return True
    # Flat chatbot dumps at Raw root (model already in filename).
    if rel.count("/") == 1 and rel.startswith("Raw/"):
        lower = name.lower()
        return any(lower.startswith(p) for p in _RAW_CHATBOT_FILENAME_PREFIXES)
    return False


def _is_intake_source(rel: str, parts: tuple[str, ...]) -> bool:
    """Accept family Raw notes + distilled cards; skip export dumps and other _machine."""
    name = parts[-1] if parts else Path(rel).name
    if _is_raw_chat_export(rel, name):
        return False
    if "_machine" in parts:
        # Only knowledge cards from chat-distill.
        return "distilled" in parts and rel.startswith("Raw/_machine/distilled/")
    return True


def iter_sources(vault: Path, *, force: bool, shard_index: int, shard_count: int, state: dict[str, Any]) -> list[Path]:
    raw_root = vault / "Raw"
    out: list[Path] = []
    for path in raw_root.rglob("*.md"):
        if path.name.startswith("_"):
            continue
        rel = path.relative_to(vault).as_posix()
        if not _is_intake_source(rel, path.parts):
            continue
        if shard_count > 1:
            shard = int(hashlib.sha1(rel.encode("utf-8")).hexdigest(), 16) % shard_count
            if shard != shard_index:
                continue
        item = state.get("items", {}).get(rel)
        if force or not item or item.get("status") == "failed":
            out.append(path)
            continue
        current = sha1_text(path.read_text(encoding="utf-8", errors="replace"))
        if item.get("sha1") != current:
            out.append(path)
    return sorted(out)


def note_exists(rel: str) -> bool:
    try:
        body = tool_obsidian_get(rel)
        return body.startswith("http=200") and len(body) > 20
    except Exception:  # noqa: BLE001
        return False


def _guess_family_from_answer(answer: str) -> str | None:
    for fam in live_families():
        if re.search(rf"\b{re.escape(fam)}\b", answer or ""):
            return fam
    return None


_EXTRA_PATH_ROOTS = (
    "Raw/_machine/reviews",
    "Raw/_machine/failures",
)


def _path_re() -> re.Pattern[str]:
    roots = [*live_families(), *_EXTRA_PATH_ROOTS]
    roots_re = "|".join(re.escape(r) for r in roots)
    return re.compile(
        rf"(?:PATH\s*[:=]\s*`?)?((?:{roots_re})/[^\n`]+?\.md)`?",
        re.I,
    )


def _guess_path_from_answer(answer: str) -> str | None:
    matches = list(_path_re().finditer(answer or ""))
    if not matches:
        return None
    # Prefer last PATH: line so earlier mentions of existing notes do not hijack.
    return matches[-1].group(1).strip().strip("`").strip()


def _guess_path_from_trace(trace: list[dict[str, Any]] | None) -> str | None:
    """Recover dest path from obsidian_put tool args when final answer omits it."""
    if not trace:
        return None
    for entry in reversed(trace):
        if (entry.get("tool") or "") != "obsidian_put":
            continue
        raw_args = entry.get("args") or ""
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
        except json.JSONDecodeError:
            args = {}
            m = re.search(rf"((?:{_PATH_ROOTS_RE})/[^\n\"']+\.md)", raw_args)
            if m:
                return m.group(1).strip()
            continue
        path = str(args.get("path") or args.get("rel") or args.get("file") or "").strip()
        if path.endswith(".md") and any(path.startswith(f"{r}/") for r in _PATH_ROOTS):
            return path
    return None


def run_intake(
    vault: Path,
    *,
    model: str,
    max_files: int = 0,
    max_steps: int = 12,
    max_tokens: int = 1600,
    pause_ms: int = 2000,
    loop: bool = False,
    sleep_seconds: int = 20,
    force: bool = False,
    shard_index: int = 0,
    shard_count: int = 1,
) -> dict[str, Any]:
    system = config.load_prompt("intake.md")
    step_budget = config.pipeline_max_steps("intake", default=max_steps or 12)
    while True:
        state = load_state(vault)
        sources = iter_sources(vault, force=force, shard_index=shard_index, shard_count=shard_count, state=state)
        if max_files > 0:
            sources = sources[:max_files]
        logging.info("Intake queued=%s backend=langgraph-obsidian", len(sources))
        if not sources:
            write_last_run(vault, f"# last-run\n\n- at: `{now_utc()}`\n- queued: 0\n- backend: langgraph-obsidian\n")
            return state.get("stats") or {}

        promoted = failed = reviewed = 0
        for path in sources:
            rel = path.relative_to(vault).as_posix()
            text = path.read_text(encoding="utf-8", errors="replace")
            digest = sha1_text(text)
            excerpt = text[:6000]
            try:
                rag_hits = tool_vault_rag(path.stem.replace("_", " "), k=4)
            except Exception as exc:  # noqa: BLE001
                rag_hits = f"(vault_rag unavailable: {exc})"
            task = f"""\
Run intake for a raw chat export.

source_rel={rel}
sha1={digest}

PREFETCHED_VAULT_RAG:
<data source="vault_rag">
{rag_hits}
</data>

CONTENT:
<data source="{rel}">
{excerpt}
</data>

If the note is noisy/low-confidence — should_write=false and write a review to
Raw/_machine/reviews/{slugify_title(path.stem)}.md via obsidian_put.
Otherwise pick a family and obsidian_put a family note.
End with family and PATH lines.
"""
            item = state.setdefault("items", {}).setdefault(rel, {})
            try:
                # Optional Decisions pre-gate: family hint + should_write (never sends Важно paths).
                pre = judge_intake_route(
                    family="Ideas",
                    summary=excerpt[:1500],
                    title=path.stem,
                )
                if pre.get("decision") == "review" and not pre.get("disabled"):
                    review_rel = f"Raw/_machine/reviews/{slugify_title(path.stem)}.md"
                    _write_review_note(
                        review_rel,
                        f"# Intake Review — {path.stem}\n\n"
                        f"- source: `{rel}`\n"
                        f"- suggested_family: `{pre.get('suggested_family')}`\n"
                        f"- reasons: `{json.dumps(pre.get('reasons') or [], ensure_ascii=False)}`\n",
                    )
                    item.update(
                        {
                            "status": "review",
                            "sha1": digest,
                            "family": pre.get("suggested_family"),
                            "artifact": review_rel,
                            "write_backend": "decisions-gate",
                            "updated_at": now_utc(),
                            "error": None,
                            "decisions": pre,
                        }
                    )
                    reviewed += 1
                    logging.info("Intake Decisions review %s family=%s", rel, pre.get("suggested_family"))
                    save_state(vault, state)
                    if pause_ms:
                        time.sleep(pause_ms / 1000.0)
                    continue

                suggested = pre.get("suggested_family") if not pre.get("disabled") else None
                if suggested and suggested in live_families():
                    task += f"\n\nDECISION_HINT_FAMILY={suggested}\n"

                result = _compat_call(
                    run_agent_loop,
                    task=task,
                    model=model,
                    max_steps=step_budget,
                    max_tokens=max_tokens,
                    system_prompt=system,
                    agent_name="intake",
                    include_tools=set(_intake_tools()),
                    max_written_notes=1,
                    thinking=True,
                )
                answer = result.get("answer") or ""
                out_path = _guess_path_from_answer(answer) or _guess_path_from_trace(
                    result.get("trace") if isinstance(result.get("trace"), list) else None
                )
                family = _guess_family_from_answer(answer) or suggested
                verified = bool(out_path and note_exists(out_path))
                if not verified and out_path and (vault / out_path).is_file():
                    # REST lag / auth flake: accept FS existence for verify
                    verified = True
                if verified and out_path and out_path.startswith("Raw/_machine/reviews/"):
                    item.update(
                        {
                            "status": "review",
                            "sha1": digest,
                            "family": family,
                            "artifact": out_path,
                            "write_backend": "langgraph-obsidian",
                            "updated_at": now_utc(),
                            "error": None,
                            "decisions": pre,
                        }
                    )
                    reviewed += 1
                elif verified and out_path:
                    item.update(
                        {
                            "status": "promoted",
                            "sha1": digest,
                            "family": family,
                            "artifact": out_path,
                            "write_backend": "langgraph-obsidian",
                            "updated_at": now_utc(),
                            "error": None,
                            "decisions": pre,
                        }
                    )
                    promoted += 1
                else:
                    fail_rel = f"Raw/_machine/failures/{slugify_title(path.stem)}.md"
                    # best-effort failure note via agent already maybe; mark failed
                    item.update(
                        {
                            "status": "failed",
                            "sha1": digest,
                            "family": family,
                            "artifact": fail_rel if note_exists(fail_rel) else out_path,
                            "write_backend": "langgraph-obsidian",
                            "updated_at": now_utc(),
                            "error": result.get("error") or "verify failed",
                        }
                    )
                    failed += 1
                    logging.error("Intake failed %s: %s", rel, item["error"])
                logging.info(
                    "Intake %s -> %s family=%s verified=%s thoughts=%s",
                    rel,
                    out_path,
                    family,
                    verified,
                    result.get("thoughtHistoryLength"),
                )
            except Exception as exc:  # noqa: BLE001
                item.update(
                    {
                        "status": "failed",
                        "sha1": digest,
                        "updated_at": now_utc(),
                        "error": str(exc),
                        "write_backend": "langgraph-obsidian",
                    }
                )
                failed += 1
                logging.exception("Intake exception %s: %s", rel, exc)
            save_state(vault, state)
            if pause_ms:
                time.sleep(pause_ms / 1000.0)

        write_last_run(
            vault,
            "\n".join(
                [
                    "# last-run",
                    "",
                    f"- at: `{now_utc()}`",
                    f"- backend: `langgraph-obsidian`",
                    f"- processed: `{len(sources)}`",
                    f"- promoted: `{promoted}`",
                    f"- review: `{reviewed}`",
                    f"- failed: `{failed}`",
                    "",
                ]
            ),
        )
        state = load_state(vault)
        if not loop:
            return state.get("stats") or {}
        logging.info("intake loop sleep %ss", sleep_seconds)
        time.sleep(sleep_seconds)
