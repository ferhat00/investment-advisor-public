---
name: portfolio-performance
description: "Report how the IBKR account is performing, the way a hedge fund manager would: sync new trades and NAV into portfolio_data/, compute returns, risk, ratios and trading statistics, and build the drag-and-drop dashboard. Use when the user asks about their own performance or trading record: 'how am I doing', 'how is my portfolio performing', 'update my trades', 'what's my Sharpe / drawdown / win rate', 'am I beating SPY', 'show my dashboard', 'review my trading', 'deep performance review'. Not for a view on a stock or for sizing a trade: that is the investment committee (ORCHESTRATOR.md)."
---

# Portfolio performance

Answers questions about the user's own account from `portfolio_data/` (committed, private repo). The
broker is **read-only**. This skill describes the record. It does not recommend trades: if the answer
leads to "what should I buy or sell", offer a committee run.

## 1. Decide whether to sync

- "Update", "latest", "how am I doing", "dashboard", or the stored data is older than the last trading day: do the full run (step 2).
- A narrow question the stored data covers ("what was my win rate in March?"): skip to step 4.

## 2. Full run

1. `tools/py tools/portfolio_perf.py need` lists the calls to make now and warns about gaps.
2. Make exactly those read-only IBKR calls, in parallel. Do not copy figures out of them: a hook saves each response, and `run` falls back to the session transcript if the hook did not fire. On a host with neither, save the responses as JSON files and pass `--file`.
3. `tools/py tools/portfolio_perf.py run` syncs the CSVs, computes the statistics and builds `build/portfolio/dashboard.html`. Allow 1 to 2 minutes; `--offline` skips risk contribution and attribution.
4. Open the dashboard for the user in the browser pane, or give the path. For a page they can reload themselves, point to `portfolio_data/portfolio_dashboard.html` and its "Load data" button (no confidence intervals, risk contribution or attribution there).

If IBKR is not connected, say so and answer from the stored data, stating its date.

## 3. Reply

Short and plain, figures from the JSON only. Never retype, estimate or recompute one by hand.

- First line: return for the period asked about (default year to date) against SPY in GBP, with the as-of date. Say if the last day is provisional.
- Then only what matters: drawdown, what changed since the last run (new orders), one or two things in the trading record that stand out, and any warning or gap.
- Quote a Sharpe ratio or alpha with its confidence range. If the range includes zero, say the record does not settle whether there is skill.
- If `policy_drawdown.rung` is 1 or more, state the rung and what the policy requires.
- Realised P&L leaves out currency gains on the original cost, so it does not add up to the NAV return. Say so if you quote both.

Committee runs also add trades, so `new_orders` counts from the last sync of either kind, not from the last report. For "since we last spoke", query `trades` by date.

If `portfolio_data/` conflicts in a merge, take the version on `main` and run step 2 again: it adds back whatever is missing.

Then ask before committing `portfolio_data/`. Never commit or push it unasked.

## 4. Narrow questions

- One window: `tools/py tools/portfolio_perf.py stats --window YTD --offline` (1M, 3M, YTD, 1Y, ALL), or `--from 2026-03-01 --to 2026-03-31`.
- Anything else: `tools/py tools/portfolio_perf.py sql "select theme, sum(realized_pnl_gbp) from trades where side='SELL' group by theme"`. Tables: trades, nav, positions, benchmarks, stats_history, sync_log. Columns: `tools/perf_store.py` SCHEMAS.
- How a statistic moved between runs: `stats_history`. Compare rows only when `calc_version` is the same.

The statistics count a sell IBKR priced at the average cost of the shares held at the result on its oldest shares. `trades` keeps IBKR's own figure, so a `sql` sum over that sell differs from them: quote the statistics.

`trades` has one row per fill and includes currency conversions (`sec_type='CASH'`). Count orders with `count(distinct order_id)`.

## 5. Deep review (only when asked: "deep performance review", "review my trading in depth")

Do the full run, then start both agents in parallel. They have no broker access and read prepared files only.

- `perf-analyst`: returns, risk, attribution, skill against luck.
- `perf-trade-coach`: entries, exits, sizing, costs, repeated habits.

Prompt for each: "Review the account as of <as_of>. Statistics: `build/portfolio/stats.json`. Data: `portfolio_data/`. Write your review to `portfolio_data/reviews/<as_of>/<agent name>.md`." Create the folder first.
Check the figures they lead with against `stats.json`, then give the user one combined summary: what works, what costs money, and the three changes with the most evidence behind them. Say where the two disagree.
