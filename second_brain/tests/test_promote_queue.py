"""Promote queue parser: only kind:promote + queued; contradict ignored."""

from __future__ import annotations

from second_brain.pipelines.promote import (
    parse_promote_queued,
    _set_block_status,
)


SAMPLE = """# Promotion queue

## Open

## 2026-11-07 — contradict — foo
- source: `Ideas/Foo.md`
- peers: `Wiki/Foo.md`
- reason: duplicate_title
- status: queued

## 2026-11-07 — promote — Bar
- kind: promote
- source: `Ideas/Bar.md`
- reason: explicit
- status: queued

## 2026-11-07 — graph-lint
- orphans: 1
- status: queued

## 2026-11-07 — promote — DoneAlready
- kind: promote
- source: `Ideas/Done.md`
- reason: explicit
- status: done
"""


def test_parse_only_promote_queued():
    items = parse_promote_queued(SAMPLE)
    assert len(items) == 1
    assert items[0]["source"] == "Ideas/Bar.md"


def test_set_block_status_skipped():
    block = (
        "## 2026-11-07 — promote — Bar\n"
        "- kind: promote\n"
        "- source: `Ideas/Bar.md`\n"
        "- status: queued\n"
    )
    out = _set_block_status(block, "skipped", reason="too_short")
    assert "- status: skipped" in out
    assert "- skip_reason: too_short" in out
    assert "queued" not in out
