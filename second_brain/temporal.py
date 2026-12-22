"""Temporal / priority helpers for second-brain notes."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .obsidian_format import FRONTMATTER_RE, today_iso
from .thought_parse import CODE_RE, extract_source_date, extract_sys_meta

EVOLUTION_HEADING = "## Эволюция решений (Timeline)"
SALVAGE_HEADING = "## Из предыдущей версии"
RETENTION_MIN = 0.6
_MIN_SUBSTANTIVE_CHARS = 20
_PRIORITY_FM_RE = re.compile(r"(?m)^priority:\s*[\"']?(p[0-3])[\"']?\s*$", re.IGNORECASE)
_AS_OF_FM_RE = re.compile(r"(?m)^as_of:\s*[\"']?([0-9]{4}-[0-9]{2}-[0-9]{2})[\"']?\s*$")
_SOURCE_DATE_FM_RE = re.compile(r"(?m)^source_date:\s*[\"']?([0-9]{4}-[0-9]{2}-[0-9]{2})[\"']?\s*$")
_PROVENANCE_FM_RE = re.compile(
    r"(?m)^provenance:\s*[\"']?(originated|endorsed|encountered|ai-inferred)[\"']?\s*$",
    re.IGNORECASE,
)
_UPDATED_FM_RE = re.compile(r"(?m)^updated:\s*[\"']?([0-9]{4}-[0-9]{2}-[0-9]{2})[\"']?\s*$")


def source_dates_for_paths(vault: Path, rels: list[str]) -> list[str]:
    dates: list[str] = []
    for rel in rels:
        p = vault / rel
        if not p.is_file():
            continue
        try:
            raw = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw = ""
        meta = extract_sys_meta(raw) if raw else {}
        iso = extract_source_date(meta=meta, path=p, raw_text=raw)
        if iso:
            dates.append(iso)
    return dates


def span_from_dates(dates: list[str]) -> tuple[str | None, str | None]:
    """Return (source_date, source_span) from ISO dates. span only when range spans months/days."""
    clean = sorted({d for d in dates if d})
    if not clean:
        return None, None
    if len(clean) == 1:
        return clean[0], None
    lo, hi = clean[0], clean[-1]
    if lo == hi:
        return lo, None
    return hi, f"{lo}..{hi}"


def ensure_evolution_section(body: str, *, date: str, bullet: str) -> str:
    """Append or extend ## Эволюция решений (Timeline) with one dated bullet."""
    text = (body or "").rstrip()
    date_str = (date or today_iso()).strip() or today_iso()
    line = f"- **{date_str}**: {(bullet or '').strip()}"
    if not line.endswith("."):
        line = line.rstrip() + "."
    if EVOLUTION_HEADING in text:
        if line in text or f"- **{date_str}**: {(bullet or '').strip()}" in text:
            return text + ("\n" if not text.endswith("\n") else "")
        parts = text.split(EVOLUTION_HEADING, 1)
        head, tail = parts[0], parts[1]
        tail_lines = tail.splitlines()
        if not tail_lines or tail_lines[0].strip():
            tail_lines.insert(0, "")
        end = len(tail_lines)
        for i in range(1, len(tail_lines)):
            if tail_lines[i].startswith("## "):
                end = i
                break
        block = tail_lines[:end]
        rest = tail_lines[end:]
        while block and not block[-1].strip():
            block.pop()
        block.append(line)
        block.append("")
        rebuilt = head.rstrip() + "\n\n" + EVOLUTION_HEADING + "\n" + "\n".join(block + rest).lstrip("\n")
        return rebuilt.rstrip() + "\n"
    return text + f"\n\n{EVOLUTION_HEADING}\n\n{line}\n"


def merge_inplace_with_evolution(
    old_body: str,
    new_body: str,
    *,
    as_of: str | None = None,
    evolution_bullet: str = "",
) -> str:
    """Keep new canon body; carry forward prior Timeline bullets + add one if provided."""
    as_of_str = (as_of or today_iso()).strip() or today_iso()
    old = old_body or ""
    new = new_body or ""
    # Harvest old evolution bullets
    old_bullets: list[str] = []
    if EVOLUTION_HEADING in old:
        chunk = old.split(EVOLUTION_HEADING, 1)[1]
        for line in chunk.splitlines():
            if line.startswith("## "):
                break
            if line.strip().startswith("- "):
                old_bullets.append(line.strip())
    # Strip evolution from new to re-merge cleanly
    if EVOLUTION_HEADING in new:
        before, after = new.split(EVOLUTION_HEADING, 1)
        rest_lines = after.splitlines()
        cut = len(rest_lines)
        for i, line in enumerate(rest_lines):
            if i > 0 and line.startswith("## "):
                cut = i
                break
        new_bullets = [ln.strip() for ln in rest_lines[:cut] if ln.strip().startswith("- ")]
        remainder = "\n".join(rest_lines[cut:]).lstrip("\n")
        new = before.rstrip() + ("\n\n" + remainder if remainder.strip() else "\n")
        old_bullets = old_bullets + new_bullets
    merged = new.rstrip() + "\n"
    seen: set[str] = set()
    for b in old_bullets:
        if b not in seen:
            # re-append via helper
            date_m = re.search(r"\*\*([0-9]{4}-[0-9]{2}-[0-9]{2})\*\*", b)
            date = date_m.group(1) if date_m else as_of_str
            text = re.sub(r"^-+\s*", "", b)
            text = re.sub(r"^\*\*[0-9]{4}-[0-9]{2}-[0-9]{2}\*\*:\s*", "", text)
            merged = ensure_evolution_section(merged, date=date, bullet=text)
            seen.add(b)
    if evolution_bullet.strip():
        merged = ensure_evolution_section(merged, date=as_of_str, bullet=evolution_bullet.strip())
    return upsert_temporal_frontmatter(merged, as_of=as_of_str, updated=today_iso())


def _flat(text: str) -> str:
    return " ".join(text.split())


def _substantive_lines(body: str) -> list[str]:
    lines = []
    for line in CODE_RE.sub("", body).splitlines():
        line = line.rstrip()
        if line.lstrip().startswith("#") or len(_flat(line.lstrip("-*+> \t"))) < _MIN_SUBSTANTIVE_CHARS:
            continue
        lines.append(line)
    return lines


_WORD_RE = re.compile(r"[^\W\d_]{3,}")
_TOKEN_RE = re.compile(r"[^\W\d_]+")
_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
NEAR_DUP_MIN = 0.6
RESTATED_MIN = 0.7
_NEGATIONS = frozenset({"не", "no", "not"})
# 2-letter function words; content shorts like КЗ/РБ must match exactly or Jaccard still treats them as restatements.
_SHORT_STOP = frozenset({
    "из", "на", "по", "от", "до", "за", "во", "со", "об", "ко", "же", "ли", "бы",
    "то", "ни", "да", "ну", "уж", "мы", "вы", "он", "ты", "их", "ее", "им", "ей",
    "in", "on", "at", "to", "of", "or", "if", "is", "as", "by", "an", "we", "it",
    "be", "do", "up", "so", "me", "my", "am",
})


def _fingerprint(line: str) -> tuple[frozenset[str], frozenset[str], frozenset[str], bool]:
    low = line.casefold()
    tokens = _TOKEN_RE.findall(low)
    shorts = frozenset(t for t in tokens if len(t) == 2 and t not in _SHORT_STOP and t not in _NEGATIONS)
    return frozenset(_WORD_RE.findall(low)), frozenset(_NUM_RE.findall(low)), shorts, bool(_NEGATIONS & set(tokens))


def _near_dup(
    a: tuple[frozenset[str], frozenset[str], frozenset[str], bool],
    b: tuple[frozenset[str], frozenset[str], frozenset[str], bool],
    threshold: float,
) -> bool:
    # Numbers must match exactly: "до 100 rps" vs "до 200 rps" are different facts, not paraphrases.
    # Full dotted versions stay one token so 0.110.2/2.6.1 vs 0.110.1/2.6.2 are not the same set.
    (wa, na, sa, ga), (wb, nb, sb, gb) = a, b
    if na != nb or sa != sb or ga != gb or len(wa) < 4 or len(wb) < 4:
        return False
    return len(wa & wb) / len(wa | wb) >= threshold


def content_retention(old: str, new: str) -> tuple[float, list[str], list[str]]:
    """Share of the old card's substantive lines still present (verbatim or paraphrased) in new."""
    old_body = FRONTMATTER_RE.sub("", old or "", count=1)
    new_body = FRONTMATTER_RE.sub("", new or "", count=1)
    new_flat = _flat(new_body)
    new_prints = [_fingerprint(ln) for ln in _substantive_lines(new_body)]
    lines = _substantive_lines(old_body)
    lost_lines = [
        ln
        for ln in lines
        if _flat(ln.lstrip("-*+> \t")) not in new_flat
        and not any(_near_dup(_fingerprint(ln), p, NEAR_DUP_MIN) for p in new_prints)
    ]
    lost_code = [
        m.group(0)
        for m in CODE_RE.finditer(old_body)
        if m.group(2).strip() and _flat(m.group(2)) not in new_flat
    ]
    retention = 1 - len(lost_lines) / len(lines) if lines else 1.0
    return round(retention, 3), lost_lines, lost_code


def _is_restatable(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith(("#", "|")) and len(_flat(s.lstrip("-*+> \t"))) >= _MIN_SUBSTANTIVE_CHARS


def drop_restated_lines(old: str, new: str) -> tuple[str, int]:
    """Drop lines the update added that only restate a line the card still has (merging duplicate cards)."""
    fm = FRONTMATTER_RE.match(new or "")
    head, body = (new[: fm.end()], new[fm.end() :]) if fm else ("", new or "")
    old_flats = {_flat(ln.lstrip("-*+> \t")) for ln in _substantive_lines(FRONTMATTER_RE.sub("", old or "", count=1))}
    segments: list[tuple[bool, str]] = []
    pos = 0
    for m in CODE_RE.finditer(body):
        segments += [(False, body[pos : m.start()]), (True, m.group(0))]
        pos = m.end()
    segments.append((False, body[pos:]))

    def is_old(line: str) -> bool:
        return _flat(line.strip().lstrip("-*+> \t")) in old_flats

    known = [
        _fingerprint(ln)
        for is_code, seg in segments
        if not is_code
        for ln in seg.splitlines()
        if _is_restatable(ln) and is_old(ln)
    ]
    dropped = 0
    out: list[str] = []
    for is_code, seg in segments:
        if is_code:
            out.append(seg)
            continue
        kept = []
        for ln in seg.splitlines(keepends=True):
            if _is_restatable(ln) and not is_old(ln):
                fp = _fingerprint(ln)
                if any(_near_dup(fp, k, RESTATED_MIN) for k in known):
                    dropped += 1
                    continue
            kept.append(ln)
        out.append("".join(kept))
    return head + "".join(out), dropped


def salvage_lost_content(old: str, new: str, *, min_retention: float = RETENTION_MIN) -> tuple[str, float, bool]:
    retention, lost_lines, lost_code = content_retention(old, new)
    salvage = lost_code + (lost_lines if retention < min_retention else [])
    if not salvage:
        return new, retention, False
    block = "\n\n".join(s.strip("\n") for s in salvage)
    text = (new or "").rstrip()
    if SALVAGE_HEADING in text:
        head, tail = text.split(SALVAGE_HEADING, 1)
        text = f"{head}{SALVAGE_HEADING}\n\n{block}\n{tail}"
    else:
        text += f"\n\n{SALVAGE_HEADING}\n\n{block}"
    return text.rstrip() + "\n", retention, True


def upsert_temporal_frontmatter(
    text: str,
    *,
    source_date: str | None = None,
    source_span: str | None = None,
    as_of: str | None = None,
    priority: str | None = None,
    provenance: str | None = None,
    updated: str | None = None,
) -> str:
    """Patch or add temporal fields inside existing YAML frontmatter."""
    body = text or ""
    m = FRONTMATTER_RE.match(body.lstrip("\ufeff"))
    if not m:
        return body
    fm = m.group(1)
    rest = body.lstrip("\ufeff")[m.end() :]

    def _set(key: str, value: str, pattern: re.Pattern[str] | None = None) -> None:
        nonlocal fm
        if pattern and pattern.search(fm):
            fm = pattern.sub(f"{key}: {value}", fm, count=1)
        elif re.search(rf"(?m)^{re.escape(key)}:\s*.*$", fm):
            fm = re.sub(rf"(?m)^{re.escape(key)}:\s*.*$", f"{key}: {value}", fm, count=1)
        else:
            fm = fm.rstrip() + f"\n{key}: {value}"

    if source_date:
        _set("source_date", source_date, _SOURCE_DATE_FM_RE)
    if source_span:
        _set("source_span", f'"{source_span}"')
    if as_of:
        _set("as_of", as_of, _AS_OF_FM_RE)
    if priority:
        pri = priority.strip().lower()
        if re.fullmatch(r"p[0-3]", pri):
            _set("priority", pri, _PRIORITY_FM_RE)
            if f"priority/{pri}" not in fm:
                if re.search(r"(?m)^tags:\s*$", fm):
                    fm = re.sub(r"(?m)^tags:\s*$", f"tags:\n  - priority/{pri}", fm, count=1)
                elif "tags:" in fm and f"priority/{pri}" not in fm:
                    fm = re.sub(r"(?m)^(tags:\s*\n)", rf"\1  - priority/{pri}\n", fm, count=1)
    if provenance:
        _set("provenance", f'"{provenance}"', _PROVENANCE_FM_RE)
    if updated:
        _set("updated", updated, _UPDATED_FM_RE)
    return f"---\n{fm.strip()}\n---\n{rest.lstrip()}"


def parse_fm_field(text: str, key: str) -> str:
    m = FRONTMATTER_RE.match((text or "").lstrip("\ufeff"))
    if not m:
        return ""
    fm = m.group(1)
    mm = re.search(rf'(?m)^{re.escape(key)}:\s*[\"\']?([^\"\'\n]+)[\"\']?\s*$', fm)
    return (mm.group(1).strip() if mm else "")


def find_family_project_note(
    vault: Path,
    family: str,
    *,
    topic_key: str = "",
    title: str = "",
) -> str | None:
    """Best-effort match of an existing project note under family/ for screenshot embeds."""
    fam = (family or "").strip().strip("/")
    if not fam:
        return None
    root = vault / fam
    if not root.is_dir():
        return None
    needles = [n.lower() for n in (topic_key.replace("_", " "), topic_key, title) if n and n.strip()]
    needles = [n for n in needles if n and n not in {"general", "ai"}]
    if not needles:
        return None
    candidates: list[tuple[int, str]] = []
    for path in root.rglob("*.md"):
        if path.name.startswith("_"):
            continue
        rel = str(path.relative_to(vault)).replace("\\", "/")
        stem = path.stem.lower()
        score = 0
        for n in needles:
            token = n.replace(" ", "-")
            if token and token in stem:
                score += 3
            if n and n in stem:
                score += 2
        try:
            body = path.read_text(encoding="utf-8", errors="replace")[:4000].lower()
        except OSError:
            body = ""
        for n in needles:
            if n and n in body:
                score += 1
        if score > 0:
            candidates.append((score, rel))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (-x[0], x[1]))
    return candidates[0][1]


def screenshot_embed_block(
    *,
    image_rel: str,
    summary: str = "",
    points: list[str] | None = None,
    source_date: str | None = None,
) -> str:
    rel = image_rel.replace("\\", "/").lstrip("/")
    lines = [
        "",
        f"### Скриншот ({source_date or today_iso()})",
        "",
        f"![[{rel}|600]]",
        "",
    ]
    if summary:
        lines.append(summary.strip())
        lines.append("")
    if points:
        lines.append("Ключевые факты:")
        for p in points:
            lines.append(f"- {p}")
        lines.append("")
    return "\n".join(lines)


def embed_screenshot_into_note(
    vault: Path,
    note_rel: str,
    *,
    image_rel: str,
    summary: str = "",
    points: list[str] | None = None,
    source_date: str | None = None,
) -> dict[str, Any]:
    path = vault / note_rel
    if not path.is_file():
        return {"ok": False, "error": "note_missing", "note_rel": note_rel}
    try:
        body = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"ok": False, "error": str(exc), "note_rel": note_rel}
    embed = f"![[{image_rel.replace(chr(92), '/').lstrip('/')}|600]]"
    if embed in body:
        return {"ok": True, "note_rel": note_rel, "skipped": "already_embedded"}
    block = screenshot_embed_block(
        image_rel=image_rel,
        summary=summary,
        points=points,
        source_date=source_date,
    )
    # Prefer appending under a Screenshots heading if present
    marker = "## Скриншоты"
    if marker in body:
        before, after = body.split(marker, 1)
        new_body = before + marker + "\n" + block + after.lstrip("\n")
    else:
        new_body = body.rstrip() + f"\n\n{marker}\n{block}"
    new_body = upsert_temporal_frontmatter(
        new_body,
        as_of=source_date or today_iso(),
        updated=today_iso(),
        source_date=source_date,
    )
    path.write_text(new_body if new_body.endswith("\n") else new_body + "\n", encoding="utf-8")
    return {"ok": True, "note_rel": note_rel, "embedded": image_rel}
