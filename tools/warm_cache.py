#!/usr/bin/env python3
"""Warm common.yf_history's file cache for every ticker a run needs.

Promoted into tools/ per ORCHESTRATOR.md step 6 after a second run needed it
(theses/2026-08-04-PORTFOLIO carried the first copy).

Why: behind the session egress proxy, yfinance's curl_cffi transport has its TLS handshake reset
(see tools/yahoo_urllib.py). common.yf_history already falls back to the urllib chart endpoint,
but only AFTER the curl attempt times out -- so a 30-name 2y pull spends most of its wall-clock
waiting on connections that can never succeed. book_scenario, systemic_tail and decision_scoring
all exceed their timeouts for this reason alone.

This script short-circuits the doomed leg (patching yfinance.Ticker.history to raise
immediately), then calls common.yf_history normally so results land in the SAME cache key the
real tools read. It changes only transport timing -- never a price.

A target must be named explicitly — a bare invocation would otherwise pull ~56 series as a
silent side effect, and every tool here is expected to exit non-zero with no arguments.

CLI:
    python3 tools/warm_cache.py --factors                 # the standard factor/benchmark set
    python3 tools/warm_cache.py --book <run>/portfolio_context_norm.json
    python3 tools/warm_cache.py --book <ctx> --periods 2y,1y --extra SPY,QQQ
    python3 tools/warm_cache.py --no-factors --extra EURGBP=X,GBPKRW=X
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import common  # noqa: E402

# Skip the curl_cffi leg: the shim's _history falls straight through to urllib.
try:
    import yfinance as yf

    def _dead(self, *a, **k):
        raise RuntimeError("curl_cffi leg skipped (proxy resets TLS) -- use urllib fallback")

    yf.Ticker.history = _dead
except Exception:
    pass

# Factor / benchmark legs used by book_scenario, systemic_tail, portfolio_opt and the charts.
FACTORS = ["SPY", "QQQ", "URTH", "^FTSE", "TLT", "GLD", "IEF", "HYG", "LQD", "UUP",
           "IWM", "EFA", "EEM", "XLK", "XLE", "XLF", "VTV", "VUG", "MTUM", "USMV",
           "GBPUSD=X", "EURUSD=X", "AUDUSD=X", "GC=F", "HG=F", "CL=F", "^TNX", "^VIX"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default=None, help="portfolio_context_norm.json to read tickers from")
    ap.add_argument("--periods", default="2y,1y")
    ap.add_argument("--extra", default="", help="comma-separated extra tickers")
    ap.add_argument("--factors", action="store_true",
                    help="warm the standard factor/benchmark set (implied by --book/--extra)")
    ap.add_argument("--no-factors", action="store_true")
    a = ap.parse_args()

    if not (a.book or a.extra or a.factors):
        ap.error("nothing to warm: pass --book, --extra or --factors")

    tickers = []
    if a.book:
        book = json.load(open(a.book))
        tickers += [r["ticker"] for r in book.get("rows", book.get("positions", []))]
    if a.extra:
        tickers += [t.strip() for t in a.extra.split(",") if t.strip()]
    if not a.no_factors:
        tickers += FACTORS
    seen, uniq = set(), []
    for t in tickers:
        if t not in seen:
            seen.add(t)
            uniq.append(t)

    periods = [p.strip() for p in a.periods.split(",") if p.strip()]
    ok, fail = [], []
    t0 = time.time()
    for tk in uniq:
        for per in periods:
            try:
                df = common.yf_history(tk, period=per)
                ok.append(f"{tk}|{per}|{len(df)}")
            except Exception as e:
                fail.append(f"{tk}|{per}|{type(e).__name__}: {str(e)[:70]}")

    print(f"warmed {len(ok)} series, {len(fail)} failed, {time.time() - t0:.0f}s")
    if fail:
        print("FAILURES (these tickers will be absent downstream -- state it, do not silently drop):")
        for f in fail:
            print("  " + f)


if __name__ == "__main__":
    main()
