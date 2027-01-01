"""Offline tests for tools/screen_backtest.py (INV-2 item 8: backtest the screen's price-only signals,
rank IC and decay, before trusting the fundamental legs). Simulated prices with a known planted edge; no network.
Run: python tests/test_screen_backtest.py
"""
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import screen_backtest as sb  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def sim_prices(n_names=30, years=6, mom_edge=0.0, seed=7):
    """Daily closes. Each name has a persistent drift (a monthly-stable trend); mom_edge scales how much
    that drift shows up in later returns, so 12-1 momentum has a planted, known predictive power."""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2018-01-01", periods=252 * years)
    drift = rng.normal(0, 0.0006, n_names)
    ret = rng.normal(0, 0.012, (len(idx), n_names)) + mom_edge * drift
    return pd.DataFrame(100 * np.exp(np.cumsum(ret, axis=0)), index=idx,
                        columns=[f"N{i:02d}" for i in range(n_names)])


def test_rank_ic():
    sig = {f"t{i}": float(i) for i in range(12)}
    check("rank_ic: perfectly aligned = +1", sb.rank_ic(sig, {t: v * 2 + 1 for t, v in sig.items()})[0] == 1.0)
    check("rank_ic: reversed = -1", abs(sb.rank_ic(sig, {t: -v for t, v in sig.items()})[0] + 1) < 1e-12)
    fwd = {t: v for t, v in zip(sig, [3, 1, 2, 5, 4, 6, 8, 7, 9, 12, 11, 10])}
    ic = sb.rank_ic(sig, fwd)[0]
    # worked by hand: sum d^2 = 18 over n=12 -> 1 - 6*18/(12*143) = 0.937063
    check("rank_ic: Spearman worked by hand", abs(ic - (1 - 6 * 18 / (12 * 143))) < 1e-9, str(ic))
    check("rank_ic: fewer than MIN_NAMES -> None", sb.rank_ic({"a": 1, "b": 2}, {"a": 1, "b": 2})[0] is None)


def test_month_ends():
    idx = pd.bdate_range("2020-01-27", "2020-03-04")
    pos = sb.month_end_positions(idx)
    check("month_end_positions: last trading day of Jan, Feb and the partial March",
          [str(idx[p].date()) for p in pos] == ["2020-01-31", "2020-02-28", "2020-03-04"],
          str([str(idx[p].date()) for p in pos]))


def test_no_lookahead():
    px = sim_prices()
    i = 700
    base = sb.signals_at(px, i)
    future = px.copy()
    future.iloc[i + 1:] *= 5.0   # a wild future must not move a signal dated i
    check("signals_at: uses only rows up to i", base == sb.signals_at(future, i))
    check("signals_at: too little history -> empty", sb.signals_at(px, 100)["price_only"] == {})


def test_planted_edge():
    on = sb.backtest(sim_prices(mom_edge=1.0))
    off = sb.backtest(sim_prices(mom_edge=0.0))
    m_on = on["stats"]["momentum_12_1"]["1m"]
    m_off = off["stats"]["momentum_12_1"]["1m"]
    check("planted drift: momentum IC clearly positive", m_on["mean_ic"] > 0.1 and m_on["t_stat_nonoverlap"] > 2,
          str(m_on))
    check("no planted drift: momentum IC indistinguishable from 0",
          abs(m_off["t_stat_nonoverlap"]) < 2, str(m_off["t_stat_nonoverlap"]))
    check("no edge: verdict is not 'supported'", not off["verdict"].startswith("supported"), off["verdict"])
    check("last months carry no forward return (6m horizon)",
          off["stats"]["momentum_12_1"]["6m"]["n_months"] < off["stats"]["momentum_12_1"]["1m"]["n_months"])


def test_stats_and_verdict():
    st = sb.ic_stats([0.1, 0.2, 0.3, None], 1)
    check("ic_stats: mean and hit rate skip None", st["mean_ic"] == 0.2 and st["hit_rate"] == 1.0 and st["n_months"] == 3,
          str(st))
    # 3-month horizon keeps every 3rd month: [1, 4] of 0.1..0.6 -> n_nonoverlap 2 -> too few for a t-stat
    st3 = sb.ic_stats([0.1, 0.2, 0.3, 0.4, 0.5, 0.6], 3)
    check("ic_stats: overlapping horizons are thinned", st3["n_nonoverlap"] == 2 and st3["t_stat_nonoverlap"] is None, str(st3))
    check("verdict: too few months -> no verdict", sb.verdict({"n_months": 10, "t_stat_nonoverlap": 5, "mean_ic": .1}).startswith("no verdict"))
    check("verdict: wrong-way signal is called inverted",
          sb.verdict({"n_months": 60, "t_stat_nonoverlap": -3.1, "mean_ic": -.05}).startswith("inverted"))


def test_local_holidays_keep_the_name():
    px = sim_prices(n_names=12)
    px.iloc[300::40, 0] = np.nan   # one name closed on a local holiday every 40th session
    res = sb.backtest(px)
    check("local holiday gaps do not drop a name from the month", min(m["n_signal"] for m in res["by_month"]) == 12,
          str(min(m["n_signal"] for m in res["by_month"])))


def test_build_gaps():
    px = sim_prices(n_names=12)

    def fetch(t, years):
        if t == "BAD":
            raise RuntimeError("no feed")
        return px[t]
    uni = {t: {} for t in list(px.columns) + ["BAD"]}
    res = sb.build(uni, fetch_prices=fetch, asof="2026-12-30")
    check("build: failed name drops out with a gap", res["n_with_prices"] == 12 and any(g.startswith("BAD") for g in res["gaps"]))
    check("build: states what is not tested", any("not point-in-time" in x for x in res["not_tested"]))
    check("build: audit holds no prices", "Close" not in str(res) and res["months_scored"] > 0)


for fn in (test_rank_ic, test_month_ends, test_no_lookahead, test_planted_edge, test_stats_and_verdict, test_local_holidays_keep_the_name, test_build_gaps):
    fn()
if FAILURES:
    print(f"\n{len(FAILURES)} FAILED: {FAILURES}")
    sys.exit(1)
print("\nall ok")
