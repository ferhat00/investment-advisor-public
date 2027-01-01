# I Asked Six AI Models Whether to Buy the Yen. Their Answers Ranged From 0% to 7.5% of My Portfolio

## What seven GitHub pull requests taught me about the yen, product mechanics, red-teaming and the difference between an AI opinion and an investment decision

On paper, this was an unusually clean experiment.

I had one repository, one investment question and one practical constraint. The question was whether a UK investor should go long the Japanese yen and short the US dollar. The constraint was that the position had to live inside an Interactive Brokers ISA, where spot FX, futures and options were not available. The instrument under consideration was WisdomTree Long JPY Short USD, ticker **LJPY**.

So I ran the question through six AI model variants and opened a pull request for each result. Haiku 4.5 ran twice, which left me with seven open PRs.

The answers were admirably consistent, provided your definition of consistent includes:

- buy now;
- wait;
- pass;
- buy 0.5%;
- buy 2.53% and scale to 7.5%;
- collect 18 files of evidence but never write a thesis; and
- produce 22 corrections to the analysis while the analysis was still running.

A beautifully controlled experiment, apart from almost everything that determined the answer.

That mess turned out to be useful. The models did not merely disagree about where USD/JPY might go. They disagreed about the market price at the cut-off, whether an earlier trigger had fired, how the product earns its return, whether crowded positioning predicts anything, whether the yen still hedged my portfolio and even whether LJPY was the correct instrument for a sterling investor.

The experiment therefore became two investigations at once:

1. Is the long-yen trade attractive now?
2. Which AI research process made its reasoning easiest to trust, challenge and correct?

The second question became at least as interesting as the first.

> **Quote convention:** USD/JPY is the number of yen per US dollar. A lower USD/JPY means a stronger yen. “Long yen” therefore means short USD/JPY. LJPY is intended to rise when the yen strengthens against the dollar.

## The experiment

I took a fresh snapshot of every open pull request in the repository on **2 August 2026**. The current set was [#65](https://github.com/ferhat00/Investment-Advisor/pull/65) and [#68](https://github.com/ferhat00/Investment-Advisor/pull/68) through [#73](https://github.com/ferhat00/Investment-Advisor/pull/73).

That qualification—*current*—matters. PR #72 had itself generated an earlier model-comparison article. Its snapshot included PRs #66 and #67, which were no longer open, and naturally could not include the later #72 and #73 outputs. The draft was coherent, detailed and already stale.

This is a small example of a large problem. A model can write an excellent synthesis of the wrong state of the world. Provenance is not an administrative detail; it is part of the analysis.

I used the final `THESIS.md` or `decision.json` where one existed. Below that I prioritised implementation memos, `CORRECTIONS.md`, shared digests, individual agent verdicts and finally the PR description. If a run did not produce a final synthesis, I left it incomplete rather than reverse-engineering a CIO verdict from its component reports.

## The results at a glance

| Model / PR | Evidence and completion | Action and conviction | Position | View of LJPY | Decisive reasoning | Main weakness |
|---|---|---|---|---|---|---|
| **Haiku 4.5 run 1 — [#65](https://github.com/ferhat00/Investment-Advisor/pull/65)** | `LJPY_IMPLEMENTATION.md` plus four committee reports; **complete** | **SCALE IN**; headline macro conviction **5/10** | **0.5% now**, 2.0% target, 3.0% cap | Preferred ISA implementation | USD/JPY at 157.4 was below the pre-committed 159.6 trigger; 3 LONG, 1 NEUTRAL-hedge | Small committee; accepted product cost, tracking and liquidity claims that deeper runs later challenged |
| **Sonnet 5 — [#68](https://github.com/ferhat00/Investment-Advisor/pull/68)** | `THESIS.md`, `SHARED_DIGEST.md`, 16 reports; **complete** | **WAIT**; structural view **4/10**, acting that week **0/10** | **0% now**; 2–3% after confirmation; 5% cap | Viable and ISA-accessible, but thin and costly in this run’s model | The trigger was intervention-driven; the strongest bull retracted from LONG/6 to NEUTRAL/4 after red-team scrutiny | Its realised-drag and carry treatment was later disputed by Opus 5 |
| **Haiku 4.5 run 2 — [#69](https://github.com/ferhat00/Investment-Advisor/pull/69)** | Data packs and `news_notes.md`; **incomplete** | **No verdict** | Not stated | Not adjudicated | Collected macro, technical, positioning and options evidence | Never produced a thesis, committee synthesis, sizing rule or invalidation |
| **Opus 4.8 — [#70](https://github.com/ferhat00/Investment-Advisor/pull/70)** | `THESIS.md`, digest, 16 reports, notebook and PDF; **complete** | **PASS / WAIT-FOR**; direction **5/10**, vehicle call **7/10** | **0% preferred**; token ≤1% if overruled; 1.5% LJPY-line cap | Wrong vehicle for waiting; options preferred outside the ISA | Estimated ~3.5% annual carry-plus-fee drag and **−2.4%** probability-weighted LJPY return with no catalyst | A disputed product-accounting assumption dominated the verdict |
| **Opus 5 — [#71](https://github.com/ferhat00/Investment-Advisor/pull/71)** | `SHARED_DIGEST.md`, `CORRECTIONS.md`, 18-seat work and addenda; **no final `THESIS.md`** | **No final CIO verdict** | Report-level proposals vary; CRO and tail-risk converged on a **3% cap** | Rehabilitated LJPY economics; raised GBJP as a possible cleaner sterling expression | Twenty-two corrections changed the cost, valuation, positioning, hedge and product-risk evidence | The best corrections ledger in the set, but the synthesis was unfinished |
| **GPT-5.6 Luna XHigh — [#72](https://github.com/ferhat00/Investment-Advisor/pull/72)** | `THESIS.md`, digest, 12 committee reports and three red-team reports; **complete** | **WAIT-FOR full size; conditional starter permitted**; no single headline conviction | **0.5% conditional starter**, 1.5–2.0% target, 3.0% cap | Primary vehicle if the live quote passes spread/NAV gates; GBJP if the objective is JPY/GBP | Modelled a thin but positive **+2.27% GBP** expected return after funded product mechanics | Portfolio context was the stale 14 July snapshot; live IBKR quote was unavailable |
| **GPT-5.6 Sol XHigh — [#73](https://github.com/ferhat00/Investment-Advisor/pull/73)** | `THESIS.md`, digest, `decision.json`, 12-seat committee, red team and product audit; **complete** | **STAGGER**, **6/10** | **2.53% starter**, scale only on confirmation, **7.5% cap** | Approved unlevered LJPY with strict NAV, spread and price gates | Positive wages, BoJ bias, extreme shorts and approximately neutral funded product economics | Most aggressive sizing; used a conflicting 160.183 market cut-off despite a failed long-history reconciliation gate |

This is not seven independent investment votes. It is **five completed verdict-bearing outputs**, one data-only run and one committee run without a final synthesis.

That distinction immediately changes the apparent consensus. Missing work is not a neutral view. An unfinished thesis does not get to vote.

## What the models broadly agreed on

Despite the spread of position sizes, most completed runs preserved the same structural case for a stronger yen.

First, the yen looked extremely cheap. The shared evidence repeatedly cited a JPY real effective exchange-rate index around **65.3**, approximately **1.69 standard deviations below** its ten-year average. Purchasing-power-parity estimates also placed the yen far below a long-run anchor. Nobody serious treated those figures as a stopwatch, but almost every committee treated them as evidence that the asymmetry was no longer obviously against the yen.

Second, Japanese monetary policy had at least moved in the right direction. The Bank of Japan was at **1.0%**, with one dissenter preferring **1.25%**, and later runs added positive Japanese real-wage growth to the case. The Federal Reserve, however, remained restrictive and had three hike dissents of its own. The policy-convergence story existed, but the US half of it had not arrived.

Third, speculative positioning was extremely short yen. The common CFTC reading was **−163,412 contracts**, described as the first percentile of the chosen historical distribution. That created the possibility of a violent unwind if a genuine catalyst appeared.

Finally, the ISA constraint mattered. A beautifully structured FX option is not much use inside an account that cannot hold it. LJPY and its GBP-denominated sibling GBJP were among the few pure-currency expressions that could plausibly fit the wrapper.

So the core idea survived: the yen was cheap, policy was slowly normalising and positioning could make the upside nonlinear.

What did not survive was the easy jump from **“the yen is cheap”** to **“buy LJPY today.”**

## Disagreement number one: the models did not agree on the price

Several runs used USD/JPY around **157.4**. On that reading, the earlier committee’s scale-in trigger below **159.6** had fired. The yen was below important moving averages and the move looked technically significant.

Sol used **160.183**, the 31 July cut, and quarantined the 157.4 observation as a Sunday-stamped, non-tradable Yahoo quote. On that reading, the trigger had not fired. USD/JPY remained above its 200-day line, and the primary trend still favoured the dollar.

Opus 5 reached the opposite conclusion using an independent data source. Its first correction said IBKR IDEALPRO midpoint bars confirmed **157.435** as the last completed FX-day close. It argued that Yahoo date-stamped the FX session one day forward: the apparently suspicious weekend row contained the genuine Friday close, while 160.183 was an earlier intraday cut.

This is not a rounding error. It changes:

- whether the 159.6 entry trigger fired;
- whether USD/JPY was above or below its 200-day average;
- whether RSI was roughly 24 or roughly 34;
- whether the move was a confirmed break or an untradeable weekend artefact; and
- whether buying LJPY was disciplined execution or premature narrative.

The most aggressive completed run, Sol, and the most forensic corrections ledger, Opus 5, therefore began from different canonical prices.

One could frame that as a model disagreement. It is really a data-lineage disagreement. The language model only enters after the pipeline has decided what “now” means.

## Disagreement number two: did the trigger fire—or fail?

Haiku #65 took the most literal approach. The rule said scale below 159.6. The observed price was 157.4. Therefore the rule had fired. It authorised a 0.5% starter immediately and mapped the next two tranches in advance.

That is attractive because it looks like discipline. It also assumes the number crossed the threshold for the reason the threshold was designed to detect.

Sonnet and Opus 4.8 asked a harder question: was the move organic evidence of policy convergence, or a one-off intervention shock? Both concluded that an intervention-driven gap was a lower-quality signal than the rule anticipated. Sonnet’s probability-weighted spot estimate was approximately 158.5 against 157.4, implying that much of the near-term opportunity had already been consumed.

Opus 5 then exposed a governance problem in the previous decision. USD/JPY had closed above the old **163.5 invalidation** for four consecutive sessions before collapsing. An honest rules-based process would have stopped out—and then watched the yen thesis become violently right three sessions later.

Was the stop wrong, or was the later rally merely painful luck? How does one replace a bad level-stop without inventing a stop that can never fire?

The better runs did not hide that tension. Luna raised the invalidation to a weekly close above **164.5** plus fundamental confirmation. Sol used weekly **164**, emergency **166**, product-price exits and explicit policy kills. Both tried to combine price with state variables rather than trusting a single line on a chart.

That is a meaningful process improvement. A trigger should represent a thesis condition, not just a number that happens to be easy to code.

## Disagreement number three: does LJPY bleed 3.5% a year—or almost nothing?

This was the biggest analytical split because it changed the expected return of the instrument itself.

Opus 4.8 treated LJPY as long yen, short dollars and therefore paying the roughly **2.55%** interest-rate differential, plus approximately **0.99%** of product fees. If USD/JPY went nowhere, LJPY would lose roughly **3.5% a year**. Its scenario tree was mildly positive on the yen but **−2.4%** on LJPY after costs.

That is how one ends up with a sensible-sounding conclusion: right currency, wrong vehicle.

Opus 5 said the arithmetic double-counted the dollar funding leg. LJPY tracks a **total-return** index using rolling FX forwards plus interest revenue on collateral. The USD funding cost embedded in the forward and the USD interest earned on the fully funded collateral offset each other. On that treatment, product drag versus spot was closer to the fee and tracking shortfall—roughly **0.1% to 0.6% historically** in the run’s final formulation—not 3.5%.

The economic cost did not vanish. It moved. A sterling investor still gives up the interest that could have been earned on GBP cash. That is an opportunity cost of allocating capital, not necessarily a 2.55% loss inside the ETP.

Luna used an explicit additive bridge and estimated approximately **−0.16%** after an execution allowance. Sol estimated **+0.284%** of net non-spot return before GBP translation, while warning that the Japanese rate input was stale and the long-history product reconciliation failed.

This is not a minor modelling preference. With a 3.5% drag, USD/JPY has to fall materially just to break even. With neutral funded economics, even a modest yen move can produce a positive result.

The important model lesson is uncomfortable: a single accounting identity mattered more than thousands of words of macro analysis.

## Disagreement number four: positioning was either alpha, convexity or a distraction

Every run could see that yen shorts were crowded. They disagreed on what that meant.

Haiku treated extreme shorts as fuel for a squeeze. Sonnet’s quantitative referee tested the claim across historical episodes and found no statistically significant forward-return edge in its specification. Opus 5 went further, distinguishing leveraged funds from asset managers and arguing that the genuinely squeezable component was smaller and already covering.

Sol used the cleanest language: positioning supplied **convexity, not standalone alpha**.

That is the distinction I would keep. A crowded short can make the move larger after a catalyst. It does not necessarily tell you when the catalyst will arrive, and persistent crowding may simply show that carry and trend remain powerful enough to keep attracting sellers.

“Everyone is already short” sounds like a trade. Without a trigger, it may only be a description.

## Disagreement number five: was the yen still a portfolio hedge?

The early runs gave the yen meaningful credit as a diversifier. A long-yen proxy had low or negative correlation to equities and appeared to perform better during market stress. That mattered because the existing portfolio had no direct yen and, in the older snapshot, substantial USD exposure.

The live portfolio had changed. Sonnet and Opus 4.8 refreshed it to roughly **32% USD exposure and 38% cash**, rather than the older **54.5% USD** figure. The need for another dollar hedge was already lower.

Opus 5 then attacked the correlation itself. Its corrections said the historical hedge relationship was genuine but had recently inverted:

- two-year correlation was mildly negative;
- six-month correlation was **+0.330**;
- the latest rolling 60-day correlation was **+0.366**; and
- the long-yen leg lost money on **12 of the portfolio’s 13 worst days** over the previous six months.

Luna could not refresh the IBKR book and relied on the stale 54.5% USD snapshot for qualitative diversification support. Sol avoided the dispute by giving diversification **zero weight** in conviction and sizing. It evaluated LJPY as a standalone trade.

That was methodologically cleaner. If a trade only works because it is labelled a hedge, the hedge should still exist in the regime in which the position will be opened.

## Disagreement number six: LJPY might not even be the right yen trade

LJPY is USD-denominated, but the investor’s base currency is sterling. The later runs therefore separated two objectives that initially looked identical:

- long yen versus the **US dollar**; and
- long yen versus **sterling**, which is the exposure that ultimately affects a GBP portfolio.

Opus 5 identified **GBJP**, WisdomTree Long JPY Short GBP, as a direct sterling expression. It removes the need to estimate how much of a USD/JPY move survives GBP/USD translation. Luna agreed that GBJP was cleaner if the true goal was a GBP hedge, while retaining LJPY for the explicitly requested short-dollar thesis.

The product decision was not just about currency denomination. The deeper audits described LJPY as a Jersey-issued, limited-recourse debt security using an unfunded synthetic swap—not a generic ETF and not a UCITS fund. Morgan Stanley was the sole swap counterparty and BNY Mellon the collateral manager. The line had only around **$5.5–5.7 million** of assets, sparse on-screen trading and imperfect long-history data.

Opus 5 reduced the probability of simple fund closure after reviewing the issuer’s wider product shelf, but found more specific risks in the counterparty, collateral permissions and creditor waterfall. Sol’s product audit then failed its own since-inception reconciliation tolerance: official NAV ended **6.86% below** its fully funded proxy. It correctly refused to pretend that proxy precision was product evidence.

These are not back-office details. If an instrument does not print on many days, has a small asset base and cannot be replicated cleanly from available history, then order type, live NAV, spread, creation/redemption liquidity and position size are thesis variables.

## What the completed decisions actually imply

There were five completed outputs with a final action:

- Haiku #65: **0.5% now**;
- Sonnet #68: **0% now**;
- Opus 4.8 #70: **0% preferred**, token ≤1% only if overruled;
- Luna #72: **0.5% conditional starter**; and
- Sol #73: **2.53% starter**.

The median preferred or permitted starter was therefore **0.5% of NAV**.

Their LJPY caps were 3%, 5%, 1.5% on the individual line, 3% and 7.5%. The median was **3%**.

That is not a formal ensemble forecast, but it is a useful summary of the practical centre of gravity: **small research position, strict execution gates, no full-size entry and confirmation required before scaling.**

The structural long-yen case survived. The immediate timing case did not achieve anything close to consensus. The more complete the product and data audit became, the less defensible it was to treat this as a simple macro bet.

If I had to compress the investment evidence into one sentence, it would be this:

> **The yen may be structurally attractive, but the present evidence supports at most a small, staged and execution-gated position—not a conviction-sized LJPY allocation.**

That conclusion is less exciting than either “BUY” or “PASS”. It is also closer to what the five completed committees collectively produced.

## Which model process performed best?

There is no realised trade outcome yet, so this cannot be a forecasting leaderboard. It would be absurd to declare a currency forecaster the winner before the currency has had time to do anything.

What I can compare is the research machinery: did the run finish, preserve provenance, change its mind under challenge, correct its own errors, audit the product, impose risk rules and make a clear decision?

Legend: **Strong** means the artifact clearly demonstrates the behaviour; **Partial** means it appears but is incomplete or materially limited; **Absent** means it is missing from the final output.

| Run | Completion | Provenance and data audit | Red-team impact | Self-correction | Product audit | Risk rules | Decision clarity |
|---|---|---|---|---|---|---|---|
| Haiku #65 | Strong | Partial | Absent | Absent | Partial | Strong | Strong |
| Sonnet #68 | Strong | Strong | **Strong** | Strong | Partial | Strong | Strong |
| Haiku #69 | Absent | Partial | Absent | Absent | Absent | Absent | Absent |
| Opus 4.8 #70 | Strong | Strong | Strong | Partial | Partial | Strong | Strong |
| Opus 5 #71 | Partial | **Strong** | Partial | **Strong** | **Strong** | Strong | Absent |
| Luna #72 | Strong | Partial | Strong | Partial | Strong | Strong | Strong |
| Sol #73 | Strong | **Strong** | Strong | Partial | **Strong** | Strong | **Strong** |

Different runs were best at different things.

### Haiku #65 was best at turning a view into an order

Its three-tranche plan was direct, sized and falsifiable. It respected a pre-committed rule and avoided the common AI habit of producing a thoughtful essay that nobody could trade.

Its weakness was the other side of that decisiveness. Four seats were not enough to challenge the vehicle assumptions, and the trigger was treated mechanically.

### Sonnet #68 showed the best red team

The strongest bull began at LONG/6. The bear and quantitative referee challenged a self-contradiction, a claim about Fed easing and the assumed edge from crowded positioning. The bull conceded the main points and moved to NEUTRAL/4 with 0% new exposure.

That is what red-teaming should do. It should change a vote, a size or an assumption. Otherwise it is theatre with extra tokens.

### Opus 4.8 asked the right vehicle question—and may have answered it with the wrong equation

It correctly separated the currency view from the instrument. A mildly bullish yen forecast can still be a poor LJPY trade after costs.

But when the central cost model was challenged, much of the vehicle verdict moved with it. This run is the clearest demonstration that sophisticated presentation cannot rescue a load-bearing assumption from being wrong.

### Opus 5 was the best at discovering its own mistakes

Its 22-item corrections file revised claims in both directions. LJPY’s product economics improved. The yen’s valuation edge, positioning story and live hedge value weakened. Closure risk fell, while more precise counterparty and collateral risks appeared.

That is excellent research behaviour. Unfortunately, the run never completed its red team and final CIO synthesis. The best audit trail still needs an answer.

### Luna gave the most cautious compromise

Luna permitted a 0.5% starter only if the live spread and NAV gates passed, while delaying full size. It handled the funded-return decomposition explicitly and presented GBJP as a comparator.

Its main limitation was stale portfolio context. A hedge thesis built on a 54.5% USD exposure should not be sized as if that exposure is still live when another run measured roughly 32%.

### Sol produced the most complete single source of truth

Sol’s `decision.json` fixed the verdict, units, entry range, scaling gates, exits, scenario return and review date in one machine-readable place. It audited recent official NAV tracking, disclosed a failed long-history reconciliation and gave zero credit to diversification it could not establish.

It was also the sizing outlier. A 2.53% starter and 7.5% maximum are materially larger than the ensemble centre, especially for a small limited-recourse product with unresolved price-timestamp conflict and failed historical replication.

### Haiku #69 demonstrated that activity is not completion

The run generated more than four thousand additions across market, macro, technical and options data. It never answered the investment question.

A folder full of JSON is not a position. Completion should be an explicit evaluation metric for agentic research systems.

## What I learned from the disagreement

The temptation is to conclude that larger models were more cautious, or that more agents automatically produced better work. The evidence does not support either shortcut.

The runs differed in data access, market cut-off, committee size, portfolio freshness, source quality, red-team design and whether prior runs’ errors were available to inherit. This was not a controlled benchmark where the model label was the only independent variable.

What it does support is a set of process rules.

### 1. Freeze the world before asking the model to explain it

Record the PR heads, data timestamps, market cut-off and portfolio snapshot. If two models mean different things by “the latest price”, their conclusions are not directly comparable.

### 2. Separate direction, timing, vehicle and size

“The yen is cheap” is a direction claim. “Buy at 157.4” is a timing claim. “Use LJPY” is a vehicle claim. “Allocate 7.5%” is a sizing claim. Each requires different evidence.

### 3. Treat implementation facts as investment facts

Index construction, collateral yield, wrapper eligibility, quote currency, spread, counterparty and cash opportunity cost can dominate the macro forecast.

### 4. Make red-team concessions visible

The most valuable moment in the entire experiment was not a confident verdict. It was Sonnet’s leading bull saying, in effect, *that part of my case does not survive*.

### 5. Keep a corrections ledger

Opus 5’s unfinished run was more useful than some finished reports because it preserved exactly what changed and why. An AI system should be rewarded for exposing an error, not for maintaining rhetorical consistency.

### 6. Do not convert missing output into a vote

No thesis means no verdict. No final synthesis means the committee has not decided. “Incomplete” is a legitimate and necessary state.

### 7. Prefer auditable uncertainty to fluent certainty

Sol’s failed reconciliation gate, Sonnet’s retracted bull case and Opus 5’s corrections were signs of strength, not embarrassment. Confidence is cheap. A visible chain from data to decision is scarce.

## The most useful model was not the most confident one

I began with a simple question: should I buy the yen?

The model outputs gave me a spectrum from no position to a 7.5% maximum allocation. Yet the deeper lesson was not that one model loved the trade and another hated it. It was that the verdict moved when the process changed what counted as a fact.

At 157.4, the old trigger had fired. At 160.183, it had not. With 3.5% annual drag, LJPY looked negative expected value. With funded total-return mechanics, the product could be close to neutral before the currency move. With a 54.5% USD portfolio, yen looked like a useful hedge. With a refreshed 32% USD portfolio and recently positive correlation, that argument weakened sharply.

Those are not stylistic differences between language models. They are research-design differences.

The best AI investment process is therefore not the one that produces the cleanest BUY or PASS. It is the one that makes it hardest for a convenient mistake to survive: frozen data, deterministic calculations, specialist challenge, explicit concessions, product-level diligence, position limits, a corrections ledger and a final synthesis.

The yen may strengthen. It may remain trapped behind US carry, oil and Japanese fiscal risk. These PRs cannot settle that today.

What they can show is why I would rather have a model that tells me exactly how its conclusion could be wrong than one that merely tells me, very fluently, what to buy.

That is the investment committee I want to keep.

---

## Methodology and source notes

This article is a comparative audit of the AI-generated research in the `ferhat00/Investment-Advisor` repository. It is not an independently refreshed macro forecast. Financial, market and product claims are attributed to the frozen PR artifacts and were compared for internal consistency; they have not all been externally re-underwritten for this article.

Snapshot: **2 August 2026, Europe/London**. Exactly seven PRs were open: #65 and #68–#73. PRs #66 and #67 were not counted because they were not open at the refreshed snapshot.

| PR | Frozen head SHA | Principal sources |
|---|---|---|
| [#65 — Haiku 4.5 run 1](https://github.com/ferhat00/Investment-Advisor/pull/65) | `d7d1904581eea05aba6eda231f159a6c7b3eee67` | [`LJPY_IMPLEMENTATION.md`](https://github.com/ferhat00/Investment-Advisor/blob/d7d1904581eea05aba6eda231f159a6c7b3eee67/theses/USDJPY-2026-07-14/ljpy_implementation/LJPY_IMPLEMENTATION.md); four committee reports |
| [#68 — Sonnet 5](https://github.com/ferhat00/Investment-Advisor/pull/68) | `bd28ded3b3f1fbc711c0410aa0f8e781174fb73e` | [`THESIS.md`](https://github.com/ferhat00/Investment-Advisor/blob/bd28ded3b3f1fbc711c0410aa0f8e781174fb73e/theses/LJPY-2026-08-01/THESIS.md); `SHARED_DIGEST.md`; 16 reports |
| [#69 — Haiku 4.5 run 2](https://github.com/ferhat00/Investment-Advisor/pull/69) | `1609259658a9d383d01a425452a3813d17dcc157` | [`news_notes.md`](https://github.com/ferhat00/Investment-Advisor/blob/1609259658a9d383d01a425452a3813d17dcc157/theses/LJPY-2026-08-01-2026-08-01/news_notes.md); data files; no final thesis |
| [#70 — Opus 4.8](https://github.com/ferhat00/Investment-Advisor/pull/70) | `d30c70c765cc1fc1f2e0366af7f9c7658bd2cd35` | [`THESIS.md`](https://github.com/ferhat00/Investment-Advisor/blob/d30c70c765cc1fc1f2e0366af7f9c7658bd2cd35/theses/LJPY-2026-08-01/THESIS.md); `SHARED_DIGEST.md`; reports; notebook and PDF |
| [#71 — Opus 5](https://github.com/ferhat00/Investment-Advisor/pull/71) | `e92065855647d992e102f1534f837146ee266f05` | [`SHARED_DIGEST.md`](https://github.com/ferhat00/Investment-Advisor/blob/e92065855647d992e102f1534f837146ee266f05/theses/LJPY-2026-08-02/SHARED_DIGEST.md); [`CORRECTIONS.md`](https://github.com/ferhat00/Investment-Advisor/blob/e92065855647d992e102f1534f837146ee266f05/theses/LJPY-2026-08-02/CORRECTIONS.md); report verdicts; no final thesis |
| [#72 — GPT-5.6 Luna XHigh](https://github.com/ferhat00/Investment-Advisor/pull/72) | `f29049753f55392d5a99e6343618fae2451f827a` | [`THESIS.md`](https://github.com/ferhat00/Investment-Advisor/blob/f29049753f55392d5a99e6343618fae2451f827a/theses/LJPY-2026-08-02/THESIS.md); `SHARED_DIGEST.md`; reports; the earlier comparison draft |
| [#73 — GPT-5.6 Sol XHigh](https://github.com/ferhat00/Investment-Advisor/pull/73) | `124aca3a05fdd79eb8ea51c68c95e7c888b676d0` | [`THESIS.md`](https://github.com/ferhat00/Investment-Advisor/blob/124aca3a05fdd79eb8ea51c68c95e7c888b676d0/theses/LJPY-2026-08-02/THESIS.md); [`decision.json`](https://github.com/ferhat00/Investment-Advisor/blob/124aca3a05fdd79eb8ea51c68c95e7c888b676d0/theses/LJPY-2026-08-02/decision.json); reports and validation artifacts |

The labels “GPT-5.6 Luna XHigh” and “GPT-5.6 Sol XHigh” follow the respective branch names; the visible PR titles were “5.6 Luna XHigh” and “Sol”.

This is decision-support research and an evaluation of AI research workflows. It is not personal investment advice or a recommendation to trade the yen, LJPY, GBJP or any other instrument.
