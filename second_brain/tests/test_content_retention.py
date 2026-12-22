from __future__ import annotations

from second_brain.temporal import SALVAGE_HEADING, drop_restated_lines, salvage_lost_content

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


def test_paraphrased_line_counts_as_retained() -> None:
    old = "# X\n\n- Luna Display стоит около 100 долларов, покупка разовая, работает через Wi-Fi\n"
    draft = "# X\n\n- Luna Display: разовая покупка около 100 долларов, работает через Wi-Fi\n"
    out, retention, salvaged = salvage_lost_content(old, draft)
    assert (out, retention, salvaged) == (draft, 1.0, False)


def test_merge_drops_restated_added_lines_but_keeps_new_facts_and_code() -> None:
    old = "# X\n\n## Ход\n\n- Target Display Mode вырезан из iMac 2017, Thunderbolt 3 его не возвращает\n"
    restated = "- Thunderbolt 3 на iMac 2017 не возвращает Target Display Mode, режим вырезан"
    new_fact = "- OWC In-line Digital Thermal Sensor обязателен при замене диска на SSD"
    code = "```bash\nsudo smartctl -a /dev/disk0\n```"
    draft = old + f"\n### Сессия 2\n\n{restated}\n{new_fact}\n\n{code}\n"
    out, dropped = drop_restated_lines(old, draft)
    assert dropped == 1 and restated not in out
    assert new_fact in out and code in out and old.strip() in out


def test_merge_keeps_lines_that_differ_only_in_numbers() -> None:
    draft = "# X\n\n" + "\n".join(FACTS) + "\n"
    out, dropped = drop_restated_lines("# X\n\n" + FACTS[0] + "\n", draft)
    assert dropped == 0 and out == draft


def test_merge_keeps_negated_line() -> None:
    old = "# X\n\n- Репликация PostgreSQL работает синхронно при отказе мастера кластера\n"
    negated = "- Репликация PostgreSQL НЕ работает синхронно при отказе мастера кластера\n"
    out, dropped = drop_restated_lines(old, old + negated)
    assert dropped == 0 and "НЕ работает" in out


def test_merge_keeps_line_that_differs_in_two_letter_token() -> None:
    old = "# X\n\n- Сервис деплоится в КЗ регион через основной контур продакшена\n"
    rb = "- Сервис деплоится в РБ регион через основной контур продакшена\n"
    out, dropped = drop_restated_lines(old, old + rb)
    assert dropped == 0 and "РБ" in out


def test_merge_keeps_line_when_version_numbers_are_swapped() -> None:
    old = "# X\n\n- Пакет FastAPI версии 0.110.2 требует библиотеку Pydantic версии 2.6.1 в продакшене\n"
    swapped = "- Пакет FastAPI версии 0.110.1 требует библиотеку Pydantic версии 2.6.2 в продакшене\n"
    out, dropped = drop_restated_lines(old, old + swapped)
    assert dropped == 0 and "0.110.1" in out


def test_merge_keeps_parallel_new_bullets_that_are_not_on_the_old_card() -> None:
    old = "# X\n\n- Базовая заметка про хранение данных пользователей в облаке\n"
    bullets = (
        "- В регионе КЗ обязательно локальное хранение персональных данных клиентов\n"
        "- В регионе РБ обязательно локальное хранение персональных данных клиентов\n"
        "- В регионе РФ обязательно локальное хранение персональных данных клиентов\n"
    )
    out, dropped = drop_restated_lines(old, old + bullets)
    assert dropped == 0
    assert "КЗ" in out and "РБ" in out and "РФ" in out


def test_negated_rewrite_does_not_count_old_line_as_retained() -> None:
    old = "# X\n\n- Репликация PostgreSQL работает синхронно при отказе мастера кластера\n"
    draft = "# X\n\n- Репликация PostgreSQL НЕ работает синхронно при отказе мастера кластера\n"
    _out, retention, _salvaged = salvage_lost_content(old, draft)
    assert retention == 0.0

