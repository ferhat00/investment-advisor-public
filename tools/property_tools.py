#!/usr/bin/env python3
"""REIT / listed-property / infrastructure: FFO/AFFO, cap-rate NAV, leverage, trusts.

CLI:
  python property_tools.py ffo TICKER
  python property_tools.py nav TICKER [--noi X] [--cap-rate Y]
  python property_tools.py leverage TICKER
  python property_tools.py trust TICKER [--nav-csv path]
  python property_tools.py all TICKER [--cap-rate Y]
  python property_tools.py selftest
"""
import sys

import pandas as pd
import yfinance as yf

from common import (
    jprint, rnd, main_guard, safe, stmt_val, yf_statements, quote_price, fred,
)

REFS = {
    "nav": ("Clayton-Ling-Naranjo (2009, JREFE); Ling-Naranjo-Scheick (2014, Real Estate Economics); "
            "Plazzi-Torous-Valkanov (2010, RFS)"),
    "trust": "Jegadeesh-Kräussl-Pollet (2015, RFS); Andonov-Kräussl-Rauh (2021, RFS)",
}

_NI = ["Net Income", "Net Income Common Stockholders"]
_DA = ["Reconciled Depreciation", "Depreciation And Amortization",
       "Depreciation Depletion And Amortization"]
_GAINS = ["Gain On Sale Of Security", "Gain On Sale Of Business",
          "Gain On Sale Of PPE", "Gain Loss On Sale Of Assets"]
_EBITDA = ["EBITDA", "Normalized EBITDA"]
_CAPEX = ["Capital Expenditure", "Purchase Of PPE", "Net PPE Purchase And Sale"]
_INT = ["Interest Expense"]


def _flag(args, name, default=None):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args) and not str(args[i + 1]).startswith("--"):
            return args[i + 1]
    return default


def _info(ticker, errs):
    return safe(lambda: yf.Ticker(ticker).info or {}, "yf-info", errs) or {}


def cap_rate_nav(noi, cap_rate, mcap=None, net_debt=0.0):
    """NAV = NOI / cap_rate; P/NAV given mcap. Pure kernel for tests."""
    noi, cap_rate = float(noi), float(cap_rate)
    if cap_rate <= 0:
        raise ValueError("cap_rate must be positive")
    nav = noi / cap_rate
    ev = (float(mcap) + float(net_debt or 0)) if mcap is not None else None
    return {
        "noi": noi,
        "cap_rate": cap_rate,
        "nav": nav,
        "p_nav": (float(mcap) / nav) if (mcap and nav) else None,
        "implied_cap_rate": (noi / ev) if (ev and ev > 0) else None,
    }


def ffo(ticker):
    errs, gaps = [], []
    inc, _bal, cf = yf_statements(ticker)
    info = _info(ticker, errs)
    ni = stmt_val(inc, _NI)
    da = stmt_val(inc, _DA) or stmt_val(cf, _DA)
    gains = stmt_val(inc, _GAINS) or 0.0
    capex = stmt_val(cf, _CAPEX)
    ffo_v = None
    if ni is not None and da is not None:
        ffo_v = ni + abs(da) - (gains or 0.0)
    else:
        gaps.append("ffo: NI or D&A missing")
    maint = abs(capex) if capex is not None else None
    affo = (ffo_v - maint) if (ffo_v is not None and maint is not None) else None
    if maint is None:
        gaps.append("affo: capex missing — maintenance-capex proxy flagged")
    px = quote_price(info)
    shares = info.get("sharesOutstanding")
    mcap = info.get("marketCap")
    ffo_ps = (ffo_v / shares) if (ffo_v is not None and shares) else None
    affo_ps = (affo / shares) if (affo is not None and shares) else None
    # FFO trend (up to 4y)
    trend = []
    for i in range(4):
        ni_i = stmt_val(inc, _NI, i)
        da_i = stmt_val(inc, _DA, i) or stmt_val(cf, _DA, i)
        g_i = stmt_val(inc, _GAINS, i) or 0.0
        if ni_i is not None and da_i is not None:
            trend.append(rnd(ni_i + abs(da_i) - g_i, 0))
        else:
            trend.append(None)
    div_ps = info.get("dividendRate") or info.get("trailingAnnualDividendRate")
    payout_affo = None
    if affo_ps and div_ps:
        payout_affo = rnd(float(div_ps) / affo_ps, 2)
    elif affo and info.get("dividendRate") and shares:
        payout_affo = rnd((float(info["dividendRate"]) * shares) / affo, 2)
    return {
        "ticker": ticker,
        "ni": rnd(ni, 0),
        "da": rnd(abs(da), 0) if da is not None else None,
        "gains_on_sale": rnd(gains, 0) if gains else 0.0,
        "ffo_proxy": rnd(ffo_v, 0) if ffo_v is not None else None,
        "maintenance_capex_proxy": rnd(maint, 0) if maint is not None else None,
        "maintenance_capex_flagged": True,
        "affo_proxy": rnd(affo, 0) if affo is not None else None,
        "ffo_per_share": rnd(ffo_ps, 3) if ffo_ps is not None else None,
        "affo_per_share": rnd(affo_ps, 3) if affo_ps is not None else None,
        "p_ffo": rnd(px / ffo_ps, 2) if (px and ffo_ps) else None,
        "p_affo": rnd(px / affo_ps, 2) if (px and affo_ps) else None,
        "payout_vs_affo": payout_affo,
        "ffo_trend": trend,
        "price": px, "mcap": mcap,
        "gaps": gaps,
        "errors": errs or None,
        "note": "FFO proxy = NI + D&A − gains on sale; AFFO − capex (flagged as maintenance proxy)",
    }


def nav(ticker, noi=None, cap_rate=None):
    errs, gaps = [], []
    info = _info(ticker, errs)
    inc, bal, _cf = yf_statements(ticker)
    ebitda = info.get("ebitda") or stmt_val(inc, _EBITDA)
    noi_v = float(noi) if noi is not None else ebitda
    if noi_v is None:
        gaps.append("noi: EBITDA missing — pass --noi")
    mcap = info.get("marketCap")
    debt = info.get("totalDebt") or 0
    cash = info.get("totalCash") or 0
    net_debt = (debt or 0) - (cash or 0)
    ev = (mcap + net_debt) if mcap is not None else None
    implied = (noi_v / ev) if (noi_v and ev and ev > 0) else None
    dgs10, d10 = None, None
    s = safe(lambda: fred("DGS10", start="2020-01-01"), "DGS10", errs)
    if s is not None and len(s):
        dgs10, d10 = float(s.iloc[-1]) / 100.0, str(s.index[-1].date())
    user_cr = float(cap_rate) if cap_rate is not None else None
    if user_cr is not None and user_cr > 1:
        user_cr = user_cr / 100.0
    nav_v = (noi_v / user_cr) if (noi_v and user_cr) else None
    pnav = (mcap / nav_v) if (mcap and nav_v) else None
    spread = (implied - dgs10) if (implied is not None and dgs10 is not None) else None
    sens = {}
    if noi_v and user_cr:
        for bp in (-50, 0, 50):
            cr = user_cr + bp / 10000.0
            if cr > 0:
                nv = noi_v / cr
                sens[f"{bp:+d}bp"] = {
                    "cap_rate_pct": rnd(100 * cr, 2),
                    "nav": rnd(nv, 0),
                    "p_nav": rnd(mcap / nv, 3) if mcap else None,
                }
    return {
        "ticker": ticker,
        "noi_proxy": rnd(noi_v, 0) if noi_v is not None else None,
        "noi_source": "user" if noi is not None else "EBITDA proxy",
        "ev": rnd(ev, 0) if ev is not None else None,
        "implied_cap_rate_pct": rnd(100 * implied, 2) if implied is not None else None,
        "user_cap_rate_pct": rnd(100 * user_cr, 2) if user_cr is not None else None,
        "nav_at_user_cap": rnd(nav_v, 0) if nav_v is not None else None,
        "p_nav": rnd(pnav, 3) if pnav is not None else None,
        "dgs10_pct": rnd(100 * dgs10, 3) if dgs10 is not None else None,
        "dgs10_date": d10,
        "cap_rate_spread_vs_dgs10_bp": rnd(10000 * spread, 0) if spread is not None else None,
        "sensitivity_50bp": sens or None,
        "gaps": gaps,
        "errors": errs or None,
        "refs": REFS["nav"],
        "note": ("implied cap = NOI/EV; sentiment-driven NAV premia mean-revert, "
                 "fundamentals-driven ones don't (Ling-Naranjo-Scheick 2014)"),
    }


def leverage(ticker):
    errs = []
    try:
        import credit_tools
        raw = safe(lambda: credit_tools.credit_profile(ticker), "credit", errs) or {}
    except Exception as e:
        raw, errs = {}, [f"credit_import: {e}"]
    info = _info(ticker, errs)
    mcap = info.get("marketCap")
    net_debt = raw.get("net_debt")
    ev = (mcap + net_debt) if (mcap is not None and net_debt is not None) else None
    ltv = (net_debt / ev) if (ev and ev > 0) else None
    ebitda = raw.get("ebitda_ttm") or info.get("ebitda")
    inc, _bal, _cf = yf_statements(ticker)
    ebit = stmt_val(inc, ["EBIT", "Operating Income"])
    interest = stmt_val(inc, _INT)
    icr = (ebit / abs(interest)) if (ebit and interest) else raw.get("interest_coverage_ebit")
    # cap-rate duration ≈ 1 / cap_rate; use implied if we can
    ebitda_v = ebitda
    implied_cr = (ebitda_v / ev) if (ebitda_v and ev and ev > 0) else None
    cap_dur = (1.0 / implied_cr) if implied_cr else None
    return {
        "ticker": ticker,
        "net_debt": net_debt,
        "ev": rnd(ev, 0) if ev is not None else None,
        "ltv_proxy": rnd(ltv, 3) if ltv is not None else None,
        "net_debt_ebitda": raw.get("net_debt_ebitda"),
        "interest_cover": rnd(icr, 2) if icr is not None else None,
        "cap_rate_duration": rnd(cap_dur, 2) if cap_dur is not None else None,
        "debt_wall": "n/a (manual: filings)",
        "altman_z_disapplied": True,
        "altman_z_raw_not_used": raw.get("altman_z"),
        "errors": errs or None,
        "note": "Altman Z disapplied for REITs; raw leverage/coverage only (credit_tools)",
    }


def trust(ticker, nav_csv=None):
    errs = []
    try:
        import fund_tools
        prem = safe(lambda: fund_tools.premium(ticker, nav_csv=nav_csv), "premium", errs)
    except Exception as e:
        prem, errs = {"error": str(e)}, errs + [f"fund_tools: {e}"]
    lev = safe(lambda: leverage(ticker), "leverage", errs)
    return {
        "ticker": ticker,
        "premium": prem,
        "ltv": (lev or {}).get("ltv_proxy"),
        "leverage": lev,
        "refs": REFS["trust"],
        "errors": errs or None,
        "note": ("UK property/infra/listed-PE trusts: discount + LTV. "
                 "Listed PE: Jegadeesh-Kräussl-Pollet 2015 (implied betas ~0.7–1.1, alpha modest); "
                 "listed infra: Andonov-Kräussl-Rauh 2021"),
    }


def all_property(ticker, cap_rate=None):
    errs = []
    out = {"ticker": ticker, "as_of": str(pd.Timestamp.now().date())}
    out["ffo"] = safe(lambda: ffo(ticker), "ffo", errs)
    out["nav"] = safe(lambda: nav(ticker, cap_rate=cap_rate), "nav", errs)
    out["leverage"] = safe(lambda: leverage(ticker), "leverage", errs)
    out["errors"] = errs
    out["refs"] = list(REFS.values())
    return out


def selftest():
    blk = cap_rate_nav(noi=100.0, cap_rate=0.05, mcap=1800.0, net_debt=200.0)
    checks = {
        "nav_equals_noi_over_cap": abs(blk["nav"] - 2000.0) < 1e-9,
        "implied_cap_equals_noi_over_ev": abs(blk["implied_cap_rate"] - 100.0 / 2000.0) < 1e-12,
        "p_nav": abs(blk["p_nav"] - 1800.0 / 2000.0) < 1e-12,
    }
    return {"checks": checks, "all_passed": all(checks.values()), "block": blk}


def main():
    args = sys.argv[1:]
    if not args:
        raise ValueError("usage: python property_tools.py ffo|nav|leverage|trust|all|selftest ...")
    cmd = args[0]
    if cmd == "selftest":
        jprint(selftest()); return
    if cmd == "ffo":
        if len(args) < 2:
            raise ValueError("usage: python property_tools.py ffo TICKER")
        jprint(ffo(args[1])); return
    if cmd == "nav":
        if len(args) < 2:
            raise ValueError("usage: python property_tools.py nav TICKER [--noi X] [--cap-rate Y]")
        noi = _flag(args, "--noi")
        cr = _flag(args, "--cap-rate")
        jprint(nav(args[1],
                   noi=float(noi) if noi is not None else None,
                   cap_rate=float(cr) if cr is not None else None))
        return
    if cmd == "leverage":
        if len(args) < 2:
            raise ValueError("usage: python property_tools.py leverage TICKER")
        jprint(leverage(args[1])); return
    if cmd == "trust":
        if len(args) < 2:
            raise ValueError("usage: python property_tools.py trust TICKER [--nav-csv path]")
        jprint(trust(args[1], nav_csv=_flag(args, "--nav-csv"))); return
    if cmd == "all":
        if len(args) < 2:
            raise ValueError("usage: python property_tools.py all TICKER [--cap-rate Y]")
        cr = _flag(args, "--cap-rate")
        jprint(all_property(args[1], cap_rate=float(cr) if cr is not None else None))
        return
    raise ValueError("usage: python property_tools.py ffo|nav|leverage|trust|all|selftest ...")


if __name__ == "__main__":
    main_guard(main)
