from __future__ import annotations

import logging
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import frontmatter

from agents.wiki_engineer.config import WikiEngineerConfig, load_config
from shared.llm_backend import chat_text
from shared.llm_json import extract_json_object
from shared.rag_context import retrieve_vault_context_block


LOGGER = logging.getLogger(__name__)
WIKILINK_PATTERN = re.compile(r"\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]")


@dataclass(frozen=True)
class VaultNote:
    path: Path
    title: str
    slug: str
    tags: tuple[str, ...]
    body: str
    links: tuple[str, ...]


def _slugify(value: str) -> str:
    lowered = value.lower().strip()
    translit = {
        "а": "a",
        "б": "b",
        "в": "v",
        "г": "g",
        "д": "d",
        "е": "e",
        "ё": "e",
        "ж": "zh",
        "з": "z",
        "и": "i",
        "й": "y",
        "к": "k",
        "л": "l",
        "м": "m",
        "н": "n",
        "о": "o",
        "п": "p",
        "р": "r",
        "с": "s",
        "т": "t",
        "у": "u",
        "ф": "f",
        "х": "h",
        "ц": "ts",
        "ч": "ch",
        "ш": "sh",
        "щ": "sch",
        "ъ": "",
        "ы": "y",
        "ь": "",
        "э": "e",
        "ю": "yu",
        "я": "ya",
    }
    lowered = "".join(translit.get(char, char) for char in lowered)
    lowered = re.sub(r"[^\w\s-]", "", lowered)
    lowered = re.sub(r"[\s_]+", "-", lowered)
    lowered = re.sub(r"-{2,}", "-", lowered)
    return lowered.strip("-") or "wiki-note"


def _read_rules(config: WikiEngineerConfig) -> str:
    if not config.rules_path.exists():
        raise FileNotFoundError(f"Rules file not found: {config.rules_path}")
    return config.rules_path.read_text(encoding="utf-8")


def _iter_markdown_files(config: WikiEngineerConfig) -> Iterable[Path]:
    seen: set[Path] = set()
    for root in config.vault_dirs:
        if not root.exists():
            continue
        for candidate in root.rglob("*.md"):
            if not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            yield candidate


def _tags_from_metadata(metadata: dict[str, Any]) -> tuple[str, ...]:
    raw = metadata.get("tags", [])
    if isinstance(raw, str):
        return tuple(tag.strip() for tag in raw.split(",") if tag.strip())
    if isinstance(raw, list):
        return tuple(str(tag).strip() for tag in raw if str(tag).strip())
    return ()


def _title_from_post(path: Path, post: frontmatter.Post) -> str:
    title = post.metadata.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    for line in str(post.content).splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return path.stem


def _load_note(path: Path) -> VaultNote:
    post = frontmatter.loads(path.read_text(encoding="utf-8", errors="replace"))
    body = str(post.content)
    title = _title_from_post(path, post)
    tags = _tags_from_metadata(post.metadata)
    return VaultNote(
        path=path,
        title=title,
        slug=path.stem,
        tags=tags,
        body=body,
        links=tuple(sorted(set(WIKILINK_PATTERN.findall(body)))),
    )


def _load_notes(config: WikiEngineerConfig) -> list[VaultNote]:
    notes: list[VaultNote] = []
    for path in sorted(_iter_markdown_files(config))[: config.max_notes_per_run]:
        try:
            notes.append(_load_note(path))
        except Exception as exc:
            LOGGER.exception("Failed to read vault note %s: %s", path, exc)
    return notes


def _token_set(note: VaultNote) -> set[str]:
    raw = " ".join((note.title, note.slug, " ".join(note.tags))).lower()
    tokens = {token for token in re.findall(r"[\w-]{3,}", raw) if not token.isdigit()}
    return tokens


def _candidate_links(note: VaultNote, notes: list[VaultNote], max_links: int) -> list[str]:
    source_tokens = _token_set(note)
    scored: list[tuple[int, str]] = []
    for candidate in notes:
        if candidate.path == note.path or candidate.slug in note.links:
            continue
        score = len(source_tokens & _token_set(candidate))
        if set(note.tags) & set(candidate.tags):
            score += 2
        if score > 0:
            scored.append((score, candidate.slug))
    return [slug for _, slug in sorted(scored, reverse=True)[:max_links]]


def _write_note(path: Path, title: str, tags: list[str], body: str, source_path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    metadata = {
        "title": title,
        "tags": tags,
        "source_note": str(source_path),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "created_by": "wiki-engineer",
    }
    post = frontmatter.Post(body.strip() + "\n", **metadata)
    path.write_text(frontmatter.dumps(post), encoding="utf-8")


def _append_links(note: VaultNote, links: list[str], dry_run: bool) -> bool:
    if not links:
        return False
    post = frontmatter.loads(note.path.read_text(encoding="utf-8", errors="replace"))
    body = str(post.content).rstrip()
    existing = set(WIKILINK_PATTERN.findall(body))
    missing = [link for link in links if link not in existing]
    if not missing:
        return False
    addition = "\n\n## Связи\n" + "\n".join(f"- [[{link}]]" for link in missing) + "\n"
    if not dry_run:
        post.content = body + addition
        note.path.write_text(frontmatter.dumps(post), encoding="utf-8")
    return True


def _build_split_prompt(note: VaultNote, known_slugs: list[str], config: WikiEngineerConfig) -> str:
    limited_body = note.body[: config.max_note_chars]
    candidates = ", ".join(known_slugs[:80])
    prompt = (
        "Refactor this oversized Obsidian note into atomic notes.\n"
        "Return only the strict JSON contract from the system rules.\n"
        f"Source note title: {note.title}\n"
        f"Source note slug: {note.slug}\n"
        f"Known target slugs for wikilinks: {candidates}\n\n"
        "Source markdown:\n"
        f"{limited_body}"
    )
    rag_block = retrieve_vault_context_block(
        f"{note.title}\n{limited_body[:2000]}",
        options=config.rag_context,
    )
    if rag_block:
        return prompt + "\n\n" + rag_block
    return prompt


def _split_large_note(
    note: VaultNote,
    notes: list[VaultNote],
    config: WikiEngineerConfig,
    rules: str,
) -> int:
    if len(note.body) < config.large_note_chars:
        return 0
    output = chat_text(
        provider=os.getenv("LLM_PROVIDER", "ollama"),
        model=config.ollama_model,
        system_prompt=rules,
        user_prompt=_build_split_prompt(note, [item.slug for item in notes], config),
        temperature=config.temperature,
        ollama_host=config.ollama_host,
    )
    parsed = extract_json_object(output)
    atomic_notes = parsed.get("atomic_notes", [])
    if not isinstance(atomic_notes, list):
        return 0

    created = 0
    for item in atomic_notes[:8]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        if not title:
            continue
        slug = _slugify(str(item.get("slug", "")) or title)
        tags_raw = item.get("tags", [])
        tags = [str(tag).strip() for tag in tags_raw if str(tag).strip()] if isinstance(tags_raw, list) else []
        body = str(item.get("body_markdown", "")).strip()
        if not body:
            continue
        target = note.path.parent / f"{slug}.md"
        if target.exists():
            continue
        if not config.dry_run:
            _write_note(target, title, tags, body, note.path)
        created += 1
    return created


def _duplicate_groups(notes: list[VaultNote]) -> list[list[VaultNote]]:
    by_slug: dict[str, list[VaultNote]] = defaultdict(list)
    for note in notes:
        key = _slugify(note.title)
        by_slug[key].append(note)
    return [group for group in by_slug.values() if len(group) > 1]


def _write_moc(config: WikiEngineerConfig, notes: list[VaultNote], dry_run: bool) -> bool:
    config.mocs_dir.mkdir(parents=True, exist_ok=True)
    target = config.mocs_dir / "wiki-engineer-overview.md"
    by_tag: dict[str, list[VaultNote]] = defaultdict(list)
    for note in notes:
        for tag in note.tags or ("без-тега",):
            by_tag[tag].append(note)

    lines = [
        "# Wiki Engineer MOC",
        "",
        "Навигационная карта автоматически собрана по текущим заметкам vault.",
        "",
    ]
    for tag, group in sorted(by_tag.items()):
        lines.append(f"## {tag}")
        for note in sorted(group, key=lambda item: item.title)[:30]:
            lines.append(f"- [[{note.slug}]] — {note.title}")
        lines.append("")

    if not dry_run:
        target.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return True


def _write_review(
    config: WikiEngineerConfig,
    notes: list[VaultNote],
    linked_notes: int,
    created_notes: int,
    dry_run: bool,
) -> Path:
    config.review_dir.mkdir(parents=True, exist_ok=True)
    duplicates = _duplicate_groups(notes)
    orphan_count = sum(1 for note in notes if not note.links)
    tag_counts = Counter(tag for note in notes for tag in note.tags)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = config.review_dir / f"wiki-engineer-review-{stamp}.md"

    lines = [
        "# Отчёт Wiki Engineer",
        "",
        f"- Режим dry-run: `{dry_run}`",
        f"- Проанализировано заметок: {len(notes)}",
        f"- Заметок без исходящих wikilinks: {orphan_count}",
        f"- Заметок с добавленными связями: {linked_notes}",
        f"- Создано атомарных заметок: {created_notes}",
        "",
        "## Частые теги",
    ]
    for tag, count in tag_counts.most_common(20):
        lines.append(f"- `{tag}`: {count}")

    lines.extend(["", "## Возможные дубли"])
    if duplicates:
        for group in duplicates[:20]:
            links = ", ".join(f"[[{note.slug}]]" for note in group)
            lines.append(f"- {links}")
    else:
        lines.append("- Явных дублей по заголовкам не найдено.")

    lines.extend(
        [
            "",
            "## Долги структуры",
            "- Противоречия не исправляются автоматически: требуется ручная проверка заметок с близкими заголовками.",
            "- Для улучшения кросс-проектных связей полезно регулярно запускать RAG reindex после refactor.",
        ]
    )
    if not dry_run:
        target.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return target


def run_refactor(config: WikiEngineerConfig | None = None) -> int:
    cfg = config or load_config()
    notes = _load_notes(cfg)
    if not notes:
        LOGGER.info("No vault notes found for Wiki Engineer.")
        return 0

    rules = _read_rules(cfg)
    linked_notes = 0
    created_notes = 0
    for note in notes:
        candidates = _candidate_links(note, notes, cfg.max_links_per_note)
        if _append_links(note, candidates, cfg.dry_run):
            linked_notes += 1
        try:
            created_notes += _split_large_note(note, notes, cfg, rules)
        except Exception as exc:
            LOGGER.exception("Failed to split oversized note %s: %s", note.path, exc)

    _write_moc(cfg, notes, cfg.dry_run)
    review_path = _write_review(cfg, notes, linked_notes, created_notes, cfg.dry_run)
    LOGGER.info("Wiki Engineer review created: %s", review_path)
    return linked_notes + created_notes + 1
