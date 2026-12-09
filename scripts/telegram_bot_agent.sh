#!/usr/bin/env bash
# Telegram bot: Raw/inbox notes + /ask vault query (scripts/second_brainctl.py telegram-loop).
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="$ROOT:$ROOT/tools${PYTHONPATH:+:$PYTHONPATH}"
cd "$ROOT"
set -a
[[ -f "$ROOT/.env" ]] && source "$ROOT/.env"
set +a
if [[ -z "${TELEGRAM_BOT_TOKEN:-}" ]]; then
  echo "Set TELEGRAM_BOT_TOKEN in .env" >&2
  exit 2
fi
export LOCAL_STT_MODEL="${LOCAL_STT_MODEL:-Qwen3-ASR-1.7B-8bit}"
export LOCAL_STT_LANG="${LOCAL_STT_LANG:-Russian}"
export LOCAL_AUDIO_BASE_URL="${LOCAL_AUDIO_BASE_URL:-http://127.0.0.1:8000/v1}"
PY="${ROOT}/.venv-local-agent/bin/python"
exec "$PY" scripts/second_brainctl.py telegram-loop --sleep-seconds "${SLEEP:-2}" "$@"
