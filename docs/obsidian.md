# Obsidian conventions

## Families

Curated notes live under family folders (`Homelab`, `Work-Dev`, `Startups`, …). Each family should have `_HOME.md` as the hub: recent links, scope, and entry points for agents (`hubs-update`).

## Note shape

- YAML frontmatter: `title`, `tags`, optional `family`, `sources`, dates
- Obsidian Flavored Markdown: wikilinks `[[Note]]`, callouts, embeds
- Prefer one canonical note per topic; `curate-raw` merges related Raw chats into groups

## Bases / Canvas

- `.base` files: filtered tables over family properties (status, project, tags)
- `.canvas` files: spatial maps for projects; agents may reference paths but do not replace manual canvas layout unless a pipeline explicitly writes them

## Safety

- Agents refuse writes to personal `Важно/`
- High-confidence promotion goes to `Promotion/` via explicit enqueue
- Deletes of Raw smoke/noise are intentional in `curate-raw`; chat archives under `Экспорты чатов/` remain

## Local REST

All interactive note put/get/search go through the Obsidian Local REST API plugin so the app stays the source of truth for vault UI state.
