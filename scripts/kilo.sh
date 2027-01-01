#!/usr/bin/env bash
# Mark this session as Kilo Code (OpenRouter) for committee model resolution.
#
# Sets COMMITTEE_PLATFORM=kilo and the default preset (session-model: every seat runs on
# the model you pick in Kilo, so set COMMITTEE_MODEL to that id or pass --model when scaffolding).
# Override examples:
#   COMMITTEE_MODEL=deepseek/deepseek-v4.1-flash-1214 scripts/kilo.sh
#   COMMITTEE_PRESET=cheap-openrouter scripts/kilo.sh
#   COMMITTEE_PRESET=grok-openrouter scripts/kilo.sh
#   COMMITTEE_MODEL=openrouter/anthropic/claude-opus-4.5 scripts/kilo.sh
#
# Usage:
#   scripts/kilo.sh                  # print choice JSON, then exec kilo if on PATH
#   scripts/kilo.sh --print-only     # choice JSON only
#   scripts/kilo.sh <kilo args…>
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export COMMITTEE_PLATFORM="${COMMITTEE_PLATFORM:-kilo}"
export COMMITTEE_PRESET="${COMMITTEE_PRESET:-session-model}"

CHOICE="$(cd "$ROOT" && sh tools/py -c "
import json, sys
sys.path.insert(0, 'tools')
import models
print(json.dumps(models.choose('kilo', '${COMMITTEE_PRESET}', None), indent=2))
")"
CIO="$(printf '%s\n' "$CHOICE" | python3 -c "import json,sys; print(json.load(sys.stdin)['cio'] or '')")"
export COMMITTEE_MODEL="${COMMITTEE_MODEL:-$CIO}"

if [[ "${1:-}" == "--print-only" ]]; then
  printf '%s\n' "$CHOICE"
  exit 0
fi

printf '%s\n' "$CHOICE" >&2
if [[ -z "$COMMITTEE_MODEL" ]]; then
  unset COMMITTEE_MODEL
  echo "No model set: scaffold with --model <the model id chosen in Kilo>." >&2
fi
if command -v kilo >/dev/null 2>&1; then
  exec kilo "$@"
fi
echo "COMMITTEE_PLATFORM=$COMMITTEE_PLATFORM COMMITTEE_PRESET=$COMMITTEE_PRESET COMMITTEE_MODEL=${COMMITTEE_MODEL:-}" >&2
echo "kilo not on PATH — export these and open Kilo Code, or scaffold with --platform kilo --preset $COMMITTEE_PRESET." >&2
printf 'export COMMITTEE_PLATFORM=%q\nexport COMMITTEE_PRESET=%q\nexport COMMITTEE_MODEL=%q\n' \
  "$COMMITTEE_PLATFORM" "$COMMITTEE_PRESET" "${COMMITTEE_MODEL:-}"
exit 0
