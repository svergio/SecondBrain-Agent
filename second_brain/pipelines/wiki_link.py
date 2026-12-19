"""Insert wikilinks to existing wiki cards without rewriting the sentence."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable

from ..obsidian_format import parse_wikilink, strip_frontmatter
from ..pidlock import PidLock
from ..thought_schema import agent_status_hits, placeholder_count
from ..tools import tool_obsidian_put
from .wiki import KIND_DIRS, load_state, normalize_key, save_state, write_wiki_home
from .wiki_search import brain_families, iter_brain_files, writer_is_running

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
    allow = set(brain_families())
    files = [path for path in iter_brain_files(vault) if path.relative_to(vault).parts[0] in allow]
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


def _normalize_vault_rel(raw: str) -> str:
    rel = (raw or "").replace("\\", "/").strip().lstrip("/")
    if rel.endswith(".md"):
        return rel
    if not rel:
        return ""
    return rel


def _wikilink_targets(text: str) -> list[str]:
    out: list[str] = []
    for inner in re.findall(r"\[\[([^\]]+)\]\]", text or ""):
        target, _alias, _heading = parse_wikilink(inner)
        t = _normalize_vault_rel(target)
        if t and t not in out:
            out.append(t if t.endswith(".md") else f"{t}.md")
    return out


def _frontmatter_sources(body: str) -> list[str]:
    m = re.match(r"\A---\s*\n(.*?)\n---\s*\n", body or "", re.DOTALL)
    if not m or "sources:" not in m.group(1):
        return []
    block = m.group(1).split("sources:", 1)[1]
    next_key = re.search(r"(?m)^[a-z_]+:\s*", block)
    if next_key:
        block = block[: next_key.start()]
    out: list[str] = []
    for line in block.splitlines():
        s = line.strip()
        if not s.startswith("-"):
            continue
        val = s[1:].strip().strip('"').strip("'")
        if val.startswith("[[") and val.endswith("]]"):
            target, _a, _h = parse_wikilink(val[2:-2])
            val = target
        rel = _normalize_vault_rel(val)
        if rel:
            if not rel.endswith(".md"):
                rel = f"{rel}.md"
            if rel not in out:
                out.append(rel)
    return out


def _vault_section_sources(body: str) -> list[str]:
    plain = strip_frontmatter(body or "")
    if "### Vault" not in plain:
        return []
    chunk = plain.split("### Vault", 1)[1]
    chunk = re.split(r"\n###\s+|\n##\s+", chunk, maxsplit=1)[0]
    return _wikilink_targets(chunk)


def _resolve_note_path(vault: Path, rel: str) -> Path | None:
    r = _normalize_vault_rel(rel)
    if not r:
        return None
    candidates = [vault / r]
    if not r.endswith(".md"):
        candidates.append(vault / f"{r}.md")
    stem = r[:-3] if r.endswith(".md") else r
    # Obsidian often omits folders for unique stems — scan once as fallback.
    for c in candidates:
        if c.is_file():
            return c
    hit = None
    for md in vault.rglob(f"{Path(stem).name}.md"):
        if "/_machine/" in f"/{md.as_posix()}/" or "Важно" in md.parts:
            continue
        try:
            hit = md
            break
        except Exception:  # noqa: BLE001
            continue
    return hit


def collect_vault_links(vault: Path, path: str) -> dict[str, Any]:
    """Outgoing wikilinks, backlinks, and source_notes chain for a vault note."""
    rel = _normalize_vault_rel(path)
    note = _resolve_note_path(vault, rel)
    if note is None or not note.is_file():
        return {"ok": False, "error": f"not_found:{rel}", "path": rel}
    try:
        rel = note.relative_to(vault).as_posix()
    except ValueError:
        return {"ok": False, "error": f"outside_vault:{path}", "path": path}
    try:
        body = note.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"ok": False, "error": str(exc), "path": rel}

    plain = strip_frontmatter(body)
    stem = note.stem
    aliases: list[str] = []
    fm = re.match(r"\A---\s*\n(.*?)\n---\s*\n", body, re.DOTALL)
    if fm and "aliases:" in fm.group(1):
        ab = fm.group(1).split("aliases:", 1)[1]
        nk = re.search(r"(?m)^[a-z_]+:\s*", ab)
        if nk:
            ab = ab[: nk.start()]
        for line in ab.splitlines():
            s = line.strip()
            if s.startswith("-"):
                aliases.append(s[1:].strip().strip('"').strip("'"))

    source_paths = _frontmatter_sources(body) + _vault_section_sources(body)
    # de-dupe preserve order
    seen_src: set[str] = set()
    source_notes: list[dict[str, Any]] = []
    for sp in source_paths:
        if sp in seen_src or sp == rel:
            continue
        seen_src.add(sp)
        deeper: list[str] = []
        spath = _resolve_note_path(vault, sp)
        exists = bool(spath and spath.is_file())
        if exists and spath is not None:
            try:
                sbody = spath.read_text(encoding="utf-8", errors="replace")
                deeper = [
                    d
                    for d in _frontmatter_sources(sbody)
                    if d.startswith("Экспорты чатов/") or d.startswith("Raw/")
                ][:8]
            except OSError:
                deeper = []
        source_notes.append(
            {
                "path": sp,
                "exists": exists,
                "chat_exports": deeper,
            }
        )

    outgoing_raw = _wikilink_targets(plain)
    wiki_pages: list[str] = []
    family_notes: list[str] = []
    missing: list[str] = []
    for t in outgoing_raw:
        if t == rel:
            continue
        resolved = _resolve_note_path(vault, t)
        if resolved is None:
            missing.append(t)
            continue
        try:
            t_rel = resolved.relative_to(vault).as_posix()
        except ValueError:
            missing.append(t)
            continue
        if t_rel.startswith("Wiki/"):
            wiki_pages.append(t_rel)
        else:
            family_notes.append(t_rel)

    # Backlinks: scan vault for [[rel]] / stem / aliases
    needles = {stem.casefold(), Path(rel).stem.casefold()}
    for a in aliases:
        if a.strip():
            needles.add(a.strip().casefold())
    rel_no_md = rel[:-3] if rel.endswith(".md") else rel
    needles.add(rel_no_md.casefold())
    needles.add(rel.casefold())
    backlinks: list[dict[str, str]] = []
    for md in vault.rglob("*.md"):
        if not md.is_file():
            continue
        try:
            other = md.relative_to(vault).as_posix()
        except ValueError:
            continue
        if other == rel or other.startswith("Важно/") or "/_machine/" in f"/{other}/":
            continue
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "[[" not in text:
            continue
        hit_line = ""
        for line in text.splitlines():
            if "[[" not in line:
                continue
            for inner in re.findall(r"\[\[([^\]]+)\]\]", line):
                target, alias, _h = parse_wikilink(inner)
                t_norm = _normalize_vault_rel(target)
                t_cf = t_norm.casefold()
                if t_cf.endswith(".md"):
                    t_cf = t_cf[:-3]
                leaf = Path(t_cf).name
                if (
                    t_cf == rel_no_md.casefold()
                    or leaf in needles
                    or (alias and alias.strip().casefold() in needles)
                ):
                    hit_line = line.strip()[:200]
                    break
            if hit_line:
                break
        if hit_line:
            backlinks.append({"path": other, "snippet": hit_line})
            if len(backlinks) >= 40:
                break

    return {
        "ok": True,
        "path": rel,
        "source_notes": source_notes,
        "outgoing_links": {
            "wiki_pages": wiki_pages[:40],
            "family_notes": family_notes[:40],
            "missing": missing[:20],
        },
        "backlinks": backlinks,
    }


_LIST_MARKER_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_BACKTICK_PATH_RE = re.compile(r"`[^`]*\.md`")


def _clean_context(line: str) -> str:
    text = _BACKTICK_PATH_RE.sub("", line.strip())
    while True:
        stripped = _LIST_MARKER_RE.sub("", text.strip())
        if stripped == text.strip():
            break
        text = stripped
    return re.sub(r"\s+", " ", text).strip(" :;,-")


def _context_snippet_for_wiki(note_body: str, wiki_name: str) -> str:
    plain = strip_frontmatter(note_body or "")
    low = wiki_name.casefold()
    for line in plain.splitlines():
        if low in line.casefold() and not line.strip().startswith("#"):
            snip = _clean_context(line)
            if len(snip) > 20:
                return snip[:180]
    m = re.search(r"(?m)^>\s*\[!abstract\][^\n]*\n>\s*(.+)$", plain)
    if m:
        return _clean_context(m.group(1))[:180]
    for line in plain.splitlines():
        if line.strip().startswith("- "):
            snip = _clean_context(line)
            if len(snip) > 20:
                return snip[:180]
    return ""


def _is_draft(note_body: str) -> bool:
    fm = re.match(r"\A---\s*\n(.*?)\n---", note_body or "", re.DOTALL)
    return bool(fm and re.search(r'(?m)^status:\s*"?draft"?\s*$', fm.group(1)))


def _patch_wiki_sources_and_context(
    page_body: str,
    *,
    note_rel: str,
    context: str,
) -> str:
    """Deterministically append note_rel to sources/### Vault and context bullet."""
    note_target = note_rel[:-3] if note_rel.endswith(".md") else note_rel
    body = page_body or ""
    # frontmatter sources
    fm = re.match(r"\A(---\s*\n)(.*?)(\n---\s*\n+)", body, re.DOTALL)
    if fm:
        head, mid, tail = fm.group(1), fm.group(2), fm.group(3)
        already = note_rel in mid or note_target in mid or f"[[{note_target}]]" in mid
        if "sources:" in mid and not already:
            # append under sources list
            src_idx = mid.find("sources:")
            after = mid[src_idx + len("sources:") :]
            insert_at = src_idx + len("sources:")
            # find end of sources block
            nk = re.search(r"(?m)^[a-z_]+:\s*", after)
            block_end = nk.start() if nk else len(after)
            insert_pos = insert_at + block_end
            mid = mid[:insert_pos] + f'\n  - "[[{note_target}]]"' + mid[insert_pos:]
        elif "sources:" not in mid:
            mid = mid.rstrip() + f'\nsources:\n  - "[[{note_target}]]"\n'
        body = head + mid + tail + body[fm.end() :]

    # ### Vault bullet
    if f"[[{note_target}]]" not in body and f"`{note_rel}`" not in body:
        bullet = f"- [[{note_target}]]"
        if "### Vault" in body:
            idx = body.find("### Vault") + len("### Vault")
            body = body[:idx] + "\n" + bullet + body[idx:]
        else:
            if "## Источники" in body:
                idx = body.find("## Источники") + len("## Источники")
                body = body[:idx] + "\n\n### Vault\n" + bullet + "\n" + body[idx:]
            else:
                body = body.rstrip() + f"\n\n## Источники\n\n### Vault\n{bullet}\n"

    # context under ## Зачем встречается во втором мозге
    section = "## Зачем встречается во втором мозге"
    if context:
        ctx_bullet = f"- Из [[{note_target}]]: {context}"
        if section in body:
            sec = body.split(section, 1)[1]
            sec_body = re.split(r"\n##\s+", sec, maxsplit=1)[0]
            if note_target not in sec_body:
                idx = body.find(section) + len(section)
                body = body[:idx] + "\n\n" + ctx_bullet + body[idx:]
        elif "## Источники" in body:
            idx = body.find("## Источники")
            body = body[:idx] + f"{section}\n\n{ctx_bullet}\n\n" + body[idx:]
        else:
            body = body.rstrip() + f"\n\n{section}\n\n{ctx_bullet}\n"

    return body if body.endswith("\n") else body + "\n"


def incremental_update_wiki_from_note(
    vault: Path,
    note_rel: str,
    note_body: str,
) -> dict[str, Any]:
    """Light patch: append family note into matched Wiki pages' sources + context."""
    rel = _normalize_vault_rel(note_rel)
    if not rel or rel.startswith("Wiki/"):
        return {"ok": True, "updated": [], "skipped": "wiki_or_empty"}
    if placeholder_count(note_body) or agent_status_hits(note_body) or _is_draft(note_body):
        return {"ok": True, "updated": [], "skipped": "draft_or_placeholder"}
    index = wiki_index(vault)
    if not index:
        return {"ok": True, "updated": [], "skipped": "no_wiki"}
    # Match pages linked in body or mentioned by title
    hay = (note_body or "").casefold()
    matched: list[dict[str, Any]] = []
    seen_pages: set[str] = set()
    for target in _wikilink_targets(note_body or ""):
        if not target.startswith("Wiki/"):
            continue
        page = target if target.endswith(".md") else f"{target}.md"
        if page in seen_pages:
            continue
        seen_pages.add(page)
        matched.append({"name": Path(page).stem, "page": page})
    for entry in index:
        name = str(entry.get("name") or "")
        page = str(entry.get("page") or "")
        if not page or page in seen_pages:
            continue
        if name and name.casefold() in hay:
            seen_pages.add(page)
            matched.append({"name": name, "page": page})

    wiki_state = load_state(vault)
    items = wiki_state.setdefault("items", {})
    updated: list[str] = []
    for entry in matched:
        page = entry["page"]
        path = vault / page
        if not path.is_file():
            continue
        try:
            old = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        context = _context_snippet_for_wiki(note_body, str(entry.get("name") or Path(page).stem))
        new = _patch_wiki_sources_and_context(old, note_rel=rel, context=context)
        if new != old:
            tool_obsidian_put(page, new)
            updated.append(page)
        # state source_paths
        key = normalize_key(str(entry.get("name") or Path(page).stem))
        item = None
        for k, v in items.items():
            if str(v.get("page_path") or "") == page or k == key:
                item = v
                break
        if item is None:
            item = items.setdefault(
                key,
                {
                    "id": key,
                    "name": entry.get("name") or Path(page).stem,
                    "status": "written",
                    "page_path": page,
                    "source_paths": [],
                },
            )
        srcs = [str(s) for s in (item.get("source_paths") or [])]
        if rel not in srcs:
            srcs.append(rel)
            item["source_paths"] = srcs[:24]
            item["status"] = item.get("status") or "written"
            item["page_path"] = page

    if updated or matched:
        save_state(vault, wiki_state)
        try:
            write_wiki_home(vault, wiki_state)
        except Exception as exc:  # noqa: BLE001
            logging.warning("incremental wiki home refresh: %s", exc)
    return {"ok": True, "updated": updated, "matched": [m["page"] for m in matched]}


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
        patched_wiki: list[str] = []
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
            if names and not source_rel.startswith("Wiki/"):
                try:
                    patch = incremental_update_wiki_from_note(vault, source_rel, updated)
                    patched_wiki.extend(patch.get("updated") or [])
                except Exception as exc:  # noqa: BLE001
                    logging.warning("wiki-link incremental patch %s: %s", source_rel, exc)
            # Persist often — full vault passes used to die mid-Raw and lose state.
            if scanned % 5 == 0 or names:
                save_link_state(vault, state)
        save_link_state(vault, state)
        if patched_wiki:
            try:
                write_wiki_home(vault, load_state(vault))
            except Exception as exc:  # noqa: BLE001
                logging.warning("wiki-link home refresh: %s", exc)
        return {
            "changed": changed,
            "scanned": scanned,
            "linked": linked_names,
            "index_fp": index_fp,
            "wiki_patched": patched_wiki,
        }
    finally:
        lock.release()


def _model_confirm() -> Callable[[str, str], bool]:
    from langchain_core.messages import HumanMessage, SystemMessage
    from ..llm import make_chat_openai

    from .. import config

    llm = make_chat_openai(config.default_model(), temperature=0, max_tokens=80)

    def confirm(name: str, sentence: str) -> bool:
        from ..llm import extract_message_text

        resp = llm.invoke(
            [
                SystemMessage(content="Ответь JSON {\"link\": true} только если слово в этой фразе — тот самый термин вики, а не случайный омоним."),
                HumanMessage(content=f"term={name}\nфраза:\n{sentence}"),
            ]
        )
        answer = extract_message_text(resp, record_usage=False)
        try:
            data = json.loads(answer)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", answer, re.DOTALL)
            if not match:
                return False
            data = json.loads(match.group(0))
        return bool(data.get("link"))

    return confirm
