from __future__ import annotations

from pathlib import Path

import pytest

from second_brain import config
from second_brain.pipelines import wiki_audit
from second_brain.wiki_schema import Provenance, provenance_report

CITED = """---
title: Docker
type: technology
---
# Docker

## What it is

- Docker packages applications into containers with isolated filesystems [[Wiki/Technologies/Containers]]
- The engine daemon exposes a REST API over a unix socket https://docs.example.org/engine
Images are built in layers and cached between builds on the same host [1]

## Sources

- Docker engine reference, plain text entry without any link at all
"""

UNCITED = """# Docker

## What it is

- Docker packages applications into containers with isolated filesystems
- The engine daemon exposes a REST API over a unix socket
Images are built in layers and cached between builds on the same host
"""


@pytest.fixture(autouse=True)
def _default_threshold(monkeypatch):
    monkeypatch.delenv("SECOND_BRAIN_WIKI_PROVENANCE_MIN_RATIO", raising=False)
    config.invalidate_yaml_cache()


def test_cited_page_passes() -> None:
    report = provenance_report(CITED)
    assert report == Provenance(total_claims=3, cited_claims=3)
    assert report.ratio == 1.0


def test_uncited_page_fails() -> None:
    report = provenance_report(UNCITED)
    assert report.total_claims == 3
    assert report.cited_claims == 0
    assert report.ratio < config.wiki_provenance_min_ratio()


def test_footnote_and_url_markers_count() -> None:
    md = (
        "# T\n\n"
        "- Claim one has several words in it [^2]\n"
        "- Claim two has several words in it http://host/page\n"
        "- Claim three has several words in it\n"
    )
    assert provenance_report(md) == Provenance(3, 2)


def test_code_headings_frontmatter_and_tables_ignored() -> None:
    md = (
        "---\ntitle: X\ntags: [a, b, c, d, e]\n---\n"
        "# Heading with several words and no source\n\n"
        "```bash\ndocker run --rm -it some image without any citation here\n```\n\n"
        "| a | b |\n|---|---|\n\n"
        "- Cited bullet with enough words [[Wiki/Note]]\n"
    )
    assert provenance_report(md) == Provenance(1, 1)


def test_sources_section_and_short_lines_ignored() -> None:
    md = (
        "# T\n\n- Cited bullet with enough words [[Wiki/Note]]\n- too short\n\n"
        "## Sources\n\n### Vault\n\n- uncited sources entry with many words here\n"
        "\n## Источники\n\n- еще одна запись без ссылки но с словами\n"
    )
    assert provenance_report(md) == Provenance(1, 1)


def test_empty_body_ratio_is_one() -> None:
    for md in ("", "---\ntitle: X\n---\n# Title\n\n## Sources\n"):
        report = provenance_report(md)
        assert report.total_claims == 0
        assert report.ratio == 1.0


def test_min_ratio_env_override_and_clamp(monkeypatch) -> None:
    assert config.wiki_provenance_min_ratio() == 0.2
    monkeypatch.setenv("SECOND_BRAIN_WIKI_PROVENANCE_MIN_RATIO", "7")
    assert config.wiki_provenance_min_ratio() == 1.0
    monkeypatch.setenv("SECOND_BRAIN_WIKI_PROVENANCE_MIN_RATIO", "-1")
    assert config.wiki_provenance_min_ratio() == 0.0
    monkeypatch.setenv("SECOND_BRAIN_WIKI_PROVENANCE_MIN_RATIO", "nope")
    assert config.wiki_provenance_min_ratio() == 0.2


def _audit(monkeypatch, tmp_path: Path, md: str) -> dict:
    monkeypatch.setattr(wiki_audit, "read_page", lambda vault, page: md)
    item = {"name": "Docker", "kind": "technology", "page_path": "Wiki/Technologies/Docker.md"}
    return wiki_audit.audit_one(
        tmp_path, item, dict(item), model="m", max_tokens=800, dry_run=True
    )


def test_audit_one_flags_uncited_page_without_judge(monkeypatch, tmp_path: Path) -> None:
    def boom(**kwargs):
        raise AssertionError("judge must not run")

    def no_web(*args, **kwargs):
        raise AssertionError("web must not run")

    monkeypatch.setattr(wiki_audit, "judge_claims", boom)
    monkeypatch.setattr(wiki_audit, "tool_web_search", no_web)
    out = _audit(monkeypatch, tmp_path, UNCITED)
    assert out["verdict"] == "needs_fix"
    assert out["reason"] == "provenance_low"
    assert out["reasons"] == ["provenance_low"]
    assert out["provenance"]["total_claims"] == 3
    assert out["provenance"]["cited_claims"] == 0


def test_audit_one_cited_page_reaches_judge(monkeypatch, tmp_path: Path) -> None:
    calls: list[str] = []

    def fake_judge(**kwargs):
        calls.append(kwargs["name"])
        return {"verdict": "pass", "reasons": [], "suspicious_claims": []}

    monkeypatch.setattr(wiki_audit, "judge_claims", fake_judge)
    monkeypatch.setattr(wiki_audit, "_gather_web", lambda name, kind, md: ("", {}))
    out = _audit(monkeypatch, tmp_path, CITED)
    assert calls == ["Docker"]
    assert out["verdict"] == "pass"
    assert "provenance" not in out
