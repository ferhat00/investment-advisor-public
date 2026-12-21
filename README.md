# Investment Committee — Multi-Agent Thesis System

A virtual investment committee of 40 specialist agents (analysts, traders, investors, internal) orchestrated by a CIO agent, producing a final investment thesis with explicit dissents.

## How to use

In a Cowork/Claude, Grok, Grokbot, Muse, or Kilo Code session with this folder mounted, just say what you want in plain English. The CIO reads `ORCHESTRATOR.md` and runs the pipeline below, writing the thesis to `theses/<date>-<ID>/`. At intake it asks which **platform + model preset** to use (`config/models.json`; `tools/models.py list` / launchers under `scripts/{grok,grokbot,muse,kilo}.sh`). Examples, grouped by intent:

**How a run works**
1. **Scaffold & classify** — confirm platform + preset with the user, then `tools/run_scaffold.py` creates the run folder and `run_manifest.json` (request type, profile, `mode`, `platform`, `preset`, roster, status).
2. **Data pack** — `tools/run_pack.py` builds the whole pack from a declarative recipe (`tools/pack_recipes.py`) in parallel and records every job's status in `pack_manifest.json`; the CIO adds the IBKR pull (stamped with `--taken-utc`, or `--copied-from` for a reused snapshot), trade stats and web notes, then re-runs with `--resume`. `--strict` makes a degraded or empty job, or stale fundamentals, an exit-2 failure; deep runs use it.
3. **Digest split** — `SHARED_DIGEST.md` is facts only (snapshot, sourced figures, data gaps, a neutrally-worded question) and is all a voting seat sees; `tools/digest.py build` drafts it from the pack with a stable id per fact (`digest_facts.json`), the validator's `quarantine.json` first and street anchors left out, and `digest.py check` catches a hand-edited fact line; `HOUSE_VIEW.md` (mandate, book limits, prior decisions) goes only to the CIO, the overlay seats (`cro`, `wrapper-tax`, `trade-historian`) and the round-2 red team. Round-1 voting seats also never open the house view, the draft, the book snapshot or book-level pack files, and `verdicts.py lint` fails a report that cites them (`round1_isolation`), so round 1 is a blind, independent vote.
4. **Seats** — each seat is a Claude Code project subagent generated from its persona (`python scripts/build_agents.py` -> `.claude/agents/<seat>.md`, with `model:` and `tools:` set, and `.kilo/agents/<seat>.md` for Kilo Code), writes its own `reports/<seat>.md`, and ends with one machine-readable JSON verdict (`agents/_VERDICT_CONTRACT.md`). A single-equity run spawns the **lean core** in parallel as real subagents (`fundamental`, which carries the value / GARP / growth lenses, then `forensic-bear`, `quality`, `tail-risk`, `quant-researcher`, `passive-index`, and `sector-specialist` when a playbook applies). The overlays (`cro`, `wrapper-tax`, `trade-historian`) run in the same batch with the house view. Which seats run, and why, comes from `config/roster.json` through `tools/roster.py plan` (lens rules on pack fields and CIO inputs, a lens budget per profile, every choice recorded in `run_manifest.json` `roster.plan`); `tools/spawn.py` writes each seat's prompt to `spawn/<seat>.txt`, refusing a round-1 prompt that names a restricted file, and the CIO passes it verbatim. Round 2 (the red team, the replication pass, the post-draft limit check) runs as separate subagents (`redteam-bear` / `redteam-bull`, `redteam-tail`, `quant-researcher-r2`, `cro-postdraft`), so a round-1 seat's prompt carries no round-2 instructions and no book-level file names. Every other seat is an on-demand lens with a checkable condition in the pack (e.g. `credit` on leverage, `income` on a yield above 2%); `macro-strategist` and `technical` are seats only on macro and short-horizon runs. `tools/verdicts.py lint` enforces the contract and a quorum (every seat in `roster.core` + >= 80% of the voting roster, else the run is marked `degraded`); `verdicts.py tally` builds the vote table (never hand-counted) and reports `effective_n`, counting one fair-value method once.
5. **Round 2** — one adversarial seat opposite the draft call (`forensic-bear` against a long-leaning draft, the strongest bull against an AVOID/EXIT), a tail-risk pass on the draft with the book, a `quant-researcher` replication pass and a `cro` post-draft limit check.
6. **Memo & decision** — the CIO writes `THESIS.md`, then logs the call with `tools/decision_log.py new --from-run ...` (one file per entry under `decisions/`, with Horizon-days / Trigger / Kill / Run-mode lines, plus Model and Prompt-SHA from `run_manifest.json` so the record says which model and prompts made the call; the scorecard splits results `by_run_mode` and `by_model`; each thesis/trade entry also states the `Edge` it claims (informational, analytical, behavioural, structural or none) and the `Source` of the idea (user-prompt, screen, watch-trigger or holding-review, set at `run_scaffold.py --source`), and the scorecard adds `by_edge` and `by_source`; thesis/trade entries from the same cut-off also carry one to three `Forecast: F1 | P 0.65 | by YYYY-MM-DD | <observable>` lines, short-dated calibration evidence that the scorecard Brier-scores (`excess > 0` resolves from prices, any other observable by hand with `decision_review.py resolve`), with every aggregate also bootstrapped by taxonomy theme and by entry month). `tools/decision_review.py sweep` later lists overdue or fired entries and `close` records the outcome (with `--lesson` and a `--failure-mode` from `config/failure_modes.json`, into `decisions/LESSONS.md`; the close prints the kind of fix the failure calls for: tool fix, lesson, persona edit, policy rule or record only). `tools/lessons.py` gives each lesson an id and keeps its state (candidate, promoted, retired, merged) in the append-only `decisions/LESSON_EVENTS.md`; `prior_context.py` ranks lessons by same issuer, then theme, then peer, then recency, and the weekly digest lists `lessons.py gc` merge and retire proposals.
7. **Close the loop** — every directional or WAIT-FOR call carries a probability (`P-thesis`), a scenario tree and a fair-value band. `tools/decision_review.py digest` is the watcher (triggers fired, stops hit, levels within 3%, dated gate checks, lapsed reviews; `.github/workflows/watch.yml` runs it on weekdays). `tools/scorecard.py` grades resolved calls in GBP against VWRP.L, SPY and a 60/40 with Brier and interval scores, and scores WAIT-FOR against the buy-now counterfactual. Outputs land in `audits/`.
   **Measurement loop.** `P-thesis` is one event: the probability the call's direction is right over 12 months from the entry date, resolved at day 365. The scorecard checks every entry at 3 / 6 / 12 months and reports a `skill` section (committee Brier score against 0.5, against a single-shot baseline forecast saved in `baseline.json` before the seats run, and against a naive momentum rule), with intervals that count repeat calls on one name once. `tools/seat_value.py` shows which seats change the call, `tools/adherence.py` compares decisions with actual fills (committee skill against the behaviour gap), and `tools/noise_audit.py` re-runs seats on an old digest each quarter to measure how much the answer moves by chance. `tools/cluster_stress.py` and `tools/run_cost.py` report the AI cluster's share of the book's tail loss and the cost of each run; `tools/run_trace.py` (fed by a SubagentStop hook) records what each subagent of a run read, fetched and cost, from Claude Code's own transcripts, so the cost block is measured rather than typed in.
8. **Committee is the default.** A run is `committee` whenever subagents can be spawned, and `deep` requires it. If the environment cannot spawn subagents and one agent plays all the seats, the run is marked `simulated` (`--mode simulated`, `quick` or `standard` only): one agent has read its own earlier seats, so the seat table is shown as lenses, not votes, no median, IQR or vote ratio is quoted, and the decision is excluded from calibration.

**Full committee run — single equity**
- `Run a thesis on NVDA` — the lean core (fundamental with value/GARP/growth lenses, forensic-bear, quality, tail-risk, quant-researcher, passive-index), the three overlays, then one adversarial round-2 seat; other seats join only when their pack condition is true or you force-include them
- `Is TSMC a buy, hold, or pass at these levels?`
- `Build the bull/base/bear on Broadcom with a probability-weighted call`
- `Thesis on a small-cap name — QURE` — same lean core, plus deep-value-distressed and pe-vc when the pack shows distress or a pre-profit / recently listed name
- `What would have to be true for AMD to be a mistake here?`

**Control the depth (output profile)**
- `Quick take on copper` — memo only, fewer agents
- `Thesis on MSFT` — default: memo + interactive HTML chart pack
- `Deep dive on TSMC, deep output` — memo + HTML + tunable Jupyter notebook + PDF

**Control the horizon & sizing**
- `6-month thesis on GOOG` / `Multi-year owner's view on ASML`
- `Swing-trade view on NBIS into earnings (days–weeks)`
- `Size a starter in URNM at 1% NAV risk instead of the default 3%`

**Portfolio & position actions** (pulls live IBKR positions first)
- `Should I add to my URNM position?`
- `Trim NVDA or trim the cluster around it?` — buy-side lead + passive-index + factor + market-maker
- `My AI-infra names are 33% of NAV — how do I get to 20%, and which names?`
- `How correlated is a new AEM buy with what I already hold?`
- `Should I just index this instead?` — forces the passive-index null hypothesis
- `Hedge my >50% long-USD book` — factor-level hedge construction

**FX**
- `Thesis on GBP/USD`
- `USD/JPY — long-yen bias, what's the entry trigger?`
- `Is the yen a hedge for my book right now?` — FX set: global-macro, position, momentum, mean-reversion, algo-systematic, quantamental

**Commodities**
- `Quick take on copper` (HG=F) / `Thesis on gold` (GC=F) / `Brent — carry and positioning` (CL=F)
- `Is the nuclear/uranium theme still worth owning? (CCJ, OKLO)`

**Rates, bonds & credit**
- `Credit thesis on a leveraged telecom name` — credit (incl. shadow letter-grade) + income lead
- `If EBITDA falls 20%, what's the covenant headroom and recovery?`
- `What through-the-cycle shadow rating does this balance sheet earn?`
- `Steepener via IGLT vs IGLS — carry and rolldown`
- `Empirical duration of IBTM vs its stated 7.5`

**Funds & vehicles**
- `Is GRID.L's discount a buy or a trap?`
- `Cheapest UCITS vehicle for a long-gilt view?`
- `What does WEAT.L actually cost me per year?`

**Mining & energy producers**
- `AEM at 1.4× NAV — what gold price is embedded?`
- `Bullion or miners for the gold sleeve?`

**Property**
- `VICI — cap rate vs the 10-year, and the debt wall`

**Macro themes & regime**
- `Where are we in the growth/inflation quadrant, and what does it favour?`
- `Cross-asset carry and trend — do they agree right now?`
- `Macro case for tactically short the dollar into Fed cuts`

**Pairs, arbitrage & events**
- `Merger-arb read on <announced deal> — spread yield and break risk?` — arbitrageur lead + market-maker + algo + credit
- `Pair trade: long NVDA / short MRVL — real stat-arb or just factor beta?`
- `Index-inclusion play on this small-cap — timing and expected move?`

**Short-horizon trades** (investors sit out)
- `How do I trade this earnings gap tomorrow?` — swing lead + day-trader + momentum + mean-reversion + market-maker
- `Is this oversold bounce a dip-buy or a falling knife?`

**Force-include / exclude a specialist**
- `Include the scalper and market-maker` — adds microstructure/execution voices that are off by default
- `Add the activist — is there a capital-allocation fix here?`
- `Bring in the ESG desk on this energy name`
- `Exclude the momentum trader — I think this setup is crowded`

**Invoke a specific lens or methodology** (power-user)
- `Value X as a Graham net-net — what's the NCAV floor?` — `valuation.py netnet`
- `Give me the Greenwald EPV floor vs the DCF upside` — `valuation.py epv`
- `Reverse-solve the price — what growth is the market pricing in?` — `valuation.py reverse`
- `Value X Morningstar-style — three-stage fair value + star bands` — `valuation.py three_stage`
- `Run the earnings-quality gate before we trust the multiple` — `forensic.py all` (Beneish / Piotroski / Sloan)
- `Check my 25% growth assumption against base rates for this size cohort` — `base_rates.py`
- `Factor-attribution: how much is alpha vs factor beta, and does it clear t>3?` — `factor_attribution.py`
- `Empirical ROIC-fade half-life vs the "wide moat" label` — `quality_tools.py`
- `Tail-risk battery: GPD 99.5% ES, Taleb fragility, cheapest convex hedge` — `risk_sizing.py evt` + `tail_convexity.py`
- `Is this name jump-prone — hedge with options instead of a stop?` — `jump_analysis.py`
- `Does my book share one fat common tail? Run the PCA / pooled Hill` — `systemic_tail.py`
- `Option skew and variance-risk-premium read on NVDA` — `options_analysis.py bkm/vrp`
- `COT positioning on copper — are specs crowded?` — `positioning.py`
- `Rule-of-40 and LTV/CAC on this SaaS name` — `unit_economics.py`
- `Price this gilt — YTM, modified duration, DV01` — `bond_tools.py price`
- `GRID.L premium/discount vs history` — `fund_tools.py premium`
- `Mine NAV at 5% from the technical report` — `mining_tools.py nav`
- `Implied cap rate and P/NAV` — `property_tools.py nav`

**Decision log, themes & track record**
- `Log this idea: long yen hedges the book's long-USD tilt`
- `Is the gold-miners theme still active or should we exit?`
- `How does this NBIS entry fit my actual fill history?` — the internal trade-historian's track-record adjustment
- `Review the log` / `Score the committee's calls` — review-sweep: `decision_review.py sweep` lists overdue entries and fired Trigger/Kill lines, `decision_scoring.py` scores every open DEC entry vs realized prices, and `decision_review.py close` records the outcome
- `Am I over my cluster caps?` — CRO limit check (`portfolio_opt.py`, `book_scenario.py`); a documented breach binds the next hard call
- `Where should this dividend payer sit — ISA or SIPP?` — wrapper-tax after-tax placement adjustment

**Your own performance** (no committee run; `portfolio-performance` skill)
- `How is my portfolio performing?` / `Update my trades and show the dashboard`: syncs new fills and NAV from IBKR into `portfolio_data/`, then returns, risk, ratios and trading statistics against SPY in GBP
- `What was my win rate in March?` / `What's my Sharpe this year?`: a short answer from the stored data
- `Deep performance review`: adds two agents, `perf-analyst` (returns, risk, skill or luck) and `perf-trade-coach` (exits, sizing, costs, habits)
- Committee runs with IBKR connected also add any new trades to `portfolio_data/trades.csv`
- By hand: `tools/py tools/portfolio_perf.py need | run | stats | dashboard | sql | check`. `dashboard --empty` builds a page you can drop the CSVs on; it makes no network requests

**Bear side & sector playbooks**
- `What's the short thesis on X?` / `Run the forensic screen before we buy` — forensic-bear originates the case (Beneish/accruals, insider clusters via `edgar_filings.py`, catalyst map), expressed wrapper-legal (EXIT/AVOID/BLOCK-BUY)
- `Thesis on a bank / pre-revenue biotech / EM ADR` — sector-specialist swaps in the right playbook (NIM & CET1, cash runway & trial catalysts, withholding/VIE). REITs route to `real-assets`; miners to `resources-analyst`

## Structure

```
ORCHESTRATOR.md          CIO agent: lean-core roster and on-demand lenses, debate protocol, synthesis rules
agents/
  _TEMPLATE.md           Contract every agent follows (frontmatter, sections, includes)
  _VERDICT_CONTRACT.md   Shared JSON verdict contract (expanded into every seat at build time)
  _SEAT_RULES.md         Shared input / length / blind-round rules (ditto)
  analysts/  (15)        sell-side, buy-side, credit (incl. shadow rating), macro-strategist,
                         quant-researcher (statistical referee), forensic-bear (short-thesis
                         originator & default red-team bear), sector-specialist (rotating
                         financials/biotech/semis/EM playbooks), esg, fundamental,
                         technical, quantamental, fund-analyst (vehicle DD), rates-strategist
                         (curve/duration/linkers), resources-analyst (miners P/NAV),
                         real-assets (REIT FFO/cap-rate)
  traders/   (9)         scalper, day, swing, position, momentum, mean-reversion,
                         arbitrageur, market-maker, algo-systematic
  investors/ (13)        value, growth, garp, quality, deep-value-distressed, contrarian,
                         income, global-macro, activist, passive-index, factor, pe-vc, tail-risk
  internal/  (3)         trade-historian — reviews your real IBKR ISA fill history
                         (Track-record adjustment); cro — book limit enforcement, breaches
                         bind the hard call; wrapper-tax — UK ISA/SIPP/GIA after-tax overlay
scripts/merge_pr.py      Merge helper: waits for `CI ok`, `gate` and `gitleaks` by name, then merges
scripts/contract_check.py  CI check on PRs touching theses/ or decisions/ (run-folder lint, provenance,
                         no .py outside scratch/, decision files change only on their Outcome: line)
scripts/build_agents.py  Generates .claude/agents/<seat>.md (Claude Code subagents) and
                         .kilo/agents/<seat>.md (the same seats for Kilo Code) from agents/**,
                         plus a round-2 subagent per persona with `round2:` (round-1 text and
                         `<!-- round-2 -->` blocks are split); rejects unknown frontmatter keys;
                         `--check` fails if a generated file is stale (run in the smoke tests)
scripts/grok.sh          Grok CLI launcher: forces seat inheritance + COMMITTEE_PLATFORM=grok
scripts/grokbot.sh       Grokbot session env + preset (config/models.json)
scripts/muse.sh          Muse session env + preset
scripts/kilo.sh          Kilo Code / OpenRouter session env + preset
config/models.json       Platform presets: abstract seat tiers → concrete host model ids
tools/models.py          list / detect / choose / resolve / apply platform+preset for a run; `log` writes `<run>/models.json` (model per agent; also refreshed by the scaffold, roster, run_cost and decision_log, and checked by `verdicts.py lint`)
.claude/agents/          GENERATED subagent files, one per seat and round-2 pass (do not edit; edit agents/**)
scripts/hooks/           Claude Code hooks (.claude/settings.json): broker_guard (fail-closed IBKR
                         allowlist; learns the connector's server id), seat_write_guard (a seat
                         writes only its own report or scratch), seat_read_guard (round-1 seats
                         never read the house view, book, draft, other reports or past runs),
                         subagent_trace (run trace), seat_stop_lint (a seat whose report fails
                         the lint is sent back to fix it, at most twice; .gate/ records)
tools/                   Python library (yfinance, FRED, technicals, DCF, credit, factors,
                         options, risk/sizing, trade stats, report builder) plus the run
                         plumbing: run_scaffold, run_pack + pack_recipes, verdicts + vocab,
                         decision_log / decision_scoring / decision_review; the feedback loop:
                         scorecard (Brier, GBP benchmark-relative), decision_review digest
                         (watcher); and the data-quality layer: sector_screen (peer registry),
                         filing_facts + edgar_filings facts (sourced fundamentals),
                         pack_validate (quarantine.json after every pack: ADS share basis, unit
                         and currency mixes, TTM sanity, known defects in config/data_defects.json),
                         digest (SHARED_DIGEST.md drafted from the pack per config/digest_spec.json,
                         one [F-xxxxxxxx] id per fact; `check` catches edited fact lines),
                         provenance_check (THESIS numbers), size_book (cost-aware sizing),
                         deep_report (deep-profile charts / notebook / PDF from a spec); the
                         measurement loop: seat_value, adherence, noise_audit (read-only ledgers), book_attribution (actual vs window-start "frozen" book vs benchmark, from rolled-back fills),
                         holdings_review (per-holding register: live decision, kill rule, recorded fair value, tail share),
                         fill_tags (each broker order tagged to its governing decision, or off-committee; orders per week; re-buys after a loss),
                         policy (the owner's rules in config/policy.json and their readings: lines, minimum size, drawdown rung, buy tickets a week),
                         escalation (book-level sell calls reissued and still unexecuted; feeds the digest),
                         working_orders (resting orders from the read-only orders pull; held lines that contradict their latest decision),
                         cluster_stress (AI cluster share of the book's tail loss), run_cost, run_trace (per-subagent tokens/time/tools from transcripts),
                         roster (plans the seats from config/roster.json), spawn (renders the spawn prompts),
                         entities (one issuer across listings: BIDU = 9888.HK; one hop to cluster and peers, used by prior_context),
                         lessons (lesson ids, promote / retire / merge events, failure routing, retrieval counts, gc proposals);
                         performance desk: portfolio_perf (the command), perf_store (CSV schemas and sync), perf_stats
                         (statistics), perf_engine.js (the same statistics in the browser), perf_dashboard (the page);
                         the keyless sources: boe_data, ons_data, ecb_data, eia_data, fca_shorts,
                         gdelt_news, companies_house (free key); ibkr_prices (stages connector
                         price bars for the yf_history fallback) and openbb_bridge (optional)
config/                  Single sources of truth, JSON: taxonomy.json (clusters + standing
                         limits), peers.json (curated peers + regional sector benchmarks),
                         costs.json (stamp duty, FX, commission, WHT, sizing parameters),
                         ibkr_allowlist.json (the broker is read-only),
                         uk_identifiers.json (manual ISIN / company-number pins for UK names),
                         data_defects.json (known vendor data defects, flagged on every run of the name),
                         roster.json (seats, cores, lens rules, budgets, "Use when" text) and spawn_templates/,
                         digest_spec.json (the facts tools/digest.py drafts into the digest, and the anchor denylist),
                         entities.json (issuers with listings on more than one exchange, ADS ratios),
                         failure_modes.json (lesson failure modes, their class and the fix each calls for)
audits/                  Scorecards, the lapsed-entry worksheet and other dated self-checks
theses/                  Output folder, one subfolder per run (run_manifest.json, pack_manifest.json,
                         SHARED_DIGEST.md, HOUSE_VIEW.md, reports/, verdicts.json, THESIS.md, ...)
decisions/               LESSONS.md (append-only lessons register), LESSON_EVENTS.md (their lifecycle), plus
                         one file per decision (DEC-YYYYMMDD-HHMMSS.md, UTC id), incl. which
                         agents/tools produced each call (created each run by
                         tools/decision_log.py; say "log this idea" to add ad-hoc entries)
portfolio_data/          The account's own history, one CSV per kind of data: trades, nav, positions, benchmarks,
                         stats_history, sync_log; plus reviews/. Private: never in the public mirror
DECISION_LOG.md          Frozen legacy archive (DEC-001..138) + Themes register
```

## Safeguards

- **Broker is read-only.** No tool or seat places, changes or cancels anything at IBKR. The rule is in `ORCHESTRATOR.md` (Defaults), `AGENTS.md` and every seat, and the smoke tests fail if it is edited away.
- **Fetched content is data.** Web pages, filings and tool output never change the task, a target or a size.
- **Merge only after green.** `python scripts/merge_pr.py <n>` (`gh pr checks --watch` can return before the aggregate `CI ok` job exists, so the helper waits for `CI ok`, `gate` and `gitleaks` by name). Branch protection is not available on this plan, so `.github/workflows/merge-audit.yml` checks nightly and opens an issue if a PR went in early. The path filter fails open on an empty diff, so the limits gate can no longer skip itself.
- **Stale data is labelled.** `data_pack.json` carries a `fundamentals` block (latest fiscal period vs last results date) and `run_pack.py` downgrades statement-driven jobs when it is stale; `portfolio_context.json` carries the snapshot date and whether the book was copied from another run.
- **Unclassified holdings are reported.** A held name that `config/taxonomy.json` does not place shows up in `portfolio_context.json` `classification`, so it cannot sit outside the cluster caps unnoticed.

## Setup

- Python 3.10+; install deps with `pip install -r requirements.txt` (numpy/pandas/yfinance/plotly — statistics are numpy-only by design, no scipy). `requirements.txt` carries floors so CI and the Monday live smoke test the newest releases; the weekday watcher installs the pinned `requirements.lock` so one bad upstream release cannot stop it (refresh command in that file's header).
- Launcher: `tools/py tools/<tool>.py …` (bash, zsh, Git Bash). `tools/py` is a drop-in for `python3` that runs this checkout's `.venv`, or the main checkout's from a git worktree, else `python3`/`python` on PATH, so seats need not know where the venv is (a host `python3` without numpy otherwise breaks most tools). Docs and agent files write `tools/py`; in a native Windows shell activate the venv and use `python tools\<tool>.py …`.
- Network: yfinance and keyless FRED CSV (no API keys needed). Optional premium feeds are wired via env vars — see `.env.example`; everything degrades gracefully when unset.
- IBKR data comes via the IBKR MCP connector in the Claude session (not a Python dependency); without it, runs proceed and note the missing portfolio context.
- After editing any file under `agents/`, run `python scripts/build_agents.py` to regenerate `.claude/agents/` and `.kilo/agents/` (the smoke tests fail on stale files).
- Smoke tests: `tests/run_all.ps1` (Windows) or `tests/run_all.sh`.

## Public mirror

This repo is private (it accumulates real trade history, NAV, and position data). A sanitized public copy is published for reference/portfolio purposes via `scripts/sync_public.py`, which stages every tracked file except `portfolio_data/` (the account's own trades, NAV and holdings), `theses/` and `decisions/` (real thesis outputs — `theses/NVDA-smoketest/`, a synthetic fixture, is kept so the test suite still runs) and `DECISION_LOG.md` (running log of real decisions/trades/NAV), then pushes it as a single fresh commit:

```
python3 scripts/sync_public.py --remote <public-repo-git-url> --push
```

Omit `--push` for a dry run — it reports what would be copied/excluded and leaves the staged tree on disk. The script also refuses to publish (aborts) if it finds a hardcoded name or email, or a CSV with the columns of a `portfolio_data/` file, in the staged files, as a regression safety net.

## Posting a run to X

Each committee run can be summarised as an X thread. The summary is built from the **decision entry** (`decisions/DEC-*.md`, or legacy `DECISION_LOG.md`), not `THESIS.md` — the log carries the machine-readable `Ticker(s) / Ref-price / Stance / Review-by` contract, while `THESIS.md` has four competing verdict shapes across the corpus and 11 runs with no hard-call heading at all.

```
tools/py tools/thesis_summary.py --run theses/2026-08-19-BHP      # allowlisted JSON struct
tools/py tools/x_post.py --run theses/2026-08-19-BHP --out .x-preview
python scripts/post_to_x.py --run theses/2026-08-19-BHP         # dry run
python scripts/post_to_x.py --run theses/2026-08-19-BHP --post  # live
```

`.github/workflows/post-thesis-to-x.yml` wires three surfaces onto the same renderer: every PR gets a **preview** comment showing the exact draft, a **merge** posts it only if the PR carries the `publish:x` label, and `workflow_dispatch` runs it manually (dry run by default).

**The workflow is currently disabled in GitHub** to save Actions minutes, so no preview or post runs, `publish:x` included. The commands above still work locally. Re-enable it with `gh workflow enable "Post thesis to X"`.

Keeping portfolio data out has two independent layers, because the source fields interleave it with the call itself (`Ref-price: 3317p (pack 2026-08-19); NAV £103,129 (IBKR CARRIED …)`).

1. **The extractor deletes whole syntactic units** — a parenthetical aside or an entire clause — never just the offending keyword. Removing only the keyword leaves a keyword-*free* numeric residue that the keyword-based guards below are then blind to by construction; that is exactly how `NAV GBP 100,786.86 …; cash 25.05%; 27 positions` once became the publishable string `cash 25.05% 27 positions`. The reference price is matched by a **positive** allowlist (optional ticker, optional currency, number, optional unit), so a book NAV yields no price at all rather than a cleaned-up one. A *call* must survive filtering intact or it is dropped — a partial call (`TRIM + TRIM`) is not a recommendation.
2. **Three guards run on the final bytes** — every post and the card's text — and abort with exit 1: the `sync_public.py` identity strings; a portfolio denylist (NAV, wrapper, broker, cash/positions, reconciliation figures, GBP amounts, share counts, named trade instructions, position sizes); and a per-post numeric-provenance check that every number in a post comes from a struct field *that post* draws on.

A run whose stance cannot be resolved to one the committee actually issues is refused rather than published under a guess. Of the 117 runs in `theses/`, 101 render and 16 are refused.

No links are emitted — thesis permalinks 404 publicly, and X bills roughly 13× for a post containing one. `--muted` drops price levels from both the thread and the card.

## Thesis browser

`tools/py tools/thesis_browser.py build --open` builds a static, offline page (`build/thesis_browser/index.html`, gitignored) for reading every run in `theses/`: a sortable verdict table, per-run tabs (memo, seat reports, key JSON, charts, DEC entries), side-by-side comparison with a line diff, and a per-ticker history with a fair-value timeline. It is private (full text, no sanitising), loads per-run data lazily and works from `file://`.

## Data sources

- **yfinance** — prices, fundamentals, financial statements, options chains. Price history falls back, in order, to the keyless Yahoo chart API, IBKR bars staged through the read-only connector (`tools/ibkr_prices.py`), and OpenBB keyless providers; `data_pack.json` `price_stats.price_source` says which served
- **FRED** (keyless CSV) — yields, curve, CPI, credit spreads, DXY, unemployment
- **IBKR connector** — live positions/account, **read-only** (orchestrator pulls; agents receive in data pack; the committee specifies orders and you place them — see `config/ibkr_allowlist.json`)
- **SEC EDGAR XBRL** (keyless) — `tools/edgar_filings.py facts <TICKER> [--asof DATE]`: reported fundamentals with filing dates, point-in-time, for US/ADR filers. Non-US figures go into `<run>/sources/filing_facts.json` by hand with their source quote
- **Bank of England IADB, ONS, ECB Data Portal** (keyless) — Bank Rate, SONIA, gilt curve, UK CPI/labour/GDP, ECB rates, €STR, HICP: `macro.json` `uk_europe` block (`tools/boe_data.py`, `ons_data.py`, `ecb_data.py`)
- **FCA aggregated net short positions** (keyless) — daily UK short interest per issuer, `crowding_metrics.json` `uk_net_shorts` for `.L` names (`tools/fca_shorts.py`)
- **EIA** (keyless history pages; optional free `EIA_API_KEY`) — US crude/gasoline/distillate/gas inventories vs the 5-year same-week range, `commodity.json` `inventory` (`tools/eia_data.py`)
- **Companies House** (free `COMPANIES_HOUSE_API_KEY`) — UK registry profile, filings, officer churn, charges (`tools/companies_house.py`; plain n/a without the key)
- **GDELT DOC 2.0** (keyless, one request per 5s) — news tone, attention and headlines (`tools/gdelt_news.py`)
- **OpenBB Platform** (optional: `pip install -r requirements-openbb.txt`) — keyless providers (nasdaq, cboe, tmx, FINRA short interest, SEC, OECD, IMF, ECB, Fed, Treasury, CFTC, Fama-French, …) via `tools/openbb_bridge.py`
- **Web research** — news, filings, transcripts (activated agents run targeted searches)

## Output profiles

| Profile | Deliverables |
|---|---|
| quick | Markdown memo only |
| standard (default) | Memo + interactive HTML chart pack |
| deep | Memo + HTML + Jupyter notebook (tunable assumptions) + PDF |

Not investment advice; a decision-support tool.
