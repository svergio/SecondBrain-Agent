# Vault paths

Assumes `SECOND_BRAIN_VAULT_ROOT` points at the Obsidian vault root.

| Path | Role |
|---|---|
| `Raw/` | Incoming markdown exports and converted docs |
| `Raw/incoming/` | Drop zone for `.pdf` / `.docx` |
| `Raw/incoming/_processed/` | Sources after successful convert |
| `Raw/.incoming_pdf_images/` | Optional PDF page image dump |
| `Raw/_machine/` | Pipeline state, logs, distilled, VLM inbox, hybrid sessions |
| `Raw/_machine/distilled/` | Chat-distill knowledge cards |
| `Raw/_machine/vlm-inbox/` | VLM draft notes (filesystem) |
| `Wiki/` | Shared wiki corpus |
| `Wiki/_machine/` | Wiki PID locks, write metrics |
| `{Family}/` | Curated family notes (e.g. `Homelab/`, `Work-Dev/`) |
| `{Family}/_HOME.md` | Family hub |
| `Promotion/` | Explicit promote target (never `Важно/`) |
| `Экспорты чатов/` | Chat export archive (source of truth for dumps) |

Agents write note bodies through Obsidian REST when possible. Machine JSON/locks stay on the filesystem under `_machine`.
