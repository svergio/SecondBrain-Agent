from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .wiki_junk import is_junk_wiki_path

FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n+", re.DOTALL)
# Model sometimes emits `# Title` then a second `---` YAML block; strip that too.
EMBEDDED_FM_RE = re.compile(
    r"(?ms)\A((?:#\s+[^\n]+\n+)+)---\s*\n(.*?)\n---\s*\n+",
)
H1_LINE_RE = re.compile(r"(?m)^#\s+(.+)$")
WIKILINK_FIND_RE = re.compile(r"(?<!!)\[\[([^\]]+)\]\]")
ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/-])(?:/Users/[^\s\]\|<>\"')]+|/home/[^\s\]\|<>\"')]+)"
)
SESSION_URL_RE = re.compile(
    r"https?://(?:claude\.ai/chat|chatgpt\.com/c|chat\.openai\.com/c|gemini\.google\.com/app)/[^\s\)\]>\"']+",
    re.IGNORECASE,
)
EMPTY_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(\s*\)")
EMPTY_LABEL_MD_LINK_RE = re.compile(r"\[\s*\]\(([^)]+)\)")
VAULT_TYPO_RE = re.compile(r"\bBibloiteka\b", re.IGNORECASE)
DOUBLE_ESC_PIPE_RE = re.compile(r"\[\[([^\]|]+)\\{2,}\|([^\]]+)\]\]")


def today_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def _dedupe_leading_h1(body: str) -> str:
    """Keep a single leading `# Title` when the model repeated it after FM strip."""
    text = (body or "").lstrip("\n")
    lines = text.splitlines()
    if not lines:
        return text
    first = lines[0].strip()
    if not first.startswith("# ") or first.startswith("##"):
        return text
    title = first[2:].strip().casefold()
    i = 1
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines) and lines[i].strip().startswith("# ") and not lines[i].strip().startswith("##"):
        if lines[i].strip()[2:].strip().casefold() == title:
            rest = lines[i + 1 :]
            return first + ("\n" + "\n".join(rest) if rest else "") + ("\n" if text.endswith("\n") else "")
    return text


def strip_frontmatter(text: str) -> str:
    body = (text or "").lstrip("\ufeff")
    m = FRONTMATTER_RE.match(body)
    if m:
        body = body[m.end() :].lstrip("\n")
    emb = EMBEDDED_FM_RE.match(body)
    if emb:
        yaml_blob = emb.group(2) or ""
        # Only strip when it looks like real frontmatter (title/type/tags), not an HR.
        if re.search(r"(?m)^(title|type|tags|aliases|sources)\s*:", yaml_blob):
            body = (emb.group(1) or "") + body[emb.end() :]
            body = body.lstrip("\n")
    return _dedupe_leading_h1(body)


def h1_lines(body: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    in_fence = False
    for i, ln in enumerate((body or "").splitlines()):
        s = ln.strip()
        if s.startswith("```"):
            in_fence = not in_fence
        elif not in_fence and re.match(r"^#\s+\S", s):
            out.append((i, s))
    return out


def keep_last_document(text: str) -> str:
    # Models sometimes write the whole note, then write it again; the last copy is the finished one.
    heads = h1_lines(text)
    if not heads:
        return text
    repeats = [i for i, s in heads if s == heads[0][1]]
    if len(repeats) < 2:
        return text
    m = FRONTMATTER_RE.match((text or "").lstrip("\ufeff"))
    lead = m.group(0) if m else ""
    return lead + "\n".join(text.splitlines()[repeats[-1] :]) + ("\n" if text.endswith("\n") else "")


def drop_repeated_list_items(text: str) -> str:
    # Quantized writers can loop on a link list until the token limit; short items like "- ok" may repeat legitimately.
    seen: set[str] = set()
    out: list[str] = []
    in_fence = False
    for ln in (text or "").splitlines(keepends=True):
        s = ln.strip()
        if s.startswith("```"):
            in_fence = not in_fence
        elif not in_fence and s.startswith(("- ", "* ")) and len(s) >= 20:
            if s in seen:
                continue
            seen.add(s)
        out.append(ln)
    return "".join(out)


def has_frontmatter(text: str) -> bool:
    return bool(FRONTMATTER_RE.match((text or "").lstrip("\ufeff")))


def extract_h1_title(text: str, fallback: str = "Note") -> str:
    body = strip_frontmatter(text)
    m = H1_LINE_RE.search(body)
    if m:
        return m.group(1).strip()
    return fallback


def parse_wikilink(inner: str) -> tuple[str, str, str]:
    """Parse wikilink inner text → (target, alias, heading). Honors \\| alias escape."""
    raw = (inner or "").strip()
    if not raw:
        return "", "", ""
    heading = ""
    alias = ""
    esc = raw.find(r"\|")
    bare = -1
    i = 0
    while i < len(raw):
        if raw[i] == "|" and (i == 0 or raw[i - 1] != "\\"):
            bare = i
            break
        i += 1
    if esc >= 0 and (bare < 0 or esc < bare):
        target_part = raw[:esc]
        alias = raw[esc + 2 :]
    elif bare >= 0:
        target_part = raw[:bare]
        alias = raw[bare + 1 :]
    else:
        target_part = raw
    if "#" in target_part:
        target, heading = target_part.split("#", 1)
    else:
        target = target_part
    target = target.strip().rstrip("\\").replace("\\/", "/")
    if target.endswith(".md"):
        target = target[:-3]
    return target.strip(), alias.strip(), heading.strip()


def _yaml_quote(value: str) -> str:
    s = str(value or "").strip().replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def _sanitize_tag(tag: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-zА-Яа-яЁё_/-]+", "-", (tag or "").strip().lower()).strip("-/")
    if not cleaned or cleaned.isdigit():
        return ""
    return cleaned


def escape_table_wikilinks(text: str) -> str:
    out_lines: list[str] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|") and "[[" in line:
            line = re.sub(
                r"\[\[([^\]|\\]+)\|([^\]]+)\]\]",
                r"[[\1\|\2]]",
                line,
            )
        out_lines.append(line)
    return "\n".join(out_lines) + ("\n" if (text or "").endswith("\n") else "")


def sanitize_obsidian_note(text: str, *, note_rel: str = "", vault_root: str = "") -> str:
    """Post-write cleanup aligned with obsidian-markdown skill."""
    body = text or ""
    body = DOUBLE_ESC_PIPE_RE.sub(r"[[\1\|\2]]", body)
    body = escape_table_wikilinks(body)
    body = EMPTY_MD_LINK_RE.sub(r"\1", body)
    body = EMPTY_LABEL_MD_LINK_RE.sub(r"\1", body)
    body = SESSION_URL_RE.sub("", body)
    body = VAULT_TYPO_RE.sub("Библиотека", body)

    vault = (vault_root or "").rstrip("/")
    if vault:

        def _abs_to_rel(m: re.Match[str]) -> str:
            path = m.group(0)
            if path.startswith(vault + "/"):
                return path[len(vault) + 1 :]
            if path == vault:
                return ""
            return ""

        body = ABS_PATH_RE.sub(_abs_to_rel, body)
    else:
        body = ABS_PATH_RE.sub("", body)

    def _rewrite_wiki(m: re.Match[str]) -> str:
        target, alias, heading = parse_wikilink(m.group(1))
        t_norm = target.replace("\\", "/").strip("/")
        if t_norm.endswith(".md"):
            t_norm = t_norm[:-3]
        if is_junk_wiki_path(t_norm):
            return alias or Path(t_norm).name
        if note_rel:
            rel = note_rel.replace("\\", "/").lstrip("/")
            if rel.endswith(".md"):
                rel = rel[:-3]
            note_leaf = Path(rel).name
            if t_norm == rel or t_norm == note_leaf or Path(t_norm).name == note_leaf:
                if heading:
                    return f"[[#{heading}]]"
                return alias or note_leaf
        inner = t_norm
        if heading:
            inner = f"{inner}#{heading}"
        if alias:
            if r"\|" in m.group(1):
                return f"[[{inner}\\|{alias}]]"
            return f"[[{inner}|{alias}]]"
        return f"[[{inner}]]"

    body = WIKILINK_FIND_RE.sub(_rewrite_wiki, body)

    body = re.sub(r"(?m)^-\s*$", "", body)
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body


EPISTEMIC_TAGS = frozenset(
    {
        "evidence",
        "conclusion",
        "definition",
        "architecture",
        "runbook",
        "comparison",
        "postmortem",
    }
)

_EPISTEMIC_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("runbook", ("## runbook", "## how to", "## steps", "## procedure", "## ходы", "## инструкция")),
    ("architecture", ("## architecture", "## design", "## system", "## архитектура", "## дизайн")),
    ("definition", ("## definition", "## glossary", "## определение", "## глоссарий")),
    ("comparison", ("## comparison", "## vs ", "## trade-off", "## сравнение")),
    ("postmortem", ("## postmortem", "## incident", "## root cause", "## постмортем")),
    ("conclusion", ("## conclusion", "## итог", "## вывод", "## tl;dr", "> [!abstract]")),
    ("evidence", ("## evidence", "## sources", "## источники", "## verified", "[e1]")),
)


def infer_epistemic_tags(text: str, *, limit: int = 2) -> list[str]:
    """Infer arXiv:2509.20187 epistemic role tags from headings/callouts."""
    body = (text or "").lower()
    found: list[str] = []
    for tag, hints in _EPISTEMIC_HINTS:
        if any(h in body for h in hints):
            found.append(tag)
        if len(found) >= max(1, limit):
            break
    return found


_PRIORITY_RE = re.compile(r"^p[0-3]$", re.IGNORECASE)
_PROVENANCE_OK = frozenset({"originated", "endorsed", "encountered", "ai-inferred"})


def normalize_priority(value: str | None) -> str | None:
    raw = (value or "").strip().lower()
    if not raw:
        return None
    if raw.startswith("priority/"):
        raw = raw.split("/", 1)[1]
    if _PRIORITY_RE.match(raw):
        return raw.lower()
    return None


def normalize_provenance(value: str | None) -> str | None:
    raw = (value or "").strip().lower().replace("_", "-")
    if raw in _PROVENANCE_OK:
        return raw
    return None


def _parse_existing_frontmatter(text: str) -> dict[str, Any]:
    """Best-effort scalar/list fields from an existing --- block for merge."""
    body = (text or "").lstrip("\ufeff")
    m = FRONTMATTER_RE.match(body)
    if not m:
        return {}
    fm = m.group(1) or ""
    out: dict[str, Any] = {}

    def _scalar(key: str) -> str:
        mm = re.search(rf'(?m)^{re.escape(key)}:\s*[\"\']?([^\"\'\n]*)[\"\']?\s*$', fm)
        return (mm.group(1).strip() if mm else "")

    for key in (
        "title",
        "family",
        "type",
        "status",
        "created",
        "updated",
        "source_date",
        "as_of",
        "source_span",
        "priority",
        "provenance",
    ):
        val = _scalar(key)
        if val:
            out[key] = val

    def _list_block(key: str) -> list[str]:
        block = re.search(rf"(?ms)^{re.escape(key)}:\s*\n((?:[ \t]*-[ \t].+\n?)*)", fm)
        if not block:
            return []
        items: list[str] = []
        for line in block.group(1).splitlines():
            lm = re.match(r"^[ \t]*-[ \t]+(.+)$", line)
            if not lm:
                continue
            item = lm.group(1).strip().strip("\"'")
            if item:
                items.append(item)
        return items

    tags = _list_block("tags")
    if tags:
        out["tags"] = tags
    aliases = _list_block("aliases")
    if aliases:
        out["aliases"] = aliases
    sources = _list_block("sources")
    if sources:
        out["sources"] = sources
    return out


def ensure_frontmatter(
    text: str,
    *,
    title: str = "",
    family: str = "",
    note_type: str = "thought",
    status: str = "active",
    tags: list[str] | None = None,
    aliases: list[str] | None = None,
    sources: list[str] | None = None,
    source_date: str | None = None,
    source_span: str | None = None,
    as_of: str | None = None,
    priority: str | None = None,
    provenance: str | None = None,
    created: str | None = None,
    updated: str | None = None,
) -> str:
    raw = escape_table_wikilinks((text or "").strip())
    existing = _parse_existing_frontmatter(raw)
    body = strip_frontmatter(raw)
    resolved_title = (
        title or str(existing.get("title") or "") or extract_h1_title(body, "Note")
    ).strip()
    family = (family or str(existing.get("family") or "")).strip()
    note_type = (note_type or str(existing.get("type") or "thought") or "thought").strip()
    status = (status or str(existing.get("status") or "active") or "active").strip()
    pri = normalize_priority(priority or str(existing.get("priority") or "") or None)
    prov = normalize_provenance(provenance or str(existing.get("provenance") or "") or None)
    merged_tags = list(existing.get("tags") or [])
    if tags is not None:
        for t in tags:
            if t not in merged_tags:
                merged_tags.append(t)
    merged_aliases = list(existing.get("aliases") or [])
    if aliases is not None:
        for a in aliases:
            if a not in merged_aliases:
                merged_aliases.append(a)
    merged_sources = list(existing.get("sources") or [])
    if sources is not None:
        for s in sources:
            if s not in merged_sources:
                merged_sources.append(s)
    tag_list: list[str] = []
    for candidate in [family.lower() if family else "", note_type, *merged_tags]:
        t = _sanitize_tag(candidate)
        if t and t not in tag_list:
            tag_list.append(t)
    if pri:
        pri_tag = f"priority/{pri}"
        if pri_tag not in tag_list:
            tag_list.append(pri_tag)
    if not any(t in EPISTEMIC_TAGS for t in tag_list):
        for epi in infer_epistemic_tags(body):
            if epi not in tag_list:
                tag_list.append(epi)
    if not tag_list:
        tag_list.append("second-brain")

    today = today_iso()
    created_str = (
        created or str(existing.get("created") or "") or source_date or today
    ).strip() or today
    updated_str = (updated or today).strip() or today
    source_str = (
        source_date or str(existing.get("source_date") or "") or created_str
    ).strip() or created_str
    as_of_str = (
        as_of or str(existing.get("as_of") or "") or source_str or today
    ).strip() or today
    if source_span is None and existing.get("source_span"):
        source_span = str(existing.get("source_span"))
    aliases = merged_aliases
    sources = merged_sources

    fm_lines = [
        "---",
        f"title: {_yaml_quote(resolved_title)}",
        f"created: {created_str}",
        f"updated: {updated_str}",
        f"source_date: {source_str}",
        f"as_of: {as_of_str}",
    ]
    if source_span and str(source_span).strip():
        fm_lines.append(f"source_span: {_yaml_quote(str(source_span).strip())}")
    if pri:
        fm_lines.append(f"priority: {pri}")
    if prov:
        fm_lines.append(f"provenance: {_yaml_quote(prov)}")
    if family:
        fm_lines.append(f"family: {_yaml_quote(family)}")
    if note_type:
        fm_lines.append(f"type: {_yaml_quote(note_type)}")
    if status:
        fm_lines.append(f"status: {_yaml_quote(status)}")
    fm_lines.append("tags:")
    for t in tag_list[:10]:
        fm_lines.append(f"  - {t}")
    if aliases:
        clean_aliases = [str(a).strip() for a in aliases if str(a).strip()]
        if clean_aliases:
            fm_lines.append("aliases:")
            for a in clean_aliases[:6]:
                fm_lines.append(f"  - {_yaml_quote(a)}")
    if sources:
        clean_sources = [str(s).strip() for s in sources if str(s).strip()]
        if clean_sources:
            fm_lines.append("sources:")
            for s in clean_sources[:8]:
                link = s[:-3] if s.endswith(".md") else s
                if not link.startswith("[["):
                    link = f"[[{link}]]"
                fm_lines.append(f"  - {_yaml_quote(link)}")
    fm_lines.append("---")
    return "\n".join(fm_lines) + "\n\n" + body.strip() + "\n"


def build_second_brain_base_yaml() -> str:
    return """filters:
  and:
    - 'file.ext == "md"'
    - not:
        - 'file.inFolder("Важно")'
        - 'file.inFolder("Raw")'
        - 'file.name.startsWith("_")'

formulas:
  days_since_update: '(now() - file.mtime).days.round(0)'
  size_kb: '(file.size / 1024).round(1)'

properties:
  note.family:
    displayName: "Family"
  note.type:
    displayName: "Type"
  note.status:
    displayName: "Status"
  note.priority:
    displayName: "Priority"
  note.source_date:
    displayName: "Source Date"
  note.as_of:
    displayName: "As Of"
  note.provenance:
    displayName: "Provenance"
  formula.days_since_update:
    displayName: "Days Old"
  formula.size_kb:
    displayName: "Size (KB)"

views:
  - type: table
    name: "All Knowledge"
    limit: 100
    sort:
      - property: file.mtime
        direction: DESC
    order:
      - file.name
      - note.family
      - note.type
      - note.status
      - note.priority
      - note.source_date
      - formula.size_kb
      - formula.days_since_update

  - type: table
    name: "By Family"
    groupBy:
      property: file.folder
      direction: ASC
    sort:
      - property: file.mtime
        direction: DESC
    order:
      - file.name
      - note.type
      - note.status
      - note.priority
      - formula.size_kb

  - type: table
    name: "By Priority & Timeline"
    sort:
      - property: note.priority
        direction: ASC
      - property: note.source_date
        direction: DESC
    order:
      - note.priority
      - note.source_date
      - note.as_of
      - file.name
      - note.family
      - note.provenance
      - note.status

  - type: kanban
    name: "Knowledge Lifecycle"
    groupBy:
      property: note.status
      direction: ASC
    groupOrder:
      - active
      - evergreen
      - review
      - null
    order:
      - file.name
      - note.family
      - note.type
"""


def build_wiki_base_yaml() -> str:
    return """filters:
  and:
    - 'file.inFolder("Wiki")'
    - 'file.ext == "md"'
    - not:
        - 'file.inFolder("Wiki/_machine")'
        - 'file.name.startsWith("_")'

formulas:
  days_since_update: '(now() - file.mtime).days.round(0)'

properties:
  note.type:
    displayName: "Kind"
  note.status:
    displayName: "Status"
  formula.days_since_update:
    displayName: "Days Old"

views:
  - type: table
    name: "Wiki Atoms"
    groupBy:
      property: file.folder
      direction: ASC
    sort:
      - property: file.name
        direction: ASC
    order:
      - file.name
      - file.folder
      - note.type
      - formula.days_since_update

  - type: cards
    name: "Wiki Cards"
    limit: 60
    order:
      - file.name
      - file.folder
      - note.tags
"""


def _hex_id(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def build_second_brain_canvas(vault: Path, families: list[str]) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    root_id = _hex_id("root:_SECOND_BRAIN_HOME")
    nodes.append(
        {
            "id": root_id,
            "type": "file",
            "file": "_SECOND_BRAIN_HOME.md",
            "x": 0,
            "y": 0,
            "width": 420,
            "height": 260,
            "color": "5",
        }
    )

    cols = 4
    col_w = 560
    row_h = 420
    colors = ["1", "2", "3", "4", "5", "6"]

    for idx, fam in enumerate(families):
        col = idx % cols
        row = idx // cols
        gx = (col - 1) * col_w - 280
        gy = (row + 1) * row_h
        gid = _hex_id(f"group:{fam}")
        color = colors[idx % len(colors)]
        nodes.append(
            {
                "id": gid,
                "type": "group",
                "x": gx,
                "y": gy,
                "width": 500,
                "height": 340,
                "label": fam,
                "color": color,
            }
        )
        home_rel = f"{fam}/_HOME.md"
        home_id = _hex_id(f"file:{home_rel}")
        if (vault / home_rel).is_file():
            nodes.append(
                {
                    "id": home_id,
                    "type": "file",
                    "file": home_rel,
                    "x": gx + 20,
                    "y": gy + 30,
                    "width": 460,
                    "height": 140,
                    "color": color,
                }
            )
        else:
            nodes.append(
                {
                    "id": home_id,
                    "type": "text",
                    "text": f"# {fam}\n\nFamily hub `{home_rel}`",
                    "x": gx + 20,
                    "y": gy + 30,
                    "width": 460,
                    "height": 140,
                    "color": color,
                }
            )
        edges.append(
            {
                "id": _hex_id(f"edge:{root_id}->{home_id}"),
                "fromNode": root_id,
                "fromSide": "bottom",
                "toNode": home_id,
                "toSide": "top",
                "toEnd": "arrow",
                "label": fam,
            }
        )

        fam_dir = vault / fam
        if fam_dir.is_dir():
            recent = sorted(
                (
                    p
                    for p in fam_dir.glob("*.md")
                    if p.is_file() and not p.name.startswith("_")
                ),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:1]
            for note_p in recent:
                rel = note_p.relative_to(vault).as_posix()
                nid = _hex_id(f"recent:{rel}")
                nodes.append(
                    {
                        "id": nid,
                        "type": "file",
                        "file": rel,
                        "x": gx + 20,
                        "y": gy + 190,
                        "width": 460,
                        "height": 120,
                    }
                )
                edges.append(
                    {
                        "id": _hex_id(f"edge:{home_id}->{nid}"),
                        "fromNode": home_id,
                        "fromSide": "bottom",
                        "toNode": nid,
                        "toSide": "top",
                        "toEnd": "arrow",
                    }
                )

    return {"nodes": nodes, "edges": edges}


def validate_base_yaml(text: str) -> list[str]:
    problems: list[str] = []
    body = (text or "").strip()
    if not body:
        return ["empty_base"]
    if "views:" not in body:
        return ["missing_views"]
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(body)
        if not isinstance(data, dict):
            problems.append("base_not_mapping")
        elif not isinstance(data.get("views"), list) or not data.get("views"):
            problems.append("views_empty")
    except ImportError:
        # PyYAML optional: structural string checks only
        if "filters:" not in body and "formulas:" not in body:
            problems.append("missing_filters_or_formulas")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"yaml_error:{type(exc).__name__}")
    return problems


def validate_canvas_json(data: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    nodes = data.get("nodes") or []
    edges = data.get("edges") or []
    if not isinstance(nodes, list) or not isinstance(edges, list):
        return ["canvas_shape"]
    ids: set[str] = set()
    for n in nodes:
        if not isinstance(n, dict):
            problems.append("node_not_object")
            continue
        nid = str(n.get("id") or "")
        if not re.fullmatch(r"[0-9a-f]{16}", nid):
            problems.append(f"bad_node_id:{nid[:24]}")
        if nid in ids:
            problems.append(f"dup_node_id:{nid}")
        ids.add(nid)
        if n.get("type") not in {"file", "text", "link", "group"}:
            problems.append(f"bad_node_type:{n.get('type')}")
    for e in edges:
        if not isinstance(e, dict):
            problems.append("edge_not_object")
            continue
        eid = str(e.get("id") or "")
        if not re.fullmatch(r"[0-9a-f]{16}", eid):
            problems.append(f"bad_edge_id:{eid[:24]}")
        fr = str(e.get("fromNode") or "")
        to = str(e.get("toNode") or "")
        if fr not in ids:
            problems.append(f"edge_from_missing:{fr}")
        if to not in ids:
            problems.append(f"edge_to_missing:{to}")
    return problems


def write_vault_bases_and_canvas(vault: Path, families: list[str]) -> dict[str, Any]:
    import os

    from .tools import tool_obsidian_put

    prev = os.environ.get("SECOND_BRAIN_VAULT")
    os.environ["SECOND_BRAIN_VAULT"] = str(vault)
    try:
        written: list[str] = []
        problems: list[str] = []
        sb_yaml = build_second_brain_base_yaml()
        problems.extend(f"sb:{p}" for p in validate_base_yaml(sb_yaml))
        tool_obsidian_put("_Second_Brain.base", sb_yaml)
        written.append("_Second_Brain.base")

        wiki_dir = vault / "Wiki"
        if wiki_dir.is_dir():
            w_yaml = build_wiki_base_yaml()
            problems.extend(f"wiki:{p}" for p in validate_base_yaml(w_yaml))
            tool_obsidian_put("Wiki/_Wiki.base", w_yaml)
            written.append("Wiki/_Wiki.base")

        canvas_data = build_second_brain_canvas(vault, families)
        problems.extend(validate_canvas_json(canvas_data))
        tool_obsidian_put(
            "_Second_Brain_Map.canvas",
            json.dumps(canvas_data, ensure_ascii=False, indent=2) + "\n",
        )
        written.append("_Second_Brain_Map.canvas")
        return {
            "ok": not problems,
            "written": written,
            "canvas_nodes": len(canvas_data["nodes"]),
            "canvas_edges": len(canvas_data["edges"]),
            "problems": problems,
        }
    finally:
        if prev is not None:
            os.environ["SECOND_BRAIN_VAULT"] = prev
        else:
            os.environ.pop("SECOND_BRAIN_VAULT", None)
