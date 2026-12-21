#!/usr/bin/env python3
"""Mining & energy-producer valuation: commodity beta, P/NAV, AISC margin, SOTP.

CLI:
  python mining_tools.py beta TICKER --commodity GC=F [--market SPY] [--period 3y]
  python mining_tools.py nav --production P --price X --aisc A --life L [--discount 5] [...]
  python mining_tools.py margin TICKER --aisc X [--commodity gold]
  python mining_tools.py sotp TICKER --segments segments.json
  python mining_tools.py jurisdiction --countries CA,AU,CL,DRC
  python mining_tools.py all TICKER --commodity GC=F [--aisc X]
  python mining_tools.py selftest
"""
import json
import sys

import numpy as np
import pandas as pd

from common import jprint, rnd, main_guard, yf_history, safe, parse_list

REFS = {
    "beta": "Tufano (1998, JF); Blose-Shieh (1995, JFR)",
    "nav": "industry convention: 5% real discount on technical-report cash flows",
    "sotp": "sotp_report.py engine (RIO/AAL promotion)",
    "miners_vs_bullion": "Erb-Harvey (2013, FAJ); Baur-Lucey (2010, Financial Review)",
}

# commodity key → Yahoo future (aligned with commodity_carry.COMMODITIES)
_COMMODITY = {
    "gold": "GC=F", "silver": "SI=F", "copper": "HG=F",
    "wti": "CL=F", "brent": "BZ=F", "natgas": "NG=F",
}
_NO_SPOT = {
    "lithium": "n/a (manual: spodumene/carbonate)",
    "uranium": "n/a (manual: U3O8 spot / term)",
}

# Coarse jurisdiction heuristic — labelled as such; Fraser Institute is the real source.
_JURISDICTION = {
    "CA": ("tier-1", "Canada — generally high Fraser scores; provincial royalty variation"),
    "AU": ("tier-1", "Australia — generally high Fraser scores; state royalty variation"),
    "US": ("tier-1", "USA — generally high Fraser scores; NEPA/permitting lag"),
    "CL": ("tier-2", "Chile — world-class copper jurisdiction; royalty/tax reform risk"),
    "PE": ("tier-2", "Peru — strong resource base; social-licence / permitting friction"),
    "MX": ("tier-2", "Mexico — resource nationalism / concession-risk episodes"),
    "BR": ("tier-2", "Brazil — large-scale; environmental-licensing lag"),
    "ZA": ("tier-3", "South Africa — power, labour, and policy risk"),
    "DRC": ("tier-3", "DRC — resource nationalism, artisanal overlap, security"),
    "RU": ("tier-3", "Russia — sanctions / offtake / title risk"),
    "CN": ("tier-3", "China — offtake concentration; outbound policy risk"),
    "ID": ("tier-2", "Indonesia — export-ban / domestic-processing policy"),
    "MN": ("tier-2", "Mongolia — OT-scale political-risk episodes"),
}


def _flag(args, name, default=None):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args) and not str(args[i + 1]).startswith("--"):
            return args[i + 1]
    return default


def two_factor_beta(stock_rets, comm_rets, mkt_rets):
    """OLS: r = a + b_c r_commodity + b_m r_market. Returns dict or None."""
    j = pd.concat([stock_rets.rename("s"), comm_rets.rename("c"),
                   mkt_rets.rename("m")], axis=1).dropna()
    if len(j) < 60:
        return None
    y = j["s"].values
    X = np.column_stack([np.ones(len(j)), j["c"].values, j["m"].values])
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ coef
    ss_tot = float(((y - y.mean()) ** 2).sum())
    r2 = 1.0 - float((resid ** 2).sum()) / ss_tot if ss_tot > 0 else 0.0
    return {
        "n_obs": int(len(j)),
        "commodity_beta": rnd(float(coef[1]), 3),
        "market_beta": rnd(float(coef[2]), 3),
        "alpha_daily": rnd(float(coef[0]), 5),
        "r2": rnd(r2, 3),
    }


def _split_beta(stock, comm, up=True):
    j = pd.concat([stock.rename("s"), comm.rename("c")], axis=1).dropna()
    mask = j["c"] > 0 if up else j["c"] < 0
    sub = j[mask]
    if len(sub) < 30:
        return None
    X = np.column_stack([np.ones(len(sub)), sub["c"].values])
    coef, *_ = np.linalg.lstsq(X, sub["s"].values, rcond=None)
    return rnd(float(coef[1]), 3)


def mine_nav(production, price, aisc, life, discount=0.05, tax=0.30,
             capex=0.0, shares=None, net_debt=0.0, mcap=None):
    """Mine-level NPV of a flat production × (price−AISC)×(1−tax) annuity at `discount`.

    All physical/cost inputs are manual (NI 43-101 / JORC). `inputs_source` is always
    "manual". Closed form: NPV = CF × (1 − (1+r)^{−T}) / r  with CF annual.
    """
    production, price, aisc, life = float(production), float(price), float(aisc), float(life)
    discount, tax = float(discount), float(tax)
    capex, net_debt = float(capex or 0), float(net_debt or 0)
    cf = production * (price - aisc) * (1.0 - tax)
    if discount == 0:
        npv_ops = cf * life
    else:
        npv_ops = cf * (1.0 - (1.0 + discount) ** (-life)) / discount
    npv = npv_ops - capex - net_debt
    nav_share = (npv / float(shares)) if shares else None
    pnav = (float(mcap) / npv) if (mcap and npv) else None
    grid = {}
    for dp in (-0.20, 0.0, 0.20):
        for da in (-0.20, 0.0, 0.20):
            cf_i = production * (price * (1 + dp) - aisc * (1 + da)) * (1.0 - tax)
            npv_i = (cf_i * life if discount == 0
                     else cf_i * (1.0 - (1.0 + discount) ** (-life)) / discount) - capex - net_debt
            grid[f"px{int(dp*100):+d}_aisc{int(da*100):+d}"] = rnd(npv_i, 2)
    # breakeven price: CF=0 → price = aisc; NPV=0 → solve price
    # NPV = prod*(P-aisc)*(1-tax)*annuity - capex - net_debt = 0
    annuity = life if discount == 0 else (1.0 - (1.0 + discount) ** (-life)) / discount
    be = aisc + (capex + net_debt) / (production * (1.0 - tax) * annuity) if production else None
    return {
        "production": production, "price": price, "aisc": aisc, "life_years": life,
        "discount_pct": rnd(100 * discount, 1), "tax": tax,
        "annual_cf": rnd(cf, 2),
        "npv": rnd(npv, 2),
        "nav_per_share": rnd(nav_share, 4) if nav_share is not None else None,
        "p_nav": rnd(pnav, 3) if pnav is not None else None,
        "breakeven_price": rnd(be, 4) if be is not None else None,
        "sensitivity": grid,
        "inputs_source": "manual",
        "note": "5% is the industry convention; it understates jurisdiction risk (see biases)",
        "refs": REFS["nav"],
    }


def beta(ticker, commodity="GC=F", market="SPY", period="3y"):
    errs = []
    if commodity.lower() in _NO_SPOT:
        return {"ticker": ticker, "commodity": commodity,
                "beta": _NO_SPOT[commodity.lower()]}
    sym = _COMMODITY.get(commodity.lower(), commodity)
    s = yf_history(ticker, period=period)["Close"].pct_change().dropna()
    c = yf_history(sym, period=period)["Close"].pct_change().dropna()
    m = yf_history(market, period=period)["Close"].pct_change().dropna()
    full = two_factor_beta(s, c, m)
    out = {"ticker": ticker, "commodity": sym, "market": market, "period": period,
           "refs": REFS["beta"]}
    if full:
        out.update(full)
    out["up_commodity_beta"] = _split_beta(s, c, up=True)
    out["down_commodity_beta"] = _split_beta(s, c, up=False)
    # rolling 1y commodity beta (univariate, 252d)
    j = pd.concat([s.rename("s"), c.rename("c")], axis=1).dropna()
    if len(j) > 252:
        window = j.tail(252)
        X = np.column_stack([np.ones(len(window)), window["c"].values])
        coef, *_ = np.linalg.lstsq(X, window["s"].values, rcond=None)
        out["rolling_1y_commodity_beta"] = rnd(float(coef[1]), 3)
    up, down = out.get("up_commodity_beta"), out.get("down_commodity_beta")
    if up is not None and down is not None:
        out["optionality_read"] = (
            "more torque on the upside (call-like / unhedged)" if up > down + 0.15 else
            "more torque on the downside (hedged / operational leverage cuts both ways)"
            if down > up + 0.15 else "roughly symmetric commodity beta")
    # implied operating leverage: commodity beta / (if we had margin). Flag as n/a without AISC.
    out["implied_operating_leverage"] = "n/a (pass --aisc via margin for a leverage read)"
    out["errors"] = errs or None
    return out


def margin(ticker, aisc, commodity="gold", reserves=None, production=None):
    errs = []
    key = commodity.lower()
    if key in _NO_SPOT:
        spot, spot_note = None, _NO_SPOT[key]
    else:
        sym = _COMMODITY.get(key, commodity)
        px = safe(lambda: yf_history(sym, period="1mo")["Close"], "spot", errs)
        spot = float(px.iloc[-1]) if px is not None and len(px) else None
        spot_note = None
    aisc = float(aisc)
    mgn = (spot - aisc) if spot is not None else None
    lev = (spot / mgn) if (mgn and mgn != 0) else None
    out = {
        "ticker": ticker, "commodity": key, "aisc": aisc,
        "spot": rnd(spot, 4) if spot is not None else spot_note,
        "aisc_margin": rnd(mgn, 4) if mgn is not None else None,
        "aisc_margin_pct": rnd(100 * mgn / spot, 1) if (mgn is not None and spot) else None,
        "margin_to_price_leverage": rnd(lev, 2) if lev is not None else None,
        "refs": REFS["beta"],
        "errors": errs or None,
    }
    if reserves and production:
        out["reserve_life_years"] = rnd(float(reserves) / float(production), 1)
    else:
        out["reserve_life_years"] = "n/a (pass --reserves and --production)"
    return out


def sotp(ticker, segments_path):
    """Thin CLI over sotp_report.py — do not fork the engine."""
    import sotp_report as S
    with open(segments_path, encoding="utf-8") as fh:
        spec = json.load(fh)
    segs = spec.get("segments") or spec
    net_debt = float(spec.get("net_debt") or 0)
    shares = float(spec.get("shares") or 1)
    spot = spec.get("spot")
    # value_fn: sum(ebitda × multiple) − net_debt, per share
    def value_fn(**kw):
        total = 0.0
        for s in segs:
            e = float(kw.get(f"{s['name']}_ebitda", s["ebitda"]))
            m = float(kw.get(f"{s['name']}_multiple", s["multiple"]))
            total += e * m
        return (total - net_debt) / shares

    scenarios = spec.get("scenarios")
    if not scenarios:
        scenarios = {"Base": {"prob": 1.0, **{f"{s['name']}_ebitda": s["ebitda"]
                                              for s in segs},
                              **{f"{s['name']}_multiple": s["multiple"] for s in segs}}}
    rows, pw = S.evaluate(scenarios, value_fn)
    implied = None
    price_key = spec.get("price_key")
    if price_key and spot is not None:
        lo, hi = float(spec.get("solve_lo", 0.1)), float(spec.get("solve_hi", 10 * float(spot)))
        implied = S.solve_implied(value_fn, pw, price_key, lo, hi,
                                  fixed={k: v for k, v in scenarios.get("Base", {}).items()
                                         if k != "prob"})
    return {
        "ticker": ticker,
        "rows": rows,
        "prob_weighted_value": rnd(pw, 4),
        "implied_commodity_price": rnd(implied, 4) if implied is not None else None,
        "spot": spot,
        "engine": "sotp_report.py",
        "refs": REFS["sotp"],
    }


def jurisdiction(countries):
    rows = []
    for c in countries:
        cc = c.strip().upper()
        tier, note = _JURISDICTION.get(cc, ("n/a", "not in the embedded heuristic table"))
        rows.append({"country": cc, "tier_heuristic": tier, "note": note})
    return {
        "countries": rows,
        "source": "n/a (manual: Fraser Institute Annual Survey of Mining Companies)",
        "note": "embedded tier table is a coarse heuristic, not a substitute for the Survey",
    }


def all_mining(ticker, commodity="GC=F", aisc=None):
    errs = []
    out = {"ticker": ticker, "as_of": str(pd.Timestamp.now().date()),
           "commodity": commodity}
    out["beta"] = safe(lambda: beta(ticker, commodity=commodity), "beta", errs)
    if aisc is not None:
        key = next((k for k, v in _COMMODITY.items() if v == commodity or k == commodity.lower()),
                   commodity)
        out["margin"] = safe(lambda: margin(ticker, aisc, commodity=key), "margin", errs)
    out["jurisdiction"] = {
        "note": "pass --countries to jurisdiction; default not assumed from the ticker"
    }
    out["nav"] = {"note": "nav requires manual NI 43-101/JORC inputs — run mining_tools.py nav ..."}
    out["errors"] = errs
    out["refs"] = list(REFS.values())
    return out


def selftest():
    # flat production annuity: CF=10, r=5%, T=10 → NPV = 10 * (1-1.05^-10)/0.05
    cf, r, t = 10.0, 0.05, 10.0
    closed = cf * (1.0 - (1.0 + r) ** (-t)) / r
    blk = mine_nav(production=10, price=2.0, aisc=1.0, life=10, discount=0.05, tax=0.0)
    # production*(price-aisc)*(1-tax) = 10*1 = 10
    rng = np.random.default_rng(1)
    c = pd.Series(rng.normal(0, 0.01, 400))
    m = pd.Series(rng.normal(0, 0.01, 400))
    s = 1.5 * c + 0.8 * m + rng.normal(0, 0.005, 400)
    b = two_factor_beta(s, c, m)
    checks = {
        "annuity_closed_form": abs(blk["npv"] - round(closed, 2)) < 1e-9,
        "breakeven_equals_aisc_when_no_capex": abs(blk["breakeven_price"] - 1.0) < 1e-6,
        "commodity_beta_near_1.5": b is not None and abs(b["commodity_beta"] - 1.5) < 0.15,
        "market_beta_near_0.8": b is not None and abs(b["market_beta"] - 0.8) < 0.15,
    }
    return {"checks": checks, "all_passed": all(checks.values()),
            "nav": blk, "closed_form": closed, "beta": b}


def main():
    args = sys.argv[1:]
    if not args:
        raise ValueError(
            "usage: python mining_tools.py beta|nav|margin|sotp|jurisdiction|all|selftest ...")
    cmd = args[0]
    if cmd == "selftest":
        jprint(selftest()); return
    if cmd == "beta":
        if len(args) < 2:
            raise ValueError("usage: python mining_tools.py beta TICKER --commodity GC=F [--market SPY] [--period 3y]")
        jprint(beta(args[1], commodity=_flag(args, "--commodity", "GC=F"),
                    market=_flag(args, "--market", "SPY"),
                    period=_flag(args, "--period", "3y")))
        return
    if cmd == "nav":
        need = ("--production", "--price", "--aisc", "--life")
        if any(_flag(args, k) is None for k in need):
            raise ValueError("nav requires --production --price --aisc --life")
        jprint(mine_nav(float(_flag(args, "--production")),
                        float(_flag(args, "--price")),
                        float(_flag(args, "--aisc")),
                        float(_flag(args, "--life")),
                        discount=float(_flag(args, "--discount", 5)) / 100
                        if float(_flag(args, "--discount", 5)) > 1
                        else float(_flag(args, "--discount", 0.05)),
                        tax=float(_flag(args, "--tax", 0.3)),
                        capex=float(_flag(args, "--capex", 0) or 0),
                        shares=float(_flag(args, "--shares")) if _flag(args, "--shares") else None,
                        net_debt=float(_flag(args, "--net-debt", 0) or 0),
                        mcap=float(_flag(args, "--mcap")) if _flag(args, "--mcap") else None))
        return
    if cmd == "margin":
        if len(args) < 2 or _flag(args, "--aisc") is None:
            raise ValueError("usage: python mining_tools.py margin TICKER --aisc X [--commodity gold]")
        jprint(margin(args[1], _flag(args, "--aisc"),
                      commodity=_flag(args, "--commodity", "gold"),
                      reserves=_flag(args, "--reserves"),
                      production=_flag(args, "--production")))
        return
    if cmd == "sotp":
        if len(args) < 2 or _flag(args, "--segments") is None:
            raise ValueError("usage: python mining_tools.py sotp TICKER --segments segments.json")
        jprint(sotp(args[1], _flag(args, "--segments"))); return
    if cmd == "jurisdiction":
        cs = _flag(args, "--countries")
        if not cs:
            raise ValueError("usage: python mining_tools.py jurisdiction --countries CA,AU,CL,DRC")
        jprint(jurisdiction(parse_list(cs))); return
    if cmd == "all":
        if len(args) < 2:
            raise ValueError("usage: python mining_tools.py all TICKER --commodity GC=F [--aisc X]")
        aisc = _flag(args, "--aisc")
        jprint(all_mining(args[1], commodity=_flag(args, "--commodity", "GC=F"),
                          aisc=float(aisc) if aisc is not None else None))
        return
    raise ValueError("usage: python mining_tools.py beta|nav|margin|sotp|jurisdiction|all|selftest ...")


if __name__ == "__main__":
    main_guard(main)
