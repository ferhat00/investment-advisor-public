# Token Efficiency Memo — Investment-Advisor

## Which models, which reasoning levels, and what actually costs money

**Date:** 2026-08-11 · **Scope:** the 36-agent committee pipeline in `ORCHESTRATOR.md` ·
**Basis:** all 92 run folders in `theses/` · **Status:** analysis only, no code changes

---

## 0. Executive summary

I measured every artefact in `theses/` and mapped it onto the seven pipeline steps in
`ORCHESTRATOR.md`. Four findings, in order of money saved:

**1. The output profile is the wrong dial.** `quick` / `standard` / `deep` is the control
this repo exposes for cost, and it controls almost nothing. A deep run's PDF, HTML chart pack
and notebook cost roughly **$0.06** in output tokens, against **~$2.50** for the markdown memo
and reports. Charts and PDFs are emitted by build scripts, so their token cost is the *script*,
not the artefact — measured leverage runs from 94× to **2148×**. Markdown is the only format
that costs 1 byte of output tokens per delivered byte. Deep output is ~1% of run cost.

**2. What actually costs money is input fan-out.** A seat that reads the raw data pack instead
of `SHARED_DIGEST.md` pulls ~236k input tokens instead of ~1.8k. Across 20 seats that is
**~$23 per run of pure waste** — roughly four times the entire cost of a well-run thesis. The
digest is already built and already works (6–105× compression). Enforcing it is the single
highest-value change available.

**3. Model tiering is the third lever, not the first — and it saves less than you would
guess.** Moving the 13 routine seats to Sonnet 5 while keeping the CIO, red team and the four
load-bearing specialists on Opus 5 takes a deep thesis from **~$6.40 to ~$4.55 (−29%)**. Worth
doing; not transformative, because the expensive judgment is exactly the part you must not
downgrade.

**4. Single-equity and portfolio runs need opposite optimisations.** Single-equity runs are
input-dominated (61% input). Portfolio runs are **output-dominated (57% output)** — the seats
write 2.8× more because they comment position-by-position. Compressing inputs is the fix for
one; report-length discipline is the fix for the other.

One thing that does **not** need fixing: the agent prompts. The entire `agents/` corpus contains
one `MUST` and one `ALWAYS`, and every `sanity-check` in it is domain method, not
verification scaffolding. This is unusually clean prompt hygiene and I recommend leaving it
alone (§8).

### Ranked levers, per deep single-equity run

| # | Lever | Saves | Where |
|---|---|---|---|
| 1 | Seats read `SHARED_DIGEST.md`, never the raw pack | **~$23.40** | step 3 |
| 2 | Tier models by phase (§3) | ~$1.85 | steps 2–7 |
| 3 | Batch API for the latency-tolerant fan-out | ~$0.92 | step 3 |
| 4 | Targeted `DECISION_LOG.md` read (header + newest 10) | ~$0.63 | step 7 |
| 5 | Prompt caching on the shared prefix | ~$0.52, compounding | step 3 |
| — | Choosing `quick` over `deep` | **~$0.06** | step 6 |

---

## 1. Where the tokens actually go

Anatomy of one deep-profile single-equity run from 2026-08-05, 20 persisted reports
(17 seats + 3 red-team), the most representative recent example in the repo.

| Phase (ORCHESTRATOR step) | Input tokens | Output tokens | Opus 5 cost |
|---|---:|---:|---:|
| 1 · Intake & classify | ~8k | ~1k | $0.07 |
| 2 · Data pack build (~20 tools) | ~67k | ~3k | $0.41 |
| 2b · `SHARED_DIGEST.md` | ~40k | ~1.8k | $0.25 |
| 3 · Specialist fan-out (17 seats) | ~340k | ~68k | $3.39 |
| 4 · Red team (3 reports) | ~135k | ~21k | $1.19 |
| 5 · CIO synthesis (`THESIS.md`) | ~90k | ~4.2k | $0.56 |
| 6 · Charts / PDF / notebook | ~15k | ~2k | $0.13 |
| 7 · Decision-log append (targeted) | ~25k | ~1.6k | $0.16 |
| **Total** | **~720k** | **~102k** | **~$6.41** |

Input is 61% of the bill. Within input, the 17-seat fan-out is 47% of everything. That is the
number to attack, and §2 is how.

Two honest caveats on this table. Output-token figures are derived from the persisted artefacts,
so they exclude **thinking tokens**, which are billed as output and are not recoverable from the
repo — on Opus 5 with adaptive thinking on by default, the true output figure is meaningfully
higher than shown. And the step-6 figure counts the build scripts that *survived*; scripts that
failed and were re-run put their tracebacks back into context, and that iteration is invisible
in the artefacts. Both push the real number up; neither changes the ranking.

---

## 2. The dominant leak: raw data-pack reads

`SHARED_DIGEST.md` is the most valuable file the orchestrator produces, and its value is
measurable:

| Run | Raw pack (json + csv) | `SHARED_DIGEST.md` | Compression |
|---|---:|---:|---:|
| NVDA-2099-08-05 | 681,246 B | 6,440 B | **105×** |
| SNOW-2099-08-05 | 194,593 B | 2,773 B | **70×** |
| DRO-2099-08-10 | 187,505 B | 5,673 B | **33×** |
| a portfolio run, 2026-08-04 | 262,717 B | 9,892 B | **26×** |
| MRVL-2099-08-06 | 216,904 B | 10,144 B | **21×** |
| SNDK-2099-08-07 | 131,749 B | 21,311 B | **6×** |

NVDA's raw pack is ~236k input tokens. Its digest is ~1.8k. A seat that reads the pack instead
of the digest costs an extra ~234k tokens; twenty of them cost an extra ~4.68M tokens, or
**$23.40 at Opus 5 input pricing** — nearly four times the entire cost of the run done properly.

The specific offenders are large and easy to name:

- **`trade_history.json`** — 172 KB to 602 KB (GOOGL-2099-07-08 is 602,381 B ≈ 201k tokens).
  `tools/trade_stats.py summary` already reduces this to ~16.6 KB, a **36× cut**. The
  orchestrator should run it *before* fan-out and hand seats the summary only. `ORCHESTRATOR.md`
  step 2 already describes this flow; nothing enforces it.
- **`portfolio_context.json`** — normally 8–19 KB, but IAG-2099-08-09's is **506,235 B**. That
  single file is ~169k tokens per seat that opens it. It is an outlier worth investigating on
  its own.
- **`prices.csv`** — 118–129 KB, and CSV of numbers is the most token-dense content in the repo
  (~2.5 chars/token). No seat should ever read it; every price-derived statistic already exists
  in `technicals.json` / `risk.json` / `regime.json`.

**Recommendation.** Make the digest the contract: seats receive `SHARED_DIGEST.md` plus a named
allowlist of two or three small JSON files relevant to their discipline, and the spawn prompt
states that the raw pack is off-limits. Fan-out input drops from ~340k to a genuine ~340k
*budgeted* rather than an accidental ~4.7M.

---

## 3. Model and effort matrix — company deep-dive

Mapped to the pipeline in `ORCHESTRATOR.md`. Prices are Anthropic list rates: Opus 5 $5/$25 per
MTok, Sonnet 5 $3/$15 (**$2/$10 introductory, live until 2026-08-31**), Haiku 4.5 $1/$5.

| Step | Phase | Model | Effort | Why |
|---|---|---|---|---|
| 1 | Intake & classify | **Opus 5** | `high` | Chooses request type, horizon and roster. Tiny input, enormous downstream leverage — the cheapest place to buy good judgment. |
| 2 | Data-pack build | **Sonnet 5** | `low` | Running ~20 deterministic Python tools and checking exit codes. There is no judgment here; effort spend is pure waste. |
| 2b | `SHARED_DIGEST.md` | **Sonnet 5** | `medium` | Highest-ROI single call in the pipeline: the 6–105× compression that every downstream seat inherits. Needs enough care to not drop a load-bearing number, not enough to justify Opus. |
| 3 | Fan-out — 13 routine seats | **Sonnet 5** | `high` | Narrow brief, pre-digested inputs, structured VERDICT output. This is exactly the bounded-scope work Sonnet 5 now handles at near-Opus quality. |
| 3 | Fan-out — 4 load-bearing seats | **Opus 5** | `high` | `forensic-bear`, `quant-researcher`, `tail-risk`, `credit`. These are the seats that catch the error that invalidates the thesis — the LJPY experiment's most valuable output was a corrections ledger, not a verdict. |
| 4 | Red team | **Opus 5** | `xhigh` | Small input (two reports), maximum decision leverage. The LJPY article's own conclusion is that the single most valuable moment across seven runs was a bull conceding under cross-examination. Do not economise here. |
| 5 | CIO synthesis | **Opus 5** | `xhigh` | Reads ~90k tokens of dissent, weights by domain relevance, writes the hard call. Use **`max`** when the run will change a position. |
| 6 | Charts / PDF / notebook | **Sonnet 5** | `medium` | Mechanical matplotlib/plotly authoring. **Not `low`** — code-gen bugs trigger re-run loops whose traceback cost exceeds the effort saved. `medium` is the floor. |
| 7 | Decision-log append | **Opus 5** | `medium` | Precision over creativity on a hard, error-prone edit ("a careless edit here once destroyed an entry"). Pair with the targeted read in §5. |

**On Haiku 4.5.** It is tempting for step 2, and it is the cheapest option at $1/$5 — but it has
a **200K context window** against 1M for Opus 5 and Sonnet 5, and it **does not accept the
`effort` parameter at all**. Given that a single `trade_history.json` can be 201k tokens, Haiku
is one bad file read away from a hard context failure. Use it only for genuinely bounded
sub-tasks with a known input size.

**On effort generally.** Opus 5 defaults to `high` and supports the full `low`→`max` ladder.
Anthropic's guidance is to start at `xhigh` for agentic work and `high` elsewhere, then sweep
*downward*, because `low` and `medium` are unusually strong on this model. That sweep is worth
running against a couple of archived theses before treating the table above as settled — the
`high` values in it are a starting point, not a measurement.

---

## 4. Model and effort matrix — portfolio analysis

Portfolio runs are a different cost shape and need a different answer.

Measured on a portfolio run from 2026-08-04 (22 reports):

| | Single-equity (NVDA) | Portfolio | Ratio |
|---|---:|---:|---:|
| `reports/` bytes | 308,233 | 865,162 | **2.8×** |
| `THESIS.md` bytes | 14,860 | 36,153 | 2.4× |
| Raw pack (json) | 551,933 | 262,717 | 0.5× |
| Output share of cost | 39% | **57%** | — |
| Est. total (all Opus 5) | ~$6.41 | **~$12.10** | 1.9× |

The reversal matters. Single-equity runs are input-dominated, so compression wins. Portfolio
runs are **output-dominated**, because every seat writes position-by-position commentary across
a 24-name book. Compressing the input pack barely moves a portfolio run's bill; shortening the
reports moves it a lot.

**What changes for portfolio runs:**

1. **Summarise trade history before fan-out, without exception.** `trade_history.json` at
   172–602 KB is the largest single input in the repo. `trade_stats.py summary` gets it to
   ~16.6 KB. This should be a hard gate, not a convention.
2. **Fewer, larger seats.** Put Opus 5 `high` on the four that actually bind the outcome —
   `cro` (its limit check is binding by design), `buy-side` (lead), `factor`, `wrapper-tax` —
   and either cut the rest or give them an explicit "book-level only, no per-name commentary"
   instruction. The 2.8× report inflation is almost entirely per-name repetition.
3. **This is where prompt caching finally pays.** Six `PORTFOLIO-*` runs happened in eight days
   (2026-07-28 through 08-04). The persona files and book structure barely change between them.
   That is the case for the **1-hour TTL** cache, which needs three or more reads to beat its
   2× write premium — a weekly cadence with intra-week reruns clears that easily. A single
   isolated run does not.
4. **CIO synthesis at `max`.** A portfolio run's output is a set of trades against a real book
   with a documented, unexecuted cluster breach. This is the one place in the repo where
   correctness plainly outweighs cost.

---

## 5. Two smaller leaks worth naming

**`DECISION_LOG.md` is a 505 KB per-run tax.** Step 7 runs on every thesis. The file is 505,673 B
across 82 entries (mean 5.6 KB, max 18.4 KB), plus a 37.7 KB header and themes register.

- Reading it whole: ~145k input tokens ≈ **$0.73** every run.
- Reading header + newest 10 entries (68,894 B): ~20k tokens ≈ **$0.10**.

The append protocol only needs the header, the themes register, and the newest entry to place
the new block correctly. A 7× saving for a narrower read.

**Prompt caching currently buys this repo nothing.** `ORCHESTRATOR.md:56` spawns every seat as a
parallel subagent. Under the Claude API cache contract, concurrent requests sharing a prefix
**all pay full price** — none can read an entry another is still writing. The repo has an ideal
prefix going unused: `SHARED_DIGEST.md` + orchestrator excerpt + spawn boilerplate ≈ 5.8k tokens,
byte-identical across all 20 seats, comfortably above Opus 5's **512-token** cache minimum (half
of Opus 4.8's 1024).

Two changes make it work:

1. **Order the prompt shared-prefix-first, persona-file-second.** Caching is a prefix match; the
   persona file differs per seat, so anything after it is uncacheable. Today's likely ordering
   puts the variable part first and wastes the opportunity entirely.
2. **Warm before fanning out.** Either send a `max_tokens: 0` pre-warm request, or fire one seat
   and wait for its first streamed token, *then* launch the other 19. They then read at ~0.1×
   instead of paying 1.0×.

Worth ~$0.52 on a single run — the smallest lever here — but it compounds on the repeat
portfolio cadence and costs nothing once implemented.

---

## 6. Comparative output-format analysis

This is the question with the most counterintuitive answer, so here is the measurement in full.

**Every artefact in `theses/`, by format:**

| Format | Files | Total bytes | Avg | Model-authored? | Token cost |
|---|---:|---:|---:|---|---|
| `.md` | 1,578 | 22.9 MB | 14.5 KB | **100%** | 1:1 output tokens |
| `.py` | 207 | 2.25 MB | 10.9 KB | **100%** | 1:1 output tokens |
| `.json` | 2,156 | 15.7 MB | 7.3 KB | 0% (tool-written) | 0 out, brutal **input** if read |
| `.csv` | 62 | 5.94 MB | 95.9 KB | 0% | 0 out, worst input density (~2.5 ch/tok) |
| `.html` | 37 | 53.4 MB | 1.44 MB | ~0% | script only |
| `.pdf` | 35 | 87.9 MB | 2.51 MB | ~0% | script only |
| `.png` | 139 | 13.9 MB | 99.8 KB | 0% | script only |
| `.ipynb` | 24 | 1.98 MB | 82.7 KB | **9.1%** source | source only |

**Script-to-artefact leverage, measured per run:**

| Run | Python authored | Artefacts emitted | Leverage |
|---|---:|---|---:|
| IAG-2099-08-09 | 25,974 B | 55.8 MB PDF | **2148×** |
| AZN-2099-08-09 | 73,409 B | 24.1 MB PDF + 9.8 MB HTML | **461×** |
| NFLX-2099-08-09 | 34,679 B | 5.0 MB HTML + 172 KB PNG | **148×** |
| DRO-2099-08-10 | 4,825 B | 450 KB HTML + 183 KB PNG | **131×** |
| RIO-2099-08-03 | 48,334 B | 5.0 MB HTML + 985 KB PDF | **124×** |
| a portfolio run, 2026-08-04 | 65,540 B | 4.9 MB HTML + 648 KB PDF + 553 KB PNG | **94×** |
| *Any markdown* | — | — | **1×** |

**How to read this.** Asking "should I produce a PDF or just a memo?" is asking the wrong
question. The PDF is nearly free — it is a `matplotlib`/`reportlab` script of a few thousand
bytes that happens to emit megabytes. The memo is not free: every one of its bytes is an output
token you paid $25/MTok for. On NVDA-2099-08-05 the deep-profile upgrade (PDF + charts +
notebook) cost **~$0.06**; the memo and reports cost **~$2.50**.

**Three qualifications, so this isn't over-read:**

1. **Notebooks are cheap to write and expensive to re-read.** They are 90.9% execution output —
   base64 PNG blobs and stdout — and only 9.1% authored source. Writing an 83 KB notebook costs
   ~2k output tokens. *Reading an executed one back* costs ~24k input tokens of mostly base64.
   Never re-read an executed `.ipynb`; read the source cells or the `.py` that generated it.
2. **Build-script iteration is a real cost the artefacts don't show.** A chart script that fails
   twice puts two tracebacks and two file re-reads into context. This is why §3 recommends
   `medium` rather than `low` effort for step 6 — cheap effort that causes re-runs is a false
   economy.
3. **The `.py` row cuts both ways.** Bespoke per-run scripts are 100% authored, and some are
   large: `PORTFOLIO-2099-07-30/build_portfolio_deep_dive.py` is 99,770 B ≈ 30k output tokens,
   about $0.75. `ORCHESTRATOR.md:63` already says that a script shape appearing in a second run
   should be promoted into `tools/`. That rule is a token rule as much as a hygiene rule —
   promoting a 30k-token script to `tools/` makes it free on every subsequent run.

---

## 7. Costed scenarios

Per deep single-equity thesis, at the modelled shape from §1. Sonnet 5 priced at the
introductory $2/$10 rate (reverts to $3/$15 after 2026-08-31, which raises the tiered figures
by roughly 20%).

| Scenario | Fan-out | Red team | CIO + log | Build | **Total** |
|---|---:|---:|---:|---:|---:|
| **A** — All Opus 5, seats read raw packs | $24.79 | $1.19 | $1.33 | $0.50 | **~$29.8** |
| **B** — All Opus 5, digest discipline | $3.39 | $1.19 | $1.33 | $0.50 | **~$6.41** |
| **C** — Tiered per §3 | $1.84 | $1.19 | $1.33 | $0.20 | **~$4.56** |
| **D** — Tiered + Batch API on fan-out | $0.92 | $1.19 | $1.33 | $0.20 | **~$3.64** |

A → B is a **78% cut** and requires no model changes at all. B → C is a further **29%**.
C → D is another **20%** and costs only latency: the specialist fan-out is the one phase nobody
watches in real time, so the Batch API's 50% discount is nearly free. (Batch does not accept the
`fallbacks` parameter — a constraint, not a blocker, for this pipeline.)

Portfolio runs scale to roughly **$12.10** under scenario B and **~$8.50** under C, with the
saving coming from report-length discipline rather than model choice (§4).

---

## 8. Opus 5 specifics that bite this repo

Three model behaviours interact directly with how this pipeline is built:

**Thinking is on by default.** Unlike Opus 4.8, omitting the `thinking` parameter on Opus 5 runs
adaptive thinking — and `max_tokens` caps thinking *plus* response text together. Any seat with
a tightly-sized `max_tokens` tuned on an older model can now truncate mid-report. Given that
reports run to 82.5 KB at the top end, headroom matters.

**Opus 5 delegates more readily than its predecessors.** This is the reverse of Opus 4.8, which
under-reached for subagents. A pipeline whose design already spawns 12–23 subagents should carry
an **explicit roster cap** in the orchestrator prompt, or Opus 5 will add seats the activation
matrix never authorised. `ORCHESTRATOR.md`'s activation matrix is the cap — it just needs to be
stated as binding.

**Opus 5 writes longer deliverables by default.** Against a codebase that pays 1:1 for markdown
and already averages 15.3 KB per report (max 82.5 KB — `PORTFOLIO-2099-07-30/reports/fundamental.md`),
this is a direct cost. `agents/_TEMPLATE.md`
defines the contract every seat follows and currently specifies **no length guidance at all** —
only the VERDICT block's shape. Adding a single line to the template ("evidence over exposition;
state the number and its source, not the derivation") is the one prompt edit in this repo that
pays for itself.

**What not to change.** I audited `agents/` for the usual dated-prompt patterns and found the
corpus unusually clean:

- Pressure language across all 37 files: **one `MUST`, one `ALWAYS`**. No `CRITICAL`, no
  `IMPORTANT`, no shouting. On a model that follows instructions literally, this is correct.
- Every `sanity-check` hit is **domain method** — cross-checking a DCF against comps, checking
  a correlation read against 1/N and HRP — not "double-check your answer" verification
  scaffolding. Opus 5 over-verifies when told to verify; it is not being told to.
- The mandatory red team is **committee design, not verification scaffolding**, and the
  distinction matters. Adversarial cross-examination by a differently-briefed seat is exactly
  what Opus 5's self-verification does *not* replace. Keep it.

The recommendation here is to leave the prompts alone and fix the architecture.

---

## 9. Recommendations, ranked

**Change the orchestrator (steps 2, 3, 7):**

1. Make `SHARED_DIGEST.md` + a named per-seat file allowlist the fan-out contract; put the raw
   pack off-limits in the spawn prompt. *(~$23/run)*
2. Gate fan-out on `trade_stats.py summary` having run — never pass raw `trade_history.json`.
3. Tier models per §3; keep Opus 5 on intake, the four load-bearing seats, red team, CIO and the
   decision-log append. *(~$1.85/run)*
4. Batch the specialist fan-out. *(~$0.92/run)*
5. Read `DECISION_LOG.md` as header + newest 10 entries, not whole-file. *(~$0.63/run)*
6. Reorder spawn prompts shared-prefix-first, and warm the cache before fanning out.
   *(~$0.52/run, compounding on weekly portfolio runs)*
7. State the activation matrix as a binding roster cap.

**Change one prompt:**

8. Add a single length/evidence-density line to `agents/_TEMPLATE.md`.

**Change nothing:**

9. The agent persona files. They are well-tuned for a literal-instruction-following model.
10. The mandatory red-team round. It is the most expensive thing in the pipeline per token and
    the most valuable per decision.
11. The `deep` output profile. It costs ~1% of a run. Use it by default.

---

## 10. Method and limitations

**Byte counts are exact and reproducible.** Every figure came from the working tree at
`145ca1c`, using:

```bash
# per-format totals across all runs
for e in md py json csv html pdf png ipynb; do
  find theses -type f -name "*.$e" -printf '%s\n' | awk '{s+=$1} END {print s+0}'
done

# per-run data pack vs digest
find theses/<RUN> -maxdepth 1 \( -name "*.json" -o -name "*.csv" \) -printf '%s\n' | awk '{s+=$1} END{print s}'
stat -c%s theses/<RUN>/SHARED_DIGEST.md

# notebook authored-source share
python3 -c "import json,glob,os; ..."   # sums len(''.join(cell['source'])) vs file size
```

**Token counts are estimates, and should be re-baselined before anyone budgets against them.**
No `ANTHROPIC_API_KEY` is available in this container, so `messages.count_tokens` could not be
run. The conversions used are:

| Content | chars/token | Rationale |
|---|---:|---|
| Markdown (financial prose, tables, tickers) | 3.5 | Denser than plain English's ~4 due to numbers and punctuation |
| JSON (numeric) | 3.0 | Structural punctuation and float literals |
| CSV (numeric) | 2.5 | Almost pure numerals and delimiters |
| Python | 3.3 | Identifiers, operators, indentation |

Before treating the §1 phase table as a budget, run `client.messages.count_tokens(model=...)`
against a representative digest, persona file and report. Note also that Sonnet 5 uses a new
tokenizer producing **~30% more tokens** than Sonnet 4.6 for identical text — the per-token
price is unchanged, but any prior Sonnet baseline will under-count. Do not use `tiktoken`; it is
OpenAI's tokenizer and undercounts Claude materially.

**Other limitations.** Output figures exclude thinking tokens (billed as output, unrecoverable
from artefacts) and exclude failed-and-retried tool calls and build-script iterations. Both
understate true cost; neither changes the ranking of levers. The cost model assumes ~20k input
tokens per seat under digest discipline, derived from persona file + digest + spawn prompt +
two or three targeted JSON reads — this is the least-certain assumption in the memo and is worth
measuring directly on the next run.

---

*Decision-support analysis of the repository's own operating cost. Not investment advice.*
