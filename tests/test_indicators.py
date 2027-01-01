"""Golden and null-distribution tests for the technical, regime, DCF and Kelly kernels.

Offline: no network, no yfinance. Every figure here is hand-computed or follows from a property
the estimator must have (a random walk is mostly called a random walk; a seeded bootstrap repeats).

Run: python tests/test_indicators.py   (exit 0 = all pass; prints one line per test)
"""
import collections
import os
import sys
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))

import regime  # noqa: E402
import risk_sizing  # noqa: E402
import technicals as ta  # noqa: E402
import valuation as v  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print(f"{status:4s}  {name}  {detail}")
    if not cond:
        FAILURES.append(name)


def _ohlcv(close, spread=0.01, vol=1e6):
    close = pd.Series(close, dtype=float, index=pd.bdate_range("2024-01-02", periods=len(close)))
    return pd.DataFrame({"Open": close.shift().fillna(close.iloc[0]), "High": close * (1 + spread),
                         "Low": close * (1 - spread), "Close": close, "Volume": vol})


# --- oscillators ---------------------------------------------------------------

def test_rsi():
    # Wilder smoothing, alpha = 1/n, hand-computed for n = 2:
    # diffs 1, -0.5, 1 -> up 1, 0.5, 0.75; down 0, 0.25, 0.125 -> RS 6 -> RSI 85.714
    r = ta.rsi(pd.Series([10.0, 11.0, 10.5, 11.5]), n=2)
    check("rsi: hand-computed n=2", abs(r.iloc[-1] - 100 * (1 - 1 / 7)) < 1e-9, f"{r.iloc[-1]:.6f}")
    up = ta.rsi(pd.Series(np.arange(1.0, 60.0)))
    check("rsi: monotone rise is 100", abs(up.iloc[-1] - 100) < 1e-9)
    zig = ta.rsi(pd.Series([10.0 + (i % 2) for i in range(400)]))
    check("rsi: symmetric zig-zag is ~50", abs(zig.iloc[-1] - 50) < 3, f"{zig.iloc[-1]:.2f}")


def test_macd():
    m, s, h = ta.macd(pd.Series(np.full(100, 50.0)))
    check("macd: flat price gives zero line, signal, hist", max(abs(m.iloc[-1]), abs(s.iloc[-1]), abs(h.iloc[-1])) < 1e-12)
    m, s, h = ta.macd(pd.Series(np.linspace(10, 40, 200)))
    check("macd: hist = line - signal", abs(h.iloc[-1] - (m.iloc[-1] - s.iloc[-1])) < 1e-12)
    check("macd: steady uptrend has a positive line", m.iloc[-1] > 0)


def test_atr_adx():
    df = pd.DataFrame({"High": [11.0, 12.0, 13.0], "Low": [9.0, 10.0, 10.5], "Close": [10.0, 11.5, 11.0]})
    # TR: 2; max(2, 2, 0) = 2; max(2.5, 1.5, 1.0) = 2.5 -> Wilder n=2: 2, 2, 2.25
    a = ta.atr(df, n=2)
    check("atr: hand-computed n=2", abs(a.iloc[-1] - 2.25) < 1e-12, f"{a.iloc[-1]}")
    df = _ohlcv(np.linspace(50, 150, 250))
    adx, pdi, mdi = ta.adx(df)
    check("adx: steady uptrend has +DI > -DI and ADX > 25", pdi.iloc[-1] > mdi.iloc[-1] and adx.iloc[-1] > 25,
          f"adx={adx.iloc[-1]:.1f}")
    check("adx: bounded 0..100", 0 <= adx.iloc[-1] <= 100)


# --- technicals.analyze ---------------------------------------------------------

def test_return_offsets_and_guards():
    c = np.arange(1.0, 301.0)
    out = ta.analyze(_ohlcv(c), ticker="TEST", now=datetime(2030, 1, 1, tzinfo=timezone.utc))
    check("ret_1m: last vs 21 sessions back", out["ret_1m_pct"] == round(100 * (300 / 279 - 1), 2), str(out["ret_1m_pct"]))
    check("ret_12m: last vs 252 sessions back", out["ret_12m_pct"] == round(100 * (300 / 48 - 1), 2), str(out["ret_12m_pct"]))
    check("tsmom 12-1: t-252 -> t-21", out["tsmom_12_1_pct"] == round(100 * (279 / 48 - 1), 2), str(out["tsmom_12_1_pct"]))
    check("sma50/200 state on a rising series is golden", out["sma50_vs_200_state"] == "golden")
    short = ta.analyze(_ohlcv(np.linspace(10, 12, 60)), ticker="IPO", now=datetime(2030, 1, 1, tzinfo=timezone.utc))
    check("short history: no IndexError, long returns null",
          short["ret_3m_pct"] is None and short["ret_12m_pct"] is None and short["sma50_vs_200_state"] is None
          and short["ret_1m_pct"] is not None)
    check("long history: EMA-200 and trend score still compute",
          out["ema200"] is not None and out["above_ema200"] is not None and out["trend_score_0_5"] is not None)
    ipo = ta.analyze(_ohlcv(np.linspace(10, 12, 21)), ticker="IPO", now=datetime(2030, 1, 1, tzinfo=timezone.utc))
    check("21-row IPO: no fabricated EMA-200, 52-week or trend read",
          ipo["history_rows"] == 21 and ipo["ema200"] is None and ipo["above_ema200"] is None
          and ipo["ema50_vs_200"] is None and ipo["trend_score_0_5"] is None
          and ipo["high52_proximity"] is None and ipo["pct_off_52w_high"] is None
          and ipo["resistance_52w_high"] is None and "insufficient" in ipo["read"]
          and ipo["regime"] == "insufficient_history", str(ipo))
    check("21-row IPO: available-window fields and unsupported oscillators are explicit",
          ipo["available_high_proximity"] is not None and ipo["resistance_available_high"] is not None
          and ipo["macd_hist"] is None and ipo["adx14"] is None)


def test_bollinger_population_sd():
    c = np.r_[np.full(40, 100.0), np.linspace(100, 110, 20)]
    out = ta.analyze(_ohlcv(c), now=datetime(2030, 1, 1, tzinfo=timezone.utc))
    tail = pd.Series(c[-20:])
    want = (c[-1] - tail.mean()) / tail.std(ddof=0)
    check("bollinger sigma uses population sd", out["bb_sigma"] == round(want, 2), f"{out['bb_sigma']} vs {want:.3f}")


def test_partial_session():
    d = date(2026, 12, 18)
    at = lambda h, m: datetime(2026, 12, 18, h, m, tzinfo=timezone.utc)  # noqa: E731
    check("partial: US name mid-session", ta.partial_session(d, "MSFT", at(18, 0)))
    check("partial: US name after the close", not ta.partial_session(d, "MSFT", at(21, 30)))
    check("partial: London name after its close", not ta.partial_session(d, "ANTO.L", at(17, 0)))
    check("partial: London name before its close", ta.partial_session(d, "ANTO.L", at(12, 0)))
    check("partial: yesterday's bar is complete", not ta.partial_session(date(2026, 12, 17), "MSFT", at(18, 0)))
    check("partial: FX today is always forming", ta.partial_session(d, "GBPUSD=X", at(23, 0)))
    df = _ohlcv(np.linspace(10, 20, 260), vol=1e6)
    df.loc[df.index[-1], "Volume"] = 1e5               # a forming bar carries a fraction of the volume
    now = datetime.combine(df.index[-1].date(), datetime.min.time(), tzinfo=timezone.utc).replace(hour=15)
    out = ta.analyze(df, ticker="MSFT", now=now)
    check("partial: flagged and volume ratio uses the last complete bar",
          out["asof_partial_session"] and out["vol_vs_20d_avg"] == 1.0, str(out["vol_vs_20d_avg"]))


# --- regime ---------------------------------------------------------------------

def test_regime_null():
    rng = np.random.default_rng(2024)
    labs = collections.Counter()
    for _ in range(150):
        p = np.exp(np.cumsum(rng.normal(0, 0.01, 504)))
        vr, z = regime.variance_ratio(np.diff(np.log(p)), 20)
        labs[regime.regime_label(regime.hurst(p), vr, z, n=504)[0]] += 1
    share = labs["random_walk"] / 150
    check("regime: >= 70% of random walks labelled random_walk at n=504", share >= 0.70, str(dict(labs)))
    mu, sd = regime.hurst_null(504)
    check("hurst null: biased below 0.5 with a real spread", 0.40 < mu < 0.50 and 0.03 < sd < 0.15,
          f"mu={mu:.3f} sd={sd:.3f}")
    check("hurst null: deterministic (seeded)", regime.hurst_null.__wrapped__(504) == (mu, sd))


def test_variance_ratio_size():
    rng = np.random.default_rng(7)
    zs = np.array([regime.variance_ratio(rng.normal(0, 0.01, 500), 20)[1] for _ in range(300)])
    rate = float((np.abs(zs) > 1.96).mean())
    check("variance ratio: ~5% rejections under the null", 0.02 <= rate <= 0.10, f"{rate:.3f}")


def test_regime_label_rules():
    mu, sd = regime.hurst_null(504)
    check("label: neither test significant -> random_walk", regime.regime_label(mu, 1.0, 0.5, n=504)[0] == "random_walk")
    check("label: both significant and agreeing -> high",
          regime.regime_label(mu + 3 * sd, 1.4, 3.0, n=504) == ("trending", "high"))
    check("label: only VR significant -> medium",
          regime.regime_label(mu, 0.7, -2.5, n=504) == ("mean_reverting", "medium"))
    check("label: significant and opposite -> random_walk",
          regime.regime_label(mu + 3 * sd, 0.7, -2.5, n=504)[0] == "random_walk")


# --- valuation guards ------------------------------------------------------------

def test_dcf_wacc_guard():
    val, m = v.dcf_value(100.0, 0.05, 0.03, 0.04, 0.03, 0.0, 1.0)
    check("dcf: wacc <= terminal_g gives NaN with an error", np.isnan(val) and "error" in m)
    val, m = v.dcf_from_path(100.0, [0.05], 0.04, 0.04, 0.0, 1.0)
    check("dcf_from_path: wacc == terminal_g guarded", np.isnan(val) and "error" in m)


def test_reverse_dcf_negative_fcf():
    orig = v._base_inputs
    try:
        v._base_inputs = lambda t, ps=1.0: (-100.0, 50.0, 300.0, 20.0, {"totalRevenue": 5000.0}, {})
        out = v.reverse_dcf("NEG", 0.09, 0.025)
        check("reverse dcf: negative FCFF gives no implied growth",
              out["implied_fcf_growth_y1_5"] is None and "implied_growth_note" in out, str(out.get("implied_fcf_growth_y1_5")))
        check("reverse dcf: negative FCFF falls back to the margin solve",
              out.get("implied_fcf0") is not None and out["implied_fcf0"] > 0 and out["current_fcf_margin_pct"] < 0,
              f"{out.get('implied_fcf0')}")
        v._base_inputs = lambda t, ps=1.0: (100.0, 50.0, 300.0, 40.0, {"totalRevenue": 5000.0}, {})
        out = v.reverse_dcf("POS", 0.09, 0.025)
        check("reverse dcf: positive FCFF still solves growth", out["implied_fcf_growth_y1_5"] is not None
              and "turbo_trigger" in out)
    finally:
        v._base_inputs = orig


def test_risk_stats_history():
    def frame(n):
        return pd.DataFrame({"Close": np.linspace(100.0, 100.0 + n, n)},
                            index=pd.bdate_range("2024-01-02", periods=n))

    orig_history, orig_rf = risk_sizing.yf_history, risk_sizing.risk_free
    try:
        risk_sizing.risk_free = lambda tenor="3m": (0.04, "test")
        risk_sizing.yf_history = lambda ticker, period="3y": frame(21)
        short = risk_sizing.stats("IPO")
        check("risk stats: 21 rows null unsupported 63d/6m/3y fields",
              short["history_rows"] == 21 and short["vol_ann_63d_pct"] is None
              and short["dd_from_6m_high_pct"] is None and short["max_dd_3y_pct"] is None
              and short["sharpe_3y"] is None and short["momentum_crash_flag"] is None
              and short["vol_regime"] == "insufficient_history", str(short))
        check("risk stats: available-window risk fields remain explicit",
              short["vol_available_ann_pct"] is not None and short["max_dd_available_pct"] is not None
              and short["sharpe_available"] is not None and short["dd_from_available_high_pct"] is not None)
        risk_sizing.yf_history = lambda ticker, period="3y": frame(800)
        long = risk_sizing.stats("LONG")
        check("risk stats: full-history fields still compute",
              long["vol_ann_63d_pct"] is not None and long["dd_from_6m_high_pct"] is not None
              and long["max_dd_3y_pct"] is not None and long["sharpe_3y"] is not None
              and long["momentum_crash_flag"] is not None)
    finally:
        risk_sizing.yf_history, risk_sizing.risk_free = orig_history, orig_rf


# --- Kelly ----------------------------------------------------------------------

def test_kelly_inputs():
    check("kelly: hand-computed", risk_sizing.kelly(0.6, 2.0)["full_kelly_pct"] == 40.0)
    check("kelly: rejects win/loss <= 0", "error" in risk_sizing.kelly(0.6, 0))
    check("kelly: rejects p outside [0,1]", "error" in risk_sizing.kelly(1.2, 2.0))


def test_kelly_tail_seeded_and_mu():
    rng = np.random.default_rng(3)
    r = pd.Series(rng.standard_t(4, 756) * 0.012 + 0.0006)
    orig_ret, orig_rf = risk_sizing._ret, risk_sizing.risk_free
    try:
        risk_sizing._ret = lambda t, period="5y", log=False: r
        risk_sizing.risk_free = lambda tenor="3m": (0.04, "test")
        a = risk_sizing.kelly_tail("X")
        b = risk_sizing.kelly_tail("X")
        check("kelly_tail: seeded bootstrap repeats", a == b, str(a["prob_drawdown_exceeds_pct"]))
        check("kelly_tail: fallback drift labelled backward-looking", a["mu_source"].startswith("fallback"))
        want = 100 * (r.mean() - 0.04 / 252) / r.var(ddof=0)
        check("kelly_tail: fallback uses EXCESS mean", abs(a["f_gaussian_pct"] - round(want, 1)) < 0.11,
              f"{a['f_gaussian_pct']} vs {want:.1f}")
        c = risk_sizing.kelly_tail("X", mu_ann=0.05)
        want = 100 * (0.05 / 252) / r.var(ddof=0)
        check("kelly_tail: input drift drives f", abs(c["f_gaussian_pct"] - round(want, 1)) < 0.11
              and c["mu_source"].startswith("input"), f"{c['f_gaussian_pct']} vs {want:.1f}")
        d = risk_sizing.kelly_tail("X", mu_ann=-0.05)
        check("kelly_tail: negative drift sizes nothing", d["prob_drawdown_exceeds_pct"] is None and d["f_gaussian_pct"] < 0)
    finally:
        risk_sizing._ret, risk_sizing.risk_free = orig_ret, orig_rf


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED: {', '.join(FAILURES)}")
        sys.exit(1)
    print("\nall indicator tests passed")
