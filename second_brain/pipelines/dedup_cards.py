"""One-off merge of duplicate family cards: dry-run report first, reviewed apply second."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from ..card_identity import UPDATE_THRESHOLD, card_score, load_cards
from ..revisions import snapshot_before_write
from ..safety import is_protected_vault_rel
from ..tools import best_effort_vault_rag_drop

REPORT_REL = "Raw/_machine/dedup-report.md"
PLAN_REL = "Raw/_machine/dedup-report.json"
_WIKILINK_RE = re.compile(r"\[\[([^\]|#\\]+)((?:#[^\]|\\]*)?(?:\\?\|[^\]]*)?)\]\]")


def find_clusters(vault: Path) -> list[dict[str, Any]]:
    cards = load_cards(vault)
    parent = list(range(len(cards)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    best: dict[int, float] = {}
    for i, a in enumerate(cards):
        for j in range(i + 1, len(cards)):
            b = cards[j]
            s = max(card_score(b, a.title, Path(a.rel).stem), card_score(a, b.title, Path(b.rel).stem))
            if s >= UPDATE_THRESHOLD:
                parent[root(j)] = root(i)
                best[i], best[j] = max(best.get(i, 0), s), max(best.get(j, 0), s)
    groups: dict[int, list[int]] = {}
    for i in range(len(cards)):
        groups.setdefault(root(i), []).append(i)
    clusters = []
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda i: -(vault / cards[i].rel).stat().st_size)
        keep = cards[members[0]]
        clusters.append(
            {
                "keep": keep.rel,
                "keep_title": keep.title,
                "merge": [
                    {"rel": cards[i].rel, "title": cards[i].title, "score": round(best[i], 3)}
                    for i in members[1:]
                ],
            }
        )
    return sorted(clusters, key=lambda c: c["keep"])


def _report(vault: Path, clusters: list[dict[str, Any]]) -> str:
    lines = [
        "# Dedup report (dry-run)",
        "",
        f"Clusters: {len(clusters)}. `dedup-cards --apply` merges every `merge` card into `keep` (UPDATE mode), "
        f"rewrites `[[links]]` to `keep`, then deletes the merged card with a revision snapshot. "
        f"Delete a cluster from `{PLAN_REL}` to skip it. Stop `orchestrate-hybrid` before applying.",
    ]
    for n, c in enumerate(clusters, 1):
        size = (vault / c["keep"]).stat().st_size // 1024
        lines += ["", f"## {n}. keep [[{c['keep'][:-3]}]] ({size} KB)"]
        for m in c["merge"]:
            msize = (vault / m["rel"]).stat().st_size // 1024
            lines.append(f"- merge [[{m['rel'][:-3]}]] score={m['score']} ({msize} KB)")
    return "\n".join(lines) + "\n"


def rewrite_links(vault: Path, old_rel: str, new_rel: str) -> list[str]:
    old_targets = {old_rel, old_rel[:-3], Path(old_rel).stem}
    new_target = new_rel[:-3]

    def sub(m: re.Match[str]) -> str:
        return f"[[{new_target}{m.group(2)}]]" if m.group(1).strip() in old_targets else m.group(0)

    changed = []
    for path in vault.rglob("*.md"):
        rel = path.relative_to(vault).as_posix()
        if rel == old_rel or rel.startswith("Raw/_machine/") or "/." in f"/{rel}" or is_protected_vault_rel(rel):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        new = _WIKILINK_RE.sub(sub, text)
        if new != text and snapshot_before_write(vault, rel, op="overwrite", command="dedup-cards") is not None:
            path.write_text(new, encoding="utf-8")
            changed.append(rel)
    return changed


def remap_wiki_state(vault: Path, old_rel: str, new_rel: str) -> int:
    path = vault / "Wiki" / "_machine" / "state.json"
    if not path.is_file():
        return 0
    state = json.loads(path.read_text(encoding="utf-8"))
    items = state.get("items", state)
    changed = 0
    for item in items.values() if isinstance(items, dict) else []:
        paths = item.get("source_paths") if isinstance(item, dict) else None
        if isinstance(paths, list) and old_rel in paths:
            item["source_paths"] = list(dict.fromkeys(new_rel if p == old_rel else p for p in paths))
            changed += 1
    if changed:
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return changed


def delete_card(vault: Path, rel: str) -> bool:
    if snapshot_before_write(vault, rel, op="delete", command="dedup-cards") is None:
        return False
    (vault / rel).unlink()
    best_effort_vault_rag_drop(rel)
    return True


def _union_merged_frontmatter(vault: Path, keep: str, dropped: str) -> None:
    from ..obsidian_format import _parse_existing_frontmatter, ensure_frontmatter

    keep_path, dropped_path = vault / keep, vault / dropped
    if not keep_path.is_file() or not dropped_path.is_file():
        return
    dropped_fm = _parse_existing_frontmatter(dropped_path.read_text(encoding="utf-8", errors="replace"))
    aliases = [str(a) for a in (dropped_fm.get("aliases") or []) if str(a).strip()]
    sources = [str(s) for s in (dropped_fm.get("sources") or []) if str(s).strip()]
    if not aliases and not sources:
        return
    keep_text = keep_path.read_text(encoding="utf-8", errors="replace")
    keep_fm = _parse_existing_frontmatter(keep_text)
    have_a = set(keep_fm.get("aliases") or [])
    have_s = set(keep_fm.get("sources") or [])
    if all(a in have_a for a in aliases) and all(s in have_s for s in sources):
        return
    merged = ensure_frontmatter(keep_text, aliases=aliases, sources=sources)
    if merged != keep_text:
        keep_path.write_text(merged if merged.endswith("\n") else merged + "\n", encoding="utf-8")


def _merge_one(vault: Path, cluster: dict[str, Any], item: dict[str, Any], writer_model: str) -> dict[str, Any]:
    from .curation import synthesize_curated_note

    keep, rel = cluster["keep"], item["rel"]
    if not (vault / keep).is_file() or not (vault / rel).is_file():
        return {"rel": rel, "ok": True, "skipped": "missing file"}
    task = {
        "title": cluster["keep_title"],
        "family": keep.split("/", 1)[0],
        "dest_rel": keep,
        "rels": [rel],
        "aliases": [item["title"]],
        "tags": [],
        "reason": "dedup-cards",
    }
    res = synthesize_curated_note(vault, task, writer_model=writer_model)
    if not res.get("ok"):
        return {"rel": rel, "ok": False, "error": res.get("error") or res.get("problems")}
    _union_merged_frontmatter(vault, keep, rel)
    relinked = rewrite_links(vault, rel, keep)
    remap_wiki_state(vault, rel, keep)
    return {"rel": rel, "ok": delete_card(vault, rel), "relinked": relinked, "retention": res.get("retention")}


def run_dedup_cards(vault: Path, *, apply: bool = False, writer_model: str = "") -> dict[str, Any]:
    if not apply:
        clusters = find_clusters(vault)
        (vault / REPORT_REL).write_text(_report(vault, clusters), encoding="utf-8")
        (vault / PLAN_REL).write_text(json.dumps(clusters, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "dry_run": True, "clusters": len(clusters), "report": REPORT_REL}
    plan_path = vault / PLAN_REL
    if not plan_path.is_file():
        return {"ok": False, "error": f"run dedup-cards --dry-run and review {REPORT_REL} first"}
    results, failed = [], []
    for cluster in json.loads(plan_path.read_text(encoding="utf-8")):
        retry = []
        for item in cluster["merge"]:
            try:
                out = _merge_one(vault, cluster, item, writer_model)
            except Exception as exc:
                out = {"rel": item["rel"], "ok": False, "error": f"{type(exc).__name__}: {exc}"}
            logging.info("[dedup-cards] %s -> %s: %s", item["rel"], cluster["keep"], out)
            results.append(out)
            if not out["ok"]:
                retry.append(item)
        if retry:
            failed.append({**cluster, "merge": retry})
    if failed:
        plan_path.write_text(json.dumps(failed, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        plan_path.unlink()
    return {"ok": not failed, "applied": results, "failed": sum(len(c["merge"]) for c in failed)}
