"""Realized trading statistics from IBKR trade history (get_account_trades JSON).

Input: file containing {"trades":[...]} — the raw MCP connector response.
Handles multi-fill orders (aggregates by order_id), filters FX-conversion noise.
IBKR supplies realized_pnl on closing fills. A fill it priced at the average cost of the shares held, not on the
oldest ones, counts at the result on the oldest shares (tools/lot_pricing.py); that needs the buys behind it in the
file, and without them IBKR's figure stands.
P&L is booked in each listing's native currency; aggregates convert to GBP (ISA base)
at CURRENT spot — an approximation, flagged in output.

CLI:
  python3 tools/trade_stats.py summary <trades.json>
  python3 tools/trade_stats.py symbol  <trades.json> NVDA
  python3 tools/trade_stats.py merge   out.json in1.json in2.json ...   (dedupe by trade_id)
  python3 tools/trade_stats.py ledger  <trades.json> [--nav 90000]      turnover + cost ledger by year

`ledger` answers "what does the trading itself cost?": per calendar year, value bought and sold,
turnover against NAV, commissions as charged, FX-conversion cost, an upper-bound stamp-duty
estimate on GBP share purchases (fills on an ETF venue are exempted), an upper-bound estimate of
the statutory transaction taxes outside the UK (config/costs.json transaction_tax, by venue suffix
and BUY/SELL leg: Hong Kong, France, Italy, Spain, Ireland, the US SEC fee; an ETF or exempt issuer
cannot be told from the fill, so it is an upper bound; UK stamp is not counted twice), and a spread
estimate from config/costs.json. Active retail books mostly lose to their own costs and
turnover, so this sits beside the scorecard, not in a footnote.
"""
import sys, json
from collections import defaultdict
from datetime import datetime
import lot_pricing
import perf_store
from common import (jprint, rnd, main_guard, fx_rate, load_config_json, transaction_tax_rate, venue_suffix,
                    yahoo_symbol)

def load(path):
    with open(path) as f:
        data = json.load(f)
    return data["trades"] if isinstance(data, dict) else data

def merge(out, paths):
    seen, trades = set(), []
    for p in paths:
        for t in load(p):
            if t["trade_id"] not in seen:
                seen.add(t["trade_id"]); trades.append(t)
    trades.sort(key=lambda t: t["trade_time"])
    with open(out, "w") as f:
        json.dump({"trades": trades}, f)
    jprint({"wrote": [out]})

def _oldest_lot_pnl(stk):
    """lot_pricing.oldest_lot_pnl for the connector's fills, which carry no transfer tax: it is worked out here as
    trades.csv records it."""
    costs = load_config_json("costs.json")
    return lot_pricing.oldest_lot_pnl(
        [t if "transfer_tax" in t or t.get("net_amount") is None
         else {**t, "transfer_tax": perf_store.transfer_tax(t, costs)} for t in stk], costs=costs)

def _orders(trades):
    """Aggregate fills into orders; keep stock (STK) only, FX noted separately."""
    stk = [t for t in trades if t.get("sec_type") == "STK"]
    oldest = _oldest_lot_pnl(stk)
    by_order = defaultdict(list)
    for t in stk:
        by_order[t["order_id"]].append(t)
    orders = []
    for oid, fills in by_order.items():
        size = sum(f["size"] for f in fills)
        val = sum(f["size"] * f["price"] for f in fills)
        orders.append({
            "order_id": oid, "symbol": fills[0]["symbol"],
            "name": fills[0].get("company_name"), "currency": fills[0].get("currency"),
            "side": fills[0]["side"], "size": size,
            "avg_price": val / size if size else None, "value": rnd(val, 0),
            # LSE fills quote `price` in PENCE while net_amount is in pounds, so size x price
            # overstates a UK order 100-fold. net_value is the cash that actually moved.
            "net_value": (sum(abs(f["net_amount"]) for f in fills)
                          if all(f.get("net_amount") is not None for f in fills) else val),
            "exchange": fills[0].get("exchange"),
            "commission": rnd(sum(f.get("commission", 0) for f in fills), 2),
            "realized_pnl": rnd(sum(oldest.get(f.get("trade_id"), f.get("realized_pnl", 0)) for f in fills), 2),
            "time": min(f["trade_time"] for f in fills),
        })
    return sorted(orders, key=lambda o: o["time"])

def _dt(s): return datetime.fromisoformat(s.replace("Z", "+00:00"))

_FX = {}
_FX_ERRS = []
def to_gbp(amount, ccy, fetch=None):
    """Convert at CURRENT spot (approximation for aggregation; realized P&L is historical).

    Uses common.fx_rate (guarded: precision gate, inverse-pair fallback, pence handling).
    Returns None when the rate cannot be resolved -- callers must treat that as a gap, never 0.
    The failure text is kept in _FX_ERRS."""
    if amount is None: return None
    ccy = (ccy or "GBP")
    if ccy.upper() == "GBP": return amount
    if ccy not in _FX:
        _FX[ccy] = fx_rate(ccy, "GBP", errs=_FX_ERRS, fetch=fetch)
    return amount * _FX[ccy] if _FX[ccy] else None

def summary(path):
    trades = load(path)
    orders = _orders(trades)
    for o in orders:  # currency-aware: convert realized P&L to GBP (ISA base)
        o["pnl_gbp"] = to_gbp(o["realized_pnl"], o["currency"]) if o["realized_pnl"] else 0   # None = unconverted
    closes = [o for o in orders if o["realized_pnl"]]
    conv_ok = all(o["pnl_gbp"] is not None for o in closes)
    key = "pnl_gbp" if conv_ok else "realized_pnl"
    wins = [o for o in closes if o["realized_pnl"] > 0]
    losses = [o for o in closes if o["realized_pnl"] < 0]
    gross_win = sum(o[key] for o in wins)
    gross_loss = -sum(o[key] for o in losses)
    per_symbol = defaultdict(lambda: {"buys": 0, "sells": 0, "buy_value": 0.0, "ccy": None,
                                      "realized_pnl": 0.0, "pnl_gbp": 0.0, "commissions": 0.0,
                                      "first": None, "last": None, "closes": [], "unconverted": False})
    for o in orders:
        s = per_symbol[o["symbol"]]
        s["ccy"] = o["currency"]
        s["buys" if o["side"] == "BUY" else "sells"] += 1
        if o["side"] == "BUY": s["buy_value"] += o["value"] or 0
        s["realized_pnl"] += o["realized_pnl"] or 0
        if o["pnl_gbp"] is None: s["unconverted"] = True
        else: s["pnl_gbp"] += o["pnl_gbp"]
        s["commissions"] += o["commission"] or 0
        s["first"] = min(s["first"] or o["time"], o["time"])
        s["last"] = max(s["last"] or o["time"], o["time"])
        if o["realized_pnl"]: s["closes"].append(o["realized_pnl"])
    sym_table = {}
    for sym, s in per_symbol.items():
        w = [x for x in s["closes"] if x > 0]
        sym_table[sym] = {"buys": s["buys"], "sells": s["sells"], "ccy": s["ccy"],
                          "realized_pnl_native": rnd(s["realized_pnl"], 0),
                          "realized_pnl_gbp": None if s["unconverted"] else rnd(s["pnl_gbp"], 0),
                          "n_closes": len(s["closes"]),
                          "close_win_rate": rnd(len(w) / len(s["closes"]), 2) if s["closes"] else None,
                          "commissions_native": rnd(s["commissions"], 1),
                          "first": s["first"][:10], "last": s["last"][:10]}
    span_days = ((_dt(orders[-1]["time"]) - _dt(orders[0]["time"])).days or 1) if orders else 0
    fx = [t for t in trades if t.get("sec_type") == "CASH"]
    out = {
        "window": {"from": orders[0]["time"][:10] if orders else None,
                   "to": orders[-1]["time"][:10] if orders else None, "days": span_days},
        "orders_total": len(orders),
        "orders_per_week": rnd(len(orders) / (span_days / 7), 1) if span_days else None,
        "closing_trades": len(closes),
        "pnl_basis": "GBP at current spot (approx)" if conv_ok else "MIXED native currencies — conversion unavailable",
        "win_rate": rnd(len(wins) / len(closes), 2) if closes else None,
        "total_realized_pnl_gbp": rnd(sum(o[key] for o in closes), 0),
        "gross_wins_gbp": rnd(gross_win, 0), "gross_losses_gbp": rnd(-gross_loss, 0),
        "profit_factor": rnd(gross_win / gross_loss, 2) if gross_loss else None,
        "avg_win_gbp": rnd(gross_win / len(wins), 0) if wins else None,
        "avg_loss_gbp": rnd(-gross_loss / len(losses), 0) if losses else None,
        "expectancy_per_close_gbp": rnd(sum(o[key] for o in closes) / len(closes), 0) if closes else None,
        "largest_win_gbp": rnd(max((o[key] for o in wins), default=None)),
        "largest_loss_gbp": rnd(min((o[key] for o in losses), default=None)),
        "fx_rates_used": {k: rnd(v, 4) for k, v in _FX.items() if v is not None},
        "fx_gaps": sorted(set(_FX_ERRS)) or None,
        "fx_conversion_fills_ignored": len(fx),
        "by_symbol": dict(sorted(sym_table.items(), key=lambda kv: kv[1]["realized_pnl_gbp"] or 0)),
    }
    return out

def symbol_history(path, sym):
    orders = [o for o in _orders(load(path)) if o["symbol"].upper() == sym.upper()]
    if not orders:
        return {"symbol": sym, "history": "no trades in window"}
    closes = [o["realized_pnl"] for o in orders if o["realized_pnl"]]
    flags = []
    for i, o in enumerate(orders):
        if o["side"] == "BUY" and i > 0:
            prev = orders[i - 1]
            if prev["realized_pnl"] and prev["realized_pnl"] < 0:
                gap = (_dt(o["time"]) - _dt(prev["time"])).days
                if gap <= 7:
                    flags.append(f"re-entered {gap}d after a realized loss on {prev['time'][:10]} (revenge-trade risk)")
        if o["side"] == "BUY" and i > 0 and orders[i-1]["side"] == "BUY" and o["avg_price"] and orders[i-1]["avg_price"]:
            if o["avg_price"] < orders[i-1]["avg_price"] * 0.97:
                flags.append(f"averaged down {o['time'][:10]} ({rnd(o['avg_price'])} vs {rnd(orders[i-1]['avg_price'])})")
    buys = [o for o in orders if o["side"] == "BUY"]
    sells = [o for o in orders if o["side"] == "SELL"]
    if buys and sells:
        holds = []
        for s in sells:
            prior = [b for b in buys if b["time"] < s["time"]]
            if prior:
                holds.append((_dt(s["time"]) - _dt(prior[-1]["time"])).days)
        med_hold = sorted(holds)[len(holds) // 2] if holds else None
    else:
        med_hold = None
    return {"symbol": sym.upper(), "currency": orders[0]["currency"],
            "orders": [{k: o[k] for k in ("time", "side", "size", "avg_price", "realized_pnl")} for o in orders],
            "realized_pnl_total_native": rnd(sum(closes), 0) if closes else 0,
            "n_round_trips": len(closes),
            "win_rate": rnd(len([c for c in closes if c > 0]) / len(closes), 2) if closes else None,
            "median_hold_days_approx": med_hold,
            "behavioral_flags": flags or ["none detected"]}

# IBKR exchange code -> Yahoo venue suffix, for the venues in costs['transaction_tax']
_EXCH_SUFFIX = {"SEHK": "HK", "SBF": "PA", "BVME": "MI", "BM": "MC", "BME": "MC", "ISED": "IR"}


def order_suffix(o):
    """Venue suffix of an aggregated order ('' = US), or None when it cannot be told: the exchange
    code first, then the symbol's Yahoo mapping. A suffix-less line quoted outside USD is unknown."""
    sfx = _EXCH_SUFFIX.get(str(o.get("exchange") or "").upper())
    if sfx:
        return sfx
    sfx = venue_suffix(yahoo_symbol(o.get("symbol") or ""))
    if sfx == "" and (o.get("currency") or "").upper() != "USD":
        return None
    return sfx


def ledger(trades, nav=None, costs=None, fx_fn=to_gbp):
    """Turnover + cost ledger by calendar year, in GBP. Pure given fx_fn (currency -> GBP)."""
    if costs is None:
        import os
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "costs.json"),
                  encoding="utf-8") as fh:
            costs = json.load(fh)
    half_spread = costs["half_spread"]["default"]
    sd_rate = costs["stamp_duty"]["rate"]
    fxc = costs["fx"]
    fx_min_gbp = fxc["min_usd"] / fxc["usd_per_gbp"]
    years, gaps, unconv = {}, set(), set()
    bad_years = {}      # year -> set of currencies that could not be converted

    def miss(yr, ccy, what):
        ccy = (ccy or "GBP").upper()
        unconv.add(ccy)
        bad_years.setdefault(yr, set()).add(ccy)
        gaps.add(f"no GBP rate for {ccy}: {what} excluded from the totals")

    def y(t):
        return years.setdefault(t["trade_time"][:4], {
            "orders": 0, "buy_value_gbp": 0.0, "sell_value_gbp": 0.0, "commission_gbp": 0.0,
            "fx_conversions": 0, "fx_cost_gbp": 0.0, "stamp_duty_est_gbp": 0.0, "transaction_tax_est_gbp": 0.0,
            "spread_est_gbp": 0.0,
            "realized_pnl_gbp": 0.0})

    for o in _orders(trades):
        b = y({"trade_time": o["time"]})
        yr = o["time"][:4]
        v = fx_fn(o["net_value"], o["currency"])
        if v is None:
            miss(yr, o["currency"], f"{o['symbol']} order (value, commission, spread, P&L)")
            continue
        b["orders"] += 1
        b["buy_value_gbp" if o["side"] == "BUY" else "sell_value_gbp"] += v
        comm = fx_fn(o["commission"] or 0, o["currency"])
        if comm is None:
            miss(yr, o["currency"], f"{o['symbol']} commission")
        else:
            b["commission_gbp"] += abs(comm)
        b["spread_est_gbp"] += half_spread * v
        pnl = fx_fn(o["realized_pnl"] or 0, o["currency"])
        if pnl is None:
            miss(yr, o["currency"], f"{o['symbol']} realized P&L")
        else:
            b["realized_pnl_gbp"] += pnl
        if (o["side"] == "BUY" and (o["currency"] or "").upper() == "GBP"
                and "ETF" not in str(o.get("exchange") or "").upper()):
            b["stamp_duty_est_gbp"] += sd_rate * v
        sfx = order_suffix(o)
        if sfx is not None:     # L is not in the table, so UK stamp is never counted twice
            b["transaction_tax_est_gbp"] += transaction_tax_rate(costs, sfx, o["side"].lower()) * v
    by_order = defaultdict(list)
    for t in trades:
        if t.get("sec_type") == "CASH":
            by_order[t["order_id"]].append(t)
    for fills in by_order.values():
        b = y(fills[0])
        notional = sum(abs(f.get("net_amount") or f["size"] * f["price"]) for f in fills)
        if notional < 1:        # sub-unit residual conversions are bookkeeping, not a trade
            continue
        charged = sum(abs(f.get("commission") or 0) for f in fills)
        fccy, yr = fills[0].get("currency"), fills[0]["trade_time"][:4]
        charged_gbp = fx_fn(charged, fccy)
        notional_gbp = fx_fn(notional, fccy)
        b["fx_conversions"] += 1
        if charged_gbp is None or (not abs(charged_gbp) > 0 and notional_gbp is None):
            miss(yr, fccy, "FX-conversion cost")
        elif abs(charged_gbp) > 0:
            b["fx_cost_gbp"] += abs(charged_gbp)
        else:
            b["fx_cost_gbp"] += max(fx_min_gbp, fxc["rate"] * notional_gbp)
    out = {}
    for yr, b in sorted(years.items()):
        traded = b["buy_value_gbp"] + b["sell_value_gbp"]
        cost = (b["commission_gbp"] + b["fx_cost_gbp"] + b["stamp_duty_est_gbp"] + b["transaction_tax_est_gbp"]
                + b["spread_est_gbp"])
        row = {k: rnd(v, 0) if isinstance(v, float) else v for k, v in b.items()}
        inc = yr in bad_years
        # totals below are PARTIAL when a currency could not be converted: flagged, and the
        # ratios that would mix a partial numerator with a full denominator are nulled
        row["incomplete"] = inc
        row["unconverted"] = sorted(bad_years[yr]) if inc else None
        row["total_cost_est_gbp"] = rnd(cost, 0)
        row["cost_pct_of_traded_value"] = None if inc else (rnd(100 * cost / traded, 3) if traded else None)
        if nav:
            row["turnover_pct_nav"] = rnd(100 * min(b["buy_value_gbp"], b["sell_value_gbp"]) / nav, 1)
            row["cost_pct_nav"] = None if inc else rnd(100 * cost / nav, 2)
        row["realized_pnl_after_est_costs_gbp"] = None if inc else rnd(
            b["realized_pnl_gbp"] - b["stamp_duty_est_gbp"] - b["transaction_tax_est_gbp"] - b["spread_est_gbp"]
            - b["fx_cost_gbp"], 0)
        out[yr] = row
    return {"by_year": out, "nav_gbp": nav,
            "basis": "GBP at current spot (approx); commissions as charged; stamp duty is an UPPER BOUND "
                     "(0.5% of GBP purchases not filled on an ETF venue; AIM lines are exempt but not identified); transaction_tax_est_gbp is also an UPPER BOUND (non-UK statutory taxes by suffix and side, ETFs and exempt issuers not identified); spread is an estimate; "
                     "turnover = min(bought, sold) / NAV; IBKR's realized P&L is already net of commissions",
            "incomplete": bool(unconv), "unconverted": sorted(unconv) or None,
            "gaps": sorted(gaps) or None}


def ledger_from_file(path, nav=None):
    res = ledger(load(path), nav)
    if _FX_ERRS:    # why a rate was unavailable (guarded fx_rate message)
        res["gaps"] = sorted(set(res["gaps"] or []) | set(_FX_ERRS))
    return res


def main():
    cmd = sys.argv[1]
    if cmd == "ledger":
        nav = float(sys.argv[sys.argv.index("--nav") + 1]) if "--nav" in sys.argv else None
        jprint(ledger_from_file(sys.argv[2], nav))
        return
    if cmd == "summary": jprint(summary(sys.argv[2]))
    elif cmd == "symbol": jprint(symbol_history(sys.argv[2], sys.argv[3]))
    elif cmd == "merge": merge(sys.argv[2], sys.argv[3:])

if __name__ == "__main__":
    main_guard(main)
