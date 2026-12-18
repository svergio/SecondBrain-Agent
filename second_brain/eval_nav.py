"""Retrieval-level mini-eval: does wiki navigation reach the source better or cheaper than plain RAG?

Deterministic and offline. No LLM judge. Three modes over a YAML list of
{question, gold_paths}:

- rag: top-k pages from a search backend. The default backend is
  vault_rag.search, which needs a built index (vault-rag-reindex) and an
  embedding endpoint. Tests and offline runs inject their own backend.
- nav: open Wiki/_HOME.md, pick entry pages linked from it by token overlap
  with the question, then follow wikilinks and backlinks for `hops` steps.
- hybrid: nav first, then the rag top-k merged in (always, no label-based
  trigger). Recall is the union of both modes and pages_read is nav pages plus
  the rag pages nav did not already visit.

pages_read counts distinct pages opened: nav counts _HOME plus every visited
page, rag counts distinct returned pages. Entry scoring reads page titles and
aliases from disk but that metadata scan is not counted as page reads. The
pages_read fraction is always relative to the corpus page count printed next
to it, so read the fraction together with that count.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import yaml

from .obsidian_format import parse_wikilink
from .pipelines.wiki import wiki_home_path
from .pipelines.wiki_link import collect_vault_links

MODES = ("rag", "nav", "hybrid")
ENTRY_LIMIT = 2

RagBackend = Callable[[Path, str, int], list[dict[str, Any]]]

_STOPWORDS = frozenset(
    "a an and are as at be by does do for from how in is it its of on or the to what when which who why with".split()
)
_FRONTMATTER_RE = re.compile(r"\A\ufeff?---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


@dataclass(frozen=True)
class Question:
    question: str
    gold_paths: tuple[str, ...]


@dataclass(frozen=True)
class Result:
    found: tuple[str, ...]
    hit: bool
    pages_read: int


@dataclass(frozen=True)
class ModeMetrics:
    mode: str
    questions: int
    recall: float
    mean_pages_read: float
    pages_fraction: float
    corpus_pages: int


def load_questions(path: Path) -> list[Question]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{path}: expected a YAML list of {{question, gold_paths}}")
    out: list[Question] = []
    for i, row in enumerate(data):
        if not isinstance(row, dict) or not str(row.get("question") or "").strip():
            raise ValueError(f"{path}: item {i} needs a non-empty question")
        gold = row.get("gold_paths")
        if isinstance(gold, str):
            gold = [gold]
        if not gold:
            raise ValueError(f"{path}: item {i} needs gold_paths")
        out.append(Question(str(row["question"]).strip(), tuple(str(g).strip() for g in gold)))
    return out


def tokenize(text: str) -> frozenset[str]:
    out: set[str] = set()
    for tok in re.findall(r"[a-z0-9]+", (text or "").casefold()):
        if tok in _STOPWORDS:
            continue
        if len(tok) > 3 and tok.endswith("s"):
            tok = tok[:-1]
        out.add(tok)
    return frozenset(out)


def wiki_pages(vault: Path) -> list[str]:
    wiki = vault / "Wiki"
    if not wiki.is_dir():
        return []
    out: list[str] = []
    for md in wiki.rglob("*.md"):
        rel = md.relative_to(vault).as_posix()
        if md.name.startswith("_") or "/_machine/" in f"/{rel}/":
            continue
        out.append(rel)
    return sorted(out)


def _frontmatter(text: str) -> dict[str, Any]:
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}
    try:
        data = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def _page_tokens(vault: Path, rel: str) -> frozenset[str]:
    text = (vault / rel).read_text(encoding="utf-8", errors="replace")
    fm = _frontmatter(text)
    names = [Path(rel).stem.replace("-", " ").replace("_", " "), str(fm.get("title") or "")]
    aliases = fm.get("aliases") or []
    if isinstance(aliases, str):
        aliases = [aliases]
    names.extend(str(a) for a in aliases)
    if not fm.get("title"):
        h1 = re.search(r"(?m)^#\s+(.+)$", text)
        if h1:
            names.append(h1.group(1))
    return tokenize(" ".join(names))


def _home_entries(home_text: str, pages: Sequence[str]) -> list[str]:
    by_rel = {p[:-3].casefold(): p for p in pages}
    by_stem: dict[str, str] = {}
    for p in pages:
        by_stem.setdefault(Path(p).stem.casefold(), p)
    out: list[str] = []
    for inner in _WIKILINK_RE.findall(home_text):
        target = parse_wikilink(inner)[0].strip().replace("\\", "/")
        key = target[:-3] if target.endswith(".md") else target
        page = by_rel.get(key.casefold()) or by_stem.get(Path(key).name.casefold())
        if page and page not in out:
            out.append(page)
    return out


def _neighbors(vault: Path, rel: str, corpus: frozenset[str]) -> list[str]:
    info = collect_vault_links(vault, rel)
    if not info.get("ok"):
        return []
    found = set(info.get("outgoing_links", {}).get("wiki_pages", []))
    found.update(b["path"] for b in info.get("backlinks", []))
    return sorted(found & corpus)


def _score(found: Sequence[str], gold: Sequence[str], pages_read: int) -> Result:
    gold_set = set(gold)
    return Result(tuple(found), any(p in gold_set for p in found), pages_read)


def run_nav(vault: Path, q: Question, *, hops: int = 2, entries: int = ENTRY_LIMIT) -> Result:
    home = wiki_home_path(vault)
    if not home.is_file():
        return _score((), q.gold_paths, 0)
    pages = wiki_pages(vault)
    corpus = frozenset(pages)
    q_tokens = tokenize(q.question)
    scored = []
    for rel in _home_entries(home.read_text(encoding="utf-8", errors="replace"), pages):
        overlap = len(q_tokens & _page_tokens(vault, rel))
        if overlap:
            scored.append((-overlap, rel))
    scored.sort()
    visited = [rel for _, rel in scored[: max(0, entries)]]
    seen = set(visited)
    frontier = list(visited)
    for _ in range(max(0, hops)):
        nxt: list[str] = []
        for rel in frontier:
            for n in _neighbors(vault, rel, corpus):
                if n not in seen:
                    seen.add(n)
                    nxt.append(n)
        visited.extend(nxt)
        frontier = nxt
    return _score(visited, q.gold_paths, 1 + len(visited))


def default_rag_backend(vault: Path, query: str, k: int) -> list[dict[str, Any]]:
    from . import vault_rag

    # rerank=False keeps the run free of the Decisions LLM judge
    return vault_rag.search(vault, query, k=k, rerank=False)


def _rag_pages(vault: Path, hits: Sequence[dict[str, Any]]) -> list[str]:
    root = vault.resolve()
    out: list[str] = []
    for hit in hits:
        raw = str(hit.get("path") or "").strip()
        if not raw:
            continue
        p = Path(raw)
        if p.is_absolute():
            try:
                raw = p.resolve().relative_to(root).as_posix()
            except ValueError:
                pass
        if raw not in out:
            out.append(raw)
    return out


def run_rag(vault: Path, q: Question, *, k: int = 5, backend: RagBackend | None = None) -> Result:
    hits = (backend or default_rag_backend)(vault, q.question, k)
    pages = _rag_pages(vault, hits)
    return _score(pages, q.gold_paths, len(pages))


def run_hybrid(
    vault: Path,
    q: Question,
    *,
    hops: int = 2,
    k: int = 5,
    backend: RagBackend | None = None,
) -> Result:
    nav = run_nav(vault, q, hops=hops)
    rag = run_rag(vault, q, k=k, backend=backend)
    extra = [p for p in rag.found if p not in nav.found]
    return _score([*nav.found, *extra], q.gold_paths, nav.pages_read + len(extra))


def evaluate(
    vault: Path,
    questions: Sequence[Question],
    modes: Sequence[str] = MODES,
    *,
    hops: int = 2,
    k: int = 5,
    rag_backend: RagBackend | None = None,
) -> dict[str, list[Result]]:
    unknown = [m for m in modes if m not in MODES]
    if unknown:
        raise ValueError(f"unknown modes: {', '.join(unknown)}")
    runners: dict[str, Callable[[Question], Result]] = {
        "rag": lambda q: run_rag(vault, q, k=k, backend=rag_backend),
        "nav": lambda q: run_nav(vault, q, hops=hops),
        "hybrid": lambda q: run_hybrid(vault, q, hops=hops, k=k, backend=rag_backend),
    }
    return {m: [runners[m](q) for q in questions] for m in modes}


def compute_metrics(results: dict[str, list[Result]], corpus_pages: int) -> list[ModeMetrics]:
    out: list[ModeMetrics] = []
    for mode, rows in results.items():
        n = len(rows)
        mean_read = sum(r.pages_read for r in rows) / n if n else 0.0
        out.append(
            ModeMetrics(
                mode=mode,
                questions=n,
                recall=sum(r.hit for r in rows) / n if n else 0.0,
                mean_pages_read=mean_read,
                pages_fraction=mean_read / corpus_pages if corpus_pages else 0.0,
                corpus_pages=corpus_pages,
            )
        )
    return out


def render_table(metrics: Sequence[ModeMetrics], *, hops: int, k: int) -> str:
    corpus = metrics[0].corpus_pages if metrics else 0
    n = metrics[0].questions if metrics else 0
    lines = [
        f"questions: {n}   corpus: {corpus} wiki pages   (pages_frac = mean_pages_read / {corpus})",
        f"recall: share of questions with a gold page among returned pages (rag: top {k}; nav/hybrid: hops={hops})",
        "",
        f"{'mode':<8}{'recall':>8}{'mean_pages_read':>17}{'pages_frac':>12}",
    ]
    for m in metrics:
        lines.append(f"{m.mode:<8}{m.recall:>8.2f}{m.mean_pages_read:>17.2f}{m.pages_fraction:>12.2f}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None, *, rag_backend: RagBackend | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eval-nav", description="Wiki navigation vs RAG retrieval mini-eval")
    parser.add_argument("--vault-root", default="")
    parser.add_argument("--questions", required=True)
    parser.add_argument("--modes", default=",".join(MODES))
    parser.add_argument("--hops", type=int, default=2)
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.vault_root:
        vault = Path(args.vault_root)
    else:
        from . import config

        vault = config.vault_root()
    vault = vault.expanduser().resolve()
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    questions = load_questions(Path(args.questions))
    try:
        results = evaluate(vault, questions, modes, hops=args.hops, k=args.k, rag_backend=rag_backend)
    except ValueError as exc:
        print(f"eval-nav: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"eval-nav: backend failed ({type(exc).__name__}: {exc}); rag needs a built vault-rag index", file=sys.stderr)
        return 1
    metrics = compute_metrics(results, len(wiki_pages(vault)))
    if args.json:
        payload = {
            "corpus_pages": metrics[0].corpus_pages if metrics else 0,
            "hops": args.hops,
            "k": args.k,
            "metrics": [asdict(m) for m in metrics],
            "results": {
                mode: [
                    {"question": q.question, **asdict(r)}
                    for q, r in zip(questions, rows)
                ]
                for mode, rows in results.items()
            },
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_table(metrics, hops=args.hops, k=args.k))
    return 0
