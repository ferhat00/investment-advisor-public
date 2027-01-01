"""How the broker priced each sell order: on the oldest shares, or at the average cost of the shares held.

The account closes its oldest shares first, and the broker's realised P&L follows that on nearly every sell. A few
fills carry the average cost of the shares held instead, while the open position keeps the cost the oldest-first
match leaves. For those, `oldest_lot_pnl` gives the result on the shares that were closed. tools/decision_ledger.py
(its broker check), tools/perf_stats.py and tools/trade_stats.py share this one reading; tools/perf_engine.js holds
its twin for the browser, compared by tests/perf_parity.js.

Costs here follow the broker's reckoning, so they can be set against its realised P&L: commission, UK stamp duty and
Hong Kong stamp duty are in, the taxes it charges apart from the trade are out (tools/perf_store.py
tax_outside_cost_basis).

Library module.
"""
import perf_store
from common import load_config_json

# Broker P&L is given to many decimals and commissions are rounded per fill: an order agrees with it when the
# two differ by at most this share of the order's proceeds, or one unit of the trade currency.
TIE_SHARE = 0.002


def tol(x):
    """Share quantities closer than this to zero are rounding left over from the matching."""
    return 1e-6 * max(1.0, abs(x))


def num(v):
    return 0.0 if v is None or v != v else float(v)


def records(df):
    """The frame's rows as dicts, blank cells as None."""
    return [{k: (None if v is None or v != v else v) for k, v in r.items()} for r in df.to_dict("records")]


def latest(positions):
    """Rows of the newest snapshot in a positions.csv frame."""
    if positions is None or not len(positions):
        return []
    return records(positions[positions["date"] == positions["date"].max()])


def basis(events, day):
    """Shares today per share held on `day`: the product of the split ratios dated after it (a split's date
    is its ex-date, so a fill on that day is already in the new shares)."""
    k = 1.0
    for d, r in events or ():
        if d > day:
            k *= r
    return k


def stock_fills(recs, costs, splits=None):
    """Stock fills in time order, restated in today's shares, with cost or proceeds per share in the trade currency:
    `local` with every cost, `broker` without the transfer tax the broker charges apart from the trade."""
    stk = [r for r in recs if r.get("sec_type") == "STK" and r.get("side") in ("BUY", "SELL")
           and r.get("trade_time") and r.get("size")]
    stk.sort(key=lambda r: (r["trade_time"], r["trade_id"]))
    out = []
    for f in stk:
        value = [abs(float(v)) for v in (f.get("net_amount"), f.get("net_gbp")) if v is not None and v == v]
        if not value:
            continue
        net, sym, day, buy = value[0] or value[-1], f["symbol"], f["trade_time"][:10], f["side"] == "BUY"
        q = f["size"] * basis((splits or {}).get(sym), day)
        tax = abs(num(f.get("transfer_tax")))
        apart = tax if tax and perf_store.tax_outside_cost_basis(f, costs) else 0.0
        sign = 1.0 if buy else -1.0
        local = (net + sign * (abs(num(f.get("commission"))) + tax)) / q
        out.append({"f": f, "sym": sym, "day": day, "time": f["trade_time"], "buy": buy, "q": q, "local": local,
                    "broker": local - sign * apart / q, "net": net})
    return out


def _in_snapshot(held):
    """Whether a fill is already in the positions snapshot `held`: later fills are not."""
    if not held:
        return lambda x: False
    day = str(held[0]["date"])
    taken = next((r.get("taken_utc") for r in held if r.get("taken_utc")), None)
    return lambda x: x["time"] <= taken if taken else x["day"] <= day


def opening_shares(fills, held=()):
    """({symbol: shares held before its first recorded fill}, [symbols whose fills and snapshot disagree]).
    Sized as the larger of the most the recorded fills ever sell short and what the snapshot still holds beyond
    them."""
    seen, qty = _in_snapshot(held), {r["symbol"]: r["qty"] for r in held}
    run, low, at_snap = {}, {}, {}
    for x in fills:
        s = x["sym"]
        run[s] = run.get(s, 0.0) + (x["q"] if x["buy"] else -x["q"])
        low[s] = min(low.get(s, 0.0), run[s])
        if seen(x):
            at_snap[s] = run[s]
    opening, mismatch = {}, []
    for s in run:
        o = max(-low[s], qty.get(s, 0.0) - at_snap.get(s, 0.0) if held else 0.0)
        if o > tol(o):
            opening[s] = o
        if s in qty and o + at_snap.get(s, 0.0) - qty[s] > tol(qty[s]):
            mismatch.append(s)
    return opening, mismatch


def sell_orders(fills, opening, held=()):
    """One row per sell order, oldest first: {date, ticker, status, pnl}. `pnl` is {trade_id: result on the oldest
    shares, trade currency}. `status`:
      agree         the broker's realised P&L is that result
      average_cost  it is the result at the average cost of the shares held, and the open position's average cost,
                    where it can be checked, is what closing the oldest shares leaves
      disagree      neither
      unchecked     the order closed shares held before the history, whose cost is unknown, or has no broker figure
    """
    seen, orders, order_avg, at_snap = _in_snapshot(held), {}, {}, {}
    lots = {s: [{"q": o, "cost": None}] for s, o in opening.items()}
    for x in fills:
        f, sym = x["f"], x["sym"]
        queue = lots.setdefault(sym, [])
        if x["buy"]:
            queue.append({"q": x["q"], "cost": x["broker"]})
        else:
            # The average is read once per order, before its first fill closes anything: a later fill of the same
            # order is priced on the shares held when the order started.
            oid = str(f.get("order_id") or f["trade_id"])
            if oid not in order_avg:
                total = sum(lot["q"] for lot in queue)
                known = queue and total + tol(total) >= x["q"] and all(lot["cost"] is not None for lot in queue)
                order_avg[oid] = sum(lot["q"] * lot["cost"] for lot in queue) / total if known else None
            avg, left, pnl, unknown = order_avg[oid], x["q"], 0.0, 0.0
            while left > tol(x["q"]) and queue:
                lot = queue[0]
                q = min(lot["q"], left)
                if lot["cost"] is None:
                    unknown += q
                else:
                    pnl += q * (x["broker"] - lot["cost"])
                lot["q"] -= q
                left -= q
                if lot["q"] <= tol(q):
                    queue.pop(0)
            # Checked per order: the broker can spread an order's lots over its fills in another order than FIFO.
            o = orders.setdefault(oid, {"date": x["day"], "ticker": sym, "pnl": {}, "broker": 0.0, "net": 0.0,
                                        "average": 0.0, "checked": True})
            o["pnl"][f["trade_id"]] = pnl
            o["broker"] += num(f.get("realized_pnl"))
            o["net"] += x["net"]
            o["average"] = None if avg is None or o["average"] is None else o["average"] + x["q"] * (x["broker"] - avg)
            o["checked"] = o["checked"] and f.get("realized_pnl") is not None and unknown <= tol(x["q"])
        if seen(x):
            at_snap[sym] = [dict(lot) for lot in queue]

    other_lots = set()
    for r in held:
        queue, avg_px = at_snap.get(r["symbol"], []), r.get("avg_price")
        if not queue or avg_px in (None, "") or any(lot["cost"] is None for lot in queue):
            continue
        q = sum(lot["q"] for lot in queue)
        if q <= tol(q) or abs(q - r["qty"]) > tol(r["qty"]):
            continue
        if abs(sum(lot["q"] * lot["cost"] for lot in queue) / q - avg_px) > max(0.001, 1e-4 * abs(avg_px)):
            other_lots.add(r["symbol"])

    def ties(o, value):
        return value is not None and abs(value - o["broker"]) <= max(1.0, TIE_SHARE * o["net"])
    out = []
    for o in orders.values():
        if not o["checked"]:
            status = "unchecked"
        elif ties(o, sum(o["pnl"].values())):
            status = "agree"
        else:
            status = "average_cost" if ties(o, o["average"]) and o["ticker"] not in other_lots else "disagree"
        out.append({"date": o["date"], "ticker": o["ticker"], "status": status, "pnl": o["pnl"]})
    return out


def oldest_lot_pnl(recs, held=(), costs=None):
    """{trade_id: realised P&L on the oldest shares, trade currency} for the fills the broker priced at average cost,
    and only those. recs: fills in the trades.csv columns; held: latest(positions)."""
    fills = stock_fills(recs, load_config_json("costs.json") if costs is None else costs)
    return {tid: pnl for o in sell_orders(fills, opening_shares(fills, held)[0], held) if o["status"] == "average_cost"
            for tid, pnl in o["pnl"].items()}
