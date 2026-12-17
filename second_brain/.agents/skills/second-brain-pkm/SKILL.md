---
name: second-brain-pkm
description: PKM methodology for this Obsidian vault — evergreen/atomic notes, organic Russian+tech families, Wiki/_HOME.md + vault_links provenance, and progressive distillation.
---

# Second Brain PKM (vault-native)

Blend of Evergreen Notes (Andy Matuschak), Zettelkasten (Ahrens), PARA + Progressive Summarization (Tiago Forte), adapted to this vault: families as Areas/Resources, `Promotion/` as high-confidence canon, `Wiki/` as reference atoms **on top** of family knowledge.

## What goes where

| Layer | Role |
|---|---|
| `Raw/` | Intake only (chats, screens). Dated, not polished. |
| Family folders | Working + durable project/area notes. Names come from live vault dirs + `custom-families.json` (e.g. `Работа-DWH`, `Homelab`, `AI-Lab`, `Сеть-и-VPN`, `Mac-и-железо`, `Проекты-и-код`) — never invent legacy English folders like `Startups/` or bare `AI/`. |
| `Promotion/` | Agent high-confidence canon + `_User_Profile` / priorities timeline |
| `Wiki/` | Technologies / Terms / Concepts — navigate via `Wiki/_HOME.md` (`wiki_toc`) and `vault_links` (`source_notes`, backlinks) |
| `Важно/` | Personal; agents never write here |

## Obsidian-created empty files (not a bug)

Following an unresolved `[[wikilink]]` makes Obsidian create a 0-byte `.md` at that path (for example `Wiki/Terms/SDC.md`). Such a file is a stub for a page nobody wrote yet: not data loss, not a failed pipeline write. Do not retry, stop, or escalate on it; treat the term as missing. `hubs-update` removes blank stubs and creates missing or empty `{Family}/_HOME.md`.

## Note kinds

- **Project / area notes** (families): can be long; hold decisions, embeds, timelines. Prefer one note per named project when sessions share a stack.
- **Atomic / evergreen** (Wiki + some Promotion): one claim per note; title is a statement, not a topic label.
- **MOC / hub** (`Wiki/_HOME.md`, `{Family}/_HOME.md`, `_Map.canvas`, `_Index.md`): curated links grouped by subtopic, not alphabet soup.

## Linking & provenance

A `[[wikilink]]` must earn its place: would a reader of A benefit from B? Shared keywords alone are not enough — use a tag instead.

For multi-hop lookup: `wiki_toc` → `vault_links` on a Wiki page → follow `source_notes` (`Wiki → Family → Экспорты чатов`) or `vault_rag` when a summary lacks exact CLI/SQL/dates.

## Capture → organize → distill → express

1. Capture into Raw with real `source_date`.
2. Organize by actionability and **project identity** (match `Promotion/_User_Profile.md` when grouping). Reuse an existing family from `vault_families()` when the topic fits.
3. Distill: abstract callout + sections; keep code/config when operational.
4. Express: promote durable notes; wiki atoms for reusable concepts; refresh `Wiki/_HOME.md` after wiki batches.

## Priorities (tags)

Use `priority: p0|p1|p2|p3` and tag `priority/pN`:

- `p0` — active focus / blocker
- `p1` — current working project
- `p2` — backlog / research
- `p3` — archive / reference

## Anti-patterns

- Endless wiki drain before family hygiene and promote.
- Bare folder names in `promote-pick` / `wiki-write` `paths`.
- Merging unrelated topics into one umbrella note.
- Titles with bot prefixes or dates instead of topical claims.
- Flat overwrite that erases how decisions changed over time.
