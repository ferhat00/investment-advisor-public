#!/usr/bin/env python3
"""Instrument-level fixed-income math + curve/scorecard pack.

CLI:
  python bond_tools.py price --coupon c --maturity YYYY-MM-DD [--price P|--yield Y] [--freq 2] [--settle D]
  python bond_tools.py curve [--country US|UK|DE|JP]
  python bond_tools.py premium
  python bond_tools.py etf TICKER [--rate ^TNX]
  python bond_tools.py scorecard [--countries US,UK,DE,JP,AU,CA]
  python bond_tools.py size --duration D --nav N --risk_pct r --stop_bp s [--nav_ccy GBP]
  python bond_tools.py all [--country CC] [--etf T]
  python bond_tools.py selftest
"""
import sys
from datetime import datetime, date

import numpy as np
import pandas as pd

from common import jprint, rnd, main_guard, yf_history, fred, safe, parse_list

REFS = {
    "price": "closed-form YTM / Macaulay / modified duration / convexity / DV01",
    "curve": "carry + rolldown on the tenor grid; real/breakeven split (US TIPS)",
    "premium": ("Cochrane-Piazzesi (2005, AER); Cieslak-Povala (2015, RFS); "
                "Adrian-Crump-Moench (2013, JFE)"),
    "etf": "empirical duration = −β of ETF returns on Δyield",
}

# FRED constant-maturity tenors (years) for the US daily curve
_US_TENOR = {
    1 / 12: "DGS1MO", 0.25: "DGS3MO", 0.5: "DGS6MO", 1: "DGS1", 2: "DGS2",
    3: "DGS3", 5: "DGS5", 7: "DGS7", 10: "DGS10", 20: "DGS20", 30: "DGS30",
}
_COUNTRY = {
    "US": {"10y": "DGS10", "2y": "DGS2", "5y": "DGS5", "30y": "DGS30",
           "3m": "DGS3MO", "policy": "DFF", "cpi": "CPILFESL", "resolution": "daily",
           "etf": "IEF"},
    "UK": {"10y": "IRLTLT01GBM156N", "3m": "IR3TIB01GBM156N", "cpi": "GBRCPIALLMINMEI",
           "resolution": "monthly", "etf": "IGLT.L"},
    "DE": {"10y": "IRLTLT01DEM156N", "cpi": "DEUCPIALLMINMEI",
           "resolution": "monthly", "etf": "IBGL.L"},
    "JP": {"10y": "IRLTLT01JPM156N", "3m": "IR3TIB01JPM156N", "cpi": "JPNCPIALLMINMEI",
           "resolution": "monthly", "etf": "2510.T"},
    "AU": {"10y": "IRLTLT01AUM156N", "cpi": "AUSCPIALLMINMEI",
           "resolution": "monthly", "etf": "VGB.AX"},
    "CA": {"10y": "IRLTLT01CAM156N", "cpi": "CANCPIALLMINMEI",
           "resolution": "monthly", "etf": "XBB.TO"},
}


def _flag(args, name, default=None):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args) and not str(args[i + 1]).startswith("--"):
            return args[i + 1]
    return default


# --- bond math (imported by tests) -------------------------------------------

def _n_periods(settle, maturity, freq):
    """Remaining coupon periods from settle to maturity (ACT/ACT simple)."""
    if isinstance(settle, str):
        settle = datetime.strptime(settle, "%Y-%m-%d").date()
    if isinstance(maturity, str):
        maturity = datetime.strptime(maturity, "%Y-%m-%d").date()
    if isinstance(settle, datetime):
        settle = settle.date()
    if isinstance(maturity, datetime):
        maturity = maturity.date()
    years = (maturity - settle).days / 365.25
    return max(1, int(round(years * freq))), years, settle, maturity


def bond_cashflows(coupon, n, freq, face=100.0):
    c = face * coupon / freq
    return [c] * (n - 1) + [c + face]


def dirty_price(ytm, coupon, n, freq, face=100.0):
    """Dirty price per 100 nominal from a periodic YTM (annualized, compounded `freq`)."""
    w = ytm / freq
    cfs = bond_cashflows(coupon, n, freq, face)
    return float(sum(cf / (1.0 + w) ** (i + 1) for i, cf in enumerate(cfs)))


def ytm_from_price(price, coupon, n, freq, face=100.0, guess=None, iters=40):
    """Newton YTM (annualized). Par identity: price=face → ytm=coupon."""
    y = coupon if guess is None else float(guess)
    for _ in range(iters):
        p = dirty_price(y, coupon, n, freq, face)
        # analytic dP/dy = -sum i * cf / (1+w)^{i+1} / freq
        w = y / freq
        cfs = bond_cashflows(coupon, n, freq, face)
        dp = float(sum(-(i + 1) * cf / (1.0 + w) ** (i + 2) for i, cf in enumerate(cfs))) / freq
        if abs(dp) < 1e-16:
            break
        y_new = y - (p - price) / dp
        if abs(y_new - y) < 1e-12:
            y = y_new
            break
        y = y_new
    return float(y)


def macaulay_duration(ytm, coupon, n, freq, face=100.0, price=None):
    """Macaulay duration in years."""
    w = ytm / freq
    cfs = bond_cashflows(coupon, n, freq, face)
    p = dirty_price(ytm, coupon, n, freq, face) if price is None else price
    mac_periods = float(sum((i + 1) * cf / (1.0 + w) ** (i + 1) for i, cf in enumerate(cfs))) / p
    return mac_periods / freq


def modified_duration(ytm, coupon, n, freq, face=100.0, price=None):
    mac = macaulay_duration(ytm, coupon, n, freq, face, price)
    return mac / (1.0 + ytm / freq)


def convexity(ytm, coupon, n, freq, face=100.0, price=None):
    """Convexity in years² (annual)."""
    w = ytm / freq
    cfs = bond_cashflows(coupon, n, freq, face)
    p = dirty_price(ytm, coupon, n, freq, face) if price is None else price
    conv_p = float(sum((i + 1) * (i + 2) * cf / (1.0 + w) ** (i + 3) for i, cf in enumerate(cfs))) / p
    return conv_p / (freq ** 2)


def dv01(mod_dur, price, face=100.0):
    """Dollar value of 01 (per 100 nominal): price change for 1bp yield rise."""
    return mod_dur * price / 10000.0 * (face / 100.0)


def accrued_act_act(coupon, freq, settle, maturity, face=100.0):
    """ACT/ACT simple accrued from last coupon date (walking back from maturity)."""
    if isinstance(settle, str):
        settle = datetime.strptime(settle, "%Y-%m-%d").date()
    if isinstance(maturity, str):
        maturity = datetime.strptime(maturity, "%Y-%m-%d").date()
    months = int(12 / freq)
    coup = maturity
    while coup > settle:
        m = coup.month - months
        y = coup.year
        while m <= 0:
            m += 12
            y -= 1
        day = min(coup.day, 28)
        try:
            coup = date(y, m, coup.day)
        except ValueError:
            coup = date(y, m, day)
    nxt = coup
    m = nxt.month + months
    y = nxt.year
    while m > 12:
        m -= 12
        y += 1
    try:
        nxt = date(y, m, coup.day)
    except ValueError:
        nxt = date(y, m, min(coup.day, 28))
    den = (nxt - coup).days or 1
    num = (settle - coup).days
    return face * coupon / freq * max(0.0, num / den), coup, nxt


def price_block(coupon, maturity, price=None, ytm=None, freq=2, settle=None, face=100.0):
    settle = settle or date.today().isoformat()
    n, years, s, m = _n_periods(settle, maturity, freq)
    if ytm is None and price is None:
        raise ValueError("price requires --price P or --yield Y")
    if ytm is None:
        ytm = ytm_from_price(float(price), coupon, n, freq, face)
    else:
        ytm = float(ytm)
        price = dirty_price(ytm, coupon, n, freq, face)
    price = float(price)
    mac = macaulay_duration(ytm, coupon, n, freq, face, price)
    mod = modified_duration(ytm, coupon, n, freq, face, price)
    conv = convexity(ytm, coupon, n, freq, face, price)
    acc, last_c, next_c = accrued_act_act(coupon, freq, s, m, face)
    return {
        "coupon": coupon, "maturity": str(m), "settle": str(s), "freq": freq,
        "n_periods": n, "years": rnd(years, 3),
        "ytm_pct": rnd(100 * ytm, 4),
        "dirty_price": rnd(price, 4),
        "accrued": rnd(acc, 4),
        "clean_price": rnd(price - acc, 4),
        "macaulay_duration": rnd(mac, 4),
        "modified_duration": rnd(mod, 4),
        "convexity": rnd(conv, 4),
        "dv01_per_100": rnd(dv01(mod, price, face), 5),
        "last_coupon": str(last_c), "next_coupon": str(next_c),
        "refs": REFS["price"],
    }


# --- curve -------------------------------------------------------------------

def _last(sid, errs, start="2000-01-01"):
    s = safe(lambda: fred(sid, start=start), sid, errs)
    if s is None or len(s) == 0:
        return None, None
    ss = s.dropna()
    return float(ss.iloc[-1]), str(ss.index[-1].date())


def _interp(tenors, yields, x):
    t = np.array(tenors, dtype=float)
    y = np.array(yields, dtype=float)
    if x <= t[0]:
        return float(y[0])
    if x >= t[-1]:
        return float(y[-1])
    return float(np.interp(x, t, y))


def curve(country="US"):
    country = country.upper()
    errs = []
    spec = _COUNTRY.get(country)
    if spec is None:
        return {"error": f"unknown country {country}; known: {', '.join(_COUNTRY)}"}
    out = {"country": country, "resolution": spec["resolution"], "refs": REFS["curve"]}
    if country == "US":
        pts = []
        for ten, sid in _US_TENOR.items():
            v, d = _last(sid, errs)
            if v is not None:
                pts.append((ten, v, d, sid))
        tenors = [p[0] for p in pts]
        ylds = [p[1] for p in pts]
        out["points"] = [{"tenor_y": t, "yield_pct": rnd(v, 3), "date": d, "fred": s}
                         for t, v, d, s in pts]
        if 2 in tenors and 10 in tenors:
            out["s2s10_bp"] = rnd(100 * (_interp(tenors, ylds, 10) - _interp(tenors, ylds, 2)), 0)
        if 5 in tenors and 30 in tenors:
            out["s5s30_bp"] = rnd(100 * (_interp(tenors, ylds, 30) - _interp(tenors, ylds, 5)), 0)
        if len(tenors) >= 3:
            # level/slope/curvature on 2s/10s/30s where present
            y2 = _interp(tenors, ylds, 2)
            y10 = _interp(tenors, ylds, 10)
            y30 = _interp(tenors, ylds, 30)
            out["level"] = rnd((y2 + y10 + y30) / 3, 3)
            out["slope"] = rnd(y10 - y2, 3)
            out["curvature"] = rnd(2 * y10 - y2 - y30, 3)
        # carry + rolldown per tenor: income = y; rolldown = (y_t - y_{t-1}) * approx mod-dur
        carry = {}
        for t in (2, 5, 7, 10, 20, 30):
            if t not in tenors and t - 1 not in tenors and not (tenors[0] <= t <= tenors[-1]):
                continue
            yt = _interp(tenors, ylds, t)
            yt1 = _interp(tenors, ylds, max(tenors[0], t - 1))
            dur = t * 0.85  # coarse modified-duration proxy on the par curve
            rd = (yt - yt1) * dur   # yield drop of (yt-yt1) pp as you roll to t-1
            carry[f"y{t}"] = {
                "yield_pct": rnd(yt, 3),
                "carry_pct": rnd(yt, 3),          # running yield if nothing happens
                "rolldown_pct": rnd(rd, 3),
                "carry_plus_rolldown_pct": rnd(yt + rd, 3),
            }
        out["carry_rolldown"] = carry
        # real / breakeven
        for key, sid in (("real_5y", "DFII5"), ("real_10y", "DFII10"), ("real_30y", "DFII30"),
                         ("be_5y", "T5YIE"), ("be_10y", "T10YIE"), ("fwd_5y5y_be", "T5YIFR")):
            v, d = _last(sid, errs)
            out[key] = {"value": rnd(v, 3), "date": d} if v is not None else None
        y10 = _interp(tenors, ylds, 10) if tenors else None
        r10 = out.get("real_10y") or {}
        be = out.get("be_10y") or {}
        if y10 is not None and r10.get("value") is not None and be.get("value") is not None:
            out["curve_read"] = (
                f"UST10 {y10:.2f}% = real {r10['value']:.2f}% + BE {be['value']:.2f}% "
                f"(a bull-steepener from falling reals ≠ one from falling breakevens)")
        out["linkers"] = "US TIPS via DFII5/10/30"
    else:
        y10, d10 = _last(spec["10y"], errs)
        y3, d3 = _last(spec["3m"], errs) if spec.get("3m") else (None, None)
        out["y10"] = {"value": rnd(y10, 3), "date": d10, "fred": spec["10y"]}
        out["y3m"] = {"value": rnd(y3, 3), "date": d3, "fred": spec.get("3m")} if y3 is not None else None
        out["s3m10y_bp"] = rnd(100 * (y10 - y3), 0) if (y10 is not None and y3 is not None) else None
        out["carry_rolldown"] = {
            "y10": {"yield_pct": rnd(y10, 3), "carry_pct": rnd(y10, 3),
                    "rolldown_pct": "n/a (sparse monthly curve — no interior tenors)",
                    "carry_plus_rolldown_pct": rnd(y10, 3)} if y10 is not None else None
        }
        out["curve_read"] = (f"{country} 10y {y10:.2f}% ({spec['resolution']})"
                             if y10 is not None else f"{country} 10y unavailable")
        if country == "UK":
            out["linkers"] = "n/a (manual: BoE yield-curve xlsx — openpyxl absent)"
        else:
            out["linkers"] = "n/a (manual: national linker curve)"
    out["errors"] = errs
    return out


def premium():
    """Cochrane-Piazzesi tent (in-sample), Cieslak-Povala cycle, ACM TP reuse."""
    errs = []
    out = {"refs": REFS["premium"]}
    # CP tent: monthly GS1..GS5, forwards, 1y excess return of the 2-5y sector
    gs = {}
    # FRED has no GS4; use GS1/2/3/5/7 as the 5-forward tent (Cochrane-Piazzesi 1–5y analogue).
    _cp_series = {1: "GS1", 2: "GS2", 3: "GS3", 4: "GS5", 5: "GS7"}
    for n, sid in _cp_series.items():
        s = safe(lambda sid=sid: fred(sid, start="1965-01-01"), sid, errs)
        if s is not None:
            gs[n] = s.resample("MS").last().dropna()
    if len(gs) == 5:
        df = pd.concat({n: gs[n] for n in range(1, 6)}, axis=1).dropna()
        # annualised forwards: f_n ≈ n y_n − (n−1) y_{n-1}  (yields in percent)
        # n here is the slot (1..5), not the tenor; slots map 1y/2y/3y/5y/7y.
        fwd = pd.DataFrame({"f1": df[1]})
        tenors = {1: 1, 2: 2, 3: 3, 4: 5, 5: 7}
        for n in range(2, 6):
            t, tprev = tenors[n], tenors[n - 1]
            fwd[f"f{n}"] = (t * df[n] - tprev * df[n - 1]) / (t - tprev)
        # 1y excess return proxy of the 5y (slot 4 = GS5): −D * Δy + carry; D≈4.5
        y5, y1 = df[4], df[1]
        rx = (y5.shift(12) / 100.0) - 4.5 * (y5.shift(12) - y5) / 100.0 - (y1 / 100.0)
        panel = pd.concat([rx.rename("rx"), fwd], axis=1).dropna()
        y = panel["rx"].values
        X = np.column_stack([np.ones(len(panel)), panel[["f1", "f2", "f3", "f4", "f5"]].values])
        coef, *_ = np.linalg.lstsq(X, y, rcond=None)
        fitted = X @ coef
        ss_tot = float(((y - y.mean()) ** 2).sum())
        r2 = 1.0 - float(((y - fitted) ** 2).sum()) / ss_tot if ss_tot > 0 else 0.0
        tent = float(coef[1:] @ panel[["f1", "f2", "f3", "f4", "f5"]].iloc[-1].values)
        out["cochrane_piazzesi"] = {
            "r2_in_sample": rnd(r2, 3),
            "tent_factor_last": rnd(tent, 3),
            "loadings": [rnd(float(c), 4) for c in coef[1:]],
            "n_obs": int(len(panel)),
            "note": ("in-sample only; Harvey-Liu-Zhu t>3 multiple-testing caution; "
                     "Gargano-Pettenuzzo-Timmermann (2019, Management Science) OOS humility"),
        }
    else:
        out["cochrane_piazzesi"] = "n/a (GS1–GS5 unavailable)"
    # Cieslak-Povala: 10y yield − trailing 10y CPI average
    ust10 = safe(lambda: fred("DGS10", start="1960-01-01"), "DGS10", errs)
    cpi = safe(lambda: fred("CPIAUCSL", start="1950-01-01"), "CPIAUCSL", errs)
    if ust10 is not None and cpi is not None:
        yoy = (cpi.pct_change(12) * 100).dropna()
        trail = yoy.rolling(120, min_periods=60).mean()
        j = pd.concat([ust10.resample("MS").last().rename("y"),
                       trail.resample("MS").last().rename("pi")], axis=1).dropna()
        if len(j):
            cyc = float(j["y"].iloc[-1] - j["pi"].iloc[-1])
            out["cieslak_povala"] = {
                "cycle_proxy_pp": rnd(cyc, 3),
                "ust10": rnd(float(j["y"].iloc[-1]), 3),
                "cpi_10y_avg": rnd(float(j["pi"].iloc[-1]), 3),
                "date": str(j.index[-1].date()),
                "note": "yield minus trailing 10y CPI moving average (Cieslak-Povala 2015, RFS)",
            }
    try:
        from macro_data import curve_decomp
        acm = safe(curve_decomp, "acm", errs)
        if isinstance(acm, dict):
            out["acm_term_premium"] = acm.get("term_premium_acm_10y")
            out["expectations_10y"] = acm.get("expectations_10y")
    except Exception as e:
        errs.append(f"acm_import: {e}")
        out["acm_term_premium"] = "n/a (macro_data.curve_decomp)"
    out["errors"] = errs
    return out


def etf(ticker, rate="^TNX"):
    errs = []
    out = {"ticker": ticker, "rate": rate, "refs": REFS["etf"]}
    try:
        import fund_tools
        prof = safe(lambda: fund_tools.profile(ticker), "profile", errs) or {}
        bh = (prof or {}).get("bond_holdings") or {}
        out["stated_duration"] = bh.get("duration")
        out["fund_profile"] = {k: prof.get(k) for k in
                                ("instrument_type", "ter_pct", "aum", "category", "bond_holdings")}
    except Exception as e:
        errs.append(f"fund_profile: {e}")
        out["stated_duration"] = None
    px = yf_history(ticker, period="3y")["Close"].pct_change().dropna()
    ry = yf_history(rate, period="3y")["Close"].dropna()
    # ^TNX is percent (≈4.5) or 10× (≈45); DGS10-like is percent. Detect.
    last_r = float(ry.iloc[-1])
    scale = 10.0 if last_r > 20 else 1.0   # 10× quote → percent
    dy = (ry / scale).diff()               # Δyield in percentage points
    j = pd.concat([px.rename("r"), dy.rename("dy")], axis=1).dropna()
    if len(j) < 60:
        out["error"] = "insufficient overlap"
        out["errors"] = errs
        return out
    y, x = j["r"].values, j["dy"].values
    X = np.column_stack([np.ones(len(j)), x])
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ coef
    ss_tot = float(((y - y.mean()) ** 2).sum())
    r2 = 1.0 - float((resid ** 2).sum()) / ss_tot if ss_tot > 0 else 0.0
    # r = a + b * Δy_pp ;  Δy_pp = 1 is 100bp; duration D satisfies r ≈ −D * Δy_decimal
    # Δy_decimal = Δy_pp / 100, so b = −D / 100  ⇒  D = −100 b
    emp = -100.0 * float(coef[1])
    out["empirical_duration"] = rnd(emp, 2)
    out["r2"] = rnd(r2, 3)
    out["n_obs"] = int(len(j))
    stated = out.get("stated_duration")
    try:
        stated_f = float(stated) if stated is not None else None
    except (TypeError, ValueError):
        stated_f = None
    out["stated_vs_empirical_gap"] = rnd(stated_f - emp, 2) if stated_f is not None else None
    try:
        import dividend_analysis as da
        div = safe(lambda: da.analyze(ticker), "div", errs)
        if isinstance(div, dict):
            out["ttm_distribution_yield_pct"] = (div.get("dividend") or {}).get("yield_pct")
    except Exception as e:
        errs.append(f"dividend: {e}")
        out["ttm_distribution_yield_pct"] = None
    out["errors"] = errs or None
    return out


def scorecard(countries=None):
    """Promote theses/2026-09-12-BONDS/build_scorecard.py: live FRED + ETF momentum."""
    countries = [c.upper() for c in (countries or list(_COUNTRY))]
    errs = []
    rows = []
    for cc in countries:
        spec = _COUNTRY.get(cc)
        if spec is None:
            errs.append(f"unknown {cc}")
            continue
        y10, d10 = _last(spec["10y"], errs)
        y2, _ = _last(spec["2y"], errs) if spec.get("2y") else (None, None)
        y5, _ = _last(spec["5y"], errs) if spec.get("5y") else (None, None)
        y30, _ = _last(spec["30y"], errs) if spec.get("30y") else (None, None)
        pol, _ = _last(spec["policy"], errs) if spec.get("policy") else (None, None)
        cpi_s = safe(lambda sid=spec["cpi"]: fred(sid, start="2000-01-01"), spec["cpi"], errs)
        real = None
        if y10 is not None and cpi_s is not None and len(cpi_s) > 12:
            yoy = float(cpi_s.iloc[-1] / cpi_s.iloc[-13] - 1.0) * 100 if cpi_s.iloc[-13] else None
            if yoy is not None:
                real = y10 - yoy
        mom = None
        etf_sym = spec.get("etf")
        if etf_sym:
            px = safe(lambda s=etf_sym: yf_history(s, period="2y")["Close"], f"etf_{cc}", errs)
            if px is not None and len(px) > 252:
                mom = rnd(100 * (float(px.iloc[-21]) / float(px.iloc[-252]) - 1.0), 1)
        crv = safe(lambda c=cc: curve(c), f"curve_{cc}", errs)
        cr = None
        if isinstance(crv, dict):
            cr = ((crv.get("carry_rolldown") or {}).get("y10") or {}).get("carry_plus_rolldown_pct")
        rows.append({
            "country": cc, "y10": rnd(y10, 3), "y10_date": d10,
            "y2": rnd(y2, 3), "y5": rnd(y5, 3), "y30": rnd(y30, 3),
            "policy": rnd(pol, 3),
            "y10_minus_policy": rnd(y10 - pol, 3) if (y10 is not None and pol is not None) else None,
            "s2s10": rnd(y10 - y2, 3) if (y10 is not None and y2 is not None) else None,
            "real_proxy": rnd(real, 3),
            "tsmom_12_1_pct": mom,
            "carry_rolldown_10y": cr,
            "etf": etf_sym,
            "resolution": spec["resolution"],
        })
    # term-premium proxy: US ACM via premium(); others = y10 − policy (slope stand-in)
    prem = safe(premium, "premium", errs)
    acm = None
    if isinstance(prem, dict):
        tp = prem.get("acm_term_premium") or {}
        if isinstance(tp, dict):
            acm = tp.get("value")
    for r in rows:
        r["term_premium_proxy"] = acm if r["country"] == "US" else r.get("y10_minus_policy")
    ranked = sorted(rows, key=lambda r: (r["y10"] is not None, r["y10"] or -999), reverse=True)
    return {
        "as_of": str(pd.Timestamp.now().date()),
        "sovereigns": ranked,
        "acm_tp_us": acm,
        "note": ("TR grids from the 2026-09-12 BONDS run used a hard-coded DUR table; "
                 "use bond_tools.py etf / price for live duration. Real proxy = 10y − trailing core CPI."),
        "refs": "promoted from theses/2026-09-12-BONDS/build_scorecard.py",
        "errors": errs,
    }


def size(duration, nav, risk_pct, stop_bp, nav_ccy="GBP"):
    """DV01-based size: notional such that `stop_bp` adverse = `risk_pct`% of NAV.

    Mirrors risk_sizing.size semantics (risk budget → position) in yield space.
    """
    if duration is None:
        return {"error": "duration missing",
                "sizing_artifact_warning": "SIZING ARTIFACT: duration missing — do not size"}
    duration, nav, risk_pct, stop_bp = float(duration), float(nav), float(risk_pct), float(stop_bp)
    risk_amt = nav * (risk_pct / 100.0)
    # loss = notional * duration * (stop_bp / 10000)
    # notional = risk_amt / (duration * stop_bp / 10000)
    denom = duration * (stop_bp / 10000.0)
    notional = risk_amt / denom if denom else None
    pct = 100.0 * notional / nav if (notional and nav) else None
    warn = None
    if pct is not None and pct > 25.0:
        warn = (f"SIZING ARTIFACT (computed weight {pct:.1f}% NAV > 25% sanity ceiling): "
                "DV01 size inverts a small stop — do not read as a position without a cap")
    return {
        "duration": duration, "nav": nav, "nav_ccy": nav_ccy,
        "risk_pct": risk_pct, "stop_bp": stop_bp,
        "risk_amount": rnd(risk_amt, 2),
        "notional": rnd(notional, 2) if notional is not None else None,
        "position_pct_nav": rnd(pct, 2) if pct is not None else None,
        "dv01_of_position": rnd(notional * duration / 10000.0, 2) if notional is not None else None,
        "sizing_artifact_warning": warn,
        "note": "bonds: use this, never risk_sizing.py macro_size (LJPY 268% artifact class)",
    }


def all_bonds(country="US", etf_ticker=None):
    errs = []
    out = {"as_of": str(pd.Timestamp.now().date()), "country": country}
    out["curve"] = safe(lambda: curve(country), "curve", errs)
    out["premium"] = safe(premium, "premium", errs)
    out["scorecard"] = safe(lambda: scorecard(), "scorecard", errs)
    if etf_ticker:
        out["etf"] = safe(lambda: etf(etf_ticker), "etf", errs)
    out["errors"] = errs
    out["refs"] = list(REFS.values())
    return out


def selftest():
    # par 10y 5% semi → YTM = coupon; mod-dur ≈ 7.79
    n, freq, coup, face = 20, 2, 0.05, 100.0
    y = ytm_from_price(100.0, coup, n, freq, face)
    mod = modified_duration(y, coup, n, freq, face, 100.0)
    mac = macaulay_duration(y, coup, n, freq, face, 100.0)
    # annuity identity: flat production unused here
    sz = size(8.5, 100000, 3.0, 50)
    checks = {
        "par_ytm_equals_coupon": abs(y - coup) < 1e-8,
        "mod_dur_near_7.79": abs(mod - 7.79) < 0.05,
        "mac_gt_mod": mac > mod,
        "dv01_positive": dv01(mod, 100.0) > 0,
        "size_notional_positive": sz["notional"] > 0,
        "size_3pct_50bp_8.5dur": abs(sz["position_pct_nav"] - 100 * 0.03 / (8.5 * 0.005)) < 0.05,
    }
    return {"checks": checks, "all_passed": all(checks.values()),
            "ytm": y, "mod_dur": mod, "mac_dur": mac, "size": sz}


def main():
    args = sys.argv[1:]
    if not args:
        raise ValueError(
            "usage: python bond_tools.py price|curve|premium|etf|scorecard|size|all|selftest ...")
    cmd = args[0]
    if cmd == "selftest":
        jprint(selftest()); return
    if cmd == "price":
        coupon = _flag(args, "--coupon")
        maturity = _flag(args, "--maturity")
        if coupon is None or not maturity:
            raise ValueError("price requires --coupon c --maturity YYYY-MM-DD and --price P or --yield Y")
        jprint(price_block(float(coupon), maturity,
                           price=_flag(args, "--price"),
                           ytm=float(_flag(args, "--yield")) / 100 if _flag(args, "--yield") else None,
                           freq=int(_flag(args, "--freq", 2)),
                           settle=_flag(args, "--settle")))
        return
    if cmd == "curve":
        jprint(curve(_flag(args, "--country", "US"))); return
    if cmd == "premium":
        jprint(premium()); return
    if cmd == "etf":
        if len(args) < 2 or args[1].startswith("--"):
            raise ValueError("usage: python bond_tools.py etf TICKER [--rate ^TNX]")
        jprint(etf(args[1], rate=_flag(args, "--rate", "^TNX"))); return
    if cmd == "scorecard":
        cs = _flag(args, "--countries")
        jprint(scorecard(parse_list(cs) if cs else None)); return
    if cmd == "size":
        d, n, r, s = _flag(args, "--duration"), _flag(args, "--nav"), _flag(args, "--risk_pct"), _flag(args, "--stop_bp")
        if None in (d, n, r, s):
            raise ValueError("size requires --duration D --nav N --risk_pct r --stop_bp s")
        jprint(size(float(d), float(n), float(r), float(s),
                    nav_ccy=_flag(args, "--nav_ccy", "GBP")))
        return
    if cmd == "all":
        jprint(all_bonds(country=_flag(args, "--country", "US"),
                         etf_ticker=_flag(args, "--etf")))
        return
    raise ValueError("usage: python bond_tools.py price|curve|premium|etf|scorecard|size|all|selftest ...")


if __name__ == "__main__":
    main_guard(main)
