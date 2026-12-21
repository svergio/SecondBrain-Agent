from __future__ import annotations

from second_brain.temporal import SALVAGE_HEADING, salvage_lost_content

FACTS = [f"- Факт номер {i}: PostgreSQL реплика держит нагрузку до {i * 100} rps" for i in range(10)]
OLD = (
    "---\ntitle: X\n---\n\n# X\n\n## Решение\n\n"
    + "\n".join(FACTS)
    + "\n\n```bash\ndocker compose up -d postgres\n```\n"
)


def test_draft_that_drops_old_code_block_gets_it_back() -> None:
    draft = "# X\n\n## Решение\n\n" + "\n".join(FACTS) + "\n- Новый факт из свежего чата про индексы\n"
    out, retention, salvaged = salvage_lost_content(OLD, draft)
    assert salvaged and retention == 1.0
    assert out.index(SALVAGE_HEADING) < out.index("docker compose up -d postgres")


def test_draft_keeping_ninety_percent_of_lines_passes_unchanged() -> None:
    draft = (
        "---\ntitle: X\nupdated: 2026-12-21\n---\n\n# X\n\n## Решение\n\n"
        + "\n".join(FACTS[1:])
        + "\n\n```bash\ndocker compose up -d postgres\n```\n"
    )
    out, retention, salvaged = salvage_lost_content(OLD, draft)
    assert (out, retention, salvaged) == (draft, 0.9, False)


def test_lines_lost_from_unseen_tail_are_salvaged_even_with_high_retention() -> None:
    draft = "# X\n\n## Решение\n\n" + "\n".join(FACTS[:9]) + "\n"
    out, retention, salvaged = salvage_lost_content("\n".join(FACTS[9:]), draft, min_retention=1.01)
    assert salvaged and retention == 0.0
    assert FACTS[9] in out.split(SALVAGE_HEADING, 1)[1]


def test_full_rewrite_below_threshold_salvages_lost_lines() -> None:
    draft = "# X\n\n## Решение\n\n" + "\n".join(FACTS[:3]) + "\n\n```bash\ndocker compose up -d postgres\n```\n"
    out, retention, salvaged = salvage_lost_content(OLD, draft)
    assert salvaged and retention == 0.3
    assert all(f in out.split(SALVAGE_HEADING, 1)[1] for f in FACTS[3:])
