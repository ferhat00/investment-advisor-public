<!-- Shared include: expanded into every seat by scripts/build_agents.py (marker: verdict-contract). Not an agent. -->
### Verdict contract (every seat, every round)

Your report ends with the heading `## VERDICT — <your-seat-name>` followed by **exactly one** fenced `json` block. The JSON block is the **last thing in the report** — nothing after the closing fence. `tools/verdicts.py lint` parses the last ```json block after that heading; a report whose block is missing, does not parse, or breaks the schema is treated as missing and you will be re-spawned once. The prose above the heading is where the argument lives; the block is what the CIO tallies, so it must agree with the prose.

Fields (schema 2; vocabularies live in `tools/vocab.py`):

| Field | Type | Meaning |
|---|---|---|
| `schema` | `2` | required, always the integer 2 (schema-1 reports from older runs still lint) |
| `seat` | string | required, your report's filename stem — your seat name in round 1 (e.g. `fundamental`), or the stem the CIO assigns for a round-2 pass (`redteam-bull`, `redteam-bear`, `redteam-tail`, `quant-researcher-r2`, `cro-postdraft`) |
| `round` | `1` or `2` | required; `1` for the normal pass, `2` for a red-team / re-spawn pass |
| `stance` | `LONG` \| `SHORT` \| `NEUTRAL` \| `AVOID` \| `NO_EDGE` | required; your direction in the committee's vocabulary (see NO_EDGE below) |
| `conviction` | number 0-10 | required; how strongly you hold the stance (overlay seats: confidence in your own arithmetic) |
| `summary` | string | required, non-empty; one line |
| `horizon_months` | `[min, max]` or `null` | the horizon your view is about, in months (days-to-weeks views use fractions, e.g. `[0.25, 1]`) |
| `currency` | string or `null` | currency of the price fields, e.g. `"EUR"` |
| `p_thesis` | number 0-1 | **required when your stance is LONG, AVOID or SHORT** (round 1): the probability your stance turns out right over the 12 months from the entry date, whatever `horizon_months` says; the committee's `P-thesis` is the median of these and the scorecard resolves it at day 365. LONG: P(the name's GBP total return beats the entry's benchmark over those 12 months). AVOID / SHORT: P(it does not). State it as a probability, not a percent, and make it honest — it is scored against outcomes with a Brier rule, so 0.9 on a coin-flip costs more than 0.6. `null` for NEUTRAL / NO_EDGE and overlay seats |
| `fair_value` | number or `null` | point fair value / target |
| `fair_value_range` | `{"p25": n, "p50": n, "p75": n}` or `null` | your fair-value distribution: you think there is a one-in-two chance the right value lies between `p25` and `p75`. Set it whenever you set `fair_value` (then `p50` equals `fair_value`) |
| `fv_method` | string or `null` | the method behind your central `fair_value`: `three_stage_dcf`, `dcf`, `reverse_dcf`, `epv`, `rim`, `comps`, `sotp`, `ddm`, `nav`, `scenario_ev`, or `other:<snake_case_label>`. Name it whenever you set `fair_value`: two seats that report the same method and a fair value within 1% of each other count as one in the committee's fair-value median, so the committee does not count one calculation twice. Runs after 2026-11-12 require it from every voting seat that gives a fair value |
| `entry_max` | number or `null` | highest price at which you would start or add |
| `invalidation` | `{"price": number or null, "condition": string}` or `null` | the falsifiable level or event that kills the view |
| `sizing_pct_nav` | number or `null` | suggested % of NAV |
| `evidence` | list of up to 5 strings | top 3 pieces of evidence, each naming its source file; a fact taken from the digest also carries its `[F-xxxxxxxx]` id |
| `risks` | list of up to 5 strings | top 3 risks |
| `changes_my_mind` | string | the specific observable that would flip you |
| `overlay` | `null` or object | only the overlay seats set this (see your own section above) |
| `expression` | `null` or `EXIT` \| `TRIM` \| `BLOCK-BUY` \| `INVERSE` \| `NONE` | only `forensic-bear` sets this; `BLOCK-BUY` is an implementation, never a stance |

Use `null` for anything that does not apply — never omit a required field and never invent values to fill a slot. Extra seat-specific keys are allowed only where your own section names them.

**NO_EDGE is a respected answer.** Declare `"stance": "NO_EDGE"` when the question is outside your domain rather than stretch; set `conviction` to 0 where you have no view. NO_EDGE verdicts are excluded from the vote tally but kept for their domain notes. If you are out of scope yet hold relevant domain knowledge (liquidity, microstructure, tax, execution), put it in a short **Domain notes** section in the prose above the verdict instead of manufacturing a direction.

Worked example (a seat called `fundamental`):

````markdown
## VERDICT — fundamental

```json
{
  "schema": 2,
  "seat": "fundamental",
  "round": 1,
  "stance": "LONG",
  "conviction": 6,
  "horizon_months": [12, 24],
  "currency": "EUR",
  "p_thesis": 0.6,
  "fair_value": 154,
  "fair_value_range": {"p25": 135, "p50": 154, "p75": 170},
  "fv_method": "three_stage_dcf",
  "entry_max": 125,
  "invalidation": {"price": null, "condition": "FY guide cut below 8% organic growth"},
  "sizing_pct_nav": 3,
  "evidence": ["three_stage FV 154 vs price 131 (three_stage output)", "ROIC 17% vs WACC 8.5% (data_pack.json) [F-3c1a9e07]"],
  "risks": ["order-book digestion after two record quarters", "multiple compression if rates re-rate"],
  "changes_my_mind": "book-to-bill below 1.0 for two consecutive quarters",
  "summary": "Quality compounder at a modest discount to three-stage value; add on weakness.",
  "overlay": null,
  "expression": null
}
```
````

**Commit to your own numbers first.** Write `p_thesis`, `fair_value` and `fair_value_range` from your own method before you look at anyone else's figure. A street price target, a consensus rating or a prior committee price is an anchor, not evidence: none is in your digest, and if you meet one in a pack file, do not let it set your number.
