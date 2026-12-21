#!/usr/bin/env bash
# Mark this session as Muse for committee model resolution (config/models.json).
#
# Sets COMMITTEE_PLATFORM=muse and the default preset (spark).
# Override: COMMITTEE_PRESET=inherit  or  COMMITTEE_MODEL=muse-spark
#
# Usage:
#   scripts/muse.sh                  # print choice JSON, then exec muse if on PATH
#   scripts/muse.sh --print-only     # choice JSON only
#   scripts/muse.sh <muse args…>
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export COMMITTEE_PLATFORM="${COMMITTEE_PLATFORM:-muse}"
export COMMITTEE_PRESET="${COMMITTEE_PRESET:-spark}"

CHOICE="$(cd "$ROOT" && sh tools/py -c "
import json, sys
sys.path.insert(0, 'tools')
import models
print(json.dumps(models.choose('muse', '${COMMITTEE_PRESET}', None), indent=2))
")"
CIO="$(printf '%s\n' "$CHOICE" | python3 -c "import json,sys; print(json.load(sys.stdin)['cio'])")"
export COMMITTEE_MODEL="${COMMITTEE_MODEL:-$CIO}"

if [[ "${1:-}" == "--print-only" ]]; then
  printf '%s\n' "$CHOICE"
  exit 0
fi

printf '%s\n' "$CHOICE" >&2
if command -v muse >/dev/null 2>&1; then
  exec muse --model "$COMMITTEE_MODEL" "$@"
fi
echo "COMMITTEE_PLATFORM=$COMMITTEE_PLATFORM COMMITTEE_PRESET=$COMMITTEE_PRESET COMMITTEE_MODEL=$COMMITTEE_MODEL" >&2
echo "muse not on PATH — export these and start Muse, or scaffold with --platform muse --preset $COMMITTEE_PRESET." >&2
printf 'export COMMITTEE_PLATFORM=%q\nexport COMMITTEE_PRESET=%q\nexport COMMITTEE_MODEL=%q\n' \
  "$COMMITTEE_PLATFORM" "$COMMITTEE_PRESET" "$COMMITTEE_MODEL"
exit 0
