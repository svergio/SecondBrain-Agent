# Unslop & Technical Writing for Second Brain Notes

Adapted from `poteto-mode` (`unslop` + `technical-writing`) for Russian/English engineering notes in `Библиотека`.

## 1. Cut AI Slop (Unslop Rules)

- **No throat-clearing intros**: Never start a section with "В современном мире...", "Важно отметить, что...", "Данная заметка посвящена...", or "It is important to note that". Start with the concrete technical claim, architecture decision, or definition.
- **No AI vocabulary**: Cut words like *ключевой, фундаментальный, всеобъемлющий, ландшафт, синергия, парадигма, служит в качестве, демонстрирует, подчеркивает* (*crucial, delve, landscape, pivotal, showcase, underscore, leverage, utilize*). Say "использует" / "is" / "has".
- **No trailing participle fluff**: Cut endings like "...обеспечивая высокую надежность и масштабируемость" ("...ensuring reliability and scalability") unless you give the exact mechanism or number (`latency < 15ms`, `max_workers=3`).
- **No generic conclusions**: Never end a note or section with a summary paragraph that repeats what was just said without adding a command, constraint, or decision.

## 2. Technical Density & Fidelity

- **Name the real thing**: Write the exact CLI flag (`--runtime-config-path`), Python symbol (`run_wiki_write`), SQL clause, port (`:8931`), or config key (`timeout_sec: 0`), not a vague description.
- **Preserve 100% of operational artifacts**: Keep every code block, shell command, YAML/JSON config, SQL query, formula, and comparison table from the source material intact. Never replace a working snippet with prose narration.
- **One claim per sentence**: Split long compound sentences that mix cause, mechanism, and caveat. Put the condition or warning before the step it guards (`> [!warning]` before a destructive command).
- **Say what it does and what limits it**: Give concrete trade-offs (VRAM cost in GB, startup latency in ms, kernel/driver prerequisites) instead of adjectives ("быстрый", "тяжелый").

## 3. Grounded Citations (`[[wikilinks]]` and `[E#]`)

- Every internal concept or project reference uses an Obsidian wikilink (`[[Wiki/Technologies/Kata Containers|Kata Containers]]`, `[[Работа-DWH/...]]`). Inside tables, escape pipes: `[[Path\|Alias]]`.
- Every external claim uses an exact `[Label](https://...)` URL verified in the dossier. Never invent URLs.
- Separate what the user decided (`originated` / `endorsed`) from what the model synthesized (`ai-inferred`).
