"""Insert wikilinks to existing wiki cards without rewriting the sentence."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable

from ..pidlock import PidLock
from ..tools import tool_obsidian_put
from .wiki import KIND_DIRS, load_state
from .wiki_search import BRAIN_FAMILIES, iter_brain_files, writer_is_running

MASK_RE = re.compile(
    r"```.*?```|`[^`\n]+`|\[\[[^\]]+\]\]|\[[^\]]+\]\([^)]+\)|https?://\S+",
    re.DOTALL,
)
AMBIGUOUS = {
    "api",
    "sql",
    "rag",
    "mcp",
    "llm",
    "cli",
    "bi",
    "etl",
    "elt",
    "sso",
    "jwt",
    "http",
    "ci",
    "cd",
}

# Never auto-link these — too common / code tokens; they shred the graph into noise.
LINK_STOPWORDS = {
    "select",
    "from",
    "where",
    "join",
    "json",
    "csv",
    "png",
    "zip",
    "ram",
    "ide",
    "mvp",
    "dqc",
    "red",
    "alt",
    "git",
    "gpu",
    "smb",
    "desktop",
    "python",
    "linux",
    "vault",
    "ideas",
    "home",
    "matrix",
    "docker",
    "excel",
    "oracle",
    "redis",
    "react",
    "markdown",
    "sqlite",
    "github",
    "http",
    "https",
    "null",
    "true",
    "false",
    "data",
    "file",
    "files",
    "page",
    "note",
    "notes",
    "test",
    "tests",
    "app",
    "apps",
    "mode",
    "tool",
    "tools",
    "option",
    "stack",
    "layer",
    "noise",
}

# Short primary titles we DO want linked when they are real wiki atoms.
ALLOW_SHORT = {
    "jdbc",
    "rls",
    "etl",
    "elt",
    "olap",
    "oltp",
    "dbt",
    "k8s",
    "grpc",
    "jwt",
    "sso",
    "rag",
    "mcp",
    "llm",
    "sdk",
    "cli",
    "api",
    "bi",
}


def link_state_path(vault: Path) -> Path:
    return vault / "Wiki" / "_machine" / "link-state.json"


def link_lock_path(vault: Path) -> Path:
    return vault / "Wiki" / "_machine" / "wiki-link.pid"


def _sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def load_link_state(vault: Path) -> dict[str, Any]:
    path = link_state_path(vault)
    if not path.exists():
        return {"version": 1, "items": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def save_link_state(vault: Path, state: dict[str, Any]) -> None:
    path = link_state_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def is_ambiguous(name: str) -> bool:
    """Ultra-generic tokens that need model confirm when used as aliases."""
    token = name.strip()
    low = token.casefold()
    if low in AMBIGUOUS:
        return True
    # Very short lowercase noise ("bi", "cd") — not a primary wiki title shape
    if len(token) <= 2:
        return True
    return False


def should_auto_link(entry: dict[str, Any]) -> bool:
    """Primary titles link; stopwords / tiny junk never auto-link."""
    name = str(entry.get("name") or "").strip()
    low = name.casefold()
    if not name or low in LINK_STOPWORDS:
        return False
    if entry.get("alias") and (is_ambiguous(name) or len(name) <= 4):
        return False
    if len(name) <= 4 and low not in ALLOW_SHORT and not entry.get("alias"):
        # Allow JDBC/RLS via ALLOW_SHORT; skip random 2–4 letter cards (PNG, IDE…)
        return False
    return True


def index_fingerprint(index: list[dict[str, Any]]) -> str:
    """Fingerprint of linkable titles so files are re-scanned when Wiki grows."""
    payload = "|".join(sorted({str(e.get("name") or "").casefold() for e in index}))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:20]


def _wiki_source_map(vault: Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for item in (load_state(vault).get("items") or {}).values():
        page = str(item.get("page_path") or "")
        if not page.startswith("Wiki/"):
            continue
        out[page] = [str(p) for p in (item.get("source_paths") or [])[:12]]
    return out


def _source_paths_for_page(wiki_sources: dict[str, list[str]], page: str) -> list[str]:
    return list(wiki_sources.get(page) or [])


def _ensure_source_wikilinks(text: str, source_paths: list[str]) -> tuple[str, list[str]]:
    """Make sure vault sources are real [[wikilinks]] so the graph connects."""
    added: list[str] = []
    if not source_paths:
        return text, added
    out = text
    for raw in source_paths:
        rel = raw.replace("\\", "/").lstrip("/")
        if not rel or rel.startswith("Wiki/_"):
            continue
        target = rel[:-3] if rel.endswith(".md") else rel
        if f"[[{target}]]" in out or f"[[{target}|" in out or f"[[{rel}]]" in out:
            continue
        # Prefer inserting under ### Vault when present
        bullet = f"- [[{target}]]"
        marker = "### Vault"
        if marker in out:
            idx = out.find(marker) + len(marker)
            out = out[:idx] + "\n" + bullet + out[idx:]
        else:
            out = out.rstrip() + f"\n\n## Связанные заметки\n{bullet}\n"
        added.append(target)
    return out, added


def _page_stem(page: str) -> str:
    name = page.rsplit("/", 1)[-1]
    return name[:-3] if name.endswith(".md") else name


def wiki_index(vault: Path, state: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    by_name: dict[str, dict[str, Any]] = {}
    wiki_state = state if state is not None else load_state(vault)
    for item in (wiki_state.get("items") or {}).values():
        if item.get("status") != "written":
            continue
        page = str(item.get("page_path") or "")
        if not page.startswith("Wiki/"):
            continue
        names = [str(item.get("name") or "")]
        names.extend(str(a) for a in (item.get("aliases") or []))
        stem = _page_stem(page)
        for name in names:
            cleaned = name.strip()
            if len(cleaned) < 3:
                continue
            by_name.setdefault(
                cleaned.casefold(),
                {"name": cleaned, "page": page, "alias": cleaned.casefold() != stem.casefold()},
            )
    for kind_dir in KIND_DIRS.values():
        root = vault / "Wiki" / kind_dir
        if not root.exists():
            continue
        for path in root.glob("*.md"):
            if path.name.startswith("_"):
                continue
            rel = path.relative_to(vault).as_posix()
            by_name.setdefault(path.stem.casefold(), {"name": path.stem, "page": rel, "alias": False})
    rows = list(by_name.values())
    rows.sort(key=lambda row: len(row["name"]), reverse=True)
    return rows


def _plain_pieces(text: str) -> list[tuple[str, bool]]:
    pieces: list[tuple[str, bool]] = []
    cursor = 0
    for match in MASK_RE.finditer(text):
        if match.start() > cursor:
            pieces.append((text[cursor : match.start()], True))
        pieces.append((match.group(0), False))
        cursor = match.end()
    if cursor < len(text):
        pieces.append((text[cursor:], True))
    return pieces


def link_markdown(
    text: str,
    index: list[dict[str, Any]],
    *,
    confirm: Callable[[str, str], bool] | None = None,
) -> tuple[str, list[str]]:
    """Link the first plain-text hit of each term. confirm is required for short aliases."""
    used: set[str] = set()
    linked: list[str] = []
    current = text
    # Cheap prefilter: only try titles that appear as substrings in this note.
    hay = text.casefold()
    narrowed = [entry for entry in index if str(entry.get("name") or "").casefold() in hay]
    for entry in narrowed:
        name = entry["name"]
        key = name.casefold()
        if key in used:
            continue
        used.add(key)
        if not should_auto_link(entry) and not (
            entry.get("alias") and confirm is not None
        ):
            # stopwords / tiny junk: only aliases with model confirm may pass
            if not entry.get("alias"):
                continue
            if confirm is None:
                continue
        pattern = re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])", re.IGNORECASE)
        pieces = _plain_pieces(current)
        for i, (chunk, editable) in enumerate(pieces):
            if not editable:
                continue
            match = pattern.search(chunk)
            if not match:
                continue
            window = chunk[max(0, match.start() - 80) : match.end() + 80]
            # Primary wiki title (exact card name) links when should_auto_link.
            # Aliases and ultra-generic tokens need confirm.
            if entry.get("alias") or is_ambiguous(name) or not should_auto_link(entry):
                if confirm is None or not confirm(name, window):
                    break
            shown = match.group(0)
            page = entry["page"][:-3] if entry["page"].endswith(".md") else entry["page"]
            replacement = f"[[{page}|{shown}]]"
            pieces[i] = (chunk[: match.start()] + replacement + chunk[match.end() :], True)
            current = "".join(part for part, _ in pieces)
            linked.append(name)
            break
    return current, linked


def _select_files(
    vault: Path,
    rel: str | None,
    max_files: int,
    *,
    include_wiki_pages: bool = False,
) -> list[Path]:
    files = [path for path in iter_brain_files(vault) if path.relative_to(vault).parts[0] in BRAIN_FAMILIES]
    if include_wiki_pages:
        for kind_dir in KIND_DIRS.values():
            root = vault / "Wiki" / kind_dir
            if not root.exists():
                continue
            files.extend(sorted(p for p in root.glob("*.md") if not p.name.startswith("_")))
    if rel:
        wanted = rel.replace("\\", "/").lstrip("/")
        files = [path for path in files if path.relative_to(vault).as_posix() == wanted]
        if not files:
            direct = vault / wanted
            if direct.is_file():
                files = [direct]
            elif direct.is_dir():
                files = sorted(p for p in direct.rglob("*.md") if p.is_file())
            else:
                logging.warning("wiki-link missing --rel skip %s", wanted)
                return []

    files = [p for p in files if p.is_file()]
    if max_files > 0:
        files = files[:max_files]
    return files


def run_wiki_link(
    vault: Path,
    *,
    rel: str | None = None,
    max_files: int = 1,
    allow_model: bool = False,
    include_wiki_pages: bool = True,
) -> dict[str, Any]:
    if allow_model and writer_is_running(vault):
        raise RuntimeError("wiki-write is running; refusing model confirmation for short wiki aliases")
    confirm = None
    if allow_model:
        confirm = _model_confirm()
    lock = PidLock(link_lock_path(vault))
    lock.acquire()
    try:
        index = wiki_index(vault)
        index_fp = index_fingerprint(index)
        state = load_link_state(vault)
        items = state.setdefault("items", {})
        state["index_fp"] = index_fp
        # Precompute page -> source_paths once (for wiki backlinks).
        wiki_sources = _wiki_source_map(vault)
        changed = 0
        scanned = 0
        linked_names: list[str] = []
        for path in _select_files(vault, rel, max_files, include_wiki_pages=include_wiki_pages):
            if not path.is_file():
                logging.warning("wiki-link skip non-file %s", path)
                continue
            source_rel = path.relative_to(vault).as_posix()
            if source_rel.startswith("Важно/"):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                logging.warning("wiki-link skip read %s: %s", source_rel, exc)
                continue
            digest = _sha1(text)
            prev = items.get(source_rel) or {}
            # Re-scan when Wiki catalog grew even if note body is unchanged.
            if prev.get("sha1") == digest and prev.get("index_fp") == index_fp:
                logging.info("wiki-link skip unchanged %s", source_rel)
                continue
            # When linking a wiki card, do not link the card to itself.
            local_index = index
            if source_rel.startswith("Wiki/"):
                local_index = [
                    entry
                    for entry in index
                    if str(entry.get("page") or "") != source_rel
                    and str(entry.get("name") or "").casefold() != path.stem.casefold()
                ]
            updated, names = link_markdown(text, local_index, confirm=confirm)
            # Wiki cards: also wikilink back to source notes that staged them.
            if source_rel.startswith("Wiki/"):
                src_paths = _source_paths_for_page(wiki_sources, source_rel)
                updated, back = _ensure_source_wikilinks(updated, src_paths)
                names = list(names) + back
            scanned += 1
            if updated != text:
                try:
                    result = tool_obsidian_put(
                        source_rel, updated if updated.endswith("\n") else updated + "\n"
                    )
                    if "http=2" not in result:
                        logging.warning("wiki-link put failed %s: %s", source_rel, result)
                        items[source_rel] = {
                            "sha1": digest,
                            "index_fp": index_fp,
                            "linked": [],
                            "status": "put_failed",
                            "error": result[:300],
                        }
                        if scanned % 10 == 0:
                            save_link_state(vault, state)
                        continue
                except Exception as exc:  # noqa: BLE001
                    logging.warning("wiki-link put exception %s: %s", source_rel, exc)
                    items[source_rel] = {
                        "sha1": digest,
                        "index_fp": index_fp,
                        "linked": [],
                        "status": "put_failed",
                        "error": str(exc)[:300],
                    }
                    if scanned % 10 == 0:
                        save_link_state(vault, state)
                    continue
                written = vault / source_rel
                if written.exists():
                    updated = written.read_text(encoding="utf-8", errors="replace")
                changed += 1
                linked_names.extend(names)
            items[source_rel] = {
                "sha1": _sha1(updated),
                "index_fp": index_fp,
                "linked": names,
                "status": "linked" if names else "unchanged",
            }
            logging.info("wiki-link %s terms=%s", source_rel, names)
            # Persist often — full vault passes used to die mid-Raw and lose state.
            if scanned % 5 == 0 or names:
                save_link_state(vault, state)
        save_link_state(vault, state)
        return {"changed": changed, "scanned": scanned, "linked": linked_names, "index_fp": index_fp}
    finally:
        lock.release()


def _model_confirm() -> Callable[[str, str], bool]:
    from langchain_core.messages import HumanMessage, SystemMessage
    from ..llm import make_chat_openai

    from .. import config

    llm = make_chat_openai(config.default_model(), temperature=0, max_tokens=80)

    def confirm(name: str, sentence: str) -> bool:
        resp = llm.invoke(
            [
                SystemMessage(content="Ответь JSON {\"link\": true} только если слово в этой фразе — тот самый термин вики, а не случайный омоним."),
                HumanMessage(content=f"term={name}\nфраза:\n{sentence}"),
            ]
        )
        answer = resp.content if isinstance(resp.content, str) else str(resp.content)
        try:
            data = json.loads(answer)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", answer, re.DOTALL)
            if not match:
                return False
            data = json.loads(match.group(0))
        return bool(data.get("link"))

    return confirm
