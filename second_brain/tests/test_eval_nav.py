from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from second_brain import eval_nav as en

FIXTURE = Path(__file__).parent / "fixtures" / "eval_nav"
QUESTIONS = FIXTURE / "questions.yaml"

MVCC = "Wiki/Concepts/mvcc.md"
CGROUPS = "Wiki/Terms/cgroups.md"
POSTGRES = "Wiki/Technologies/postgres.md"
DOCKER = "Wiki/Technologies/docker.md"
WAL = "Wiki/Terms/write-ahead-log.md"

ONE_HOP = en.Question("How does PostgreSQL keep readers from blocking writers?", (MVCC,))
TWO_HOP = en.Question("How does Docker keep one container from starving its neighbours?", (CGROUPS,))
NOT_ON_HOME = en.Question("What is a write-ahead log?", (WAL,))


def stub_backend(pages: list[str]):
    calls: list[tuple[str, int]] = []

    def backend(vault: Path, query: str, k: int) -> list[dict[str, Any]]:
        calls.append((query, k))
        return [{"path": p, "heading": "", "score": 1.0} for p in pages]

    backend.calls = calls  # type: ignore[attr-defined]
    return backend


def test_load_questions_from_fixture() -> None:
    qs = en.load_questions(QUESTIONS)
    assert len(qs) == 20
    assert all(isinstance(q.gold_paths, tuple) and q.gold_paths for q in qs)
    assert qs[0] == en.Question("What is Docker?", (DOCKER,))


def test_load_questions_rejects_missing_gold(tmp_path: Path) -> None:
    bad = tmp_path / "q.yaml"
    bad.write_text("- question: no gold here\n", encoding="utf-8")
    with pytest.raises(ValueError):
        en.load_questions(bad)


def test_corpus_excludes_home_and_service_pages() -> None:
    pages = en.wiki_pages(FIXTURE)
    assert len(pages) == 18
    assert not any(Path(p).name.startswith("_") for p in pages)


def test_nav_reaches_one_hop_page() -> None:
    res = en.run_nav(FIXTURE, ONE_HOP, hops=1)
    assert res.hit
    assert POSTGRES in res.found and MVCC in res.found


def test_nav_reaches_two_hop_page_only_with_two_hops() -> None:
    assert en.run_nav(FIXTURE, TWO_HOP, hops=2).hit
    assert not en.run_nav(FIXTURE, TWO_HOP, hops=1).hit


def test_nav_zero_hops_returns_entry_pages_only() -> None:
    res = en.run_nav(FIXTURE, ONE_HOP, hops=0)
    assert not res.hit
    assert POSTGRES in res.found
    assert MVCC not in res.found
    assert res.pages_read == 1 + len(res.found)


def test_nav_counts_distinct_pages_including_home() -> None:
    res = en.run_nav(FIXTURE, ONE_HOP, hops=2)
    assert len(set(res.found)) == len(res.found)
    assert res.pages_read == 1 + len(res.found)


def test_nav_misses_page_not_linked_from_home_without_overlap() -> None:
    res = en.run_nav(FIXTURE, NOT_ON_HOME, hops=2)
    assert not res.hit
    assert res.found == ()
    assert res.pages_read == 1


def test_nav_entry_tie_break_is_by_path(tmp_path: Path) -> None:
    wiki = tmp_path / "Wiki"
    for folder in ("Terms", "Concepts"):
        (wiki / folder).mkdir(parents=True)
        (wiki / folder / "widget.md").write_text(f"# Widget {folder}\n", encoding="utf-8")
    (wiki / "_HOME.md").write_text("[[Wiki/Terms/widget]]\n[[Wiki/Concepts/widget]]\n", encoding="utf-8")
    q = en.Question("widget", ("Wiki/Concepts/widget.md",))
    res = en.run_nav(tmp_path, q, hops=0, entries=1)
    assert res.found == ("Wiki/Concepts/widget.md",)


def test_nav_without_home_degrades_to_empty(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    shutil.copytree(FIXTURE, vault)
    (vault / "Wiki" / "_HOME.md").unlink()
    res = en.run_nav(vault, ONE_HOP, hops=2)
    assert res == en.Result((), False, 0)
    assert en.run_nav(tmp_path / "no-wiki-at-all", ONE_HOP) == en.Result((), False, 0)


def test_rag_uses_injected_backend_and_dedupes_chunks() -> None:
    backend = stub_backend([MVCC, POSTGRES, MVCC, str(FIXTURE.resolve() / WAL)])
    res = en.run_rag(FIXTURE, ONE_HOP, k=3, backend=backend)
    assert backend.calls == [(ONE_HOP.question, 3)]
    assert res.found == (MVCC, POSTGRES, WAL)
    assert res.hit
    assert res.pages_read == 3


def test_rag_miss() -> None:
    res = en.run_rag(FIXTURE, ONE_HOP, backend=stub_backend([DOCKER]))
    assert not res.hit


def test_hybrid_always_queries_rag_and_merges() -> None:
    backend = stub_backend([DOCKER])
    nav = en.run_nav(FIXTURE, ONE_HOP, hops=2)
    res = en.run_hybrid(FIXTURE, ONE_HOP, hops=2, backend=backend)
    assert backend.calls == [(ONE_HOP.question, 5)]
    assert res.hit and nav.hit
    assert set(nav.found) <= set(res.found)
    assert res.pages_read == nav.pages_read + (0 if DOCKER in nav.found else 1)


def test_hybrid_recovers_page_nav_misses() -> None:
    nav = en.run_nav(FIXTURE, NOT_ON_HOME, hops=2)
    backend = stub_backend([WAL, DOCKER])
    res = en.run_hybrid(FIXTURE, NOT_ON_HOME, hops=2, k=2, backend=backend)
    assert not nav.hit
    assert res.hit
    assert backend.calls == [(NOT_ON_HOME.question, 2)]
    assert res.pages_read == nav.pages_read + 2


def test_hybrid_does_not_double_count_pages_nav_already_read() -> None:
    q = en.Question(ONE_HOP.question, ("Wiki/Technologies/nonexistent.md",))
    nav = en.run_nav(FIXTURE, q, hops=2)
    res = en.run_hybrid(FIXTURE, q, hops=2, backend=stub_backend([MVCC, WAL]))
    assert not res.hit
    assert MVCC in nav.found
    assert res.pages_read == nav.pages_read + (0 if WAL in nav.found else 1)


def test_metrics_math() -> None:
    results = {
        "rag": [en.Result(("a",), True, 2), en.Result(("b",), False, 4)],
        "nav": [en.Result((), True, 9), en.Result((), True, 9)],
    }
    rag, nav = en.compute_metrics(results, 18)
    assert (rag.recall, rag.mean_pages_read, rag.pages_fraction, rag.corpus_pages) == (0.5, 3.0, 3 / 18, 18)
    assert (nav.recall, nav.mean_pages_read, nav.pages_fraction) == (1.0, 9.0, 0.5)


def test_metrics_empty_question_list() -> None:
    (m,) = en.compute_metrics({"nav": []}, 18)
    assert (m.recall, m.mean_pages_read, m.pages_fraction) == (0.0, 0.0, 0.0)


def test_evaluate_fixture_nav_vs_rag_differ() -> None:
    qs = en.load_questions(QUESTIONS)
    res = en.evaluate(FIXTURE, qs, ("nav", "rag"), rag_backend=stub_backend([]))
    assert sum(r.hit for r in res["nav"]) > 0
    assert sum(r.hit for r in res["rag"]) == 0
    (nav,) = en.compute_metrics({"nav": res["nav"]}, len(en.wiki_pages(FIXTURE)))
    assert nav.corpus_pages == 18
    assert nav.pages_fraction == pytest.approx(nav.mean_pages_read / 18)


def test_evaluate_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError):
        en.evaluate(FIXTURE, [ONE_HOP], ("graph",))


def test_cli_prints_table_with_corpus_size(capsys: pytest.CaptureFixture[str]) -> None:
    rc = en.main(
        ["--vault-root", str(FIXTURE), "--questions", str(QUESTIONS)],
        rag_backend=stub_backend([DOCKER]),
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "corpus: 18 wiki pages" in out
    for mode in en.MODES:
        assert any(line.startswith(mode) for line in out.splitlines())


def test_cli_json_output(capsys: pytest.CaptureFixture[str]) -> None:
    rc = en.main(
        ["--vault-root", str(FIXTURE), "--questions", str(QUESTIONS), "--modes", "nav", "--hops", "0", "--json"],
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["corpus_pages"] == 18
    assert [m["mode"] for m in payload["metrics"]] == ["nav"]
    assert len(payload["results"]["nav"]) == 20


def test_cli_unknown_mode_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    rc = en.main(["--vault-root", str(FIXTURE), "--questions", str(QUESTIONS), "--modes", "graph"])
    assert rc == 2
    assert "unknown modes" in capsys.readouterr().err


def test_cli_missing_home_does_not_crash(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    vault = tmp_path / "vault"
    shutil.copytree(FIXTURE, vault)
    (vault / "Wiki" / "_HOME.md").unlink()
    rc = en.main(["--vault-root", str(vault), "--questions", str(QUESTIONS), "--modes", "nav"])
    assert rc == 0
    assert "nav" in capsys.readouterr().out
