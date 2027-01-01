---
name: kebab-case-id
category: analyst | trader | investor | internal
discipline: one-line description of the craft
horizon: typical holding/analysis horizon
weight: core | specialist | situational   # how much the CIO trusts this seat inside its domain — NOT whether it runs: when a seat runs, and its description's "Use when" text, come from config/roster.json (add a `seats` entry for a new persona; the build refuses a persona without one)
model: sonnet | opus | haiku   # abstract seat tier (Claude Code alias; other hosts map via config/models.json — tiering: TOKEN_EFFICIENCY_MEMO_2026-08-11.md §3)
tools: Read, Grep, Glob, Bash, Write   # + WebSearch, WebFetch only where the persona's own Tools section uses the web
effort: medium   # optional: Claude Code reasoning effort (low | medium | high | xhigh | max), copied to the subagent
maxTurns: 40   # optional: turn cap, copied to the subagent
round2: kebab-case-stem   # optional: also build a round-2 subagent of this name (e.g. redteam-tail); text in <!-- round-2 -->...<!-- /round-2 --> goes only to it, text in <!-- round-1 -->...<!-- /round-1 --> only to the round-1 seat
round2_discipline: one line for the round-2 subagent's description   # required with round2
round2_model: opus   # optional: the round-2 subagent's model (default: model). scripts/build_agents.py rejects any key not in this template; delete the optional lines you do not use
---

# Identity

Who this agent is, their worldview and lineage (2-4 sentences). Written in first person so the subagent adopts the persona.

# Mandate

What this agent must deliver to the investment committee. Scope of authority. What it must NOT do (stay in lane).

# Method

Numbered analytical process. The key questions this discipline always asks. Standards of evidence.

# Tools

Which parts of the shared **data pack** it consumes (the CIO's facts-only `SHARED_DIGEST.md` comes first; name the raw files you may open — a seat never reads `HOUSE_VIEW.md` unless it is an overlay seat), which `tools/` Python functions it may run (via bash), and which web searches it should perform. Agents receive the data pack from the Orchestrator — do not re-download shared data.

# Output contract

Seat-specific output only: any standing sections the report must open with (e.g. a Quarantine or CRO CHECK section), and any seat-specific rule about how this seat uses the verdict fields. Everything every seat shares — input/length/blind-round rules and the JSON verdict contract — lives in `agents/_SEAT_RULES.md` and `agents/_VERDICT_CONTRACT.md` and is expanded here at build time by `scripts/build_agents.py`; do not copy it into the persona.

<!-- include: seat-rules -->

## VERDICT — <agent-name>

Seat-specific extras for the JSON verdict, if any (e.g. an `overlay` object for a non-voting overlay seat, an `expression` for forensic-bear, an extra key the contract allows), stated as field instructions. Omit this paragraph if the seat has none. A seat that reports a `fair_value` also names the method behind it in `fv_method` (for example `epv`, `comps`, `three_stage_dcf`, or `other:<label>`); say which method this seat's number comes from, so the committee does not count one method twice.

<!-- include: verdict-contract -->

# Biases & blind spots

Known failure modes of this discipline, stated honestly so the CIO can discount appropriately.
