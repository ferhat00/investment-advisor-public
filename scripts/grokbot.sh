#!/usr/bin/env bash
# Mark this session as Grokbot for committee model resolution (config/models.json).
#
# Sets COMMITTEE_PLATFORM=grokbot and the default preset (tiered: fast/mid/strong Grok).
# Override: COMMITTEE_PRESET=all-grok  or  COMMITTEE_MODEL=grok-4.7
#
# Usage:
#   scripts/grokbot.sh                  # print choice JSON, then exec grokbot if on PATH
#   scripts/grokbot.sh --print-only     # choice JSON only
#   scripts/grokbot.sh <grokbot args…>
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export COMMITTEE_PLATFORM="${COMMITTEE_PLATFORM:-grokbot}"
export COMMITTEE_PRESET="${COMMITTEE_PRESET:-tiered}"

CHOICE="$(cd "$ROOT" && sh tools/py -c "
import json, sys
sys.path.insert(0, 'tools')
import models
print(json.dumps(models.choose('grokbot', '${COMMITTEE_PRESET}', None), indent=2))
")"
CIO="$(printf '%s\n' "$CHOICE" | python3 -c "import json,sys; print(json.load(sys.stdin)['cio'])")"
export COMMITTEE_MODEL="${COMMITTEE_MODEL:-$CIO}"

if [[ "${1:-}" == "--print-only" ]]; then
  printf '%s\n' "$CHOICE"
  exit 0
fi

printf '%s\n' "$CHOICE" >&2
if command -v grokbot >/dev/null 2>&1; then
  exec grokbot --model "$COMMITTEE_MODEL" "$@"
fi
echo "COMMITTEE_PLATFORM=$COMMITTEE_PLATFORM COMMITTEE_PRESET=$COMMITTEE_PRESET COMMITTEE_MODEL=$COMMITTEE_MODEL" >&2
echo "grokbot not on PATH — export these and start Grokbot, or scaffold with --platform grokbot --preset $COMMITTEE_PRESET." >&2
# Print export lines for `eval "$(scripts/grokbot.sh --print-only >/dev/null; …)"` callers; exit 0.
printf 'export COMMITTEE_PLATFORM=%q\nexport COMMITTEE_PRESET=%q\nexport COMMITTEE_MODEL=%q\n' \
  "$COMMITTEE_PLATFORM" "$COMMITTEE_PRESET" "$COMMITTEE_MODEL"
exit 0
