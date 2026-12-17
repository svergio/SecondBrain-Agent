---
name: pstack-clean-code
description: Unslop and technical writing for Second Brain notes and Wiki — no AI filler, concrete commands/configs, minimize reader load.
---

# Clean prose (Second Brain)

Adapted from poteto unslop, technical-writing, and minimize-reader-load for Russian/English vault notes.

## Note body

- No throat-clearing (`Важно отметить`, `В современном мире`, `Давайте рассмотрим`, `It is important to note`).
- No AI vocabulary fluff (*ключевой, ландшафт, синергия, парадигма, crucial, delve, leverage*).
- One claim per sentence. Name the exact CLI flag, config key, path, or protocol.
- Preserve 100% of code blocks, SQL, YAML/JSON, and comparison tables from sources.
- Never emit a second YAML `---` block after `# Title` — frontmatter is only at file start.

## Structure

- Start sections with the concrete claim or decision, not a summary of the section title.
- End with a constraint, command, or decision — not a paragraph that only restates what was said.
- Ground `## Зачем встречается во втором мозге` in concrete `[[Family/Note]]` / `source_notes` from `vault_links`, not generic praise.

## Review habits

- Before finishing: delete filler sentences, unused aliases, and invented URLs.
- Keep a sentence only when it encodes a fact, trade-off, or path a reader can act on.
