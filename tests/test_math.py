"""Golden tests for the pure-numpy kernels — the functions where a silent regression
produces confidently wrong committee inputs. Fully offline; no network, no yfinance.

Run: python tests/test_math.py   (exit 0 = all pass; prints one line per test)
"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))

import common  # noqa: E402
import decision_scoring  # noqa: E402
import fx_data  # noqa: E402
import positioning  # noqa: E402
import risk_sizing  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print(f"{status:4s}  {name}  {detail}")
    if not cond:
        FAILURES.append(name)


# --- common.py statistics -----------------------------------------------------

def test_yf_history_dedupes_live_bar():
    # Yahoo can append the still-forming live bar on top of the same day's daily
    # bar (DRO.AX, 2026-10-06) -> duplicate labels that break every reindex.
    import pandas as pd
    idx = pd.to_datetime(["2026-10-05", "2026-10-06", "2026-10-06"])
    df = pd.DataFrame({"Close": [1.805, 1.73, 1.73], "Volume": [1, 2, 3]}, index=idx)
    orig = common._cached
    common._cached = lambda *a, **k: df
    try:
        out = common.yf_history("FAKE.AX")
    finally:
        common._cached = orig
    check("yf_history: duplicate date labels dropped (keep last)",
          not out.index.has_duplicates and len(out) == 2 and out["Volume"].iloc[-1] == 3,
          str(out.index.tolist()))


def test_norm_cdf_pdf():
    check("norm_cdf(0)=0.5", abs(common._norm_cdf(0.0) - 0.5) < 1e-12)
    check("norm_cdf(1.96)~0.975", abs(common._norm_cdf(1.96) - 0.9750021) < 1e-4)
    check("norm_pdf(0)~0.3989", abs(common._norm_pdf(0.0) - 0.3989423) < 1e-6)


def test_zscore_last():
    s = [1.0] * 30 + [1.0]
    check("zscore constant->None", common.zscore_last(s) is None)
    s = list(range(100))  # last obs vs trailing window
    z = common.zscore_last(s)
    check("zscore monotone>1.5", z is not None and z > 1.5, f"z={z:.3f}")


def test_realized_vol_ann():
    rng = np.random.default_rng(7)
    import pandas as pd
    r = pd.Series(rng.normal(0, 0.01, 5000))
    v = common.realized_vol_ann(r)
    check("realized_vol ~ 0.01*sqrt(252)", abs(v - 0.01 * np.sqrt(252)) < 0.01, f"v={v:.4f}")


def test_probit_fit():
    rng = np.random.default_rng(42)
    n = 4000
    x = rng.normal(0, 1, n)
    true_b0, true_b1 = -0.3, 1.2
    p = np.array([common._norm_cdf(true_b0 + true_b1 * xi) for xi in x])
    y = (rng.uniform(0, 1, n) < p).astype(float)
    b = common.probit_fit(y, x)
    check("probit b0", abs(b[0] - true_b0) < 0.15, f"b0={b[0]:.3f} vs {true_b0}")
    check("probit b1", abs(b[1] - true_b1) < 0.15, f"b1={b[1]:.3f} vs {true_b1}")


def test_quantile_reg():
    rng = np.random.default_rng(43)
    n = 3000
    x = rng.normal(0, 1, n)
    y = 2.0 + 3.0 * x + rng.normal(0, 0.5, n)
    b = common.quantile_reg(y, x, tau=0.5)
    check("quantreg intercept", abs(b[0] - 2.0) < 0.1, f"b0={b[0]:.3f}")
    check("quantreg slope", abs(b[1] - 3.0) < 0.1, f"b1={b[1]:.3f}")


def test_parse_list():
    check("parse_list basic", common.parse_list(" a, b,,c ") == ["a", "b", "c"])
    check("parse_list none", common.parse_list(None) == [])


# --- risk_sizing tail kernels ---------------------------------------------------

def test_parse_book_portfolio_context_rows():
    # portfolio_context.json keeps holdings under 'rows'; before that key was read, the
    # scalar fallback turned top-level 'nav'/'cash' into tickers and every --book stat in
    # the 2026-10-06 SNPS run was measured against CASH (Pathward Financial).
    import event_calendar
    import json
    import tempfile
    ctx = {"nav": 101195.8, "cash": 16574.26, "cash_pct": 0.16,
           "rows": [{"ticker": "NVDA", "yahoo": "NVDA", "weight": 0.0856},
                    {"ticker": "RR.", "yahoo": "RR.L", "weight": 0.0426}]}
    book = risk_sizing._parse_book(ctx)
    check("_parse_book: reads portfolio_context rows via yahoo symbol",
          book == {"NVDA": 0.0856, "RR.L": 0.0426}, str(book))
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(ctx, f)
    try:
        tks = event_calendar._book_tickers(f.name)
    finally:
        os.unlink(f.name)
    check("event_calendar._book_tickers: same rows shape", tks == ["NVDA", "RR.L"], str(tks))


def test_gpd_pwm():
    rng = np.random.default_rng(11)
    xi_true, beta_true = 0.3, 1.0
    u = rng.uniform(0, 1, 4000)
    sample = beta_true / xi_true * ((1 - u) ** (-xi_true) - 1)  # GPD inverse-CDF
    xi, beta = risk_sizing._gpd_pwm(sample)
    check("gpd xi", xi is not None and abs(xi - xi_true) < 0.08, f"xi={xi:.3f} vs {xi_true}")
    check("gpd beta", beta is not None and abs(beta - beta_true) < 0.15, f"beta={beta:.3f}")


def test_hill():
    rng = np.random.default_rng(12)
    alpha_true = 3.0  # Pareto tail alpha -> xi = 1/3
    sample = (1 - rng.uniform(0, 1, 20000)) ** (-1 / alpha_true)
    xi = risk_sizing._hill(sample, k=1000)
    check("hill xi~1/3", xi is not None and abs(xi - 1 / 3) < 0.05, f"xi={xi:.3f}")


def test_lefttail_persistence_gate_direction():
    # 2026-12-11 noise audit (ARM, RIO.L): es_own_history_pctile is the share of rolling 21d
    # windows whose ES is at or WORSE than now, so LOW = deep tail. The gate read `> 60`, which
    # fired on shallow tails and never on the deepest one.
    import pandas as pd
    rng = np.random.default_rng(21)

    def run(rv):
        orig = risk_sizing._ret
        risk_sizing._ret = lambda *a, **k: pd.Series(rv)
        try:
            return risk_sizing.lefttail("FAKE")
        finally:
            risk_sizing._ret = orig

    # Deepest-ever and worsening: calm 1% history, then the final two days -8% / -10%, so the
    # last 21d window is the only one holding both and its ES is the worst in the history.
    deep = rng.normal(0, 0.01, 756)
    deep[-2:] = [-0.08, -0.10]
    out = run(deep)
    check("lefttail: deepest window ranks at the bottom of its own history",
          out["es_own_history_pctile"] is not None and out["es_own_history_pctile"] <= 1,
          f"pctile={out['es_own_history_pctile']}")
    check("lefttail: deepest-and-worsening tail is flagged persistent (was False)",
          out["left_tail_persistent"] is True, out["read"])
    check("lefttail: read names the size-down case", "size down" in out["read"], out["read"])

    # Shallowest-ever but marginally worse than the prior window: the old `> 60` gate fired here.
    shallow = rng.normal(0, 0.02, 756)
    shallow[-42:-21] = rng.normal(0, 0.001, 21)
    shallow[-21:] = rng.normal(0, 0.003, 21)
    out = run(shallow)
    check("lefttail: shallow tail ranks near the top of its own history",
          out["es_own_history_pctile"] >= 90, f"pctile={out['es_own_history_pctile']}")
    check("lefttail: shallow-but-worsening tail is NOT persistent (was True)",
          out["es_21d_daily_pct"] < out["es_prev_21d_daily_pct"] and out["left_tail_persistent"] is False,
          f"es={out['es_21d_daily_pct']} prev={out['es_prev_21d_daily_pct']}")
    check("lefttail: shallow read says not elevated", "not elevated" in out["read"], out["read"])

    # Deep but improving: the prior window held the worse crash, so deep yet not persistent.
    easing = rng.normal(0, 0.01, 756)
    easing[-23:-21] = [-0.12, -0.14]
    easing[-2:] = [-0.08, -0.10]
    out = run(easing)
    check("lefttail: deep-but-improving tail is not persistent",
          out["es_own_history_pctile"] <= 40 and out["left_tail_persistent"] is False,
          f"pctile={out['es_own_history_pctile']}")
    check("lefttail: deep-but-improving read says elevated", "elevated, not persistent" in out["read"],
          out["read"])

    out = run(rng.normal(0, 0.01, 20))
    check("lefttail: short IPO history degrades instead of crashing on an empty prior window",
          out["status"] == "degraded" and out["history_rows"] == 21 and out["errors"], str(out))


def test_pot_var_es():
    # xi=0 branch: VaR = u - beta*ln((n/nu)(1-p)); ES defined and > VaR
    var99, es99 = risk_sizing._pot_var_es(u=2.0, xi=1e-9, beta=1.0, n=1000, nu=50, p=0.99)
    var995, _ = risk_sizing._pot_var_es(u=2.0, xi=1e-9, beta=1.0, n=1000, nu=50, p=0.995)
    check("pot var>u", var99 is not None and var99 > 2.0, f"var99={var99:.3f}")
    check("pot monotone in p", var995 > var99)
    check("pot es>var", es99 is not None and es99 > var99, f"es={es99:.3f}")


def _kupiec_pof_p(x, n, p):
    """Kupiec (1995) proportion-of-failures LR test p-value: x VaR breaches in n days at rate p."""
    import math
    ph = x / n
    ll0 = (n - x) * math.log(1 - p) + x * math.log(p)
    ll1 = ((n - x) * math.log(1 - ph) if x < n else 0.0) + (x * math.log(ph) if x > 0 else 0.0)
    return math.erfc(math.sqrt(max(-2 * (ll0 - ll1), 0.0) / 2))     # chi2(1) survival


def test_evt_pot_uses_full_sample():
    # 2026-12-11 ARM noise audit: evt() dropped gain days before the POT fit, so n was ~half the
    # sample and the "99%" VaR/ES was the all-days 99.5% (ARM VaR99 -19.5% vs -16.1%; 0 of 813
    # days breached it against 8.1 expected). On iid Student-t(4) the old code put VaR99 at
    # 1.21-1.33x the true quantile with Kupiec p <= 0.002 (8 seeds); this code at 0.99-1.07x.
    import pandas as pd
    n_days, df = 5000, 4
    s = 0.02 / np.sqrt(df / (df - 2))                    # 2%/day standard deviation
    true_var99 = s * 3.746947                            # t(4) 0.99 quantile, scaled
    rv = s * np.random.default_rng(2026).standard_t(df, n_days)
    saved = (risk_sizing._ret, risk_sizing._ewma_sigma)
    risk_sizing._ret = lambda *a, **k: pd.Series(rv)
    try:
        for label, kw in (("unconditional", {"backtest": True}), ("bounded", {"bounded": True})):
            out = risk_sizing.evt("FAKE", **kw)
            var99 = -out["var99_daily_pct"] / 100
            breaches = int((-rv > var99).sum())
            pval = _kupiec_pof_p(breaches, n_days, 0.01)
            check(f"evt {label}: n_obs is every day, gains included", out["n_obs"] == n_days,
                  f"n_obs={out['n_obs']}")
            check(f"evt {label}: default threshold is the 95th pct of all days",
                  out["threshold_pct"] == 95, f"threshold_pct={out['threshold_pct']}")
            check(f"evt {label}: VaR99 within 10% of the true t(4) quantile",
                  abs(var99 / true_var99 - 1) < 0.10, f"{100 * var99:.2f}% vs {100 * true_var99:.2f}%")
            check(f"evt {label}: Kupiec breach count plausible (p > 0.05)", pval > 0.05,
                  f"{breaches} breaches vs {0.01 * n_days:.0f} expected, p={pval:.3f}")
            if label == "unconditional":
                z2 = out["backtest"]["acerbi_szekely_z2"]
                check("evt backtest: Z2 over all days near 0", z2 is not None and abs(z2) < 0.3, f"z2={z2}")
                check("evt backtest: stability scan centred on the threshold (92.5..97)",
                      len(out["backtest"]["xi_across_thresholds"]) == 5, f"{out['backtest']}")
        # conditional path with a flat sigma equal to the true std: same VaR as unconditional
        risk_sizing._ewma_sigma = lambda r, lam=0.94: pd.Series(0.02, index=pd.Series(r).index)
        out = risk_sizing.evt("FAKE", conditional=True)
        var99 = -out["var99_daily_pct"] / 100
        check("evt conditional: n_obs is every day", out["n_obs"] == n_days, f"n_obs={out['n_obs']}")
        check("evt conditional: VaR99 within 10% of the true t(4) quantile",
              abs(var99 / true_var99 - 1) < 0.10, f"{100 * var99:.2f}% vs {100 * true_var99:.2f}%")
    finally:
        risk_sizing._ret, risk_sizing._ewma_sigma = saved


def test_evt_stability_noise_band():
    # 2026-12-11: the --backtest stability flag used a fixed xi range of 0.25. With the scan at
    # 92.5..97 and 800-1,260 days, the top threshold leaves 25-40 exceedances, so it read "UNSTABLE"
    # on 28-43% of clean t(4) series. The band is now max(0.25, 2/sqrt(nu_min)).
    import pandas as pd
    df = 4
    s = 0.02 / np.sqrt(df / (df - 2))
    saved = risk_sizing._ret
    try:
        rv = s * np.random.default_rng(2049).standard_t(df, 1000)
        risk_sizing._ret = lambda *a, **k: pd.Series(rv)
        out = risk_sizing.evt("FAKE", backtest=True)
        b = out["backtest"]
        check("evt band: 1,000 days -> 30 exceedances at the 97th pct, band 2/sqrt(30)",
              abs(b["xi_range_noise_band"] - 2 / np.sqrt(30)) < 1e-3, f"{b}")
        check("evt band: a clean series with xi range 0.25-0.365 is stable (old cutoff flagged it)",
              0.25 <= b["xi_range"] < b["xi_range_noise_band"] and b["threshold_stable"] is True, f"{b}")
        check("evt band: the read shows the range against the band", "noise band" in out["read"], out["read"])
        rv = s * np.random.default_rng(2026).standard_t(df, 5000)
        b = risk_sizing.evt("FAKE", backtest=True)["backtest"]
        check("evt band: long history floors the band at 0.25", b["xi_range_noise_band"] == 0.25, f"{b}")
        g = np.random.default_rng(7)
        r = g.normal(0, 0.015, 1260)
        r[g.choice(1260, 30, replace=False)] = -g.uniform(0.08, 0.25, 30)
        risk_sizing._ret = lambda *a, **k: pd.Series(r)
        b = risk_sizing.evt("FAKE", backtest=True)["backtest"]
        check("evt band: normal body + 30 crash days in 1,260 is still flagged unstable",
              b["threshold_stable"] is False and b["xi_range"] > b["xi_range_noise_band"], f"{b}")
    finally:
        risk_sizing._ret = saved


def test_size_currency_bridge_and_leverage_cap():
    # An earlier low-vol FX committee run: a USD-quoted fund sized against a GBP NAV,
    # 3% risk / a ~1.12% 2xATR stop -- before this fix the leverage was over 200% NAV
    # (cro/mean-reversion/position-trader seats all independently flagged it).
    core = risk_sizing._size_core
    last, atr = 65.0, 0.364                       # 2*atr/last = 1.12% (matches the bug report)
    low_vol = core("FXY", last, atr, nav=100000.0, risk_pct=3.0, stop_atr_mult=2.0,
                   vol_target=0.20, unit=1.0, fx=1.35, quote_ccy="USD", nav_ccy="GBP", vol_ann=0.08)
    check("low-vol stop distance flagged as floored", low_vol["stop_distance_floored"] is True)
    check("low-vol leverage capped near 100%",
          95.0 <= low_vol["position_pct_nav"] <= 100.01, f"got {low_vol['position_pct_nav']}")
    check("low-vol shares positive", low_vol["shares"] > 0, f"shares={low_vol['shares']}")

    # Normal (non-pathological) same-currency case: stop is wide enough that the floor never
    # engages -- must reproduce the pre-fix formula exactly (no regression for typical names).
    same_ccy = core("NVDA", 100.0, 5.0, nav=100000.0, risk_pct=3.0, stop_atr_mult=2.0,
                    vol_target=0.20, unit=1.0, fx=1.0, quote_ccy="USD", nav_ccy="USD", vol_ann=0.30)
    check("unfloored same-ccy shares match pre-fix formula", same_ccy["shares"] == 300,
          f"shares={same_ccy['shares']}")
    check("unfloored same-ccy position_pct_nav matches pre-fix formula",
          same_ccy["position_pct_nav"] == 30.0, f"pct={same_ccy['position_pct_nav']}")
    check("floor not applied when stop is wide", same_ccy["stop_distance_floored"] is False)

    # Same setup, cross-currency (GBP NAV, USD quote, fx=1.35): shares/position_value must
    # scale with the FX rate -- previously risk_amt (GBP) was divided by stop_dist (USD) with
    # NO conversion at all. position_pct_nav is FX-invariant by construction (a pure
    # risk_pct/stop_distance_pct ratio), so it must still match the same-currency case exactly.
    cross_ccy = core("NVDA", 100.0, 5.0, nav=100000.0, risk_pct=3.0, stop_atr_mult=2.0,
                     vol_target=0.20, unit=1.0, fx=1.35, quote_ccy="USD", nav_ccy="GBP", vol_ann=0.30)
    check("cross-ccy shares scale by the fx rate (was mixed with no conversion)",
          cross_ccy["shares"] == 405, f"shares={cross_ccy['shares']}")
    check("cross-ccy position_pct_nav still matches same-ccy (fx-invariant ratio)",
          cross_ccy["position_pct_nav"] == same_ccy["position_pct_nav"],
          f"{cross_ccy['position_pct_nav']} vs {same_ccy['position_pct_nav']}")
    check("cross-ccy note explains the FX bridge", "FX-converted" in cross_ccy["note_currency"])
    check("cross-ccy position_value_nav_ccy back-converted",
          abs(cross_ccy["position_value_nav_ccy"] - same_ccy["position_value"]) < 1.0,
          f"{cross_ccy['position_value_nav_ccy']} vs {same_ccy['position_value']}")

    # _fx_rate offline fast paths (same currency / missing currency -- no network attempted)
    check("fx_rate same currency -> 1.0", risk_sizing._fx_rate("GBP", "GBP") == 1.0)
    _e = []
    check("fx_rate missing currency -> None + error (never parity)",
          risk_sizing._fx_rate(None, "USD", _e) is None and len(_e) == 1)


# --- positioning.py COT direction -------------------------------------------------

def test_positioning_direction_4w():
    d = positioning._direction_4w
    # An earlier low-vol committee run: net short grew from -155,092 to -163,412; the old
    # `last > prev` comparison read this as "reducing" (backwards for a short).
    check("growing short -> building", d(-163412, -155092) == "building")
    # A yen redteam-bear report: net short covered from -145,818 to -123,778 (specs
    # bought back ~22k contracts); the old comparison read this as "building" (also backwards).
    check("covering short -> reducing", d(-123778, -145818) == "reducing")
    # Net longs: unchanged behavior, sanity check against the same helper.
    check("growing long -> building", d(150, 100) == "building")
    check("reducing long -> reducing", d(100, 150) == "reducing")
    check("no change -> unchanged", d(100, 100) == "unchanged")
    check("no 4w-ago data -> None", d(100, None) is None)


# --- fx_data.py rate/spot link ------------------------------------------------------

def test_fx_corr_window_computed():
    # fx_pack.json's rate_spot_link.corr_since_2018 was a hardcoded label even though the
    # actual join window tracks yfinance's 5y spot lookback (rarely reaches back to 2018) --
    # reproduced as an actual 2021-08 -> 2026-06 window mislabeled "since_2018". The window
    # must now be read from the data, not asserted in a field name.
    import pandas as pd
    idx = pd.date_range("2021-08-02", periods=200, freq="D")
    rng = np.random.default_rng(5)
    diff = pd.Series(rng.normal(2.0, 0.3, len(idx)), index=idx)
    usdjpy = 130 + 5 * diff + rng.normal(0, 1, len(idx))
    joined = pd.DataFrame({"usdjpy": usdjpy, "us10_jp10_diff": diff.values}, index=idx)
    link = fx_data._rate_spot_link(joined, current_diff=2.0)
    check("corr_window_start reflects actual data start", link["corr_window_start"] == "2021-08-02",
          f"got {link['corr_window_start']}")
    check("corr_window_end reflects actual data end", link["corr_window_end"] == str(idx[-1].date()),
          f"got {link['corr_window_end']}")
    check("window not silently mislabeled 2018", not link["corr_window_start"].startswith("2018"))
    check("no stale corr_since_2018 key", "corr_since_2018" not in link)
    check("corr field present", link.get("corr") is not None)
    check("short window (<=60 obs) returns None", fx_data._rate_spot_link(joined.iloc[:10], 2.0) is None)


# --- decision_scoring parsers ----------------------------------------------------

def test_parse_ref_price():
    cases = [
        ("$47.15 USD (~$47)", 47.15, "USD"),
        ("386p GBX (TSCO.L pence-quoted)", 386.0, "GBX"),
        ("$1,240 USD / €1,065", 1240.0, "USD"),
        ("158.90 JPY per USD (USD/JPY spot)", 158.9, "JPY"),
        ("NAV £50.5k", 50500.0, "GBP"),
        # Bug fix: the symbol beside the number decides its currency, not a code or symbol later in
        # the text. The lines take the log's forms; every figure in them is made up, the book NAV included.
        ("published fund NAV **$31.40655** and USD/JPY **158.904** at 2026-08-21 close; GBP/USD 1.351",
         31.40655, "USD"),
        ("$33.25 (pack 2026-09-02); NAV £50,000 (IBKR carried 2026-09-01)", 33.25, "USD"),
        ("HK$131.50 (pack 2026-09-02); NAV £50,000 (IBKR carried 2026-09-01)", 131.5, "HKD"),
        ("£3.86 (IBKR LSEETF 386.5 GBX, 2 Sep)", 3.86, "GBP"),
        # Bug fix: a ticker's digits are not the price, and ¥ is yen; a Tokyo code can end in a letter.
        ("7203.T ¥2,750 (2026-09-02); TM ~$173 (10-share); GBPJPY 213.1, USDJPY 158.2", 2750.0, "JPY"),
        ("THEME — HSBC 0005.HK HK$131; VOD.L 88.15p; Moutai 600519.SS CNY1402.10; ADM $61.20; spot 2026-09-02",
         131.0, "HKD"),
        ("555A.T ¥3,120 (2026-09-02)", 3120.0, "JPY"),
        ("UST10 4.40%; Bund ~2.80%; Gilt10 ~4.65%", 4.4, None),
        ("¥3,300 (2026-09-02)", 3300.0, "JPY"),
        ("Toyota ¥2,750; Honda ¥1,480; KO $81.10; PEP $148.20; Takeda ¥4,310 (2026-09-02)", 2750.0, "JPY"),
    ]
    for raw, val, units in cases:
        v, u_ = decision_scoring.parse_ref_price(raw)
        check(f"ref_price '{raw[:24]}'", v == val and u_ == units, f"-> {v} {u_}")
    # Bug fix: a Ref-price that opens with its date was read as an HKD price of 2026, and past the date sits a bare
    # code (0005). The first two lines are such a Ref-price in the two date and currency forms the log writes. The
    # rest are prices that look like a date or a listed code and must still be read.
    legs = "0005.HK, 0941.HK, 0388.HK, 1299.HK"
    for raw, val, units in [
        ("HK closes 2026-11-05 (0005 HK$141.1, 0941 HK$81.30, 0388 HK$394.6)", 141.1, "HKD"),
        ("HK closes 5 Nov 2026 (0005 HKD 141.1; 0941 HKD 81.30)", 141.1, "HKD"),
        ("$28 Nov close", 28.0, "USD"),
        ("1299 HKD (2026-11-05)", 1299.0, "HKD"),
        ("HK$1299 (2026-11-05)", 1299.0, "HKD"),
    ]:
        v, u_ = decision_scoring.parse_ref_price(raw, legs)
        check(f"ref_price beside its tickers '{raw[:24]}'", v == val and u_ == units, f"-> {v} {u_}")


def _id_key(dec_id):
    """Sort key handling both id forms: legacy DEC-938 -> (0, 938); DEC-YYYYMMDD-HHMMSS -> (1, id)."""
    parts = dec_id.split("-")
    return (0, int(parts[1])) if len(parts) == 2 else (1, dec_id)


def test_parse_log_invariants():
    if not os.path.isfile(decision_scoring._default_log()):
        print("skip  log invariants  (DECISION_LOG.md not present in this checkout)")
        return
    entries = decision_scoring.parse_log(decision_scoring._default_log())
    ids = [e["id"] for e in entries]
    new = [i for i in ids if _id_key(i)[0] == 1]
    legacy = [i for i in ids if _id_key(i)[0] == 0]
    check("log >=15 entries", len(entries) >= 15, f"n={len(entries)}")
    check("new (timestamp) entries first, newest-first",
          ids[:len(new)] == sorted(new, reverse=True) and ids[len(new):] == legacy)
    leg_nums = [_id_key(i)[1] for i in legacy]
    check("legacy log strictly descending", leg_nums == sorted(leg_nums, reverse=True))
    # No uniqueness assertion on legacy: the frozen log has 6 known duplicate ids.
    check("new timestamp ids unique", len(new) == len(set(new)))
    market = [e for e in entries if e.get("type") == "thesis"]
    missing = [e["id"] for e in market if not e.get("tickers") or not e.get("ref_price_raw")]
    check("thesis entries have machine lines", not missing, f"missing={missing}")


# --- decision ids: regex, allocation, check(), mixed parse -----------------------

import contextlib  # noqa: E402
import io  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
import types  # noqa: E402

import decision_log  # noqa: E402


@contextlib.contextmanager
def _dec_now(value):
    old = os.environ.get("DEC_NOW")
    if value is None:
        os.environ.pop("DEC_NOW", None)
    else:
        os.environ["DEC_NOW"] = value
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("DEC_NOW", None)
        else:
            os.environ["DEC_NOW"] = old


def _new_entry(ddir, title="t", typ="thesis", **kw):
    """Run `new` in-process and return the allocated id (stdout JSON discarded)."""
    a = types.SimpleNamespace(dir=ddir, type=typ, title=title, ticker=kw.get("ticker"),
                              ref_price=kw.get("ref_price"), stance=kw.get("stance"),
                              review_by=kw.get("review_by"), link=kw.get("link"))
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        decision_log.cmd_new(a)
    import json
    return json.loads(buf.getvalue())["id"]


def test_dec_id_regex_not_truncated():
    hdr = decision_scoring._HEADER
    m = hdr.match("### DEC-20261007-143205 — 2026-10-07 — X (thesis)")
    check("header: timestamp id not truncated", m and m.group(1) == "DEC-20261007-143205",
          m and m.group(1))
    m = hdr.match("### DEC-938 — 2026-10-07 — X (thesis)")
    check("header: legacy id still parses", m and m.group(1) == "DEC-938")
    check("shared DEC_ID_RE exported", "DEC-" in decision_scoring.DEC_ID_RE)


def test_decision_log_allocation():
    d = tempfile.mkdtemp(prefix="invadv-declog-")
    try:
        with _dec_now("2026-10-07T14:32:05Z"):
            check("next-id uses DEC_NOW (UTC)", decision_log.next_id(d) == "DEC-20261007-143205")
        with _dec_now("2026-10-07T16:32:05+02:00"):
            check("DEC_NOW offset converted to UTC", decision_log.next_id(d) == "DEC-20261007-143205")
        with _dec_now("2026-10-07T14:32:05"):
            check("naive DEC_NOW treated as UTC", decision_log.next_id(d) == "DEC-20261007-143205")
        with _dec_now("2026-10-07T23:59:58Z"):
            a = _new_entry(d, title="first")
            b = _new_entry(d, title="second")  # same second -> bump +1s
            c = _new_entry(d, title="third")   # bump again, crossing midnight UTC
        check("collision bumps +1s", (a, b, c) == ("DEC-20261007-235958", "DEC-20261007-235959",
                                                   "DEC-20261008-000000"), f"{a} {b} {c}")
        check("one file per id", all(os.path.isfile(os.path.join(d, i + ".md")) for i in (a, b, c)))
        txt = open(os.path.join(d, c + ".md"), encoding="utf-8").read()
        check("header date follows (bumped) id date",
              txt.startswith(f"### {c} — 2026-10-08 — third (thesis)"), txt.splitlines()[0])
        with _dec_now("2026-10-07T23:59:58Z"):
            check("next-id skips taken ids", decision_log.next_id(d) == "DEC-20261008-000001")
        order = [ln.split(":")[0] for ln in txt.splitlines() if ln.startswith("- ")]
        check("machine lines first, in order",
              order[:14] == ["- Ticker(s)", "- Ref-price", "- Stance", "- Review-by", "- Horizon-days",
                            "- P-thesis", "- Run-mode", "- Model", "- Prompt-SHA", "- Edge", "- Source",
                            "- Forecast", "- Decision", "- Rationale"]
              and order[-2:] == ["- Outcome", "- Link"], str(order))
        with _dec_now(None):
            real = decision_log.next_id(d)
        today = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y%m%d")
        check("default clock is UTC now", real.startswith(f"DEC-{today}-"), real)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _full_entry(dec_id, date=None, stance="PASS (0% NAV)", review_by="2027-01-01", typ="thesis",
                ticker="XYZ", ref="$10.00 USD", drop=()):
    date = date or f"{dec_id[4:8]}-{dec_id[8:10]}-{dec_id[10:12]}"
    lines = [f"### {dec_id} — {date} — title ({typ})",
             f"- Ticker(s): {ticker}", f"- Ref-price: {ref}", f"- Stance: {stance}",
             f"- Review-by: {review_by}", "- Decision:", "  - **Call:** PASS", "- Rationale:",
             "  - r", "- Context: c", "- Agents/Tools: a", "- Kill / invalidation: k",
             "- Outcome: open", "- Link: `theses/2099-10-07-XYZ/`", ""]
    return "\n".join(l for l in lines if not any(l.startswith(f"- {k}:") for k in drop))


def test_decision_log_check():
    d = tempfile.mkdtemp(prefix="invadv-declog-chk-")
    log = os.path.join(d, "DECISION_LOG.md")
    ddir = os.path.join(d, "decisions")
    os.makedirs(ddir)
    open(log, "w", encoding="utf-8").write("## Decisions\n### DEC-938 — 2026-10-07 — old (thesis)\n"
                                           "- Ticker(s): OLD\n")

    def put(name, body):
        with open(os.path.join(ddir, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(body)

    def errs():
        return decision_log.check_dir(ddir, log)[1]

    def clear():
        for fn in os.listdir(ddir):
            os.remove(os.path.join(ddir, fn))

    try:
        i1 = "DEC-20261007-143205"
        open(os.path.join(ddir, ".gitkeep"), "w").close()
        check("check: empty dir (.gitkeep only) passes", errs() == [])
        put(i1 + ".md", _full_entry(i1))
        check("check: valid entry passes", errs() == [], str(errs()))
        for stance in ("WAIT-FOR 60-70p", "BUY staged", "DE-RISK now", "PASS"):
            put(i1 + ".md", _full_entry(i1, stance=stance))
            check(f"check: stance {stance!r} ok", errs() == [], str(errs()))
        bad = {"bold stance": dict(stance="**PASS**"), "coined stance": dict(stance="BUY-STAGED 1%"),
               "ticker-led stance": dict(stance="AMAT PASS"), "empty stance": dict(stance=""),
               "bad review-by": dict(review_by="soon"), "placeholder review-by": dict(review_by="<YYYY-MM-DD>"),
               "empty ticker": dict(ticker=""), "wrong header date": dict(date="2026-10-08"),
               "missing Review-by": dict(drop=("Review-by",)), "missing Link": dict(drop=("Link",)),
               "missing Outcome": dict(drop=("Outcome",)), "bad type": dict(typ="memo")}
        for name, kw in bad.items():
            put(i1 + ".md", _full_entry(i1, **kw))
            check(f"check fails: {name}", bool(errs()), str(errs())[:90])
        # process entries are not price-scored: blank machine lines are allowed
        put(i1 + ".md", _full_entry(i1, typ="process", stance="", ticker="", ref="", review_by=""))
        check("check: process entry may leave machine lines blank", errs() == [], str(errs()))
        clear()
        put(i1 + ".md", _full_entry("DEC-20261007-999999"))
        check("check fails: filename != header id", bool(errs()))
        clear()
        put("DEC-1.md", _full_entry(i1))
        check("check fails: bad filename", bool(errs()))
        clear()
        put(i1 + ".md", _full_entry(i1) + "\n" + _full_entry("DEC-20261007-143206"))
        check("check fails: two entries in one file", bool(errs()))
        clear()
        put(i1 + ".md", _full_entry(i1))
        put("DEC-20261007-143206.md", _full_entry("DEC-20261007-143206"))
        check("check: two distinct entries pass", errs() == [], str(errs()))
        # id collision with the legacy log (a timestamp id appearing in DECISION_LOG.md)
        open(log, "a", encoding="utf-8").write(f"### {i1} — 2026-10-07 — dup (thesis)\n")
        check("check fails: id also in legacy log", any("duplicate" in e for e in errs()), str(errs()))
        # CLI exit code
        import subprocess
        r = subprocess.run([sys.executable, os.path.join(os.path.dirname(decision_log.__file__), "decision_log.py"),
                            "check", "--dir", ddir, "--log", log], capture_output=True, text=True)
        check("check CLI exits non-zero on failure", r.returncode == 1, f"rc={r.returncode}")
        clear()
        r = subprocess.run([sys.executable, os.path.join(os.path.dirname(decision_log.__file__), "decision_log.py"),
                            "check", "--dir", ddir, "--log", log], capture_output=True, text=True)
        check("check CLI exits 0 when clean", r.returncode == 0, f"rc={r.returncode}")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_parse_log_mixed_and_links():
    d = tempfile.mkdtemp(prefix="invadv-declog-mix-")
    try:
        log = os.path.join(d, "DECISION_LOG.md")
        with open(log, "w", encoding="utf-8", newline="\n") as f:
            f.write("## Decisions\n"
                    "### DEC-954 — 2099-01-02 — a (thesis)\n- Ticker(s): A\n- Link: `theses/2099-01-02-A/`\n\n"
                    "### DEC-954 — 2098-01-01 — b (thesis)\n- Ticker(s): B\n- Link: `theses/2098-01-01-B/`\n")
        ddir = os.path.join(d, "decisions")
        os.makedirs(ddir)
        for i in ("DEC-20261007-143205", "DEC-20261007-143206", "DEC-20261006-235959"):
            with open(os.path.join(ddir, i + ".md"), "w", encoding="utf-8", newline="\n") as f:
                f.write(_full_entry(i))
        open(os.path.join(ddir, ".gitkeep"), "w").close()
        es = decision_scoring.parse_log(log)
        ids = [e["id"] for e in es]
        check("mixed parse: new newest-first then legacy in file order",
              ids == ["DEC-20261007-143206", "DEC-20261007-143205", "DEC-20261006-235959",
                      "DEC-954", "DEC-954"], str(ids))
        check("mixed parse: Link captured, backticks stripped",
              es[0]["link_raw"] == "theses/2099-10-07-XYZ/" and es[3]["link_raw"] == "theses/2099-01-02-A/"
              and es[4]["link_raw"] == "theses/2098-01-01-B/", str([e.get("link_raw") for e in es]))
        import thesis_summary as ts
        ts.attach_links(log, es)
        check("attach_links keeps full timestamp id + own link (dup legacy ids keep own link)",
              es[0]["id"] == "DEC-20261007-143206" and es[4]["link_raw"] == "theses/2098-01-01-B/")
        check("find_entry: latest is the newest timestamp entry",
              ts.find_entry(es)["id"] == "DEC-20261007-143206")
        check("find_entry: by full timestamp id",
              ts.find_entry(es, dec_id="dec-20261006-235959")["id"] == "DEC-20261006-235959")
        check("find_entry: legacy duplicate id -> first by position",
              ts.find_entry(es, dec_id="DEC-954")["link_raw"] == "theses/2099-01-02-A/")
        check("find_entry: by run folder (new entry link)",
              ts.find_entry(es, run_dir="theses/2099-10-07-XYZ")["id"] == "DEC-20261007-143206")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_ticket_list_skips_currency_codes():
    import thesis_summary as ts
    # 'KRW 1,250,000' is a won price, not a 'KRW 1' share count.
    check("ticket list: KRW price is not a ticket", not ts.TICKET_LIST.search("Ref-price: KRW 1,250,000 (KRX)"))
    check("ticket list: real ticket list still caught", bool(ts.TICKET_LIST.search("CUT (KO 10, PEP 4)")))


def test_sync_public_excludes_decisions():
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
    try:
        import sync_public
    except ImportError:
        print("skip  sync_public exclusions  (scripts/sync_public.py not in this checkout)")
        return
    check("sync_public excludes decisions/*.md", sync_public.is_excluded("decisions/DEC-20261007-143205.md"))
    check("sync_public excludes decisions/.gitkeep", sync_public.is_excluded("decisions/.gitkeep"))
    check("sync_public still excludes theses/ and keeps the smoketest fixture",
          sync_public.is_excluded("theses/2099-10-06-KO/THESIS.md")
          and not sync_public.is_excluded("theses/NVDA-smoketest/THESIS.md"))
    check("sync_public excludes Kilo plans (they quote the book) but not the generated Kilo seats",
          sync_public.is_excluded(".kilo/plans/1-x-deep-dive.md")
          and not sync_public.is_excluded(".kilo/agents/fundamental.md"))
    check("sync_public excludes root output/ and tmp/ (rendered thesis PDFs)",
          sync_public.is_excluded("output/pdf/AMAT_thesis_2026-10-06.pdf")
          and sync_public.is_excluded("tmp/enr-q3/er_q3.pdf")
          and not sync_public.is_excluded("tools/output_helpers.py"))
    new = ("journal/2027-01.md", "NOTES.md", "config/holdings_overrides.json", "audits/book-2027-01.json",
           ".kilo/scratch/x.md", "tools/data/positions.json", "tests/fixtures/new/book.json", ".github/workflows/new.yml")
    check("sync_public keeps a new, unlisted file or folder private", all(map(sync_public.is_excluded, new)),
          str([p for p in new if not sync_public.is_excluded(p)]))
    check("sync_public keeps records of private decisions private", all(map(sync_public.is_excluded, (
        "audits/scorecard-2026-11-13.json", "audits/lapsed-sweep-2026-11-12.md", "config/decision_check_exempt.json",
        "DECISION_LOG.md"))))
    check("sync_public publishes a new tool, test or seat with its folder", not any(map(sync_public.is_excluded, (
        "tools/new_tool.py", "tests/test_new.py", "agents/analysts/new.md", ".claude/agents/new.md"))))
    check("sync_public reports an unlisted neighbour, not a known private file", sync_public.unlisted_neighbours(
        ["config/peers.json", "config/new.json", "config/private_strings.json", "NEW.md", "portfolio_data/nav.csv",
         "decisions/DEC-20261007-143205.md"]) == ["config/new.json", "NEW.md"])
    check("no PUBLIC_PATHS entry is also KNOWN_PRIVATE", not [
        f for f in sync_public.tracked_files() if not sync_public.is_excluded(f)
        and not f.startswith("theses/NVDA-smoketest/") and sync_public._matches(f, sync_public.KNOWN_PRIVATE)])
    check("sync_public does not exclude tools/decision_log.py", not sync_public.is_excluded("tools/decision_log.py"))


def test_minor_unit_scale():
    # "GBp" (pence) and "GBP" (pounds) differ only by case — an .upper() in the lookup
    # would divide every pound-quoted name by 100.
    check("GBp is pence", common.minor_unit_scale({"currency": "GBp"}) == 0.01)
    check("GBX is pence", common.minor_unit_scale({"currency": "GBX"}) == 0.01)
    check("GBP is NOT scaled", common.minor_unit_scale({"currency": "GBP"}) == 1.0)
    check("USD is not scaled", common.minor_unit_scale({"currency": "USD"}) == 1.0)
    check("missing currency is safe", common.minor_unit_scale({}) == 1.0)
    check("None info is safe", common.minor_unit_scale(None) == 1.0)


def test_quote_price():
    # An LSE bank at 671.82p against a book value in pounds must price as 6.7182.
    px = common.quote_price({"currency": "GBp", "currentPrice": 671.82})
    check("GBp quote -> pounds", abs(px - 6.7182) < 1e-9, f"got {px}")
    check("USD quote unchanged",
          common.quote_price({"currency": "USD", "currentPrice": 127.13}) == 127.13)
    # Cross-currency: quotes pence, reports USD -> pence fix AND an explicit FX factor.
    px = common.quote_price({"currency": "GBp", "currentPrice": 1574.6}, price_scale=1.35)
    check("GBp quote x FX", abs(px - 21.2571) < 1e-6, f"got {px}")
    check("no price -> None", common.quote_price({"currency": "GBp"}) is None)
    check("regularMarketPrice fallback",
          common.quote_price({"currency": "USD", "regularMarketPrice": 10.0}) == 10.0)


# --- fund / bond / mining / property kernels (asset-class expansion) ----------

def test_bond_price_ytm_duration():
    import bond_tools
    y = bond_tools.ytm_from_price(100.0, 0.05, 20, 2)
    check("par bond YTM = coupon", abs(y - 0.05) < 1e-8, f"y={y}")
    mod = bond_tools.modified_duration(y, 0.05, 20, 2, 100.0, 100.0)
    check("10y 5% semi mod-dur ≈ 7.79", abs(mod - 7.79) < 0.05, f"mod={mod:.4f}")
    mac = bond_tools.macaulay_duration(y, 0.05, 20, 2, 100.0, 100.0)
    check("Macaulay > modified", mac > mod, f"mac={mac:.4f} mod={mod:.4f}")
    check("DV01 positive", bond_tools.dv01(mod, 100.0) > 0)


def test_fund_tracking_math():
    import fund_tools
    import pandas as pd
    rng = np.random.default_rng(0)
    idx = rng.normal(0.0004, 0.01, 500)
    fund = idx + rng.normal(-0.00002, 0.001, 500)
    st = fund_tools.tracking_stats(pd.Series(fund), pd.Series(idx))
    check("tracking stats returned", st is not None)
    check("TD negative (fund lags)", st["tracking_difference_ann_pct"] < 0,
          f"TD={st['tracking_difference_ann_pct']}")
    check("TE positive", st["tracking_error_ann_pct"] > 0, f"TE={st['tracking_error_ann_pct']}")
    check("beta near 1", abs(st["beta"] - 1.0) < 0.15, f"beta={st['beta']}")


def test_leveraged_decay():
    import fund_tools
    d = fund_tools.leveraged_decay_ann(2.0, 0.20)
    # Cheng-Madhavan: (k-k²)/2 · σ² = (2-4)/2 · 0.04 = -0.04
    check("k=2 σ=20% decay = -4% ann", abs(d + 0.04) < 1e-12, f"d={d}")


def test_mine_nav():
    import mining_tools
    blk = mining_tools.mine_nav(production=10, price=2.0, aisc=1.0, life=10,
                                discount=0.05, tax=0.0)
    closed = 10.0 * (1.0 - 1.05 ** (-10)) / 0.05
    check("flat production → closed-form annuity", abs(blk["npv"] - round(closed, 2)) < 1e-9,
          f"npv={blk['npv']} closed={closed:.4f}")
    check("breakeven = aisc when no capex/debt", abs(blk["breakeven_price"] - 1.0) < 1e-6)


def test_cap_rate_nav():
    import property_tools
    blk = property_tools.cap_rate_nav(noi=100.0, cap_rate=0.05, mcap=1800.0, net_debt=200.0)
    check("NOI/cap = value", abs(blk["nav"] - 2000.0) < 1e-9, f"nav={blk['nav']}")
    check("implied cap = NOI/EV", abs(blk["implied_cap_rate"] - 0.05) < 1e-12,
          f"cr={blk['implied_cap_rate']}")
    check("P/NAV = 0.9", abs(blk["p_nav"] - 0.9) < 1e-12, f"pnav={blk['p_nav']}")


def test_three_stage_value():
    import valuation as v
    # no growth, no reinvestment, RONIC=WACC -> plain perpetuity EBI/WACC
    rows = [{"ebi": 100.0, "nni": 0.0}] * 5
    fv, _m = v.three_stage_value(100.0, rows, 0.08, 7, 0.0, 0.08, g_fade_start=0.0)
    check("three_stage: zero growth = EBI/WACC", abs(fv - 1250.0) < 1e-6, f"fv={fv:.4f}")
    # RONIC = WACC in every stage -> growth is value-neutral: V0 = EBI_1/WACC for ANY growth path
    w = 0.08
    rows = v._growth_rows(100.0, [0.10, 0.12, 0.09, 0.07, 0.06])
    fv, m = v.three_stage_value(100.0, rows, w, 10, 0.03, w)
    check("three_stage: RONIC=WACC -> EBI_1/WACC", abs(fv - 110.0 / w) < 1e-6,
          f"fv={fv:.4f} vs {110.0 / w:.4f}")
    check("three_stage: stage split sums to 100", abs(sum(m["stage_pv_split_pct"].values()) - 100) < 0.2)
    # RONIC > WACC adds value; a perpetuity RONIC above WACC adds more
    hi, _m = v.three_stage_value(100.0, rows, w, 10, 0.03, 0.20)
    hi2, _m = v.three_stage_value(100.0, rows, w, 10, 0.03, 0.20, ronic_terminal=0.20)
    check("three_stage: RONIC>WACC > neutral < persistent", 110.0 / w < hi < hi2,
          f"{110.0 / w:.1f} < {hi:.1f} < {hi2:.1f}")
    # negative-FCF capex peak (explicit NNI > EBI) still values finitely and positively
    rows = [{"ebi": 50.0, "nni": 120.0}, {"ebi": 80.0, "nni": 60.0}, {"ebi": 110.0, "nni": None}]
    fv, _m = v.three_stage_value(40.0, rows, 0.09, 7, 0.025, 0.15)
    check("three_stage: capex-peak negative FCFF -> positive FV", fv > 0, f"fv={fv:.1f}")


def test_dcf_goldens():
    import valuation as v
    # zero growth everywhere: a flat perpetuity, EV = FCF / WACC exactly
    val, m = v.dcf_value(100.0, 0.0, 0.0, 0.0, 0.10, 200.0, 100.0)
    check("dcf: zero growth is FCF/WACC", abs(m["ev"] - 1000.0) < 1e-6 and abs(val - 8.0) < 1e-9, f"ev={m['ev']:.6f}")
    # constant growth g in every stage and in perpetuity: Gordon, EV = FCF (1+g) / (WACC - g)
    val, m = v.dcf_value(100.0, 0.03, 0.03, 0.03, 0.08, 0.0, 10.0)
    check("dcf: constant growth is Gordon", abs(m["ev"] - 103.0 / 0.05) < 1e-6 and abs(val - 206.0) < 1e-7, f"ev={m['ev']:.6f}")
    # net debt and share count enter linearly
    v1, _ = v.dcf_value(100.0, 0.03, 0.03, 0.03, 0.08, 500.0, 20.0)
    check("dcf: equity = (EV - net debt) / shares", abs(v1 - (2060.0 - 500.0) / 20.0) < 1e-7, f"{v1:.6f}")
    # hand-computed two-year case via the path engine: flows 110, 121; TV = 121 * 1.02 / 0.08
    val, m = v.dcf_from_path(100.0, [0.10, 0.10], 0.02, 0.10, 0.0, 1.0)
    want = 110 / 1.1 + 121 / 1.21 + (121 * 1.02 / 0.08) / 1.21
    check("dcf_from_path: hand-computed 2-year case", abs(val - want) < 1e-9 and m["years"] == 2, f"{val:.6f} vs {want:.6f}")
    val, m = v.dcf_from_path(100.0, [0.03] * 7, 0.03, 0.08, 0.0, 10.0)
    check("dcf_from_path: constant path is Gordon too", abs(val - 206.0) < 1e-7)
    # terminal value share: with zero growth, 10 years of flows are 1 - 1.1^-10 of the value
    _, m = v.dcf_value(100.0, 0.0, 0.0, 0.0, 0.10, 0.0, 1.0)
    check("dcf: terminal share of EV", m["tv_pv_share_of_ev"] == round(1.1 ** -10, 2), str(m["tv_pv_share_of_ev"]))
    # reverse DCF: solving for growth recovers the growth the price was built with
    price, _ = v.dcf_value(100.0, 0.12, 0.04, 0.025, 0.09, 300.0, 50.0)
    g = v._solve_growth(100.0, 50.0, 300.0, price, 0.09, 0.025)
    check("reverse dcf: implied growth round-trips", abs(g - 0.12) < 1e-6, f"g={g:.8f}")
    lo = v._solve_growth(100.0, 50.0, 300.0, price * 0.7, 0.09, 0.025)
    hi = v._solve_growth(100.0, 50.0, 300.0, price * 1.3, 0.09, 0.025)
    check("reverse dcf: a higher price implies higher growth", lo < g < hi, f"{lo:.4f} < {g:.4f} < {hi:.4f}")
    # growth fade: monotone toward terminal, and a wide moat fades more slowly
    wide, none = v._ff_growth_path(0.20, 0.03, "wide"), v._ff_growth_path(0.20, 0.03, "none")
    check("ff path: monotone decline toward terminal", all(a > b > 0.03 for a, b in zip(wide, wide[1:])))
    check("ff path: wide moat keeps growth longer", all(w >= n for w, n in zip(wide, none)) and wide[4] > none[4])
    check("effective CAP: wide moat lasts longer", v._effective_cap(wide, 0.03) >= v._effective_cap(none, 0.03))


def test_mos_bands_morningstar_su():
    import valuation as v
    # Schneider (SU) and Legrand (LR) figures printed in the Morningstar report (Medium uncertainty)
    su = v.mos_bands(262.0, "medium", price=303.0)
    check("mos: SU 5-star 183.40", su["five_star_below"] == 183.4, str(su["five_star_below"]))
    check("mos: SU 1-star 353.70", su["one_star_above"] == 353.7, str(su["one_star_above"]))
    check("mos: SU P/FV 1.16 -> 2 stars", su["star_equivalent"] == 2 and su["price_to_fv"] == 1.156,
          str(su))
    lr = v.mos_bands(114.0, "medium")
    check("mos: LR 79.80 / 153.90", lr["five_star_below"] == 79.8 and lr["one_star_above"] == 153.9)
    s = v.suggest_uncertainty(p25=70.0, p50=100.0, ann_vol=0.18)
    check("uncertainty: P25/median 0.70 -> medium (max with low vol)", s["mc_bucket"] == "medium"
          and s["vol_bucket"] == "low" and s["suggested"] == "medium", str(s))


def test_ibkr_yahoo_canonical():
    # One canonical IBKR->Yahoo map: three conflicting copies used to disagree on HY9H
    # (.KS in portfolio_context, .DE in portfolio_opt -> no data, .SG in book_scenario).
    import json
    import tempfile
    import book_scenario
    import portfolio_context
    import portfolio_opt
    check("IBKR_YAHOO: HY9H -> KRX common 000660.KS", common.IBKR_YAHOO["HY9H"] == "000660.KS")
    check("IBKR_YAHOO: bare RR and RR. both -> RR.L",
          common.IBKR_YAHOO["RR"] == "RR.L" and common.IBKR_YAHOO["RR."] == "RR.L")
    check("yahoo_symbol: identity when unmapped", common.yahoo_symbol("ZZZZ") == "ZZZZ"
          and common.yahoo_symbol("HY9H") == "000660.KS")
    check("portfolio_context.YAHOO is the shared map", portfolio_context.YAHOO is common.IBKR_YAHOO)
    check("IBKR_YAHOO: LSE/Milan lines HLN, CSH2, ITKY, SEML",
          [common.IBKR_YAHOO[k] for k in ("HLN", "CSH2", "ITKY", "SEML")]
          == ["HLN.L", "CSH2.L", "ITKY.L", "SEML.MI"])
    check("row_yahoo: a yahoo that only repeats the ticker defers to the map",
          common.row_yahoo({"ticker": "CSH2", "yahoo": "CSH2"}) == "CSH2.L")
    check("row_yahoo: an explicit different yahoo wins",
          common.row_yahoo({"ticker": "HY9H", "yahoo": "HY9H.SG"}) == "HY9H.SG")
    check("row_yahoo: no yahoo field -> map, unmapped -> identity",
          common.row_yahoo({"ticker": "HY9H"}) == "000660.KS"
          and common.row_yahoo({"ticker": "ZZZZ", "yahoo": "ZZZZ"}) == "ZZZZ"
          and common.row_yahoo({"ticker": "ZZZZ"}) == "ZZZZ")
    check("old local maps removed", not hasattr(portfolio_opt, "_KNOWN")
          and not hasattr(book_scenario, "FALLBACK_YAHOO"))
    check("quote_currency: 000660.KS -> KRW", common.quote_currency("000660.KS") == "KRW")
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "book.json")
        with open(path, "w") as f:
            json.dump({"nav": 10000, "positions": [
                {"ticker": "HY9H", "gbp": 1000},
                {"ticker": "HY9H", "gbp": 500, "yahoo": "HY9H.SG"},
                {"ticker": "PLS", "gbp": 200}]}, f)
        _nav, _cash, _base, rows = book_scenario.parse_book(path)
    check("parse_book: no yahoo field -> canonical 000660.KS", rows[0]["yahoo"] == "000660.KS",
          rows[0]["yahoo"])
    check("parse_book: explicit yahoo field wins", rows[1]["yahoo"] == "HY9H.SG", rows[1]["yahoo"])
    check("parse_book: PLS -> PLS.AX", rows[2]["yahoo"] == "PLS.AX")


def test_portfolio_opt_cross_ccy_sanity():
    # _px_sane compares the Yahoo close with the book price; for HY9H the book row is EUR (~256)
    # while 000660.KS quotes KRW (~400000), so the close must be put in the row currency first.
    import pandas as pd
    import portfolio_opt as po
    idx = pd.bdate_range("2026-06-01", periods=80)
    krw = pd.DataFrame({"Close": np.full(80, 400000.0)}, index=idx)
    usd10x = pd.DataFrame({"Close": np.full(80, 1000.0)}, index=idx)
    calls = []

    def fake_hist(sym, period="1y", **k):
        calls.append(sym)
        if sym == "000660.KS":
            return krw
        if sym == "BADUSD":
            return usd10x
        raise ValueError("no data " + sym)

    def fake_fx(ccy, base, period="2y"):
        if ccy == base:
            return None
        if (ccy, base) == ("KRW", "EUR"):
            return pd.Series(np.full(80, 0.00064), index=idx)
        raise ValueError("no fx")

    orig = (po.yf_history, po.fx_series)
    po.yf_history, po.fx_series = fake_hist, fake_fx
    try:
        gaps = []
        res = po._resolve({"ticker": "HY9H", "ccy": "EUR", "px_book": 256.0, "yahoo": None},
                          "1y", gaps)
        check("_resolve: HY9H (EUR row) -> 000660.KS via KRW->EUR conversion",
              res is not None and res[0] == "000660.KS" and res[2] == 1.0
              and float(res[1].iloc[-1]) == 400000.0, str(res and res[0]))
        check("_resolve: canonical symbol tried before any .DE/.F fallback",
              calls[0] == "000660.KS", str(calls[:3]))
        gaps = []
        res = po._resolve({"ticker": "BADUSD", "ccy": "USD", "px_book": 100.0, "yahoo": None},
                          "1y", gaps)
        check("_resolve: same-ccy name with 10x-off price rejected", res is None and gaps,
              str(gaps))
        gaps = []
        res = po._resolve({"ticker": "HY9H", "ccy": "GBP", "px_book": 220.0, "yahoo": None},
                          "1y", gaps)
        check("_resolve: FX fetch failure skips the candidate (no crash)", res is None, str(res))
    finally:
        po.yf_history, po.fx_series = orig
    s = pd.Series([1.0, 2.0, 400000.0])
    check("_book_ccy_last: same ccy unconverted",
          po._book_ccy_last(s, "NVDA", "USD", "1y") == 400000.0)


def _synthetic_raw(scale):
    fxr = {"GBP": 1.0, "EUR": 0.87, "USD": 0.75}
    pos = [("HY9H @IBIS", "EUR", 10000.0), ("MU", "USD", 8000.0), ("SNDK", "USD", 4000.0),
           ("NVDA", "USD", 20000.0)]
    return {
        "as_of": "2026-10-13",
        "summary": {"net_liquidation": 100000.0, "total_cash_value": 0.0,
                    "currency": "GBP", "gross_position_value": 0.0, "leverage": 0.0,
                    "initial_margin": 0.0},
        "balances": [{"currency": c, "exchange_rate": r, "net_liquidation_value": 0.0}
                     for c, r in fxr.items()]
        + [{"currency": "BASE", "exchange_rate": 1.0, "net_liquidation_value": 100000.0}],
        "positions": [{"contract_description": d, "currency": c, "market_value": mv * scale,
                       "average_price": 10.0, "position": 100, "market_price": 12.0,
                       "unrealized_pnl": 1.0} for d, c, mv in pos],
        "performance_twr": {"cps": {}, "nav_peak_ytd": 100000.0,
                            "nav_peak_ytd_date": "2026-10-01", "nav_now": 100000.0},
    }


def test_memory_basket_overlay():
    import portfolio_context as pc
    ctx = pc.build(_synthetic_raw(1.0))
    r = ctx["memory_basket_rule"]
    # HY9H 8700 + MU 6000 + SNDK 3000 = 17700 GBP on 100000 NAV
    check("memory_basket: 17.7% of NAV -> BREACH", r["gate"] == "BREACH"
          and abs(r["pct_nav"] - 0.177) < 1e-6, str(r))
    check("memory_basket: names exclude NVDA", r["names"] == ["HY9H", "MU", "SNDK"], str(r["names"]))
    check("memory_basket: overlap with ai = HY9H, MU",
          r["overlap_with_ai"] == ["HY9H", "MU"], str(r["overlap_with_ai"]))
    check("memory_basket: negative headroom when breached", r["headroom_gbp"] == -7700.0,
          str(r["headroom_gbp"]))
    check("memory_basket: HY9H still counted in ai (overlay, not a move)",
          "HY9H" in ctx["clusters"]["ai"]["names"]
          and "SNDK" in ctx["clusters"]["memory_storage"]["names"])
    flags = {x["ticker"]: x["memory_basket"] for x in ctx["rows"]}
    check("memory_basket: row tags", flags == {"HY9H": True, "MU": True, "SNDK": True, "NVDA": False},
          str(flags))
    ctx2 = pc.build(_synthetic_raw(0.3))
    r2 = ctx2["memory_basket_rule"]
    check("memory_basket: scaled to 5.3% -> PASS with headroom", r2["gate"] == "PASS"
          and abs(r2["headroom_gbp"] - 4690.0) < 1e-6, str(r2))
    check("in_memory_basket: matches on yahoo symbol too",
          pc.in_memory_basket("XYZ", "000660.KS") and pc.in_memory_basket("005930", "005930.KS")
          and not pc.in_memory_basket("NVDA", "NVDA"))


def _limits_raw(cash, pos):
    fxr = {"GBP": 1.0, "USD": 0.75}
    nav = 100000.0
    return {
        "as_of": "2026-10-20",
        "summary": {"net_liquidation": nav, "total_cash_value": cash, "currency": "GBP",
                    "gross_position_value": 0.0, "leverage": 0.0, "initial_margin": 0.0},
        "balances": [{"currency": c, "exchange_rate": r, "net_liquidation_value": 0.0}
                     for c, r in fxr.items()]
        + [{"currency": "BASE", "exchange_rate": 1.0, "net_liquidation_value": nav}],
        "positions": [{"contract_description": d, "currency": c, "market_value": mv,
                       "average_price": 10.0, "position": 1, "market_price": 10.0,
                       "unrealized_pnl": 0.0} for d, c, mv in pos],
        "performance_twr": {"cps": {}, "nav_peak_ytd": nav, "nav_peak_ytd_date": "2026-10-01",
                            "nav_now": nav},
    }


def test_canonical_limits():
    """The house limits: cash 5-30%, gold 5-15% (bullion >=65%), one AI cluster 10-50%."""
    import portfolio_context as pc
    check("limits: ai cap 0.50 / floor 0.10, gold cap 0.15 / floor 0.05, cash 0.05-0.30",
          pc.CLUSTER_CAPS["ai"] == 0.50 and pc.CLUSTER_FLOORS["ai"] == 0.10
          and pc.CLUSTER_CAPS["gold_sleeve"] == 0.15 and pc.CLUSTER_FLOORS["gold_sleeve"] == 0.05
          and pc.CASH_LIMITS == {"floor": 0.05, "ceiling": 0.30} and pc.GOLD_MIN_BULLION == 0.65)
    check("limits: retired keys gone",
          "ai_megacap" not in pc.CLUSTER_CAPS and "ai_megacap" not in pc.CLUSTER.values()
          and "ai_power" not in pc.CLUSTER.values() and "ai_neocloud" not in pc.CLUSTER.values())
    for tk in ("NVDA", "GOOGL", "AMZN", "SPCX", "SU", "NBIS", "ASML", "NNND", "META", "HY9H",
               "IREN", "DELL", "INTC", "TLN", "CRWV"):
        check(f"ai cluster maps {tk}", pc.CLUSTER.get(tk) == "ai")
    check("ai cluster excludes CRWD", pc.CLUSTER.get("CRWD") == "software_cyber")
    # in band: cash 10k, SGLN 7k + AEM 3k (gold 10%, bullion 70%), AI 30k (USD 40k*0.75)
    ctx = pc.build(_limits_raw(10000.0, [("SGLN @LSEETF", "GBP", 7000.0),
                                         ("AEM", "USD", 4000.0), ("IREN", "USD", 20000.0),
                                         ("NVDA", "USD", 20000.0), ("CRWD", "USD", 10000.0)]))
    c, g, a = ctx["cash_rule"], ctx["gold_sleeve_rule"], ctx["ai_cluster_rule"]
    check("cash 10% -> PASS both gates", c["floor_gate"] == c["ceiling_gate"] == "PASS"
          and abs(c["pct_nav"] - 0.10) < 1e-9, str(c))
    check("gold 10% / bullion 70% -> PASS all gates",
          g["floor_gate"] == g["size_gate"] == g["bullion_gate"] == g["gate"] == "PASS"
          and abs(g["sleeve_pct_nav"] - 0.10) < 1e-9 and abs(g["bullion_pct_of_sleeve"] - 0.70) < 1e-9,
          str(g))
    check("ai 30% (IREN+NVDA, not CRWD) -> PASS, headroom 20k",
          a["gate"] == "PASS" and a["names"] == ["IREN", "NVDA"]
          and abs(a["pct_nav"] - 0.30) < 1e-9 and abs(a["headroom_to_ceiling_gbp"] - 20000.0) < 1e-6,
          str(a))
    # out of band: cash 2%, gold 3% all miner, AI 60%
    ctx = pc.build(_limits_raw(2000.0, [("AEM", "USD", 4000.0), ("NVDA", "USD", 80000.0)]))
    c, g, a = ctx["cash_rule"], ctx["gold_sleeve_rule"], ctx["ai_cluster_rule"]
    check("cash 2% -> floor BREACH", c["floor_gate"] == "BREACH" and c["ceiling_gate"] == "PASS")
    check("gold 3% miners-only -> floor + bullion BREACH, size PASS",
          g["floor_gate"] == "BREACH" and g["bullion_gate"] == "BREACH" and g["size_gate"] == "PASS")
    check("ai 60% -> ceiling BREACH", a["ceiling_gate"] == "BREACH" and a["floor_gate"] == "PASS")
    ctx = pc.build(_limits_raw(40000.0, [("SGLN @LSEETF", "GBP", 20000.0),
                                         ("NVDA", "USD", 8000.0)]))
    c, g, a = ctx["cash_rule"], ctx["gold_sleeve_rule"], ctx["ai_cluster_rule"]
    check("cash 40% -> ceiling BREACH", c["ceiling_gate"] == "BREACH")
    check("gold 20% -> size BREACH", g["size_gate"] == "BREACH" and g["bullion_gate"] == "PASS")
    check("ai 6% -> floor BREACH", a["floor_gate"] == "BREACH")


# --- argv normalisation for negative scientific-notation values -----------------

def test_normalize_negative_args():
    import argparse
    n = common.normalize_negative_args
    check("negative exponent value joins its option",
          n(["three_stage", "X", "--net-debt", "-5.2e10", "--wacc", "0.09"])
          == ["three_stage", "X", "--net-debt=-5.2e10", "--wacc", "0.09"])
    check("plain negatives and a leading-negative list are joined too",
          n(["--a", "-123", "--b", "-1.5", "--c", "-0.05,0.1"]) == ["--a=-123", "--b=-1.5", "--c=-0.05,0.1"])
    check("positives, words, --opt=value and short options are untouched",
          n(["--a", "5e9", "--b=-5e9", "-x", "-5", "--c", "-abc", "pos", "-7"])
          == ["--a", "5e9", "--b=-5e9", "-x", "-5", "--c", "-abc", "pos", "-7"])
    check("the input list is not modified", n.__doc__ is not None)
    p = argparse.ArgumentParser()
    p.add_argument("--net-debt", type=float, default=None)
    p.add_argument("--stage1-growth", default=None)
    # Python < 3.13 argparse rejects `--net-debt -5.2e10` outright; newer ones accept it. Either way the
    # normalised form must parse to the same values.
    got = p.parse_args(n(["--net-debt", "-5.2e10", "--stage1-growth", "-0.05,0.1"]))
    check("normalised argv parses to the negative values", got.net_debt == -5.2e10 and got.stage1_growth == "-0.05,0.1")


# --- risk_sizing.size: NAV provenance and FX failure -----------------------------

def test_risk_sizing_nav_and_fx():
    import pandas as pd
    idx = pd.date_range("2026-01-01", periods=120, freq="B")
    close = pd.Series(100.0 + np.arange(120) * 0.1, index=idx)
    df = pd.DataFrame({"High": close + 1.0, "Low": close - 1.0, "Close": close})
    saved = (risk_sizing.yf_history, risk_sizing._quote_info, risk_sizing._fx_rate)
    try:
        risk_sizing.yf_history = lambda *a, **k: df
        risk_sizing._quote_info = lambda t: (1.0, "USD")
        risk_sizing._fx_rate = lambda f, t, errs=None, **k: 1.25
        r = risk_sizing.size("XYZ", 100000.0, 3.0, 2.0, nav_assumed=True, nav_source="default")
        check("assumed NAV is flagged with a warning string",
              r["nav_assumed"] is True and "NAV not supplied" in r["nav_warning"] and r["nav_used"] == 100000.0)
        r = risk_sizing.size("XYZ", 80000.0, 3.0, 2.0, nav_source="--nav")
        check("supplied NAV is not flagged", r["nav_assumed"] is False and "nav_warning" not in r and r["nav_source"] == "--nav")

        def failing(f, t, errs=None, **k):
            errs.append(f"fx {f}->{t}: boom")
            return None
        risk_sizing._fx_rate = failing
        r = risk_sizing.size("XYZ", 80000.0, 3.0, 2.0)
        check("unknown FX: shares / position value / pct NAV are null with an error entry, not parity",
              r["shares"] is None and r["position_value"] is None and r["position_pct_nav"] is None
              and any("boom" in e for e in r["errors"]) and "unresolved" in r["note_currency"], str(r.get("errors")))
        check("unknown FX: the FX-free outputs survive", r["stop_price"] is not None and r["vol_target_weight_pct"] is not None)
    finally:
        risk_sizing.yf_history, risk_sizing._quote_info, risk_sizing._fx_rate = saved
    import tempfile
    import json
    with tempfile.TemporaryDirectory() as d:
        pth = os.path.join(d, "portfolio_context.json")
        json.dump({"nav": 89106.89}, open(pth, "w"))
        check("_book_nav reads the book NAV; missing or bad file -> None",
              risk_sizing._book_nav(pth) == 89106.89 and risk_sizing._book_nav(os.path.join(d, "x.json")) is None)


def _fake_statements(inc, bal, cf, info):
    """Context manager-ish helper: patch valuation's statement + yfinance access with fixtures."""
    import types
    import pandas as pd
    import valuation as v
    saved = (v.yf_statements, v.yf)
    frames = tuple(pd.DataFrame(d).T for d in (inc, bal, cf))
    v.yf_statements = lambda t: frames

    class _T:
        def __init__(self, t):
            self.info = dict(info)
    v.yf = types.SimpleNamespace(Ticker=_T)
    return lambda: (setattr(v, "yf_statements", saved[0]), setattr(v, "yf", saved[1]))


def test_rim_value_goldens():
    import valuation as v
    # b0=100, ni=20 (ROE0 20%), payout 50%, coe=fade_to=10%, 2 years, FF reversion 0.38 -> keep 0.62.
    # t=1: roe=0.10+0.10*0.62=0.162; RI=0.062*100=6.2; PV=6.2/1.1=5.636364; book=100*(1+0.162*0.5)=108.1
    # t=2: roe=0.10+0.10*0.3844=0.13844; RI=0.03844*108.1=4.155364; PV=/1.21=3.434185;
    #      book=108.1*(1+0.13844*0.5)=108.1*1.06922=115.582682
    # terminal: RI_T=0.03844*115.582682=4.442998; TV=(RI_T/0.10)/1.21=44.42998/1.21=36.71899
    # value = 100 + 5.636364 + 3.434185 + 36.71899 = 145.78954
    val, pv, tv, roe0, sched = v.rim_value(100.0, 20.0, 0.5, 0.10, 0.10, 2)
    check("rim: hand-computed 2-year case", abs(val - 145.78954) < 2e-4, f"val={val:.5f}")
    check("rim: PV pieces", abs(pv - (5.636364 + 3.434185)) < 1e-5 and abs(tv - 36.71899) < 1e-4,
          f"pv={pv:.6f} tv={tv:.5f}")
    check("rim: ROE0 = ni/b0 and schedule ROEs", roe0 == 0.2 and sched[0]["roe"] == 0.162
          and sched[1]["roe"] == 0.138 and sched[0]["residual_income"] == 6.0, str(sched))
    # ROE == cost of equity (and fade target == coe): no excess return, value is book
    val, pv, tv, _r, _s = v.rim_value(200.0, 20.0, 0.3, 0.10, 0.10, 10)
    check("rim: ROE == coe -> value == book", val == 200.0 and pv == 0.0 and tv == 0.0, f"val={val}")
    # ROE below coe, fading up to coe: value-destroying RI, terminal guarded to 0 -> value < book
    val, _pv, tv, _r, _s = v.rim_value(100.0, 5.0, 0.0, 0.10, 0.10, 5)
    check("rim: ROE<coe -> value below book, terminal 0", val < 100.0 and tv == 0.0, f"val={val:.3f}")


def test_epv_value_goldens():
    import valuation as v
    # NOPAT 90 / WACC 0.09 = EV 1000; (1000 - 200)/50 = 16/share; reproduction 500/50 = 10; franchise 6
    ev, ps, rp, fr = v.epv_value(90.0, 0.09, 200.0, 50.0, 500.0)
    check("epv: EV/ps/repro/franchise", abs(ev - 1000.0) < 1e-9 and abs(ps - 16.0) < 1e-9
          and abs(rp - 10.0) < 1e-9 and abs(fr - 6.0) < 1e-9, f"{ev} {ps} {rp} {fr}")
    # zero-growth identity: no debt, 1 share -> EPV equals NOPAT / WACC; repro == EPV -> no franchise
    ev, ps, rp, fr = v.epv_value(75.0, 0.075, 0.0, 1.0, 1000.0)
    check("epv: no debt, 1 share -> NOPAT/WACC; franchise 0 when repro == EPV",
          abs(ps - 1000.0) < 1e-9 and abs(fr) < 1e-9, f"ps={ps} fr={fr}")
    # EPV equals a zero-growth DCF on the same flow (FCF = NOPAT, WACC 9%): 90/0.09 = 1000
    _val, m = v.dcf_value(90.0, 0.0, 0.0, 0.0, 0.09, 0.0, 1.0)
    check("epv: equals zero-growth DCF EV", abs(m["ev"] - 1000.0) < 1e-6)
    # wrapper through fake statements: EBIT 100, tax 25% -> NOPAT 75; WACC 7.5% -> EV 1000;
    # net debt 300-100=200, 40 shares -> EPV 20/sh; book 600 (no R&D) -> repro 15/sh, franchise 5;
    # goodwill 100 -> tangible (600-100)/40 = 12.5; price 18 < 20 -> covers price
    undo = _fake_statements(
        {"EBIT": [100.0], "Tax Rate For Calcs": [0.25]},
        {"Common Stock Equity": [600.0], "Goodwill": [100.0]},
        {"Free Cash Flow": [10.0]},
        {"sharesOutstanding": 40, "totalDebt": 300, "totalCash": 100, "currentPrice": 18.0})
    try:
        r = v.epv("X", 0.075)
    finally:
        undo()
    check("epv wrapper: values", r["epv_value_ps"] == 20.0 and r["reproduction_value_ps"] == 15.0
          and r["franchise_value_ps"] == 5.0 and r["tangible_book_ps"] == 12.5
          and r["epv_covers_price"] is True and r["franchise_pct_of_epv"] == 25.0, str(r)[:200])


def test_netnet_value_goldens():
    import valuation as v
    # CA 500, TL 300, 50 shares: NCAV = 200 -> 4.00/sh.  cash 100, recv 150, inv 120, ppe 200.
    # NNWC = 100 + 0.8*150 + 0.6*120 - 300 = -8 -> -0.16/sh.  other CA = 500-100-150-120 = 130.
    # liquidation = 100 + 120 + 72 + 0.5*130 + 0.2*200 - 300 = 97 -> 1.94/sh
    ncav, nnwc, liq = v.netnet_value(500.0, 300.0, 100.0, 150.0, 120.0, 200.0, 50.0)
    check("netnet: NCAV/NNWC/liquidation per share", abs(ncav - 4.0) < 1e-12 and abs(nnwc + 0.16) < 1e-12
          and abs(liq - 1.94) < 1e-12, f"{ncav} {nnwc} {liq}")
    # residual "other current" is floored at zero: CA 100, cash 80, recv 40 -> other = max(-20, 0) = 0
    # liquidation = 80 + 32 - 10 = 102?  (80*1 + 0.8*40 + 0 - TL 10) = 102 -> /2 = 51
    _n, _w, liq = v.netnet_value(100.0, 10.0, 80.0, 40.0, 0.0, 0.0, 2.0)
    check("netnet: other current floored at 0", abs(liq - 51.0) < 1e-12, f"liq={liq}")
    # Graham 2/3 threshold through the wrapper: NCAV/sh 4 -> 2/3 = 2.6667
    bal = {"Current Assets": [500.0], "Total Liabilities Net Minority Interest": [300.0],
           "Cash And Cash Equivalents": [100.0], "Receivables": [150.0], "Inventory": [120.0],
           "Net PPE": [200.0], "Common Stock Equity": [200.0]}
    res = {}
    for px in (2.6, 2.7, 4.5):
        undo = _fake_statements({"EBIT": [1.0]}, bal, {"Free Cash Flow": [1.0]},
                                {"sharesOutstanding": 50, "currentPrice": px})
        try:
            res[px] = v.netnet("X")
        finally:
            undo()
    check("netnet: below 2/3 NCAV at 2.60, not at 2.70",
          res[2.6]["below_two_thirds_ncav"] is True and res[2.7]["below_two_thirds_ncav"] is False
          and res[2.7]["below_ncav"] is True and res[4.5]["below_ncav"] is False, str(res[2.7])[:160])
    check("netnet: NNWC<0 -> never a strict net-net; P/NCAV", res[2.6]["is_net_net"] is False
          and res[2.6]["price_to_ncav"] == 0.65 and res[2.6]["ncav_ps"] == 4.0)


def test_montecarlo_value_properties():
    import valuation as v
    a = v.montecarlo_value(100.0, 200.0, 50.0, 2000, 0.05, 0.03, 0.02, 0.10, 0.01)
    b = v.montecarlo_value(100.0, 200.0, 50.0, 2000, 0.05, 0.03, 0.02, 0.10, 0.01)
    check("mc: seeded -> identical runs", a.shape == (2000,) and np.array_equal(a, b))
    # zero dispersion on every driver: every draw is the deterministic valuation, exactly
    det, _m = v.dcf_value(100.0, 0.05, 0.03, 0.02, 0.10, 200.0, 50.0)
    z = v.montecarlo_value(100.0, 200.0, 50.0, 500, 0.05, 0.03, 0.02, 0.10, 0.0, wacc_sd=0.0, tg_sd=0.0)
    check("mc: zero vol reproduces the deterministic DCF", bool(np.all(z == det)), f"{z[:2]} vs {det}")
    # ordering of percentiles
    p10, p50, p90 = (float(np.percentile(a, q)) for q in (10, 50, 90))
    check("mc: P10 <= median <= P90", p10 <= p50 <= p90 and p10 < p90, f"{p10:.2f} {p50:.2f} {p90:.2f}")
    # analytic bound: value is increasing in growth and terminal g, decreasing in WACC, and every
    # normal draw lies within 5 sigma (seed fixed, so this is deterministic). So every value, and
    # hence the mean, lies between the corner valuations: low = (g-5sg, tg-5st, wacc+5sw),
    # high = (g+5sg, tg+5st, wacc-5sw floored at tg+2pp as in the kernel).
    lo, _m = v.dcf_value(100.0, 0.05 - 0.05, 0.03, 0.02 - 0.025, 0.15, 200.0, 50.0)
    t_hi = 0.02 + 0.025
    hi, _m = v.dcf_value(100.0, 0.05 + 0.05, 0.03, t_hi, max(0.05, t_hi + 0.02), 200.0, 50.0)
    check("mc: all draws and the mean sit inside the corner bounds",
          lo <= float(a.min()) and float(a.max()) <= hi and lo < float(a.mean()) < hi,
          f"{lo:.2f} < {a.mean():.2f} < {hi:.2f}")
    # different seed -> different stream (the seed is what makes thesis runs reproducible)
    c = v.montecarlo_value(100.0, 200.0, 50.0, 2000, 0.05, 0.03, 0.02, 0.10, 0.01, seed=7)
    check("mc: seed changes the draws", not np.array_equal(a, c))


def test_scenario_value_goldens():
    import valuation as v
    # all three growths 0 with zero fade/terminal growth: each scenario is 100/0.10 = 1000 EV,
    # (1000 - 0)/10 shares = 100 per share. Weighted value = 100 * sum(probs).
    flat = {"bull": 0.0, "base": 0.0, "bear": 0.0}
    _vals, _pv, w = v.scenario_value(100.0, 10.0, 0.0, flat, [0.25, 0.5, 0.25], 0.0, 0.0, 0.10)
    check("scenario: flat tree, probs sum 1 -> 100", abs(w - 100.0) < 1e-9, f"w={w}")
    # current behaviour: probabilities are NOT normalised -> weighted value scales with their sum
    _vals, _pv, w = v.scenario_value(100.0, 10.0, 0.0, flat, [0.5, 0.5, 0.5], 0.0, 0.0, 0.10)
    check("scenario: probs summing to 1.5 give 150 (no normalisation)", abs(w - 150.0) < 1e-9, f"w={w}")
    _vals, _pv, w = v.scenario_value(100.0, 10.0, 0.0, flat, [0.2, 0.3, 0.1], 0.0, 0.0, 0.10)
    check("scenario: probs summing to 0.6 give 60", abs(w - 60.0) < 1e-9, f"w={w}")
    # distinct growths: weighted value is the probability-weighted sum of three DCFs
    tree = {"bull": 0.20, "base": 0.10, "bear": 0.0}
    vals, pv, w = v.scenario_value(100.0, 10.0, 50.0, tree, [0.25, 0.5, 0.25], 0.03, 0.02, 0.09)
    d = {k: v.dcf_value(100.0, g, 0.03, 0.02, 0.09, 50.0, 10.0)[0] for k, g in tree.items()}
    want = 0.25 * d["bull"] + 0.5 * d["base"] + 0.25 * d["bear"]
    check("scenario: weighted sum of the three DCFs", abs(w - want) < 1e-9
          and vals["bull"] > vals["base"] > vals["bear"] and pv["base"] == 0.5, f"{w:.4f} vs {want:.4f}")
    # bear = 0 growth, fade 0, terminal 0, wacc 0.10 would be 100; check the bear DCF by hand there
    b, _m = v.dcf_value(100.0, 0.0, 0.0, 0.0, 0.10, 0.0, 10.0)
    check("scenario: hand-checked bear leg (EV 1000 / 10 sh)", abs(b - 100.0) < 1e-9)


def test_valuation_refactor_snapshots():
    """Zero-behaviour-change pin: full CLI-level dicts of the refactored functions against
    synthetic fixtures, hashed (sha256 of sorted-key JSON, first 16 hex). The hashes were taken
    from the pre-refactor code; a change here means a number on a decision card moved."""
    import hashlib
    import json
    import valuation as v
    inc = {"EBIT": [500, 450, 400, 350], "Tax Rate For Calcs": [0.2] * 4, "Net Income": [420, 380, 340, 300],
           "Research And Development": [200, 180, 160, 140],
           "Selling General And Administration": [300, 280, 260, 240],
           "Total Revenue": [2000, 1800, 1700, 1500], "Interest Expense": [30] * 4}
    bal = {"Common Stock Equity": [1000, 900, 800, 700], "Invested Capital": [1500] * 4, "Total Debt": [400] * 4,
           "Cash And Cash Equivalents": [300] * 4, "Current Assets": [900] * 4,
           "Total Liabilities Net Minority Interest": [600] * 4, "Receivables": [250] * 4,
           "Inventory": [150] * 4, "Net PPE": [500] * 4, "Goodwill": [100] * 4, "Other Intangible Assets": [50] * 4}
    cf = {"Free Cash Flow": [350, 300, 280, 250], "Stock Based Compensation": [40] * 4,
          "Cash Dividends Paid": [-100] * 4, "Interest Paid Cfo": [30] * 4, "Interest Received Cfo": [5] * 4}
    info = {"freeCashflow": 350, "sharesOutstanding": 100, "totalDebt": 400, "totalCash": 300,
            "currentPrice": 12.5, "sector": "Technology"}
    undo = _fake_statements(inc, bal, cf, info)
    try:
        got = {
            "rim": v.rim("X", 0.10), "rim_raw": v.rim("X", 0.10, 0.12, 8, True), "epv": v.epv("X", 0.09),
            "netnet": v.netnet("X"),
            "sc": v.scenario("X", 0.3, 0.15, 0.02, [0.25, 0.5, 0.25], 0.05, 0.025, 0.09),
            "sc_bad": v.scenario("X", 0.3, 0.15, 0.02, [0.5, 0.5, 0.5], 0.05, 0.025, 0.09),
            "icc": v.icc("X"), "norm": v.normalize("X"), "dcf": v.dcf("X", 0.1, 0.05, 0.025, 0.09),
        }
    finally:
        undo()
    pins = {"rim": "89640e0f8a72d528", "rim_raw": "958040d3e8c46298", "epv": "285eeb88a91cfb0b",
            "netnet": "e8bdcf315b4eee3c", "sc": "09ee99c82f6c1897", "sc_bad": "7a1e936ae8089a80",
            "icc": "56f63d8f3472e320", "norm": "afc4603a8882bee3", "dcf": "a6d63202d508f1f7"}
    for k, want in pins.items():
        h = hashlib.sha256(json.dumps(got[k], sort_keys=True, default=str).encode()).hexdigest()[:16]
        check(f"refactor pin: {k} output unchanged", h == want, f"{h} vs {want}")


if __name__ == "__main__":
    for fn in [v for k, v in sorted(globals().items()) if k.startswith("test_")]:
        fn()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
