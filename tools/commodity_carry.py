"""Commodity term-structure / carry signals for macro commodity expressions.

The three legs of the commodity risk premium a macro trader trades (Gorton-Rouwenhorst
2006; Szymanowska-de Roon-Nijman-van den Goorbergh 2014; Fuertes-Miffre-Rallis 2010):

  - ROLL YIELD / curve shape (backwardation = positive carry; contango = negative carry;
    theory of storage: low inventory ⇒ backwardation, Brennan 1958). Needs a second point
    on the futures curve; Yahoo does not serve deferred contracts reliably, so roll yield
    is computed when a deferred symbol is wired (COMMODITY_CURVE_* / DEFERRED map) and
    degrades to an n/a pointer otherwise — the same feed-seam pattern as the premium legs
    in common.py.
  - MOMENTUM (12-1 time-series momentum — Miffre-Rallis 2007; Moskowitz-Ooi-Pedersen 2012):
    always computed from the front future.
  - HEDGING PRESSURE (De Roon-Nijman-Veld 2000): speculator net positioning from
    positioning.cot() — high speculative crowding = a mean-reversion warning.

The Fuertes-Miffre-Rallis double sort (long backwardated winners / short contangoed losers)
is surfaced as basis_momentum_signal when roll yield is available, else momentum-only.

CLI:
  python commodity_carry.py all
  python commodity_carry.py wti|gold|copper|natgas|corn ...
"""
import os
import sys
import numpy as np
import pandas as pd
from common import yf_history, jprint, rnd, safe, main_guard

COMMODITIES = {
    "wti": "CL=F", "brent": "BZ=F", "natgas": "NG=F", "gasoline": "RB=F",
    "gold": "GC=F", "silver": "SI=F", "copper": "HG=F",
    "corn": "ZC=F", "wheat": "ZW=F", "soybean": "ZS=F",
    "coffee": "KC=F",
}
# map to eia_data.py inventory keys (US weekly stocks). Brent has no US stock series of its own:
# US commercial crude is used and labelled as a proxy.
_EIA_MAP = {"wti": "crude", "brent": "crude", "natgas": "natgas", "gasoline": "gasoline"}
# map to positioning.py COT market keys for hedging pressure
_COT_MAP = {"wti": "crude", "natgas": "natgas", "gold": "gold", "silver": "silver",
            "copper": "copper", "corn": "corn", "wheat": "wheat", "coffee": "coffee"}
# Deferred-contract yfinance symbols for the second point on the curve.
# Env COMMODITY_CURVE_<KEY> still overrides (e.g. COMMODITY_CURVE_WTI="CLQ25.NYM").
# Defaults use Yahoo deferred-month symbols (GCZ26.CMX-style); months-to-deferred is
# computed from the contract month so roll_yield_ann_pct is not permanently null.
# If Yahoo rejects a symbol the existing n/a seam still fires.
_MONTH_CODE = {1: "F", 2: "G", 3: "H", 4: "J", 5: "K", 6: "M",
               7: "N", 8: "Q", 9: "U", 10: "V", 11: "X", 12: "Z"}
_DEFERRED_SPEC = {
    "wti": ("CL", "NYM", (6, 12)), "brent": ("BZ", "NYM", (6, 12)),
    "natgas": ("NG", "NYM", (4, 10)), "gasoline": ("RB", "NYM", (4, 10)),
    "gold": ("GC", "CMX", (6, 12)), "silver": ("SI", "CMX", (7, 12)),
    "copper": ("HG", "CMX", (7, 12)),
    "corn": ("ZC", "CBT", (7, 12)), "wheat": ("ZW", "CBT", (7, 12)),
    "soybean": ("ZS", "CBT", (7, 11)),
    "coffee": ("KC", "NYB", (3, 12)),
}
_ETC_MAP = {
    "gold": "SGLN.L", "silver": "SSLN.L", "brent": "BRNT.L",
    "wheat": "WEAT.L", "corn": "CORN.L", "coffee": "COFF.L",
}


def _next_deferred(key, asof=None, min_months=3):
    """Next preferred-month contract ≥ min_months out. Returns (symbol, months) or (None, None)."""
    spec = _DEFERRED_SPEC.get(key)
    if not spec:
        return None, None
    root, exch, months = spec
    asof = asof or pd.Timestamp.now()
    y, m = int(asof.year), int(asof.month)
    for add in range(min_months, 25):
        mm = m + add
        yy = y + (mm - 1) // 12
        mo = ((mm - 1) % 12) + 1
        if mo in months:
            return f"{root}{_MONTH_CODE[mo]}{yy % 100:02d}.{exch}", add
    return None, None


_DEFERRED = {k: _next_deferred(k)[0] for k in COMMODITIES if _next_deferred(k)[0]}


def _trend(px):
    """12-1 TSMOM + multi-lookback trend agreement (−1..+1) from a price series."""
    out = {}
    if len(px) > 252:
        ts = 100.0 * (float(px.iloc[-21]) / float(px.iloc[-252]) - 1.0)
        out["tsmom_12_1_pct"] = rnd(ts, 1)
        out["tsmom_signal"] = "long" if ts > 0 else "short"
    else:
        out["tsmom_12_1_pct"] = None
        out["tsmom_signal"] = "n/a"
    lbs = [l for l in (20, 50, 100, 200) if len(px) > l]
    if lbs:
        last = float(px.iloc[-1])
        frac = np.mean([last > float(px.rolling(l).mean().iloc[-1]) for l in lbs])
        out["trend_agreement"] = rnd(2 * frac - 1, 2)
    return out


def _roll_yield(key, front):
    """Annualized roll yield between front and (wired) deferred contract. Positive =
    backwardation. Returns (roll_pct, curve_state, meta) or (None, note, meta)."""
    defsym = os.environ.get(f"COMMODITY_CURVE_{key.upper()}") or _DEFERRED.get(key)
    meta = {"deferred_symbol": defsym, "months_to_deferred": None}
    if not defsym:
        return None, "n/a (manual — wire deferred contract via COMMODITY_CURVE_%s)" % key.upper(), meta
    _, months = _next_deferred(key)
    if os.environ.get(f"COMMODITY_CURVE_{key.upper()}"):
        months = months or 1  # env-wired: keep the computed month if the key matches, else 1
    months = months or 1
    meta["months_to_deferred"] = months
    deferred = yf_history(defsym, period="1mo")["Close"]
    f, d = float(front.iloc[-1]), float(deferred.iloc[-1])
    if d <= 0:
        return None, "n/a (bad deferred price)", meta
    spacing = months
    if abs(f - d) < 1e-9:
        # The continuous front already rolled to the wired deferred month (seen on KC=F in Nov:
        # Yahoo's front was Mar while the first deferred pick was also Mar), so the gap is 0
        # by construction. Use the next listed contract and annualise over the spacing.
        defsym2, months2 = _next_deferred(key, min_months=months + 1)
        if defsym2:
            deferred = yf_history(defsym2, period="1mo")["Close"]
            d = float(deferred.iloc[-1])
            meta["deferred_symbol"], meta["months_to_deferred"] = defsym2, months2
            spacing = months2 - months
            meta["front_assumed_months"] = months
            meta["roll_spacing_months"] = spacing  # the gap is annualised over this, not months_to_deferred
    gap = (f - d) / d
    roll_ann = 100.0 * gap * (12.0 / spacing)
    return rnd(roll_ann, 1), ("backwardation" if gap > 0 else "contango" if gap < 0 else "flat"), meta


def analyze(key):
    key = key.lower()
    if key not in COMMODITIES:
        return {"commodity": key, "error": f"unknown; known: {', '.join(COMMODITIES)}"}
    errs = []
    sym = COMMODITIES[key]
    out = {"commodity": key, "yf_symbol": sym}
    px = safe(lambda: yf_history(sym, period="2y")["Close"].dropna(), f"px_{key}", errs)
    if px is not None and len(px):
        out["last"] = rnd(float(px.iloc[-1]))
        out.update(_trend(px))
    roll = safe(lambda: _roll_yield(key, px), f"roll_{key}", errs) if px is not None else None
    if roll is not None:
        out["roll_yield_ann_pct"], out["curve_state"], meta = roll
        out["deferred_symbol"] = meta.get("deferred_symbol")
        out["months_to_deferred"] = meta.get("months_to_deferred")
    else:
        out["roll_yield_ann_pct"], out["curve_state"] = None, "n/a"
    # hedging pressure (speculator crowding) from CFTC COT
    cot_key = _COT_MAP.get(key)
    if cot_key:
        try:
            import positioning
            c = safe(lambda: positioning.cot(cot_key), f"cot_{key}", errs)
            if isinstance(c, dict):
                out["hedging_pressure"] = {
                    "speculator_net_pctile": c.get("net_position_pctile"),
                    "speculator_net_z_5y": c.get("net_position_z_5y"),
                    "extreme_flag": c.get("extreme_flag"), "read": c.get("read"),
                }
        except Exception as e:
            errs.append(f"cot_import_{key}: {e}")
    etc = _ETC_MAP.get(key)
    if etc:
        def _etc():
            import fund_tools
            return fund_tools.rollcost(etc, COMMODITIES[key])
        out["etc_basis"] = safe(_etc, f"etc_{key}", errs)
        if out["etc_basis"] is None:
            out["etc_basis"] = "n/a (fund_tools.rollcost failed — see errors)"
    out["inventory_pctile"] = ("n/a (manual — EIA petroleum/natgas stocks or USDA WASDE; "
                               "low inventory ⇒ backwardation, Brennan 1958)")
    eia_key = _EIA_MAP.get(key)
    if eia_key:
        def _inv():
            import eia_data
            return eia_data.inventory(eia_key)
        inv = safe(_inv, f"eia_{key}", errs)
        if isinstance(inv, dict) and inv.get("same_week_pctile") is not None:
            out["inventory_pctile"] = inv["same_week_pctile"]
            out["inventory"] = {k: inv.get(k) for k in (
                "label", "units", "level", "week_ending", "chg_1w", "same_week_5y_avg", "vs_5y_avg_pct",
                "same_week_pctile", "same_week_z", "read", "route", "source_url")}
            if key == "brent":
                out["inventory"]["note"] = "proxy: US commercial crude stocks (no Brent-basin weekly series)"
            cs, ip = out.get("curve_state"), inv["same_week_pctile"]
            if cs in ("backwardation", "contango"):
                agree = (cs == "backwardation" and ip <= 0.4) or (cs == "contango" and ip >= 0.6)
                out["inventory"]["curve_consistency"] = (
                    f"{cs} with inventory at the {ip:.0%} same-week percentile — "
                    + ("consistent with the theory of storage" if agree else
                       "NOT what storage theory predicts; check for a transitory curve dislocation"))
    # Fuertes-Miffre-Rallis double-sort read (needs both curve + momentum)
    ry, ts = out.get("roll_yield_ann_pct"), out.get("tsmom_12_1_pct")
    if isinstance(ry, (int, float)) and isinstance(ts, (int, float)):
        if ry > 0 and ts > 0:
            out["basis_momentum_signal"] = "long (backwardated winner — carry+momentum aligned)"
        elif ry < 0 and ts < 0:
            out["basis_momentum_signal"] = "short (contangoed loser — carry+momentum aligned)"
        else:
            out["basis_momentum_signal"] = "mixed (carry and momentum disagree)"
    elif isinstance(ts, (int, float)):
        out["basis_momentum_signal"] = f"momentum-only ({out.get('tsmom_signal')}); curve feed not wired"
    out["refs"] = ("Gorton-Rouwenhorst 2006; Szymanowska et al 2014; Fuertes-Miffre-Rallis 2010; "
                   "De Roon-Nijman-Veld 2000; Brennan 1958.")
    out["errors"] = errs
    return out


def all_commodities():
    errs = []
    res = {}
    for key in COMMODITIES:
        r = safe(lambda key=key: analyze(key), f"analyze_{key}", errs)
        if r is not None:
            res[key] = r
    return {"as_of": str(pd.Timestamp.now().date()), "commodities": res, "build_errors": errs}


def main():
    args = sys.argv[1:] or ["all"]
    if args[0] == "all":
        jprint(all_commodities())
    elif len(args) == 1:
        jprint(analyze(args[0]))
    else:
        jprint({k: analyze(k) for k in args})


if __name__ == "__main__":
    main_guard(main)
