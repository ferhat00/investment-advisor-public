"""Data-pack recipes: the declarative job table behind tools/run_pack.py.

Pure data, no I/O. Each recipe transcribes the shared-data-pack step of
ORCHESTRATOR.md (and the per-run `_run_pack.py` prototypes it was promoted from) into
`Job` rows. Only tool invocations live here -- IBKR pulls, web searches and digest
writing are not jobs.

Placeholders substituted into `argv` tokens by run_pack:
  {ticker}  the subject ticker (a free-form label for portfolio-action)
  {outdir}  the run folder
  {peers}   comma-separated peer list. A token that expands to "" is DROPPED, so a job
            that merely *accepts* peers (factors/quality/attribution) degrades to its
            no-peers form instead of being skipped; list "peers" in `needs` when the
            job is meaningless without them.
  {book}    path to a portfolio_context.json / book_pca.json

`needs` entries: "peers" | "book" | "file:<name in outdir>". Unmet -> status "skipped".
`merge_into`: several jobs share one output JSON, keyed by `merge_key` (default: label),
written once after all members finish. Merge members have out=None.
`writes_own_files`: the tool writes files into {outdir} itself (stdout is only a receipt, never
saved to `out`; when `out` is set it names the principal file the tool must leave behind and
is what --resume checks).
`optional`: failure/timeout does not fail the run's exit code (options for a
non-optionable name, premium feeds, conditional data sets).

Request types: single-equity | macro (macro-theme, commodity, fx) | fund | bond-credit |
portfolio-action.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Job:
    label: str
    argv: tuple
    out: str = None
    timeout: int = 600
    needs: tuple = ()
    merge_into: str = None
    merge_key: str = None
    writes_own_files: bool = False
    optional: bool = False


def _j(label, argv, out=None, timeout=600, needs=(), merge_into=None, merge_key=None,
       writes_own_files=False, optional=False):
    return Job(label, tuple(argv), out, timeout, tuple(needs), merge_into, merge_key,
               writes_own_files, optional)


RISK = "tools/risk_sizing.py"
VAL = "tools/valuation.py"
OPT = "tools/options_analysis.py"
TAIL = "tools/tail_convexity.py"
MD = "tools/market_data.py"

_BOOK = ["--book", "{book}"]

# Book-level, optional: cluster_stress.py takes the book as a positional argument. Skipped when no
# --book is given (needs "book").
_CLUSTER_STRESS = _j("cluster_stress", ["tools/cluster_stress.py", "{book}"], "cluster_stress.json", 400,
                     needs=["book"], optional=True)


def _prior():
    """Earlier decisions/runs on the same name (empty history is a valid, harmless result)."""
    return _j("prior_context", ["tools/prior_context.py", "{ticker}", "{outdir}"], "prior_context.json", 90,
              writes_own_files=True, optional=True)


def _single_equity():
    return [
        _prior(),
        # core pack
        _j("market_data_pack", [MD, "pack", "{ticker}", "{outdir}"], "data_pack.json", 300, writes_own_files=True),
        _j("macro", ["tools/macro_data.py", "full"], "macro.json", 300),
        _j("technicals", ["tools/technicals.py", "{ticker}"], "technicals.json"),
        _j("regime", ["tools/regime.py", "{ticker}"], "regime.json"),
        _j("structure", ["tools/structure.py", "{ticker}"], "structure.json"),
        _j("credit", ["tools/credit_tools.py", "{ticker}"], "credit.json"),
        # factors / quality / attribution (peers enrich, not required)
        _j("factors", ["tools/quant_factors.py", "{ticker}", "{peers}"], "factors.json", 300),
        _j("quality", ["tools/quality_tools.py", "all", "{ticker}", "{peers}"], "quality.json", 300),
        _j("attribution", ["tools/factor_attribution.py", "{ticker}", "{peers}"], "attribution.json", 400),
        # options (a non-optionable name returns {"error": ...} -> optional)
        _j("options", [OPT, "{ticker}"], "options.json", 300, optional=True),
        _j("options_bkm", [OPT, "bkm", "{ticker}"], "options_bkm.json", 300, optional=True),
        _j("options_vrp", [OPT, "vrp", "{ticker}"], "options_vrp.json", 300, optional=True),
        # risk core
        _j("risk_stats", [RISK, "stats", "{ticker}"], "risk.json"),
        _j("risk_corr", [RISK, "corr", "{ticker}", "SPY,QQQ,TLT,GLD"], "risk_corr.json"),
        _j("risk_size", [RISK, "size", "{ticker}", "--risk_pct", "3"], "risk_size.json"),
        # tail battery
        _j("risk_evt", [RISK, "evt", "{ticker}", "--conditional", "--backtest"], "risk_evt.json", 300),
        _j("risk_condvol", [RISK, "condvol", "{ticker}"], merge_into="risk_tail.json", merge_key="condvol"),
        _j("risk_drawdown", [RISK, "drawdown", "{ticker}"], merge_into="risk_tail.json", merge_key="drawdown"),
        _j("risk_semivar", [RISK, "semivar", "{ticker}"], merge_into="risk_tail.json", merge_key="semivar"),
        _j("risk_lefttail", [RISK, "lefttail", "{ticker}"], merge_into="risk_tail.json", merge_key="lefttail"),
        _j("risk_comoments", [RISK, "comoments", "{ticker}"], merge_into="risk_tail.json", merge_key="comoments"),
        # co-crash (mes needs no book; the four book-based legs do)
        _j("risk_mes", [RISK, "mes", "{ticker}"], timeout=300, merge_into="risk_cocrash.json", merge_key="mes"),
        _j("risk_exceedcorr", [RISK, "exceedcorr", "{ticker}"] + _BOOK, timeout=400, needs=["book"],
           merge_into="risk_cocrash.json", merge_key="exceedcorr"),
        _j("risk_taildep", [RISK, "taildep", "{ticker}"] + _BOOK, timeout=400, needs=["book"],
           merge_into="risk_cocrash.json", merge_key="taildep"),
        _j("risk_dbeta", [RISK, "dbeta", "{ticker}"] + _BOOK, timeout=400, needs=["book"],
           merge_into="risk_cocrash.json", merge_key="dbeta"),
        _j("risk_covar", [RISK, "covar", "{ticker}"] + _BOOK, timeout=400, needs=["book"],
           merge_into="risk_cocrash.json", merge_key="covar"),
        # tail-aware sizing (ORCHESTRATOR step 2; CBRS ran these ad hoc)
        _j("risk_esbudget", [RISK, "esbudget", "{ticker}"], "risk_esbudget.json", optional=True),
        _j("risk_ddbudget", [RISK, "ddbudget", "{ticker}"], "risk_ddbudget.json", optional=True),
        _j("risk_kelly_tail", [RISK, "kelly_tail", "{ticker}"], "risk_kelly_tail.json", optional=True),
        # fragility / jump (fragility+hedge+quadrant read the option chain)
        _j("fragility", [TAIL, "fragility", "{ticker}"], "fragility.json", 300, optional=True),
        _j("quadrant", [TAIL, "quadrant", "{ticker}"], "quadrant.json", 300, optional=True),
        _j("hedge", [TAIL, "hedge", "{ticker}"], "hedge.json", 300, optional=True),
        _j("jump", ["tools/jump_analysis.py", "{ticker}"], "jump.json", 300),
        # calendar / filings / analyst / sentiment
        _j("events", ["tools/event_calendar.py", "{ticker}"], "events.json"),
        _j("edgar", ["tools/edgar_filings.py", "all", "{ticker}"], "edgar.json", 600),
        # XBRL point-in-time facts at the run root. NOT sources/filing_facts.json (hand-sourced, never
        # overwritten). A non-US ticker answers status "degraded" with empty facts: optional, no failure.
        _j("edgar_facts", ["tools/edgar_filings.py", "facts", "{ticker}"], "edgar_facts.json", 300, optional=True),
        # UK registry (Companies House): plain n/a for non-UK tickers or without the free key.
        _j("companies_house", ["tools/companies_house.py", "profile", "{ticker}"], "companies_house.json", 120,
           optional=True),
        _j("analyst", ["tools/analyst_signals.py", "{ticker}"], "analyst.json", 300),
        _j("crowding", ["tools/quant_factors.py", "crowding", "{ticker}"], "crowding.json"),
        _j("crowding_metrics", ["tools/crowding_metrics.py", "{ticker}"], "crowding_metrics.json", optional=True),
        _j("sentiment", ["tools/sentiment_regime.py", "{ticker}"], "sentiment.json", 300),
        _j("news_sentiment", ["tools/news_sentiment.py", "file", "{outdir}/news_notes.md"],
           "news_sentiment.json", 120, needs=["file:news_notes.md"], optional=True),
        # GDELT tone + attention + headlines. The only GDELT caller in a run (one request per 5s).
        _j("gdelt_news", ["tools/gdelt_news.py", "news", "{ticker}"], "gdelt_news.json", 150, optional=True),
        _j("dividend", ["tools/dividend_analysis.py", "{ticker}"], "dividend.json", optional=True),
        # sector screen
        _j("peers", ["tools/sector_screen.py", "peers", "{ticker}"], "peers.json"),
        _j("rs", ["tools/sector_screen.py", "rs", "{ticker}"], "rs.json"),
        # outside view: the bundled reference-class growth table (no network). The CIO runs
        # `base_rates.py check <T> --growth <reverse-DCF implied>` once valuation_reverse.json exists.
        _j("base_rates", ["tools/base_rates.py", "table"], "base_rates.json", 60, optional=True),
        # valuation suite
        _j("valuation_epv", [VAL, "epv", "{ticker}"], "valuation_epv.json", 300),
        _j("valuation_reverse", [VAL, "reverse", "{ticker}"], "valuation_reverse.json", 300),
        _j("valuation_dcf", [VAL, "dcf", "{ticker}"], "valuation_dcf.json", 300),
        _j("valuation_scenario", [VAL, "scenario", "{ticker}"], "valuation_scenario.json", 300),
        _j("valuation_comps", [VAL, "comps", "{ticker}", "{peers}"], "valuation_comps.json", 300, needs=["peers"]),
        _j("valuation_normalize", [VAL, "normalize", "{ticker}"], "valuation_normalize.json", 300),
        _j("valuation_rim", [VAL, "rim", "{ticker}"], "valuation_rim.json", 300),
        # forensic / systemic tail / premium-feed legs
        _j("forensic", ["tools/forensic.py", "all", "{ticker}"], "forensic.json", 300),
        _j("systemic_tail", ["tools/systemic_tail.py", "hill", "{ticker}", "--peers", "{peers}"],
           "systemic_tail.json", 400, needs=["peers"]),
        # book-level: the AI cluster's share of the BOOK's tail loss (Euler expected shortfall). Written at
        # the run root; round-1 voting seats do not read it (overlays and the round-2 tail pass do).
        _CLUSTER_STRESS,
        _j("flow_pressure", ["tools/flow_pressure.py", "{ticker}"], "flow_pressure.json", 200, optional=True),
        _j("retail_attention", ["tools/retail_attention.py", "{ticker}"], "retail_attention.json", 200,
           optional=True),
    ]


def _macro():
    """macro-theme / commodity / fx. {ticker} is the instrument (yfinance symbol such as
    GC=F, HG=F, GBPUSD=X, ^TNX; for the fx_data pack a pair such as USDJPY)."""
    return [
        _j("macro", ["tools/macro_data.py", "full"], "macro.json", 300),
        _j("cross_asset", ["tools/cross_asset.py", "all"], "cross_asset.json", 300),
        _j("positioning", ["tools/positioning.py", "pack"], "positioning.json", 300),
        _j("fx_carry", ["tools/fx_data.py", "carry"], merge_into="fx.json", merge_key="carry", optional=True),
        _j("fx_value", ["tools/fx_data.py", "value"], merge_into="fx.json", merge_key="value", optional=True),
        _j("fx_dollar", ["tools/fx_data.py", "dollar"], merge_into="fx.json", merge_key="dollar", optional=True),
        _j("fx_basis", ["tools/fx_data.py", "basis"], merge_into="fx.json", merge_key="basis", optional=True),
        _j("fx_pair_pack", ["tools/fx_data.py", "pack", "{ticker}", "{outdir}"], timeout=300,
           writes_own_files=True, optional=True),
        _j("commodity", ["tools/commodity_carry.py", "all"], "commodity.json", 300),
        _j("technicals", ["tools/technicals.py", "{ticker}"], "technicals.json", optional=True),
        _j("regime", ["tools/regime.py", "{ticker}"], "regime.json", optional=True),
        _j("risk_stats", [RISK, "stats", "{ticker}"], "risk.json", optional=True),
    ]


def _fund():
    """fund: ETF / ETC / trust. fund_tools `--index`/`--future` legs need per-fund inputs
    the runner does not take; run `fund_tools.py tracking|rollcost` by hand for those."""
    return [
        _prior(),
        _j("market_data_pack", [MD, "pack", "{ticker}", "{outdir}"], "data_pack.json", 300, writes_own_files=True),
        _j("fund", ["tools/fund_tools.py", "all", "{ticker}"], "fund.json", 300),
        _j("macro", ["tools/macro_data.py", "full"], "macro.json", 300),
        _j("technicals", ["tools/technicals.py", "{ticker}"], "technicals.json"),
        _j("regime", ["tools/regime.py", "{ticker}"], "regime.json"),
        _j("risk_stats", [RISK, "stats", "{ticker}"], "risk.json"),
        _j("risk_corr", [RISK, "corr", "{ticker}", "SPY,QQQ,TLT,GLD"], "risk_corr.json"),
        _j("risk_size", [RISK, "size", "{ticker}", "--risk_pct", "3"], "risk_size.json"),
    ]


def _bond_credit():
    """bond-credit: US curve/premium/scorecard (+ETF block when {ticker} is a bond ETF);
    other countries need `bond_tools.py all --country <CC>` by hand."""
    return [
        _prior(),
        _j("bonds", ["tools/bond_tools.py", "all", "--country", "US", "--etf", "{ticker}"], "bonds.json", 300),
        _j("fund", ["tools/fund_tools.py", "all", "{ticker}"], "fund.json", 300, optional=True),
        _j("credit", ["tools/credit_tools.py", "{ticker}"], "credit.json", optional=True),
        _j("macro", ["tools/macro_data.py", "full"], "macro.json", 300),
        _j("cross_asset", ["tools/cross_asset.py", "all"], "cross_asset.json", 300),
        _j("technicals", ["tools/technicals.py", "{ticker}"], "technicals.json", optional=True),
        _j("regime", ["tools/regime.py", "{ticker}"], "regime.json", optional=True),
        _j("risk_stats", [RISK, "stats", "{ticker}"], "risk.json", optional=True),
    ]


def _portfolio_action():
    """portfolio-action: everything is book-level (needs a portfolio_context.json / book
    file). {ticker} is only a label for the run."""
    return [
        _j("macro", ["tools/macro_data.py", "full"], "macro.json", 300),
        _j("opt_minvar", ["tools/portfolio_opt.py", "minvar"] + _BOOK, timeout=300, needs=["book"],
           merge_into="opt.json", merge_key="minvar"),
        _j("opt_hrp", ["tools/portfolio_opt.py", "hrp"] + _BOOK, timeout=300, needs=["book"],
           merge_into="opt.json", merge_key="hrp"),
        _j("scenario", ["tools/book_scenario.py"] + _BOOK, "scenario.json", 600, needs=["book"]),
        _j("systemic_pca", ["tools/systemic_tail.py", "pca"] + _BOOK, "systemic_tail.json", 400, needs=["book"]),
        _j("events", ["tools/event_calendar.py"] + _BOOK, "events.json", 600, needs=["book"]),
        _CLUSTER_STRESS,
    ]


_RECIPES = {
    "single-equity": _single_equity,
    "macro": _macro,
    "fund": _fund,
    "bond-credit": _bond_credit,
    "portfolio-action": _portfolio_action,
}

# request types an orchestrator may say -> the recipe that covers them
ALIASES = {"macro-theme": "macro", "commodity": "macro", "fx": "macro"}

REQUEST_TYPES = tuple(_RECIPES)


def recipe(request_type):
    """Job list for a request type (aliases macro-theme/commodity/fx -> macro)."""
    key = ALIASES.get(request_type, request_type)
    if key not in _RECIPES:
        raise ValueError(f"unknown request type '{request_type}' (use {', '.join(REQUEST_TYPES)})")
    return _RECIPES[key]()


if __name__ == "__main__":  # pure data module: not a CLI (see tools/run_pack.py)
    import sys
    print('{"error": "pack_recipes is a data module; run tools/run_pack.py"}')
    sys.exit(2)
