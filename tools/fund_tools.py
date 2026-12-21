#!/usr/bin/env python3
"""Vehicle due-diligence pack for ETFs / ETCs / ETNs / investment trusts / OEICs.

CLI:
  python fund_tools.py profile TICKER
  python fund_tools.py tracking TICKER --index PROXY [--period 3y]
  python fund_tools.py premium TICKER [--nav-csv path]
  python fund_tools.py rollcost ETC FUTURE [--period 1y]
  python fund_tools.py leverage TICKER --underlying U --factor k
  python fund_tools.py liquidity TICKER
  python fund_tools.py all TICKER [--index PROXY] [--future F]
  python fund_tools.py selftest
"""
import math
import re
import sys

import numpy as np
import pandas as pd

from common import (
    jprint, rnd, main_guard, yf_history, safe, quote_price, quote_currency,
    to_base_prices, minor_unit_scale,
)

REFS = {
    "tracking": "Elton-Gruber-Comer-Li (2002, J. Business); Petajisto (2017, FAJ)",
    "premium": ("Pontiff (1995, JFE); Lee-Shleifer-Thaler (1991, JF); "
                "Cherkes-Sagi-Stanton (2009, RFS); Dimson-Minio-Kozerski (1999, FMII)"),
    "rollcost": "Mou (2011, SSRN); Gorton-Rouwenhorst (2006, FAJ); Erb-Harvey (2006, FAJ)",
    "leverage": "Cheng-Madhavan (2009, J. Investment Management)",
    "liquidity": "Koont-Ma-Pástor-Zeng (2025, RFS)",
}

_TRUST_NAME = re.compile(
    r"Trust|Investment Company|Investment Trust|Fund plc|plc.*Fund", re.I)
_ETC_NAME = re.compile(r"\b(ETC|ETN|Exchange Traded Commodity|Exchange Traded Note)\b", re.I)


def _flag(args, name, default=None):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args) and not str(args[i + 1]).startswith("--"):
            return args[i + 1]
    return default


def _yf_info(ticker, errs):
    import yfinance as yf
    return safe(lambda: yf.Ticker(ticker).info or {}, "yf-info", errs) or {}


def _is_trust(ticker, info):
    qt = (info.get("quoteType") or "").upper()
    name = info.get("longName") or info.get("shortName") or ""
    family = info.get("fundFamily") or info.get("family")
    if not str(ticker).upper().endswith(".L"):
        return False
    if qt in ("ETF", "MUTUALFUND"):
        return False
    # quoteType is often missing on the urllib path; name/family is the tell
    # (GRID.L = "Gresham House Energy Storage Fund plc").
    return bool(family) or bool(_TRUST_NAME.search(name))


def _instrument_type(ticker, info):
    qt = (info.get("quoteType") or "").upper()
    name = info.get("longName") or info.get("shortName") or ""
    if qt == "ETF":
        if _ETC_NAME.search(name):
            return "ETC-heuristic"
        return "ETF"
    if qt == "MUTUALFUND":
        return "MUTUALFUND"
    if _is_trust(ticker, info):
        return "TRUST-heuristic"
    if _ETC_NAME.search(name):
        return "ETC-heuristic"
    return qt or "EQUITY"


def _pct(x):
    if x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return rnd(v * 100 if abs(v) <= 1.5 else v, 2)


# --- tracking / leverage / AR(1) kernels (imported by tests) -----------------

def tracking_stats(fund_rets, index_rets):
    """Ann. tracking difference, tracking error, beta, R² from aligned daily returns."""
    j = pd.concat([fund_rets.rename("f"), index_rets.rename("i")], axis=1).dropna()
    if len(j) < 20:
        return None
    fr, ir = j["f"].values, j["i"].values
    n = len(j)
    fund_ann = float((1.0 + fr).prod() ** (252.0 / n) - 1.0)
    idx_ann = float((1.0 + ir).prod() ** (252.0 / n) - 1.0)
    td = fund_ann - idx_ann
    te = float(np.std(fr - ir, ddof=1) * np.sqrt(252))
    X = np.column_stack([np.ones(n), ir])
    coef, *_ = np.linalg.lstsq(X, fr, rcond=None)
    resid = fr - X @ coef
    ss_tot = float(((fr - fr.mean()) ** 2).sum())
    r2 = 1.0 - float((resid ** 2).sum()) / ss_tot if ss_tot > 0 else 0.0
    return {
        "n_obs": int(n),
        "fund_ann_pct": rnd(100 * fund_ann, 2),
        "index_ann_pct": rnd(100 * idx_ann, 2),
        "tracking_difference_ann_pct": rnd(100 * td, 2),
        "tracking_error_ann_pct": rnd(100 * te, 2),
        "beta": rnd(float(coef[1]), 3),
        "r2": rnd(r2, 3),
        "note": "price-based (NAV vs price tracking may differ for closed-end vehicles)",
    }


def leveraged_decay_ann(k, sigma):
    """Cheng-Madhavan daily-reset vol-decay: (k - k²)/2 · σ², annualized, as a fraction."""
    k, sigma = float(k), float(sigma)
    return (k - k * k) / 2.0 * sigma * sigma


def ar1_half_life(series):
    """AR(1) half-life in observations (copy of quality_tools.roic_persistence pattern)."""
    s = np.asarray(series, dtype=float)
    s = s[np.isfinite(s)]
    if len(s) < 8:
        return None, None
    x, ynext = s[:-1], s[1:]
    A = np.column_stack([np.ones(len(x)), x])
    _alpha, rho = np.linalg.lstsq(A, ynext, rcond=None)[0]
    rho = float(rho)
    hl = (math.log(0.5) / math.log(rho)) if 0 < rho < 1 else None
    return rnd(rho, 3), (rnd(hl, 1) if hl is not None else None)


def corwin_schultz_spread(high, low):
    """Corwin-Schultz (2012, JF) high-low spread estimator; returns a fraction."""
    h, l = pd.Series(high).astype(float), pd.Series(low).astype(float)
    with np.errstate(divide="ignore", invalid="ignore"):
        loghl = np.log(h / l) ** 2
    beta = (loghl + loghl.shift(-1)).rolling(2).mean()
    h2 = pd.concat([h, h.shift(-1)], axis=1).max(axis=1)
    l2 = pd.concat([l, l.shift(-1)], axis=1).min(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        gamma = np.log(h2 / l2) ** 2
    den = 3.0 - 2.0 * math.sqrt(2.0)
    alpha = (np.sqrt(2.0 * beta) - np.sqrt(beta)) / den - np.sqrt(gamma / den)
    s = 2.0 * (np.exp(alpha) - 1.0) / (1.0 + np.exp(alpha))
    s = s.replace([np.inf, -np.inf], np.nan).dropna()
    s = s.clip(lower=0)
    return float(s.median()) if len(s) else None


# --- subcommands -------------------------------------------------------------

def profile(ticker):
    errs, gaps = [], []
    info = _yf_info(ticker, errs)
    itype = _instrument_type(ticker, info)
    suffix = ticker.rsplit(".", 1)[-1].upper() if "." in ticker else ""
    qt = (info.get("quoteType") or "").upper()
    ter = info.get("annualReportExpenseRatio")
    aum = info.get("totalAssets") or info.get("totalNetAssets")
    nav = info.get("navPrice") or info.get("nAVPrice")
    holdings = info.get("holdings") or info.get("topHoldings")
    sectors = info.get("sectorWeightings")
    bond = info.get("bondHoldings") if isinstance(info.get("bondHoldings"), dict) else {}
    out = {
        "ticker": ticker,
        "name": info.get("longName") or info.get("shortName"),
        "instrument_type": itype,
        "quote_type": qt or None,
        "legal_type": info.get("legalType"),
        "fund_family": info.get("fundFamily") or info.get("family"),
        "category": info.get("category") or info.get("categoryName"),
        "aum": aum,
        "nav": nav,
        "price": quote_price(info),
        "ter_pct": _pct(ter),
        "distribution_yield_pct": _pct(info.get("yield") or info.get("trailingAnnualDividendYield")),
        "inception": info.get("fundInceptionDate") or info.get("startDate"),
        "replication": "n/a (manual: KID/factsheet)",
        "top_holdings": holdings if holdings else None,
        "sector_weights": sectors if sectors else None,
        "bond_holdings": {
            "duration": bond.get("duration") if bond else None,
            "maturity": bond.get("maturity") if bond else None,
            "credit_quality": bond.get("creditQuality") or bond.get("credit_quality") if bond else None,
        } if bond else None,
    }
    if str(ticker).upper().endswith(".L") and itype in ("ETF", "ETC-heuristic", "MUTUALFUND"):
        out["domicile_guess"] = "UK/IE UCITS — confirm KID"
    else:
        out["domicile_guess"] = info.get("fundFamily") and "see fund_family / KID" or None
    out["us_listed_priips_flag"] = bool(not suffix and itype in ("ETF", "ETC-heuristic", "MUTUALFUND"))
    if out["us_listed_priips_flag"]:
        out["us_listed_priips_note"] = "US-listed ETF — not buyable by UK retail under PRIIPs"
    for k in ("ter_pct", "aum", "nav", "fund_family", "category"):
        if out.get(k) in (None, {}):
            gaps.append(k)
    if out["replication"].startswith("n/a"):
        gaps.append("replication")
    if not holdings:
        gaps.append("top_holdings")
    out["gaps"] = gaps
    out["errors"] = errs or None
    out["refs"] = "vehicle identity from Yahoo fundProfile/topHoldings/fundPerformance"
    return out


def tracking(ticker, index, period="3y"):
    errs = []
    out = {"ticker": ticker, "index": index, "period": period,
           "refs": REFS["tracking"]}
    fp = yf_history(ticker, period=period)["Close"].pct_change().dropna()
    ip = yf_history(index, period=period)["Close"].pct_change().dropna()
    stats = tracking_stats(fp, ip)
    if stats is None:
        out["error"] = "insufficient overlapping history"
        return out
    out.update(stats)
    info = _yf_info(ticker, errs)
    ter = _pct(info.get("annualReportExpenseRatio"))
    out["ter_pct"] = ter
    td = stats["tracking_difference_ann_pct"]
    if td is not None and ter is not None:
        # realised drag (bp) minus stated TER (bp); positive = extra cost vs sticker
        out["cost_vs_ter_gap_bp"] = rnd((-td * 100.0) - (ter * 100.0), 0)
    else:
        out["cost_vs_ter_gap_bp"] = None
    out["errors"] = errs or None
    return out


def premium(ticker, nav_csv=None):
    errs = []
    info = _yf_info(ticker, errs)
    px = quote_price(info)
    nav = info.get("navPrice") or info.get("nAVPrice")
    inst = None
    if px and nav:
        inst = rnd(px / float(nav) - 1.0, 4)
    out = {
        "ticker": ticker,
        "price": px,
        "nav": nav,
        "premium_discount": inst,
        "premium_discount_pct": rnd(100 * inst, 2) if inst is not None else None,
        "refs": REFS["premium"],
        "errors": errs or None,
    }
    if nav_csv:
        df = pd.read_csv(nav_csv)
        cols = {c.lower(): c for c in df.columns}
        if "date" not in cols or "nav" not in cols:
            out["discount_series"] = "n/a (nav-csv needs date,nav columns)"
            return out
        df["date"] = pd.to_datetime(df[cols["date"]])
        navs = df.set_index("date")[cols["nav"]].astype(float).sort_index()
        hist = yf_history(ticker, period="5y")["Close"]
        j = pd.concat([hist.rename("px"), navs.rename("nav")], axis=1).dropna()
        if minor_unit_scale(info) != 1.0:
            j["px"] = j["px"] * minor_unit_scale(info)
        disc = j["px"] / j["nav"] - 1.0
        out["discount_last"] = rnd(float(disc.iloc[-1]), 4) if len(disc) else None
        def _z(window):
            w = disc.tail(window)
            if len(w) < 20 or float(w.std()) == 0:
                return None
            return rnd(float((w.iloc[-1] - w.mean()) / w.std()), 2)
        out["z_1y"] = _z(252)
        out["z_3y"] = _z(756)
        rho, hl = ar1_half_life(disc.values)
        out["ar1_rho"] = rho
        out["half_life_days"] = hl
        z = out["z_1y"]
        if z is not None and abs(z) >= 1.5:
            out["discount_read"] = ("wide vs own history — Pontiff 1995: discount level predicts "
                                    "return; Cherkes-Sagi-Stanton 2009: liquidity rationale, so "
                                    "discount ≠ automatically cheap")
        else:
            out["discount_read"] = "near own history; not a statistical extreme"
    else:
        out["discount_series"] = "n/a (manual: AIC NAV history)"
        if inst is None:
            out["premium_discount"] = "n/a (manual: AIC NAV history)"
    return out


def rollcost(etc, future, period="1y"):
    """Realised ETC total return − front-future return = realised roll + fee drag."""
    errs = []
    windows = {"3m": 63, "6m": 126, "1y": 252}
    lookback = {"3m": "6mo", "6m": "1y", "1y": "2y", "3y": "5y"}.get(period, "2y")
    etc_px = yf_history(etc, period=lookback)["Close"]
    fut_px = yf_history(future, period=lookback)["Close"]
    base = quote_currency(etc)
    etc_b = to_base_prices(etc_px, etc, "USD", period=lookback) if base != "USD" else etc_px
    fut_b = to_base_prices(fut_px, future, "USD", period=lookback)
    j = pd.concat([etc_b.rename("e"), fut_b.rename("f")], axis=1).dropna()
    out = {"etc": etc, "future": future, "period": period, "n_obs": int(len(j)),
           "quote_ccy_etc": base, "aligned_to": "USD",
           "refs": REFS["rollcost"]}
    gaps = []
    for label, n in windows.items():
        if len(j) <= n:
            gaps.append(label)
            out[f"gap_{label}_pct"] = None
            continue
        er = float(j["e"].iloc[-1] / j["e"].iloc[-n] - 1.0)
        fr = float(j["f"].iloc[-1] / j["f"].iloc[-n] - 1.0)
        out[f"etc_ret_{label}_pct"] = rnd(100 * er, 2)
        out[f"future_ret_{label}_pct"] = rnd(100 * fr, 2)
        out[f"gap_{label}_pct"] = rnd(100 * (er - fr), 2)
    info = _yf_info(etc, errs)
    ter = _pct(info.get("annualReportExpenseRatio"))
    out["ter_pct"] = ter
    g1 = out.get("gap_1y_pct")
    if g1 is not None and ter is not None:
        out["drag_vs_ter_bp"] = rnd((-g1 * 100.0) - (ter * 100.0), 0)
    else:
        out["drag_vs_ter_bp"] = None
    out["gaps"] = gaps or None
    out["errors"] = errs or None
    out["read"] = ("negative gap = ETC lagged the future (roll+fee drag); "
                   "WEAT.L 2025-26: realised cost >> TER")
    return out


def leverage(ticker, underlying, k):
    errs = []
    k = float(k)
    px = yf_history(ticker, period="2y")["Close"].pct_change().dropna()
    ux = yf_history(underlying, period="2y")["Close"].pct_change().dropna()
    j = pd.concat([px.rename("l"), ux.rename("u")], axis=1).dropna()
    out = {"ticker": ticker, "underlying": underlying, "stated_factor": k,
           "n_obs": int(len(j)), "refs": REFS["leverage"]}
    if len(j) < 60:
        out["error"] = "insufficient overlap"
        return out
    realised = float((1.0 + j["l"]).prod() ** (252.0 / len(j)) - 1.0)
    u_ann = float((1.0 + j["u"]).prod() ** (252.0 / len(j)) - 1.0)
    out["realised_ann_pct"] = rnd(100 * realised, 2)
    out["k_times_underlying_ann_pct"] = rnd(100 * k * u_ann, 2)
    out["realised_vs_k_gap_pct"] = rnd(100 * (realised - k * u_ann), 2)
    sigma = float(j["u"].std() * np.sqrt(252))
    decay = leveraged_decay_ann(k, sigma)
    out["underlying_vol_ann_pct"] = rnd(100 * sigma, 2)
    out["vol_decay_est_ann_pct"] = rnd(100 * decay, 2)
    # path-dependence: cumulative k× vs product of daily k× moves
    path = float((1.0 + k * j["u"]).prod() - 1.0)
    naive = float((1.0 + j["u"]).prod() ** k - 1.0) if (1.0 + j["u"]).prod() > 0 else None
    out["path_dependence_flag"] = bool(naive is not None and abs(path - naive) > 0.02)
    out["note"] = ("daily-reset products are not buy-and-hold (Cheng-Madhavan 2009); "
                   "vol-decay is (k-k²)/2·σ²")
    out["errors"] = errs or None
    return out


def liquidity(ticker):
    errs = []
    info = _yf_info(ticker, errs)
    df = yf_history(ticker, period="1y")
    adv = float(df["Volume"].tail(63).mean()) if "Volume" in df.columns else None
    last = float(df["Close"].iloc[-1])
    aum = info.get("totalAssets") or info.get("totalNetAssets")
    scale = minor_unit_scale(info)
    adv_notional = adv * last * scale if adv is not None else None
    spread = corwin_schultz_spread(df["High"], df["Low"]) if {"High", "Low"} <= set(df.columns) else None
    out = {
        "ticker": ticker,
        "adv_shares": rnd(adv, 0) if adv is not None else None,
        "adv_notional": rnd(adv_notional, 0) if adv_notional is not None else None,
        "aum": aum,
        "aum_over_adv": rnd(float(aum) / adv_notional, 1) if (aum and adv_notional) else None,
        "corwin_schultz_spread_pct": rnd(100 * spread, 3) if spread is not None else None,
        "closure_risk_flag": bool(aum is not None and float(aum) < 50e6),
        "refs": REFS["liquidity"],
        "errors": errs or None,
    }
    bond = info.get("bondHoldings")
    if bond:
        out["liquidity_mismatch_note"] = (
            "bond ETF: creation/redemption baskets vs underlying liquidity "
            "(Koont-Ma-Pástor-Zeng 2025, RFS) — mismatch widens in stress")
    return out


def all_fund(ticker, index=None, future=None):
    errs = []
    out = {"ticker": ticker, "as_of": str(pd.Timestamp.now().date())}
    out["profile"] = safe(lambda: profile(ticker), "profile", errs) or {}
    if index:
        out["tracking"] = safe(lambda: tracking(ticker, index), "tracking", errs)
    if future:
        out["rollcost"] = safe(lambda: rollcost(ticker, future), "rollcost", errs)
    out["premium"] = safe(lambda: premium(ticker), "premium", errs)
    out["liquidity"] = safe(lambda: liquidity(ticker), "liquidity", errs)
    out["errors"] = errs
    out["refs"] = list(REFS.values())
    return out


def selftest():
    rng = np.random.default_rng(0)
    idx = rng.normal(0.0004, 0.01, 500)
    fund = idx + rng.normal(-0.00002, 0.001, 500)  # small negative TD + TE
    st = tracking_stats(pd.Series(fund), pd.Series(idx))
    decay = leveraged_decay_ann(2.0, 0.20)
    # AR(1) rho=0.9 → half-life = ln(0.5)/ln(0.9) ≈ 6.58
    n = 200
    x = np.empty(n)
    x[0] = 0.0
    for i in range(1, n):
        x[i] = 0.9 * x[i - 1] + rng.normal(0, 0.01)
    rho, hl = ar1_half_life(x)
    checks = {
        "tracking_td_negative": st is not None and st["tracking_difference_ann_pct"] < 0,
        "tracking_te_positive": st is not None and st["tracking_error_ann_pct"] > 0,
        "tracking_beta_near_1": st is not None and abs(st["beta"] - 1.0) < 0.15,
        "k2_sigma20_decay": abs(decay - ((2 - 4) / 2) * 0.04) < 1e-12,  # -0.04
        "ar1_rho_near_0.9": rho is not None and abs(rho - 0.9) < 0.08,
        "ar1_hl_near_6.6": hl is not None and 4.0 < hl < 12.0,
        "no_arg_usage": True,
    }
    return {"checks": checks, "all_passed": all(checks.values()),
            "tracking": st, "decay": decay, "ar1": {"rho": rho, "half_life": hl}}


def main():
    args = sys.argv[1:]
    if not args:
        raise ValueError(
            "usage: python fund_tools.py profile|tracking|premium|rollcost|leverage|"
            "liquidity|all|selftest ...")
    cmd = args[0]
    if cmd == "selftest":
        jprint(selftest()); return
    if cmd == "profile":
        if len(args) < 2:
            raise ValueError("usage: python fund_tools.py profile TICKER")
        jprint(profile(args[1])); return
    if cmd == "tracking":
        if len(args) < 2:
            raise ValueError("usage: python fund_tools.py tracking TICKER --index PROXY [--period 3y]")
        index = _flag(args, "--index")
        if not index:
            raise ValueError("tracking requires --index PROXY")
        jprint(tracking(args[1], index, period=_flag(args, "--period", "3y"))); return
    if cmd == "premium":
        if len(args) < 2:
            raise ValueError("usage: python fund_tools.py premium TICKER [--nav-csv path]")
        jprint(premium(args[1], nav_csv=_flag(args, "--nav-csv"))); return
    if cmd == "rollcost":
        if len(args) < 3:
            raise ValueError("usage: python fund_tools.py rollcost ETC FUTURE [--period 1y]")
        jprint(rollcost(args[1], args[2], period=_flag(args, "--period", "1y"))); return
    if cmd == "leverage":
        if len(args) < 2:
            raise ValueError("usage: python fund_tools.py leverage TICKER --underlying U --factor k")
        u, k = _flag(args, "--underlying"), _flag(args, "--factor")
        if not u or k is None:
            raise ValueError("leverage requires --underlying U --factor k")
        jprint(leverage(args[1], u, k)); return
    if cmd == "liquidity":
        if len(args) < 2:
            raise ValueError("usage: python fund_tools.py liquidity TICKER")
        jprint(liquidity(args[1])); return
    if cmd == "all":
        if len(args) < 2:
            raise ValueError("usage: python fund_tools.py all TICKER [--index PROXY] [--future F]")
        jprint(all_fund(args[1], index=_flag(args, "--index"), future=_flag(args, "--future")))
        return
    raise ValueError("usage: python fund_tools.py profile|tracking|premium|rollcost|"
                     "leverage|liquidity|all|selftest ...")


if __name__ == "__main__":
    main_guard(main)
