"""Family layout review: migrate notes, heal weak notes, build thematic canvases."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from langchain_core.messages import HumanMessage, SystemMessage

from .. import config
from ..gpu_lock import acquire_gpu
from ..harness import run_agent_loop
from ..llm import extract_message_text, make_chat_openai
from ..obsidian_format import (
    FRONTMATTER_RE,
    ensure_frontmatter,
    has_frontmatter,
    parse_wikilink,
    sanitize_obsidian_note,
    today_iso,
    validate_canvas_json,
)
from ..revisions import snapshot_before_write
from ..safety import assert_family_move_delete, assert_family_note_rel, assert_obsidian_writable
from ..skills import with_skills
from ..temporal import EVOLUTION_HEADING, merge_inplace_with_evolution, upsert_temporal_frontmatter
from ..tools import tool_obsidian_put

STUB_CHARS = 450
WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
FAMILY_FM_RE = re.compile(r"(?m)^family:\s*[\"']?([^\"'\n]+)[\"']?\s*$")
HOME_LINK_RE = re.compile(r"\[\[([^\]|#]+)/_HOME(?:\|[^\]]+)?\]\]")


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def state_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "family-review-state.json"


def _with_vault_env(vault: Path):
    prev = os.environ.get("SECOND_BRAIN_VAULT")
    os.environ["SECOND_BRAIN_VAULT"] = str(vault)

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            if prev is not None:
                os.environ["SECOND_BRAIN_VAULT"] = prev
            else:
                os.environ.pop("SECOND_BRAIN_VAULT", None)

    return _Ctx()


def _norm_rel(rel: str) -> str:
    return (rel or "").replace("\\", "/").lstrip("/")


def _link_targets_for_rel(rel: str) -> set[str]:
    norm = _norm_rel(rel)
    if norm.endswith(".md"):
        stem = norm[:-3]
    else:
        stem = norm
    leaf = Path(stem).name
    return {stem, leaf, norm, f"{stem}.md", f"{leaf}.md"}


def _rewrite_wikilink_inner(inner: str, old_targets: set[str], new_stem: str) -> str | None:
    target, alias, heading = parse_wikilink(inner)
    t_norm = target.replace("\\", "/").strip("/")
    if t_norm.endswith(".md"):
        t_norm = t_norm[:-3]
    candidates = {t_norm, Path(t_norm).name, f"{t_norm}.md", f"{Path(t_norm).name}.md"}
    if not (candidates & old_targets):
        return None
    rebuilt = new_stem
    if heading:
        rebuilt = f"{rebuilt}#{heading}"
    if alias:
        if r"\|" in inner:
            return f"{rebuilt}\\|{alias}"
        return f"{rebuilt}|{alias}"
    return rebuilt


def rewrite_vault_wikilinks(vault: Path, old_rel: str, new_rel: str) -> dict[str, Any]:
    """Rewrite [[wikilinks]] and canvas file refs from old_rel to new_rel across the vault."""
    old_rel = _norm_rel(old_rel)
    new_rel = _norm_rel(new_rel)
    old_targets = _link_targets_for_rel(old_rel)
    new_stem = new_rel[:-3] if new_rel.endswith(".md") else new_rel
    changed_files: list[str] = []
    replacements = 0

    skip_dirs = {".obsidian", ".trash", ".git", "_machine"}
    for path in vault.rglob("*"):
        if not path.is_file():
            continue
        if any(part in skip_dirs for part in path.parts):
            continue
        if path.suffix.lower() not in {".md", ".canvas"}:
            continue
        rel = path.relative_to(vault).as_posix()
        if rel in {old_rel, new_rel}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        original = text
        if path.suffix.lower() == ".md":

            def _sub(m: re.Match[str]) -> str:
                nonlocal replacements
                rebuilt = _rewrite_wikilink_inner(m.group(1), old_targets, new_stem)
                if rebuilt is None:
                    return m.group(0)
                replacements += 1
                return f"[[{rebuilt}]]"

            text = WIKILINK_RE.sub(_sub, text)
        else:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            nodes = data.get("nodes") if isinstance(data, dict) else None
            if not isinstance(nodes, list):
                continue
            for node in nodes:
                if not isinstance(node, dict) or node.get("type") != "file":
                    continue
                file_ref = str(node.get("file") or "").replace("\\", "/").lstrip("/")
                if file_ref in old_targets or file_ref == old_rel:
                    node["file"] = new_rel
                    replacements += 1
            text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"

        if text != original:
            snapshot_before_write(vault, rel, op="relink", command="family-review")
            with _with_vault_env(vault):
                try:
                    tool_obsidian_put(rel, text if text.endswith("\n") else text + "\n")
                except Exception:  # noqa: BLE001
                    path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
            changed_files.append(rel)

    return {
        "ok": True,
        "old_rel": old_rel,
        "new_rel": new_rel,
        "replacements": replacements,
        "files": changed_files,
    }


def _update_family_frontmatter(body: str, *, family: str, title: str = "") -> str:
    text = body or ""
    if not has_frontmatter(text):
        return ensure_frontmatter(text, title=title or Path(family).name, family=family, note_type="thought")
    m = FRONTMATTER_RE.match(text.lstrip("\ufeff"))
    if not m:
        return ensure_frontmatter(text, title=title or family, family=family, note_type="thought")
    fm = m.group(1)
    rest = text.lstrip("\ufeff")[m.end() :]
    if FAMILY_FM_RE.search(fm):
        fm = FAMILY_FM_RE.sub(f'family: "{family}"', fm, count=1)
    else:
        fm = fm.rstrip() + f'\nfamily: "{family}"'
    # Retarget [[Old/_HOME]] style links in body.
    rest = HOME_LINK_RE.sub(f"[[{family}/_HOME]]", rest)
    if f"[[{family}/_HOME]]" not in rest and "[[" in rest[:400]:
        pass
    return f"---\n{fm.strip()}\n---\n{rest.lstrip()}"


def _delete_family_source(vault: Path, rel: str) -> dict[str, Any]:
    assert_family_move_delete(rel)
    path = vault / rel
    rest_ok = False
    rest_err = ""
    if config.obsidian_rest_enabled():
        try:
            from ..tools import obsidian_request, vault_url_path

            with _with_vault_env(vault):
                try:
                    status, _body = obsidian_request("DELETE", f"/vault/{vault_url_path(rel)}", timeout=6)
                    rest_ok = int(status) < 400
                    if not rest_ok:
                        rest_err = f"http={status}"
                except Exception as exc:  # noqa: BLE001
                    rest_err = f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001
            rest_err = f"{type(exc).__name__}: {exc}"
    else:
        rest_ok = True
    fs_deleted = False
    if path.is_file():
        path.unlink(missing_ok=True)
        fs_deleted = not path.exists()
    if not rest_ok:
        logging.warning(
            "family_review delete REST failed for %s (%s); fs_deleted=%s",
            rel,
            rest_err or "unknown",
            fs_deleted,
        )
    return {
        "rel": rel,
        "rest_ok": rest_ok,
        "rest_error": rest_err,
        "fs_deleted": fs_deleted,
        "rest_delete_failed": not rest_ok,
    }


def move_vault_note(
    vault: Path,
    src_rel: str,
    dest_family: str,
    *,
    dest_name: str = "",
    dry_run: bool = False,
    reason: str = "",
) -> dict[str, Any]:
    src = assert_family_note_rel(src_rel)
    src_path = vault / src
    if not src_path.is_file():
        raise FileNotFoundError(src)
    family = config.discover_or_register_family(dest_family, vault=vault)
    name = (dest_name or Path(src).name).strip()
    if not name.endswith(".md"):
        name = f"{name}.md"
    dest = f"{family}/{name}"
    if dest == src:
        return {"ok": True, "src": src, "dest": dest, "moved": False, "reason": "same_path"}
    if (vault / dest).exists() and dest != src:
        stem = Path(name).stem
        dest = f"{family}/{stem}-migrated.md"
    body = src_path.read_text(encoding="utf-8", errors="replace")
    title_m = re.search(r"(?m)^#\s+(.+)$", body)
    title = title_m.group(1).strip() if title_m else Path(name).stem
    new_body = _update_family_frontmatter(body, family=family, title=title)
    new_body = sanitize_obsidian_note(new_body, note_rel=dest, vault_root=str(vault))
    if not new_body.endswith("\n"):
        new_body += "\n"

    out: dict[str, Any] = {
        "ok": True,
        "src": src,
        "dest": dest,
        "family": family,
        "dry_run": dry_run,
        "reason": reason or "",
        "moved": False,
    }
    if dry_run:
        out["preview_chars"] = len(new_body)
        return out

    snapshot_before_write(vault, src, op="move", command="family-review")
    assert_obsidian_writable(dest)
    with _with_vault_env(vault):
        tool_obsidian_put(dest, new_body)
    if not (vault / dest).is_file():
        (vault / dest).parent.mkdir(parents=True, exist_ok=True)
        (vault / dest).write_text(new_body, encoding="utf-8")
    relink = rewrite_vault_wikilinks(vault, src, dest)
    delete_meta = _delete_family_source(vault, src)
    out["moved"] = True
    out["relink"] = relink
    out["delete"] = delete_meta
    if delete_meta.get("rest_delete_failed"):
        out["rest_delete_failed"] = True
    logging.info(
        "family-review move %s -> %s replacements=%s rest_ok=%s",
        src,
        dest,
        relink.get("replacements"),
        delete_meta.get("rest_ok"),
    )
    return out


def iter_family_notes(vault: Path, family: str) -> list[Path]:
    root = vault / family
    if not root.is_dir():
        return []
    out: list[Path] = []
    for path in root.rglob("*.md"):
        if not path.is_file():
            continue
        rel = path.relative_to(vault).as_posix()
        if "/_machine/" in f"/{rel}/" or path.name.startswith("_"):
            continue
        out.append(path)
    return sorted(out)


_HUB_ONLY_NAMES = frozenset({"_Index.md", "_HOME.md", "_MOC.md"})


def prune_empty_family_dirs(vault: Path, families: list[str] | None = None) -> list[str]:
    """Remove family dirs that only have hub stubs (_Index/_HOME) after moves/splits."""
    targets = [str(x).strip() for x in (families or config.vault_families()) if str(x).strip()]
    pruned: list[str] = []
    for name in targets:
        if name in config._SYSTEM_VAULT_TOP_DIRS or name.startswith("."):
            continue
        root = vault / name
        if not root.is_dir():
            continue
        notes = iter_family_notes(vault, name)
        if notes:
            continue
        leftover = [p for p in root.rglob("*") if p.is_file()]
        non_hub = [p for p in leftover if p.name not in _HUB_ONLY_NAMES and not p.name.startswith(".")]
        if non_hub:
            continue
        try:
            for path in leftover:
                path.unlink(missing_ok=True)
            # Remove empty dirs bottom-up.
            for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                if path.is_dir():
                    try:
                        path.rmdir()
                    except OSError:
                        pass
            root.rmdir()
        except OSError as exc:
            logging.warning("prune empty family %s failed: %s", name, exc)
            continue
        # Drop from custom-families.json if present.
        try:
            custom_path = vault / "Raw" / "_machine" / "custom-families.json"
            if custom_path.is_file():
                data = json.loads(custom_path.read_text(encoding="utf-8"))
                fams = [f for f in (data.get("families") or []) if f != name]
                if len(fams) != len(data.get("families") or []):
                    data["families"] = fams
                    custom_path.write_text(
                        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
        except Exception as exc:  # noqa: BLE001
            logging.warning("prune custom-families cleanup %s: %s", name, exc)
        pruned.append(name)
        logging.info("family-review pruned empty family dir %s", name)
    return pruned


def note_quality_flags(vault: Path, rel: str, body: str, *, broken_from: set[str] | None = None) -> list[str]:
    flags: list[str] = []
    text = body or ""
    if len(text.strip()) < STUB_CHARS:
        flags.append("stub")
    if not has_frontmatter(text):
        flags.append("missing_frontmatter")
    if broken_from and rel in broken_from:
        flags.append("broken_links")
    if "```md\nuser:" in text or text.count("\nuser:") > 3:
        flags.append("chat_residue")
    if not re.search(r"(?m)^##\s+", text) and len(text) > STUB_CHARS:
        flags.append("flat_structure")
    return flags


def detect_heal_candidates(
    vault: Path,
    *,
    families: list[str] | None = None,
    max_notes: int = 40,
    graph_broken: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    broken_from = {str(b.get("from") or "") for b in (graph_broken or []) if b.get("from")}
    targets = families or list(config.vault_families())
    candidates: list[dict[str, Any]] = []
    for fam in targets:
        for path in iter_family_notes(vault, fam):
            rel = path.relative_to(vault).as_posix()
            body = path.read_text(encoding="utf-8", errors="replace")
            flags = note_quality_flags(vault, rel, body, broken_from=broken_from)
            if not flags:
                continue
            candidates.append(
                {
                    "rel": rel,
                    "family": fam,
                    "flags": flags,
                    "chars": len(body),
                    "action": "heal",
                }
            )
            if len(candidates) >= max_notes:
                return candidates
    return candidates


def heal_family_note(
    vault: Path,
    rel: str,
    *,
    dry_run: bool = False,
    model: str = "",
    max_steps: int = 6,
    max_tokens: int = 4000,
) -> dict[str, Any]:
    src = assert_family_note_rel(rel)
    path = vault / src
    if not path.is_file():
        raise FileNotFoundError(src)
    body = path.read_text(encoding="utf-8", errors="replace")
    family = src.split("/", 1)[0]
    flags = note_quality_flags(vault, src, body)
    out: dict[str, Any] = {
        "ok": True,
        "rel": src,
        "family": family,
        "flags": flags,
        "dry_run": dry_run,
        "healed": False,
    }
    if dry_run:
        return out

    snapshot_before_write(vault, src, op="heal", command="family-review")
    dmodel = (model or config.decision_model()).strip()
    system = with_skills(
        (
            f"You are healing a weak Obsidian family note under `{family}/`.\n"
            "Improve structure using Obsidian markdown best practices: YAML frontmatter, H1, "
            "clear ## sections, callouts (> [!abstract], > [!info]), valid [[wikilinks]], "
            f"and a link to [[{family}/_HOME]]. Keep factual content; do not invent sources.\n"
            "Preserve source_date/as_of/priority/provenance; append ## Эволюция решений when decisions change.\n"
            "Return ONLY the full rewritten markdown note (no fences, no commentary)."
        ),
        ("obsidian-markdown", "epistemic-temporal-memory", "second-brain-pkm"),
    )
    task = (
        f"Heal note `{src}` (flags={flags}).\n\n"
        f"CURRENT NOTE:\n```md\n{body[:12000]}\n```\n\n"
        "Use vault_rag / obsidian_search / obsidian_get if you need neighbor notes to fix links. "
        "Do not call obsidian_put; return the final markdown in your answer."
    )
    def _compat_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        params = inspect.signature(fn).parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return fn(*args, **kwargs)
        return fn(*args, **{k: v for k, v in kwargs.items() if k in params})

    try:
        with _with_vault_env(vault):
            result = _compat_call(
                run_agent_loop,
                task=task,
                model=dmodel,
                system_prompt=system,
                include_tools=set(
                    config.pipeline_tools(
                        "family_heal",
                        frozenset(
                            {
                                "sequentialthinking",
                                "vault_rag",
                                "vault_grep",
                                "obsidian_search",
                                "obsidian_list",
                                "obsidian_get",
                                "list_skills",
                                "load_skill",
                            }
                        ),
                    )
                ),
                max_steps=max_steps,
                max_tokens=max_tokens,
                session_id=f"family-heal-{family.lower()}",
                agent_name="family-heal",
                target_note=src,
                allowed_write_paths={src},
                max_written_notes=1,
                thinking=True,
            )
        answer = str(result.get("answer") or "").strip()
    except Exception as exc:  # noqa: BLE001
        logging.warning("family-heal agent failed %s: %s — heuristic heal", src, exc)
        answer = ""

    if answer.startswith("```"):
        answer = re.sub(r"^```(?:md|markdown)?\s*", "", answer)
        answer = re.sub(r"\s*```$", "", answer).strip()
    if len(answer) < max(200, len(body) // 4):
        # Heuristic fallback: frontmatter + abstract callout + home link.
        healed = _update_family_frontmatter(body, family=family)
        if "> [!abstract]" not in healed:
            healed = healed.rstrip() + "\n\n> [!abstract] Summary\n> Needs editorial pass after family-review heal.\n"
        if f"[[{family}/_HOME]]" not in healed:
            healed = healed.rstrip() + f"\n\nSee also: [[{family}/_HOME]]\n"
        answer = healed
    answer = sanitize_obsidian_note(answer, note_rel=src, vault_root=str(vault))
    answer = _update_family_frontmatter(answer, family=family)
    as_of = today_iso()
    if body.strip() and answer.strip() and answer.strip() != body.strip():
        answer = merge_inplace_with_evolution(
            body,
            answer,
            as_of=as_of,
            evolution_bullet="family-review heal / rewrite",
        )
    else:
        answer = upsert_temporal_frontmatter(answer, as_of=as_of, updated=as_of)
    if EVOLUTION_HEADING not in answer and EVOLUTION_HEADING in body:
        answer = merge_inplace_with_evolution(body, answer, as_of=as_of)
    if not answer.endswith("\n"):
        answer += "\n"
    with _with_vault_env(vault):
        tool_obsidian_put(src, answer)
    if not path.is_file() or path.read_text(encoding="utf-8", errors="replace") != answer:
        path.write_text(answer, encoding="utf-8")
    out["healed"] = True
    out["chars"] = len(answer)
    return out


def _hex_id(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def normalize_canvas_ids(data: dict[str, Any], *, family: str) -> dict[str, Any]:
    nodes = data.get("nodes") if isinstance(data, dict) else None
    edges = data.get("edges") if isinstance(data, dict) else None
    if not isinstance(nodes, list):
        nodes = []
    if not isinstance(edges, list):
        edges = []
    id_map: dict[str, str] = {}
    for i, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        old = str(node.get("id") or f"n{i}")
        new = old if re.fullmatch(r"[0-9a-f]{16}", old) else _hex_id(f"{family}:node:{old}:{i}")
        id_map[old] = new
        node["id"] = new
        if node.get("type") not in {"file", "text", "link", "group"}:
            node["type"] = "text"
            node.setdefault("text", str(node.get("label") or node.get("file") or family))
        for key in ("x", "y", "width", "height"):
            try:
                node[key] = int(node.get(key) or 0)
            except (TypeError, ValueError):
                node[key] = 0
        if node["width"] <= 0:
            node["width"] = 360
        if node["height"] <= 0:
            node["height"] = 120
    for i, edge in enumerate(edges):
        if not isinstance(edge, dict):
            continue
        old = str(edge.get("id") or f"e{i}")
        edge["id"] = old if re.fullmatch(r"[0-9a-f]{16}", old) else _hex_id(f"{family}:edge:{old}:{i}")
        fr = str(edge.get("fromNode") or "")
        to = str(edge.get("toNode") or "")
        edge["fromNode"] = id_map.get(fr, fr if re.fullmatch(r"[0-9a-f]{16}", fr) else _hex_id(f"{family}:missing:{fr}"))
        edge["toNode"] = id_map.get(to, to if re.fullmatch(r"[0-9a-f]{16}", to) else _hex_id(f"{family}:missing:{to}"))
        edge.setdefault("fromSide", "bottom")
        edge.setdefault("toSide", "top")
        edge.setdefault("toEnd", "arrow")
    return {"nodes": [n for n in nodes if isinstance(n, dict)], "edges": [e for e in edges if isinstance(e, dict)]}


def build_family_canvas_fallback(vault: Path, family: str, *, limit: int = 12) -> dict[str, Any]:
    notes = iter_family_notes(vault, family)[:limit]
    home_rel = f"{family}/_HOME.md"
    home_id = _hex_id(f"{family}:home")
    nodes: list[dict[str, Any]] = [
        {
            "id": home_id,
            "type": "file" if (vault / home_rel).is_file() else "text",
            "file": home_rel if (vault / home_rel).is_file() else None,
            "text": None if (vault / home_rel).is_file() else f"# {family}",
            "x": 0,
            "y": 0,
            "width": 420,
            "height": 180,
            "color": "5",
        }
    ]
    if not (vault / home_rel).is_file():
        nodes[0].pop("file", None)
    else:
        nodes[0].pop("text", None)
    edges: list[dict[str, Any]] = []
    cols = 3
    for idx, path in enumerate(notes):
        rel = path.relative_to(vault).as_posix()
        nid = _hex_id(f"{family}:note:{rel}")
        col = idx % cols
        row = idx // cols
        nodes.append(
            {
                "id": nid,
                "type": "file",
                "file": rel,
                "x": (col - 1) * 480,
                "y": 260 + row * 200,
                "width": 400,
                "height": 140,
            }
        )
        edges.append(
            {
                "id": _hex_id(f"{family}:edge:{home_id}:{nid}"),
                "fromNode": home_id,
                "fromSide": "bottom",
                "toNode": nid,
                "toSide": "top",
                "toEnd": "arrow",
            }
        )
    return {"nodes": nodes, "edges": edges}


def write_family_canvas(
    vault: Path,
    family: str,
    canvas: dict[str, Any] | None = None,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    data = normalize_canvas_ids(canvas or build_family_canvas_fallback(vault, family), family=family)
    problems = validate_canvas_json(data)
    rel = f"{family}/_Map.canvas"
    out = {
        "ok": not problems,
        "rel": rel,
        "family": family,
        "dry_run": dry_run,
        "problems": problems,
        "nodes": len(data.get("nodes") or []),
        "edges": len(data.get("edges") or []),
        "written": False,
    }
    if dry_run or problems:
        return out
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    snapshot_before_write(vault, rel, op="canvas", command="family-review")
    with _with_vault_env(vault):
        try:
            tool_obsidian_put(rel, payload)
        except Exception:  # noqa: BLE001
            (vault / family).mkdir(parents=True, exist_ok=True)
            (vault / rel).write_text(payload, encoding="utf-8")
    if not (vault / rel).is_file():
        (vault / family).mkdir(parents=True, exist_ok=True)
        (vault / rel).write_text(payload, encoding="utf-8")
    _ensure_home_canvas_link(vault, family)
    out["written"] = True
    out["ok"] = True
    return out


def _ensure_home_canvas_link(vault: Path, family: str) -> None:
    home_rel = f"{family}/_HOME.md"
    home = vault / home_rel
    if not home.is_file():
        config.discover_or_register_family(family, vault=vault)
    if not home.is_file():
        return
    body = home.read_text(encoding="utf-8", errors="replace")
    marker = f"[[{family}/_Map.canvas]]"
    if marker in body:
        return
    section = f"\n## Map\n\n- {marker}\n"
    if "## Map" in body:
        return
    new_body = body.rstrip() + "\n" + section
    with _with_vault_env(vault):
        try:
            tool_obsidian_put(home_rel, new_body if new_body.endswith("\n") else new_body + "\n")
        except Exception:  # noqa: BLE001
            home.write_text(new_body if new_body.endswith("\n") else new_body + "\n", encoding="utf-8")


def _family_snapshot(vault: Path, family: str, *, limit: int = 24) -> dict[str, Any]:
    notes = []
    for path in iter_family_notes(vault, family)[:limit]:
        rel = path.relative_to(vault).as_posix()
        body = path.read_text(encoding="utf-8", errors="replace")
        title_m = re.search(r"(?m)^#\s+(.+)$", body)
        notes.append(
            {
                "rel": rel,
                "title": (title_m.group(1).strip() if title_m else path.stem)[:120],
                "chars": len(body),
                "flags": note_quality_flags(vault, rel, body),
                "preview": re.sub(r"\s+", " ", body[:240]).strip(),
            }
        )
    return {
        "family": family,
        "note_count": len(iter_family_notes(vault, family)),
        "notes": notes,
        "has_map": (vault / family / "_Map.canvas").is_file(),
        "has_home": (vault / family / "_HOME.md").is_file(),
    }


def _parse_json_object(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if not raw:
        return {}
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return {}
        try:
            data = json.loads(m.group(0))
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}


def decisions_triage_family_notes(
    vault: Path,
    family: str,
    notes: list[dict[str, Any]],
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Decisions pass: keep | move_other_family | heal_rewrite (+ dest family)."""
    from .. import decisions_client

    if not notes or not decisions_client.decisions_enabled():
        return {"moves": [], "heals": [], "disabled": True}
    if not force and not decisions_client.decisions_can_run_without_thrash(allow_if_unloaded=False):
        return {"moves": [], "heals": [], "deferred": True}

    families = [f for f in config.vault_families() if f != family][:12]
    if not families:
        families = ["Работа-DWH", "AI-Агенты-и-MCP", "Homelab-и-GPU", "Идеи"]
    family_criteria = {fam: f"move into {fam}/" for fam in families}
    family_criteria[family] = f"keep in {family}/"

    lines = [f"Family note triage for `{family}/`.", "Notes:"]
    for i, n in enumerate(notes[:16]):
        lines.append(
            f"[{i}] rel={n.get('rel')} title={n.get('title')} flags={n.get('flags')}\n"
            f"preview={(n.get('preview') or '')[:220]}"
        )
    state = "\n".join(lines)
    questions: dict[str, Any] = {}
    for i, _n in enumerate(notes[:16]):
        questions[f"v{i}"] = {
            "type": "choice",
            "instructions": f"Best verdict for note [{i}]:",
            "criteria": {
                "keep": "Correct family and quality OK",
                "move_other_family": "Belongs in a different family folder",
                "heal_rewrite": "Same family but weak/stub/broken and needs rewrite",
            },
        }
        questions[f"f{i}"] = {
            "type": "choice",
            "instructions": f"If moving note [{i}], best destination family (else keep current):",
            "criteria": family_criteria,
        }
    try:
        resp = decisions_client.ask_many(state, questions)
    except Exception as exc:  # noqa: BLE001
        logging.warning("decisions_triage_family_notes failed: %s", exc)
        return {"moves": [], "heals": [], "error": str(exc)}
    if resp.get("disabled"):
        return {"moves": [], "heals": [], "disabled": True}
    answers = resp.get("answers") or {}
    moves: list[dict[str, Any]] = []
    heals: list[str] = []
    for i, n in enumerate(notes[:16]):
        verdict = (answers.get(f"v{i}") or {}).get("choice") or "keep"
        dest = (answers.get(f"f{i}") or {}).get("choice") or family
        rel = str(n.get("rel") or "")
        if not rel:
            continue
        if verdict == "heal_rewrite":
            heals.append(rel)
        elif verdict == "move_other_family" and dest and dest != family:
            moves.append({"rel": rel, "dest_family": dest, "reason": "decision_family_triage"})
            # Moving often implies structure cleanup later; still heal stubs after move optionally.
            if n.get("flags"):
                heals.append(rel)
    return {"moves": moves, "heals": heals, "disabled": False}


def triage_family_plan(
    vault: Path,
    family: str,
    *,
    model: str = "",
    max_notes: int = 24,
) -> dict[str, Any]:
    snap = _family_snapshot(vault, family, limit=max_notes)
    known = config.vault_families()
    decision_hints = decisions_triage_family_notes(vault, family, snap.get("notes") or [], force=False)
    fallback = {
        "family": family,
        "summary": "heuristic triage",
        "moves": list(decision_hints.get("moves") or []),
        "heals": list(
            dict.fromkeys(
                [*(decision_hints.get("heals") or []), *[n["rel"] for n in snap["notes"] if n.get("flags")]]
            )
        ),
        "canvas_needed": bool(snap["note_count"] >= 5 and not snap["has_map"]),
        "canvas": None,
        "new_families": [],
    }
    if snap["note_count"] == 0:
        return fallback

    dmodel = (model or config.decision_model()).strip()
    split_needed = int(snap.get("note_count") or 0) >= 10
    system = (
        f"You are the Family Layout Reviewer for Obsidian Second Brain (`{dmodel}`).\n"
        f"Inspect notes currently under `{family}/` and decide whether some belong in another family "
        "or whether this folder must be SPLIT into narrower organic families.\n"
        "Family names MUST be Russian with tech terms "
        "(e.g. Работа-DWH, Карьера-и-Переписка, Homelab-и-GPU, AI-Агенты-и-MCP, BI-и-Дашборды).\n"
        "If note_count >= 10 or topics are mixed, propose new_families and moves to split/regroup.\n"
        "Also mark weak notes for heal and decide if this folder needs a thematic JSON Canvas.\n"
        f"Known families: {', '.join(known) if known else '(none)'}.\n"
        "Return ONLY JSON:\n"
        "{\n"
        '  "family": "' + family + '",\n'
        '  "summary": "...",\n'
        '  "new_families": ["Работа-DWH", "Карьера-и-Переписка"],\n'
        '  "moves": [{"rel": "Creative/X.md", "dest_family": "Работа-DWH", "reason": "..."}],\n'
        '  "heals": ["Работа-DWH/Y.md"],\n'
        '  "canvas_needed": true,\n'
        '  "canvas": {"nodes": [...], "edges": [...]} or null\n'
        "}\n"
        "Canvas nodes must use type file|text|group|link with x,y,width,height. Prefer file nodes for notes."
    )
    task = (
        f"Review family `{family}` snapshot:\n"
        f"{json.dumps(snap, ensure_ascii=False, indent=2)}\n\n"
        f"split_needed={split_needed}. Decide moves/heals/canvas/new_families. Do not write files."
    )
    try:
        llm = make_chat_openai(model=dmodel, temperature=0.2, max_tokens=3500, thinking=True)
        resp = llm.invoke([SystemMessage(content=system), HumanMessage(content=task)])
        answer = extract_message_text(resp, model=dmodel, phase="family-review-triage", record_usage=True) or ""
        plan = _parse_json_object(answer)
    except Exception as exc:  # noqa: BLE001
        logging.warning("family-review triage failed for %s: %s", family, exc)
        return fallback
    if not plan:
        return fallback
    plan.setdefault("family", family)
    plan.setdefault("moves", [])
    plan.setdefault("heals", fallback["heals"])
    plan.setdefault("canvas_needed", fallback["canvas_needed"])
    plan.setdefault("new_families", [])
    # Merge Decisions hints without overriding stronger LLM moves.
    if decision_hints.get("moves"):
        seen = {(m.get("rel"), m.get("dest_family")) for m in (plan.get("moves") or []) if isinstance(m, dict)}
        for m in decision_hints["moves"]:
            key = (m.get("rel"), m.get("dest_family"))
            if key not in seen:
                plan.setdefault("moves", []).append(m)
                seen.add(key)
    if decision_hints.get("heals"):
        plan["heals"] = list(dict.fromkeys([*(plan.get("heals") or []), *decision_hints["heals"]]))
    return plan


def _apply_family_plan(
    vault: Path,
    plan: dict[str, Any],
    *,
    dry_run: bool,
    model: str,
    max_moves: int,
    max_heals: int,
) -> dict[str, Any]:
    family = str(plan.get("family") or "")
    for name in plan.get("new_families") or []:
        if str(name).strip():
            config.discover_or_register_family(str(name), vault=vault)

    moved: list[dict[str, Any]] = []
    for row in (plan.get("moves") or [])[:max_moves]:
        if not isinstance(row, dict):
            continue
        rel = str(row.get("rel") or "").strip()
        dest_family = str(row.get("dest_family") or "").strip()
        if not rel or not dest_family:
            continue
        try:
            moved.append(
                move_vault_note(
                    vault,
                    rel,
                    dest_family,
                    dry_run=dry_run,
                    reason=str(row.get("reason") or ""),
                )
            )
        except Exception as exc:  # noqa: BLE001
            moved.append({"ok": False, "rel": rel, "error": str(exc)})

    healed: list[dict[str, Any]] = []
    heal_rels = [str(x).strip() for x in (plan.get("heals") or []) if str(x).strip()]
    for rel in heal_rels[:max_heals]:
        # Skip notes that were moved away.
        if any(m.get("src") == rel and m.get("moved") for m in moved):
            continue
        if not (vault / rel).is_file() and not dry_run:
            continue
        try:
            healed.append(heal_family_note(vault, rel, dry_run=dry_run, model=model))
        except Exception as exc:  # noqa: BLE001
            healed.append({"ok": False, "rel": rel, "error": str(exc)})

    canvas_out: dict[str, Any] | None = None
    if plan.get("canvas_needed"):
        canvas_data = plan.get("canvas") if isinstance(plan.get("canvas"), dict) else None
        if not canvas_data:
            # Ask LLM for canvas with json-canvas skill when needed and none provided.
            canvas_data = _generate_family_canvas_llm(vault, family, model=model) if not dry_run else None
        canvas_out = write_family_canvas(vault, family, canvas_data, dry_run=dry_run)

    pruned: list[str] = []
    if not dry_run:
        prune_targets = {family}
        for row in moved:
            if isinstance(row, dict) and row.get("src"):
                prune_targets.add(str(row["src"]).split("/", 1)[0])
        for name in plan.get("new_families") or []:
            if str(name).strip():
                prune_targets.add(config.normalize_family_name(str(name)))
        pruned = prune_empty_family_dirs(vault, sorted(prune_targets))

    return {
        "family": family,
        "summary": plan.get("summary") or "",
        "moved": moved,
        "healed": healed,
        "canvas": canvas_out,
        "canvas_needed": bool(plan.get("canvas_needed")),
        "pruned_empty_families": pruned,
        "new_families": list(plan.get("new_families") or []),
    }


def _generate_family_canvas_llm(vault: Path, family: str, *, model: str = "") -> dict[str, Any] | None:
    snap = _family_snapshot(vault, family, limit=20)
    dmodel = (model or config.decision_model()).strip()
    system = with_skills(
        (
            f"Build a thematic Obsidian JSON Canvas for family `{family}`.\n"
            "Return ONLY a JSON object with keys nodes and edges. "
            "Use 16-char hex ids when possible; invalid ids will be normalized. "
            "Include a group per cluster and file nodes for important notes."
        ),
        ("json-canvas",),
    )
    task = f"Family snapshot:\n{json.dumps(snap, ensure_ascii=False, indent=2)}\n\nReturn canvas JSON only."
    try:
        llm = make_chat_openai(model=dmodel, temperature=0.2, max_tokens=3500, thinking=False)
        resp = llm.invoke([SystemMessage(content=system), HumanMessage(content=task)])
        answer = extract_message_text(resp, model=dmodel, phase="family-review-canvas", record_usage=True) or ""
        data = _parse_json_object(answer)
        if isinstance(data.get("nodes"), list):
            return data
    except Exception as exc:  # noqa: BLE001
        logging.warning("family canvas llm failed for %s: %s", family, exc)
    return None


def run_family_review(
    vault: Path,
    *,
    family: str = "",
    families: list[str] | None = None,
    max_notes: int = 24,
    max_moves: int = 12,
    max_heals: int = 8,
    dry_run: bool = False,
    model: str = "",
    skip_triage_llm: bool = False,
) -> dict[str, Any]:
    lock = acquire_gpu(vault, "family-review")
    try:
        if family:
            targets = [family]
        elif families:
            targets = families
        else:
            targets = list(config.vault_families())

        # Seed heal candidates from graph-lint broken links when available.
        graph_broken: list[dict[str, str]] = []
        lint_path = vault / "Wiki" / "_machine" / "graph-lint-state.json"
        if lint_path.is_file():
            try:
                lint = json.loads(lint_path.read_text(encoding="utf-8"))
                graph_broken = list(lint.get("broken") or [])
            except (OSError, json.JSONDecodeError):
                graph_broken = []

        results: list[dict[str, Any]] = []
        for fam in targets:
            if not (vault / fam).is_dir():
                results.append({"family": fam, "skipped": True, "reason": "missing_dir"})
                continue
            if skip_triage_llm:
                heals = [
                    c["rel"]
                    for c in detect_heal_candidates(
                        vault, families=[fam], max_notes=max_notes, graph_broken=graph_broken
                    )
                ]
                plan = {
                    "family": fam,
                    "summary": "heuristic",
                    "moves": [],
                    "heals": heals,
                    "canvas_needed": len(iter_family_notes(vault, fam)) >= 5
                    and not (vault / fam / "_Map.canvas").is_file(),
                    "canvas": None,
                    "new_families": [],
                }
            else:
                plan = triage_family_plan(vault, fam, model=model, max_notes=max_notes)
                # Merge detector heals.
                auto = {
                    c["rel"]
                    for c in detect_heal_candidates(
                        vault, families=[fam], max_notes=max_notes, graph_broken=graph_broken
                    )
                }
                heals = list(dict.fromkeys([*(plan.get("heals") or []), *auto]))
                plan["heals"] = heals
            applied = _apply_family_plan(
                vault,
                plan,
                dry_run=dry_run,
                model=model,
                max_moves=max_moves,
                max_heals=max_heals,
            )
            results.append(applied)

        # Refresh hubs for touched families when applying.
        hubs_out: dict[str, Any] = {}
        if not dry_run:
            try:
                from .hubs import run_hubs_update

                touched = sorted(
                    {
                        str(r.get("family") or "")
                        for r in results
                        if r.get("family") and not r.get("skipped")
                    }
                )
                if touched:
                    hubs_out = run_hubs_update(vault, apply=True, families=touched)
            except Exception as exc:  # noqa: BLE001
                logging.warning("family-review hubs-update failed: %s", exc)
                hubs_out = {"ok": False, "error": str(exc)}

        state = {
            "version": 1,
            "updated_at": now_utc(),
            "dry_run": dry_run,
            "families": [r.get("family") for r in results],
            "results": results,
        }
        path = state_path(vault)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {
            "ok": True,
            "dry_run": dry_run,
            "families": len(results),
            "results": results,
            "hubs": hubs_out,
        }
    finally:
        lock.release()
