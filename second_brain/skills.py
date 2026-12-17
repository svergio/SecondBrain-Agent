from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import config

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
_NAME_RE = re.compile(r"(?m)^name:\s*[\"']?([^\"'\n]+)[\"']?\s*$")
_DESC_RE = re.compile(r"(?m)^description:\s*[\"']?(.+?)[\"']?\s*$")

# Obsidian Second Brain only — never Jupyter/DuckDB/Telegram/coding packs.
SECOND_BRAIN_SKILLS_ALLOWLIST = frozenset(
    {
        "agent-tool-discipline",
        "pstack-principles",
        "pstack-clean-code",
        "second-brain-pkm",
        "epistemic-temporal-memory",
        "obsidian-markdown",
        "obsidian-bases",
        "json-canvas",
    }
)

SkillRef = str | tuple[str, str] | list[str]

WRITE_PRELOAD_DEFAULT: tuple[SkillRef, ...] = (
    "obsidian-markdown",
    "pstack-clean-code",
    "epistemic-temporal-memory",
    "second-brain-pkm",
)
PLANNER_PRELOAD_DEFAULT: tuple[SkillRef, ...] = (
    "agent-tool-discipline",
    "pstack-principles",
    "epistemic-temporal-memory",
    "second-brain-pkm",
)
DECIDE_PRELOAD_DEFAULT: tuple[SkillRef, ...] = (
    "agent-tool-discipline",
    "pstack-principles",
    "second-brain-pkm",
)
SUBAGENT_PRELOAD_DEFAULT: tuple[SkillRef, ...] = (
    "agent-tool-discipline",
    "pstack-principles",
)
HUBS_PRELOAD: tuple[SkillRef, ...] = ("obsidian-bases", "json-canvas")


def skills_root() -> Path:
    override = config.env("SECOND_BRAIN_SKILLS_ROOT", "")
    if override:
        return Path(override).expanduser().resolve()
    # In-package first (standalone clone + nested BibLLMsteak host).
    candidates = [
        (config.PACKAGE_ROOT / ".agents" / "skills").resolve(),
        (config.REPO_ROOT / ".agents" / "skills").resolve(),
        (config.REPO_ROOT.parent / ".agents" / "skills").resolve(),
    ]
    for path in candidates:
        if path.is_dir():
            return path
    return candidates[0]


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    body = text or ""
    m = _FRONTMATTER_RE.match(body)
    meta: dict[str, str] = {}
    if not m:
        return meta, body
    block = m.group(1)
    nm = _NAME_RE.search(block)
    if nm:
        meta["name"] = nm.group(1).strip()
    for line in block.splitlines():
        if line.startswith("description:"):
            raw = line.split(":", 1)[1].strip().strip("\"'")
            meta["description"] = raw
            break
    return meta, body[m.end() :].lstrip("\n")


def discover_skills() -> list[dict[str, Any]]:
    root = skills_root()
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for skill_md in sorted(root.glob("*/SKILL.md")):
        text = skill_md.read_text(encoding="utf-8", errors="replace")
        meta, _ = _parse_frontmatter(text)
        name = meta.get("name") or skill_md.parent.name
        if name not in SECOND_BRAIN_SKILLS_ALLOWLIST:
            continue
        out.append(
            {
                "name": name,
                "description": meta.get("description") or "",
                "path": str(skill_md),
                "dir": str(skill_md.parent),
            }
        )
    return out


def _skill_dir(name: str) -> Path | None:
    root = skills_root()
    direct = root / name
    if (direct / "SKILL.md").is_file():
        if name in SECOND_BRAIN_SKILLS_ALLOWLIST:
            return direct
        return None
    for info in discover_skills():
        if info["name"] == name:
            return Path(info["dir"])
    return None


def list_skills() -> list[dict[str, str]]:
    return [
        {"name": s["name"], "description": s["description"], "path": s["path"]}
        for s in discover_skills()
    ]


def load_skill(name: str, *, ref: str = "", max_chars: int = 24_000) -> str:
    skill_name = (name or "").strip()
    if not skill_name:
        raise ValueError("skill name required")
    if skill_name not in SECOND_BRAIN_SKILLS_ALLOWLIST:
        raise FileNotFoundError(f"skill not in SecondBrain allowlist: {skill_name}")
    d = _skill_dir(skill_name)
    if d is None:
        raise FileNotFoundError(f"skill not found: {skill_name}")
    ref_name = (ref or "").strip().lstrip("./")
    if ref_name:
        candidates = [
            d / "references" / ref_name,
            d / ref_name,
        ]
        path = next((p for p in candidates if p.is_file()), None)
        if path is None:
            raise FileNotFoundError(f"skill ref not found: {skill_name}/{ref_name}")
        try:
            path.resolve().relative_to(d.resolve())
        except ValueError as exc:
            raise PermissionError(f"ref outside skill dir: {ref_name}") from exc
        text = path.read_text(encoding="utf-8", errors="replace")
        header = f"# Skill `{skill_name}` reference `{ref_name}`\n\n"
        body = header + text
    else:
        text = (d / "SKILL.md").read_text(encoding="utf-8", errors="replace")
        meta, body_only = _parse_frontmatter(text)
        title = meta.get("name") or skill_name
        body = f"# Skill `{title}`\n\n{body_only.strip()}\n"
    if max_chars > 0 and len(body) > max_chars:
        body = body[: max_chars - 80].rstrip() + "\n\n[skill truncated]\n"
    return body


def skills_catalog_block(names: list[str] | None = None) -> str:
    skills = list_skills()
    if names:
        allow = {n.strip() for n in names if n.strip()}
        skills = [s for s in skills if s["name"] in allow]
    if not skills:
        return ""
    lines = [
        "## Available agent skills",
        "Use `list_skills` / `load_skill` before writing Obsidian markdown, bases, or canvas.",
        "",
    ]
    for s in skills:
        desc = (s.get("description") or "").strip()
        if len(desc) > 180:
            desc = desc[:177] + "..."
        lines.append(f"- `{s['name']}`: {desc}" if desc else f"- `{s['name']}`")
    return "\n".join(lines)


def _normalize_skill_item(item: Any) -> tuple[str, str]:
    if isinstance(item, (tuple, list)) and item:
        name = str(item[0]).strip()
        ref = str(item[1]).strip() if len(item) > 1 else ""
        return name, ref
    return str(item).strip(), ""


def with_skills(
    system: str,
    names: list[Any] | tuple[Any, ...],
    *,
    max_chars: int = 12_000,
) -> str:
    base = (system or "").rstrip()
    chunks: list[str] = []
    remaining = max_chars
    for item in names:
        if remaining <= 200:
            break
        name, ref = _normalize_skill_item(item)
        if not name or name not in SECOND_BRAIN_SKILLS_ALLOWLIST:
            continue
        try:
            body = load_skill(name, ref=ref, max_chars=remaining)
        except (FileNotFoundError, ValueError, PermissionError):
            continue
        chunks.append(body)
        remaining -= len(body) + 4
    if not chunks:
        return base
    return base + "\n\n---\n\n" + "\n\n---\n\n".join(chunks)


def tool_list_skills() -> str:
    skills = list_skills()
    if not skills:
        return "(no skills under second_brain/.agents/skills)"
    lines = [f"{s['name']}\t{s.get('description') or ''}" for s in skills]
    return "\n".join(lines)


def tool_load_skill(name: str, ref: str = "") -> str:
    try:
        return load_skill(name, ref=ref or "")
    except Exception as exc:  # noqa: BLE001
        return f"TOOL_ERROR {type(exc).__name__}: {exc}"
