#!/usr/bin/env bash
# Launch the Grok CLI so every seat runs on a Grok model, never on a Claude tier.
#
# Why: .claude/agents/*.md carry `model: sonnet|opus` in their frontmatter, and Grok scans that
# folder. Left alone, a committee run routes seats to Claude and fails when the Claude weekly cap
# is spent. Project .grok/config.toml cannot set [compat], [subagents], [features] or [models]
# (only [mcp_servers], [plugins], [permission], [env]), so this wrapper sets them by environment.
#
# Preset: config/models.json platform=grok (default preset all-grok). Override with
#   COMMITTEE_PRESET=grok-4.6  or  GROK_SEAT_MODEL=grok-4.6
# Usage:  scripts/grok.sh [grok args...]      e.g. scripts/grok.sh -m grok-4.6
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export COMMITTEE_PLATFORM="${COMMITTEE_PLATFORM:-grok}"
export COMMITTEE_PRESET="${COMMITTEE_PRESET:-all-grok}"

# Prefer an explicit seat model, else the preset's cio from models.py, else grok-4.7.
if [[ -n "${GROK_SEAT_MODEL:-}" ]]; then
  MODEL="$GROK_SEAT_MODEL"
elif [[ -n "${COMMITTEE_MODEL:-}" ]]; then
  MODEL="$COMMITTEE_MODEL"
else
  MODEL="$(cd "$ROOT" && sh tools/py -c "
import sys
sys.path.insert(0, 'tools')
import models
print(models.choose('grok', '${COMMITTEE_PRESET}')['cio'])
" 2>/dev/null || echo "grok-4.7")"
fi
export COMMITTEE_MODEL="$MODEL"
export GROK_SEAT_MODEL="${GROK_SEAT_MODEL:-$MODEL}"

# 1. Ignore the Claude-format agent files, so `model: sonnet|opus` is never read.
export GROK_CLAUDE_AGENTS_ENABLED=0
# 2. Subagents always inherit the parent model; a spawn that names another model fails.
export GROK_SUBAGENT_MODEL_INHERITANCE=1
# 3. Default model and effort (overlay allows only models/features/toolset).
export GROK_CONFIG="{\"models\":{\"default\":\"${MODEL}\",\"default_reasoning_effort\":\"high\"}}"

exec grok --model "$MODEL" "$@"
