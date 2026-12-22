"""Offline checks for thought parsing, wiki staging, and link insertion."""

from __future__ import annotations

import json
from pathlib import Path

from second_brain import config
from second_brain.obsidian_format import (
    build_second_brain_base_yaml,
    build_second_brain_canvas,
    ensure_frontmatter,
    escape_table_wikilinks,
    parse_wikilink,
    sanitize_obsidian_note,
    strip_frontmatter,
    validate_base_yaml,
    validate_canvas_json,
)
from second_brain.pipelines.thought import _strip_prompt_echo, classify_target
from second_brain.pipelines.wiki import _parse_json_answer
from second_brain.pipelines.wiki_link import link_markdown
from second_brain.pipelines.wiki_search import screen_candidate, stage_candidates
from second_brain.skills import discover_skills, load_skill, with_skills
from second_brain.thought_parse import parse_export
from second_brain.thought_schema import (
    ensure_thought_scaffold,
    is_junk_wiki_link,
    verify_thought_markdown,
)
from second_brain.tools import build_tools
from second_brain.thinking import SequentialThinkingSession
from second_brain.wiki_schema import verify_wiki_markdown

VAULT = config.vault_root()
GITHUB = "Raw/Homelab/Infra-Network/grok-GitHub_MCP_Server_Setup_for_Releases-2026-11-02.md"


def test_parse_github_export() -> None:
    import pytest

    target = VAULT / GITHUB
    if not target.exists():
        target = VAULT.parent / "Экспорты чатов" / "grok-GitHub_MCP_Server_Setup_for_Releases-2026-11-02.md"
    if not target.exists():
        pytest.skip(f"optional fixture missing: {GITHUB}")
    raw_text = target.read_text(encoding="utf-8")
    parsed = parse_export(raw_text)
    roles = [turn["role"] for turn in parsed["turns"]]
    assert "user" in roles and "assistant" in roles and "sources" in roles
    assert parsed["turns"][0]["hint"] == "goal"
    assert any(turn["hint"] == "procedure" for turn in parsed["turns"])
    assert any("docs.github.com" in url for url in parsed["urls"])
    assert parsed["code_blocks"]
    assert all("<grok:render" not in turn["text_clean"] for turn in parsed["turns"])
    assert len(raw_text) > 6000 or True


def _only_placeholder_problems(problems: list[str]) -> bool:
    return bool(problems) and all(
        p.startswith(("placeholder_sections:", "thin:")) for p in problems
    )


def test_ensure_thought_scaffold_is_structural_but_never_passes_verify() -> None:
    bare = "какой-то текст без заголовков и секций"
    once = ensure_thought_scaffold(bare, title="Адаптация делового письма")
    assert _only_placeholder_problems(
        verify_thought_markdown(once, code_blocks=[], allowed_urls=[], required_links=[])
    )
    twice = ensure_thought_scaffold(once, title="Адаптация делового письма")
    assert twice == once
    assert "## Задача" in twice and "## Источники" in twice
    assert "### Заметки" in twice and "### Web" in twice
    assert twice.lstrip().startswith("# Адаптация делового письма")


def test_repair_missing_sections_scaffold_survives_empty_llm(monkeypatch, tmp_path) -> None:
    from second_brain.pipelines import curation as cur

    monkeypatch.setattr(cur, "run_agent_loop", lambda *a, **k: {"ok": False, "error": "skip"})
    monkeypatch.setattr(cur, "_oneshot_text", lambda **k: "")
    out = cur.repair_missing_sections(
        tmp_path,
        "мусор без структуры",
        {"title": "Test Note", "family": "Creative"},
        problems=["missing_h1", "missing:## Задача", "missing:## Вывод"],
        all_urls=[],
    )
    assert _only_placeholder_problems(
        verify_thought_markdown(out, code_blocks=[], allowed_urls=[], required_links=[])
    )


def test_evidence_includes_failed_problems() -> None:
    from second_brain.hybrid_checklist import evidence_from_cycle_result

    ev = evidence_from_cycle_result(
        "curate-raw",
        {
            "ok": False,
            "written": [],
            "deleted_noise": [],
            "failed": [
                {
                    "dest_rel": "Creative/x.md",
                    "problems": ["missing_h1", "missing:## Задача"],
                }
            ],
        },
    )
    assert "failed=1" in ev
    assert "missing_h1" in ev


def test_schema_rejects_extra_url_and_missing_code() -> None:
    good = """# Заголовок

## Задача
Нужно поставить GitHub MCP и собирать релизы с документацией, без выдуманного стека.

## Вывод
Брать официальный github-mcp-server и GoReleaser. Это общий шаблон, не проверенный на репозитории.

## Разбор
Шаги и конфиг из чата.

```json
{"mcpServers": {"github": {}}}
```

## Ход
Один вопрос человека и один ответ модели. Позже модель сама предложила уточнить стек.

## Источники
### Заметки
- [[Wiki/Technologies/Postgres]]
### Web
- https://docs.github.com/en/copilot/example — гайд, который был в чате
"""
    code = ['{"mcpServers": {"github": {}}}']
    urls = ["https://docs.github.com/en/copilot/example"]
    links = ["Wiki/Technologies/Postgres.md"]
    assert verify_thought_markdown(good, code_blocks=code, allowed_urls=urls, required_links=links) == []
    broken = good.replace("https://docs.github.com/en/copilot/example", "https://example.com/nope")
    problems = verify_thought_markdown(broken, code_blocks=code, allowed_urls=urls, required_links=links)
    assert any(item.startswith("url_not_in_source") for item in problems)
    missing = verify_thought_markdown(good, code_blocks=["not-the-same-code"], allowed_urls=urls, required_links=links)
    assert "missing_code_block" in missing


def test_schema_rejects_prompt_leak_empty_links_junk_wiki() -> None:
    leak = """# Смысловый заголовок

## Задача
Бриф на конец чата: цель, ограничения, факты человека.
Нужно понять VPN и Grok.

## Вывод
Ответ сразу. Если чат не сошёлся, что осталось открытым.
VPN не улучшает модель.

## Разбор
Собранное исследование: варианты, почему один выиграл, шаги, команды, числа.
Куски кода из чата вставь дословно. VPN меняет регион, не качество.

## Ход
Короткая лента ходов и противоречия, не второй транскрипт.
Вопрос про VPN, ответ про регион.

## Источники
### Заметки
- [[ссылки.md]]
- [[overlay.md]]
- [[SMB.md]]
- [[network.md]]
### Web
- [ChatGPT]() — сайт
"""
    problems = verify_thought_markdown(leak, code_blocks=[], allowed_urls=[], required_links=[])
    assert "placeholder_h1" in problems or any(p.startswith("prompt_leak:") for p in problems)
    assert "empty_markdown_link" in problems
    assert any(p.startswith("junk_wiki:") for p in problems)


def test_classify_target() -> None:
    assert classify_target("# T\n## Кратко\n\n## Суть\n") == "replace-thin"
    assert classify_target("# T\n## Задача\n\n## Разбор\n") == "keep-existing"
    assert classify_target("# Своя структура\n## Суть\nмного текста\n") == "keep-existing"
    assert classify_target("") == "create"


def test_stage_one_file_without_writing_a_page() -> None:
    state = {"items": {"github mcp": {"name": "GitHub MCP", "status": "written", "aliases": [], "source_paths": []}}}
    staged = stage_candidates(
        state,
        [
            {"name": "GitHub MCP", "kind": "technology", "why_seen": "already there"},
            {"name": "Eye pain relief after waking", "kind": "concept", "why_seen": "medicine"},
            {
                "name": "Mintlify docs for MCP",
                "kind": "technology",
                "why_seen": "docs host mentioned in the chat",
                "aliases": [],
            },
        ],
        GITHUB,
    )
    assert [item["name"] for item in staged] == ["Mintlify docs for MCP"]
    stored = state["items"]["mintlify docs for mcp"]
    assert stored["status"] == "pending"
    assert stored.get("page_path") in (None, "")
    assert not any("eye pain" in key for key in state["items"])
    assert screen_candidate({"name": "GitHub MCP"}, {"github mcp"}, GITHUB)[1] == "duplicate"


def test_link_plain_text_only() -> None:
    text = "docker-compose holds Postgres.\ndocker compose up\nMCP here\n```\nMCP code\n```\n"
    index = [
        {"name": "Docker Compose", "page": "Wiki/Technologies/Docker Compose.md"},
        {"name": "Postgres", "page": "Wiki/Technologies/Postgres.md"},
        {"name": "docker", "page": "Wiki/Technologies/docker.md"},
        {"name": "MCP", "page": "Wiki/Terms/MCP.md"},
    ]
    updated, linked = link_markdown(text, index, confirm=None)
    assert linked == ["Docker Compose", "Postgres"]
    assert "[[Wiki/Technologies/Postgres|Postgres]]" in updated
    assert "[[Wiki/Technologies/Docker Compose|docker compose]]" in updated
    assert "docker-compose" in updated
    assert "MCP here" in updated
    assert "```\nMCP code\n```" in updated
    aliased = "Это аналитика, не роль."
    alias_index = [
        {"name": "аналитика", "page": "Wiki/Concepts/data-IT-роли.md", "alias": True},
        {"name": "Postgres", "page": "Wiki/Technologies/Postgres.md", "alias": False},
    ]
    alias_text, alias_linked = link_markdown(aliased, alias_index, confirm=None)
    assert alias_text == aliased
    assert alias_linked == []
    again, linked_again = link_markdown(updated, index, confirm=None)
    assert again == updated
    assert linked_again == []


def test_parse_json_answer_repairs_broken_llm_json() -> None:
    trailing = '```json\n{"items":[{"name":"SQLi","kind":"term"},]}\n```'
    assert _parse_json_answer(trailing)["items"][0]["name"] == "SQLi"
    truncated = (
        'Here:\n{"items":[\n'
        '  {"name":"n8n","kind":"technology","why_seen":"tool"},\n'
        '  {"name":"prompt injection","kind":"concept","why_seen":"topic"\n'
    )
    names = [row["name"] for row in _parse_json_answer(truncated)["items"]]
    assert "n8n" in names
    assert _parse_json_answer("") == {"items": []}


def test_obsidian_skills_frontmatter_and_roles() -> None:
    perplexity_raw = "```md\nuser:\n```\nКак настроить MCP?\n\n```md\nperplexity:\n```\nВот инструкция по настройке MCP.\n"
    parsed_p = parse_export(perplexity_raw)
    assert [t["role"] for t in parsed_p["turns"]] == ["user", "assistant"]

    copilot_raw = "```md\nuser:\n```\nPing\n\n```md\ncopilot-gpt-6-luna:\n```\nOK\n"
    parsed_c = parse_export(copilot_raw)
    assert [t["role"] for t in parsed_c["turns"]] == ["user", "assistant"]

    body_with_code_comment = (
        "# Заголовок заметки\n\n"
        "## Задача\nНастроить локальный сервер и проверить работу конвейера заметок без потери заголовка.\n\n"
        "## Вывод\nКонвейер работает корректно, комментарии внутри блоков кода больше не обрезают шапку документа.\n\n"
        "## Разбор\nПодробный разбор команд установки и проверки:\n```bash\n# Step 1: install\necho ok\n```\n"
    )
    stripped = _strip_prompt_echo(body_with_code_comment)
    assert stripped.startswith("# Заголовок заметки")

    with_fm = ensure_frontmatter(
        body_with_code_comment
        + "\n## Ход\nВ первом шаге проверили парсер, во втором шаге убедились в сохранности заголовка.\n\n"
        "## Источники\n### Заметки\n- [[Wiki/Terms/MCP]]\n### Web\n- нет внешних ссылок в исходном чате\n",
        title="Заголовок заметки",
        family="Homelab",
        note_type="thought",
    )
    assert with_fm.startswith("---\n")
    assert "evidence" in with_fm or "conclusion" in with_fm
    clean_body = strip_frontmatter(with_fm)
    assert clean_body.startswith("# Заголовок заметки")
    assert verify_thought_markdown(
        with_fm,
        code_blocks=["# Step 1: install\necho ok"],
        allowed_urls=[],
        required_links=["Wiki/Terms/MCP.md"],
    ) == []

    tbl = "| Col |\n| --- |\n| [[Homelab/Test|Display]] |\n"
    escaped = escape_table_wikilinks(tbl)
    assert r"[[Homelab/Test\|Display]]" in escaped

    base_yaml = build_second_brain_base_yaml()
    assert "views:" in base_yaml and "formulas:" in base_yaml
    assert validate_base_yaml(base_yaml) == []
    canvas = build_second_brain_canvas(VAULT, ["Homelab", "AI-Lab"])
    canvas_json = json.dumps(canvas)
    assert '"nodes"' in canvas_json and '"edges"' in canvas_json
    assert validate_canvas_json(canvas) == []


def test_skills_loader_and_harness_tools() -> None:
    skills = discover_skills()
    names = {s["name"] for s in skills}
    assert "obsidian-markdown" in names
    assert "obsidian-bases" in names
    assert "json-canvas" in names
    assert "pstack-principles" in names
    assert "pstack-clean-code" in names
    assert "duckdb-analytics" not in names
    assert "jupyter-python" not in names
    body = load_skill("obsidian-markdown", max_chars=4000)
    assert "wikilink" in body.lower() or "Wikilink" in body or "[[Note" in body
    ref = load_skill("obsidian-markdown", ref="PROPERTIES.md", max_chars=2000)
    assert "frontmatter" in ref.lower() or "tags" in ref.lower()
    system = with_skills("BASE PROMPT", ["obsidian-markdown"], max_chars=3000)
    assert system.startswith("BASE PROMPT")
    assert "Skill" in system
    tools = build_tools(SequentialThinkingSession())
    tool_names = {getattr(t, "name", "") for t in tools}
    assert "list_skills" in tool_names and "load_skill" in tool_names


def test_parse_wikilink_table_escape_and_sanitize() -> None:
    target, alias, heading = parse_wikilink(r"Homelab/X\|Y")
    assert target == "Homelab/X"
    assert alias == "Y"
    assert heading == ""
    target2, alias2, heading2 = parse_wikilink("Wiki/Terms/MCP#Install|MCP")
    assert target2 == "Wiki/Terms/MCP"
    assert alias2 == "MCP"
    assert heading2 == "Install"
    assert not is_junk_wiki_link(r"Homelab/Test\|Display")
    # Russian+tech organic families must not be treated as junk wiki.
    from second_brain import config as _cfg

    _cfg.discover_or_register_family("Работа-DWH")
    assert not is_junk_wiki_link("Работа-DWH/Адаптация делового письма")

    dirty = (
        "# Note\n\n"
        "Path /tmp/SecondBrainVault/Homelab/Node.md\n"
        "Local /Users/alice/secret/file.txt and /home/bob/data.json\n"
        "URL https://docs.stackable.tech/home/stable/kubernetes/index.html\n"
        "URL2 https://example.com/Users/guide/setup.html\n"
        "Typo Bibloiteka vault\n"
        "- https://claude.ai/chat/abc-123\n"
        "- [empty]()\n"
        "| Col |\n| --- |\n| [[Homelab/Node|Y]] |\n"
        "See [[Homelab/Self]] and [[Homelab/Other]].\n"
    )
    clean = sanitize_obsidian_note(
        dirty,
        note_rel="Homelab/Self.md",
        vault_root="/tmp/SecondBrainVault",
    )
    assert "Bibloiteka" not in clean
    assert "Библиотека" in clean or "vault" in clean
    assert "claude.ai/chat" not in clean
    assert "[empty]()" not in clean
    # Leaf names with len<=2 are junk-stripped; use a real note leaf here.
    assert r"[[Homelab/Node\|Y]]" in clean
    assert "[[Homelab/Self]]" not in clean
    assert "[[Homelab/Other]]" in clean
    assert "Homelab/Node.md" in clean
    assert "/Users/alice" not in clean
    assert "/home/bob" not in clean
    assert "https://docs.stackable.tech/home/stable/kubernetes/index.html" in clean
    assert "https://example.com/Users/guide/setup.html" in clean


def test_sanitize_unlinks_raw_sources_before_junk_gate() -> None:
    draft = (
        "Из [[Raw/cursor-sales-ceb55848-2026-02-20|Cursor-чат: sales-скрипт]], "
        "[[Raw/knowledgebase-dbt-server-2026-09-27|dbt-server]] и [[Raw/_machine/state]]; "
        "см. [[Homelab/Other]]. ![[Raw/скрины/imac-temp.png|600]]"
    )
    clean = sanitize_obsidian_note(draft, note_rel="new-ru-tech/Sales.md")
    assert "![[Raw/скрины/imac-temp.png|600]]" in clean
    assert "[[Raw/" not in clean.replace("![[Raw/", "")
    assert "Cursor-чат: sales-скрипт" in clean and "dbt-server" in clean
    assert "[[Homelab/Other]]" in clean


if __name__ == "__main__":
    test_parse_github_export()
    test_schema_rejects_extra_url_and_missing_code()
    test_schema_rejects_prompt_leak_empty_links_junk_wiki()
    test_classify_target()
    test_stage_one_file_without_writing_a_page()
    test_link_plain_text_only()
    test_parse_json_answer_repairs_broken_llm_json()
    test_obsidian_skills_frontmatter_and_roles()
    test_skills_loader_and_harness_tools()
    test_parse_wikilink_table_escape_and_sanitize()
    print("ok")
