"""Decision ledger: the profit and loss each committee decision earned, in basis points of NAV.

Joins portfolio_data/trades.csv fills to decisions through tools/fill_tags.py (an order is credited to a
decision only when it is `tagged`: it went the way the decision called), then reports per decision the
realised and unrealised result, weighted by the size actually traded, plus hit rate and payoff ratio.

Method (the numbers a reader should be able to reproduce):
  * Stock fills are matched FIFO per symbol. A buy's cost per share is (net + commission + transfer tax) / size
    and a sell's proceeds per share (net - commission - transfer tax) / size, in GBP at the fill's own exchange
    rate, so costs and FX moves are in the result. Transfer tax is UK stamp duty reserve tax, Hong Kong stamp
    duty and the French, Italian and Spanish financial transaction taxes, which trades.csv records per fill
    (tools/perf_store.py transfer_tax). A closed lot's result belongs to the decision that governed the BUY that
    opened it, because that call put the capital at risk.
  * A followed sell (fill_tags class tagged) is marked on the decision that called the sale: shares times
    (proceeds per share minus the later price) over NAV on the sale day, in bps. Positive means the sale
    avoided a fall. The later price is the close at the decision's horizon (Horizon-days from the entry
    date, else the Review-by date, and never sooner than 30 days after the sale) once that date has passed,
    else the latest close, an open mark. The close is read under the map, else the code stored on the fill,
    else the symbol, and it is already on today's split basis, so it is not divided by a later split again.
    The sale-day exchange rate converts the later close, so a later FX move is not in the mark. Where the
    price series quotes in another currency than the fill, that close is converted at the sale-day rate from
    its own currency, not multiplied by the fill's rate. The mark is added
    to that decision's total beside its buy lots, so hit rate and
    payoff still count the decision once.
  * Orders classed against are keyed by their decision in `overrides`, with that table's own hit rate and
    payoff, and are left out of the decision hit rate. An overriding buy keeps its lot result. An overriding
    sell is the followed-sell mark with the sign reversed. The call was right when the override lost.
  * WAIT-FOR triggers are checked when closes are passed to fill_tags, so a buy after a fired trigger is
    tagged rather than against. --no-splits skips that read and says so in gaps.
  * Splits: every fill is restated in today's shares (size times the product of the split ratios dated after
    it, price divided by the same), so a lot carried across a split closes against the right quantity.
    The CLI reads split events from Yahoo; build() takes them as `splits`.
  * Shares held before the trade history starts: the broker keeps about four quarters of fills, so a sell
    can close shares bought before the first recorded fill. Per symbol they are rebuilt as one opening lot at
    the FRONT of the FIFO queue (the broker matches the oldest shares first), sized as the larger of the most
    the recorded fills ever sell short and what the positions snapshot still holds beyond them. Its cost
    is not recorded, so the result of the shares it supplies to a sell is the broker's realised P&L for that
    sell less the part recorded lots earned by the broker's reckoning (without the taxes it charges apart), at
    the sell-date exchange rate (FX moves while it was held are not in it). Opening lots go to the
    `pre_history` bucket; opening shares still held are left unmarked. When the history starts before the
    first logged decision, every opening lot predates the committee and can never count toward a decision.
  * Realised bps = lot result / NAV on the sell date. Unrealised bps = open lots marked at the latest
    positions.csv price in GBP / NAV on the as-of date. A decision's bps add up, so a big position moves it
    more than a small one: that is the size weighting.
  * Buys that were not tagged go to buckets named for their class (against, neutral, off_committee,
    before_first_decision), opening lots to `pre_history`. Buckets are shown beside the decisions and left
    out of hit rate and payoff.
  * Hit rate = share of decisions with a positive total; payoff ratio = mean winning bps / mean losing bps.
    Both are also given for decisions that are fully closed (no open lot and no open sale mark), and that
    closed figure includes resolved sale marks, not realised lots alone.
  * Broker check: every sell order closed wholly against recorded lots is recomputed in its trade currency
    and compared with the broker's realised P&L, and the whole book's realised bps are set beside the
    broker's. The broker charges the French, Italian and Spanish taxes apart from the trade, outside its
    realised P&L and the position's average cost, so the check leaves them out (tools/perf_store.py
    tax_outside_cost_basis). An order that differs points at a missing fill, an unrecorded split, a broker lot
    method other than FIFO, or UK or Hong Kong stamp duty recorded wrongly, such as an exempt line charged or a
    taxed one left out. The book's realised bps include the French, Italian and Spanish taxes and the broker's
    do not.
    An order the broker priced at the average cost of the shares held, while FIFO differs, is listed under
    average_cost and is not that kind of gap: the platform prices some fills that way. The ledger keeps
    FIFO. When the open position's average cost can be checked and it is not the FIFO remainder, the
    order stays a disagreement, because the lots themselves were not closed oldest-first.

Legacy blocks that share an id are separate decisions, so `decisions` and `overrides` can each hold two rows
with the same id.

Only bps, counts, dates, tickers, split ratios and DEC ids are written: no quantities, prices or GBP amounts.

CLI:
  python tools/decision_ledger.py --data-dir portfolio_data [--decisions decisions] [--log DECISION_LOG.md]
         [--window-days 30] [--asof YYYY-MM-DD] [--no-splits] [--out-dir audits]
  -> JSON on stdout; with --out-dir also writes <out-dir>/decision_ledger-<asof>.json
  --no-splits is the offline run: it skips every Yahoo read (splits, sale marks and WAIT-FOR closes).
  The gaps say the WAIT-FOR check was skipped. Fills are then taken as they are, and sells are not marked.
"""
import argparse
import datetime
import json
import os
import re
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import (IBKR_YAHOO, _cached, _repair_quote_prices, _retry, fx_rate, jprint, listing_yahoo,  # noqa: E402
                    load_config_json, main_guard, quote_currency, quote_units, split_events, yahoo_symbol)
import fill_tags as ft  # noqa: E402
import lot_pricing as lp  # noqa: E402
import perf_store  # noqa: E402
from adherence import load_entries  # noqa: E402

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def _nav_on(nav, day):
    """NAV on `day`, or the last one before it; the first NAV when `day` predates the series."""
    prior = nav[nav["date"] <= day]
    row = prior.iloc[-1] if len(prior) else nav.iloc[0]
    return float(row["nav_gbp"])


def _stats(values):
    n = len(values)
    wins = [v for v in values if v > 0]
    losses = [v for v in values if v < 0]
    payoff = None
    if wins and losses:
        payoff = round((sum(wins) / len(wins)) / (-sum(losses) / len(losses)), 2)
    return {"n": n, "wins": len(wins), "losses": len(losses),
            "hit_rate": round(len(wins) / n, 3) if n else None,
            "avg_win_bps": round(sum(wins) / len(wins), 1) if wins else None,
            "avg_loss_bps": round(sum(losses) / len(losses), 1) if losses else None,
            "payoff_ratio": payoff, "total_bps": round(sum(values), 1)}


def _fills(recs, splits, costs):
    """lot_pricing.stock_fills with the pound figures beside: `gbp` is `local` at the fill's own exchange rate."""
    out = lp.stock_fills([r for r in recs if r.get("net_gbp") is not None], costs, splits)
    for x in out:
        f = x["f"]
        fx = abs(f["net_gbp"]) / x["net"] if x["net"] else 1.0
        x.update(gbp=x["local"] * fx, fx=fx, ccy=str(f.get("currency") or "").upper(),
                 yahoo=f.get("yahoo") if isinstance(f.get("yahoo"), str) else None)
    return out


_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_MIN_SALE_DAYS = 30


def _as_date(value):
    if hasattr(value, "isoformat") and not isinstance(value, str):
        return value
    return datetime.date.fromisoformat(str(value)[:10])


def _close_on(series, day):
    """Last close on or before `day`, or None."""
    if series is None or len(series) == 0:
        return None
    s = series.dropna()
    if s.empty:
        return None
    idx = pd.to_datetime(s.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    s = s.copy()
    s.index = idx.normalize()
    s = s.sort_index()
    prior = s[s.index <= pd.Timestamp(day)]
    return None if prior.empty else float(prior.iloc[-1])


def major_closes(yahoo, series):
    """Store sale-mark closes in pounds only when the source quotes in pence."""
    if series is None or series.empty or quote_units(yahoo, series) != "GBp":
        return series
    out = series / 100.0
    out.attrs["quote_units"] = "GBP"
    return out


def _mark_date(entry, sale_day, asof_d):
    """(date, open) for a sale mark. Horizon-days from the entry, else Review-by, and never sooner than
    30 days after the sale. Open when that date is still ahead of as-of: the mark is then the latest close."""
    floor = sale_day + datetime.timedelta(days=_MIN_SALE_DAYS)
    stated = None
    v2 = (entry or {}).get("v2") or {}
    hz = v2.get("horizon_days")
    if isinstance(hz, (int, float)) and not isinstance(hz, bool) and hz > 0 and (entry or {}).get("date"):
        stated = datetime.date.fromisoformat(str(entry["date"])[:10]) + datetime.timedelta(days=int(hz))
    else:
        m = _ISO_DATE.search(str((entry or {}).get("review_by") or ""))
        if m:
            stated = datetime.date.fromisoformat(m.group(0))
    target = max(stated, floor) if stated else floor
    if target <= asof_d:
        return target, False
    return asof_d, True


def _later_gbp(raw, yahoo, major, fill_ccy, fill_fx, sale_day, fx_fn):
    """Later close in pounds at the sale-day rate. A matched listing is already in the fill's currency (a
    sterling LSE line has been put in pounds) and uses the fill's own rate. A canonical series that quotes in
    another currency, the won line behind an euro GDR, is converted from that currency: multiplying it by the
    fill's rate prices a won close as if it were euros. An unsuffixed symbol has no venue, so its series is
    the fill's currency, which is also how an injected test price arrives."""
    ccy = str(fill_ccy or "").upper()
    if raw is None or major is None:
        return None
    if not ccy or major == ccy or "." not in str(yahoo):
        return raw * fill_fx
    rate = fx_fn(major, sale_day)
    return None if rate is None else raw * rate


def build(entries, trades, nav, positions, window_days=30, asof=None, splits=None, costs=None,
          closes_fn=None, marks_fn=None, fx_fn=None):
    """trades / nav / positions are DataFrames in the portfolio_data schemas; entries from adherence.load_entries.
    splits: {trades.csv symbol: [(ex-date ISO, new shares per old share), ...]}, or None when not checked.
    costs: config/costs.json, read when not given.
    closes_fn(yahoo, start) feeds fill_tags so a buy after a fired WAIT-FOR is tagged; None skips it.
    marks_fn(yahoo, start, end) is split-adjusted closes in major units, not dividend-adjusted, for sale marks;
    None skips those marks. Both are None on the offline run.
    fx_fn(currency, date) is pounds per unit of that currency on the sale day, for a series that does not
    quote in the fill's currency. None uses the shared sale-day rate."""
    costs = load_config_json("costs.json") if costs is None else costs
    if fx_fn is None:
        def fx_fn(ccy, day):
            return fx_rate(ccy, "GBP", asof=day.isoformat() if hasattr(day, "isoformat") else str(day)[:10])
    gaps = []
    recs = lp.records(trades)
    tagged = ft.build(entries, recs, window_days=window_days, with_keys=True, closes_fn=closes_fn)
    by_key = {r["order_key"]: r for r in tagged["orders"]}
    if closes_fn is None:
        gaps.append("WAIT-FOR triggers not checked (offline, no prices): a buy after a fired trigger stays against")
    else:
        for g in tagged.get("gaps") or []:
            if "WAIT-FOR" in g or "trigger" in g:
                gaps.append(g)

    nav = nav.sort_values("date").reset_index(drop=True)
    asof = asof or str(nav["date"].iloc[-1])
    nav_asof = _nav_on(nav, asof)
    pos_recs = lp.latest(positions)
    pos_date = str(pos_recs[0]["date"]) if pos_recs else None
    if pos_date and pos_date != asof:
        gaps.append(f"positions are dated {pos_date}, not the as-of date {asof}: unrealised is marked at {pos_date}")
    now_px = {r["symbol"]: r["value_gbp"] / r["qty"] for r in pos_recs if r["qty"]}

    ev = {s: sorted((d, float(r)) for d, r in v if d <= asof and r and r > 0) for s, v in (splits or {}).items()}
    fills = _fills(recs, ev, costs)
    history_starts = min((r["trade_time"][:10] for r in recs if r.get("trade_time")), default=None)
    first_decision = min((e["date"] for e in entries if e.get("date")), default=None)

    opening, qty_mismatch = lp.opening_shares(fills, pos_recs)

    splits_applied = []
    for s, events in ev.items():
        for d, r in events:
            held = opening.get(s, 0.0) + sum((x["q"] if x["buy"] else -x["q"]) for x in fills
                                             if x["sym"] == s and x["day"] < d)
            if held > lp.tol(held) and (history_starts is None or d > history_starts):
                splits_applied.append({"ticker": s, "date": d, "ratio": r})

    # A decision is keyed by its position in `entries` (0 is a real key, so test against None), a bucket by name.
    def owner(fill):
        row = by_key.get(str(fill.get("order_id")))
        if row is None:
            return "before_first_decision", None, None
        if row["class"] == "tagged":
            return "decision", row["entry_index"], row
        return row["class"], row.get("entry_index"), row

    book, meta = {}, {}

    def acc(key, kind=None):
        if key not in book:
            book[key] = {"realised_bps": 0.0, "unrealised_bps": 0.0, "lots_closed": 0, "lots_open": 0,
                         "tickers": set(), "first_buy": None, "last_sell": None,
                         "sell_avoided_bps": 0.0, "sell_resolved_bps": 0.0, "sell_marks": 0, "sell_open": 0}
            meta[key] = kind
        return book[key]

    # Against orders, keyed by the decision they overrode. Buy lots keep the same bps as the against bucket.
    # An against sell stores the followed-sell mark with the sign reversed: positive means the price rose,
    # so the sale lost and the call was right.
    overrides = {}

    def ov(dec):
        if dec not in overrides:
            overrides[dec] = {"buy_bps": 0.0, "sell_bps": 0.0, "tickers": set(),
                              "lots_closed": 0, "lots_open": 0, "sell_marks": 0, "sell_open": 0}
        return overrides[dec]

    lots = {s: [{"q": o, "gbp": None, "broker": None, "key": "pre_history"}] for s, o in opening.items()}
    for s in opening:
        acc("pre_history", "pre_history")["tickers"].add(s)
    pre_sells, broker_bps, sale_rows = 0, 0.0, []
    for x in fills:
        f, sym, day = x["f"], x["sym"], x["day"]
        if x["buy"]:
            kind, dec, _row = owner(f)
            key = dec if kind == "decision" else kind
            a = acc(key, kind)
            a["tickers"].add(sym)
            a["first_buy"] = a["first_buy"] or day
            lot = {"q": x["q"], "gbp": x["gbp"], "broker": x["broker"], "key": key}
            if kind == "against" and dec is not None:
                lot["override_of"] = dec
            lots.setdefault(sym, []).append(lot)
            continue
        kind, dec, row = owner(f)
        if row and row.get("class") in ("tagged", "against"):
            sale_rows.append((x, dec, row["class"]))
        remaining, nv = x["q"], _nav_on(nav, day)
        queue = lots.setdefault(sym, [])
        from_opening, recorded_broker = 0.0, 0.0
        while remaining > lp.tol(x["q"]) and queue:
            lot = queue[0]
            q = min(lot["q"], remaining)
            if lot["gbp"] is None:
                from_opening += q
            else:
                a = acc(lot["key"])
                bps = q * (x["gbp"] - lot["gbp"]) / nv * 1e4
                a["realised_bps"] += bps
                a["lots_closed"] += 1
                a["last_sell"] = day
                recorded_broker += q * (x["broker"] - lot["broker"])
                if lot.get("override_of") is not None:
                    o = ov(lot["override_of"])
                    o["buy_bps"] += bps
                    o["tickers"].add(sym)
                    o["lots_closed"] += 1
            lot["q"] -= q
            remaining -= q
            if lot["q"] <= lp.tol(q):
                queue.pop(0)
        broker = lp.num(f.get("realized_pnl"))
        broker_bps += broker * x["fx"] / nv * 1e4
        if from_opening > lp.tol(x["q"]):
            a = acc("pre_history", "pre_history")
            a["realised_bps"] += (broker - recorded_broker) * x["fx"] / nv * 1e4
            a["lots_closed"] += 1
            a["last_sell"] = day
            pre_sells += 1

    checked = [o for o in lp.sell_orders(fills, opening, pos_recs) if o["status"] != "unchecked"]
    disagree, average_cost = ([{"date": o["date"], "ticker": o["ticker"]} for o in checked if o["status"] == status]
                              for status in ("disagree", "average_cost"))

    open_symbols_no_price, opening_held = [], []
    for sym, queue in lots.items():
        held = sum(lot["q"] for lot in queue)
        if held <= lp.tol(held):
            continue
        if sym not in now_px:
            open_symbols_no_price.append(sym)
            continue
        for lot in queue:
            a = acc(lot["key"])
            a["lots_open"] += 1
            if lot["gbp"] is None:
                opening_held.append(sym)
                continue
            bps = lot["q"] * (now_px[sym] - lot["gbp"]) / nav_asof * 1e4
            a["unrealised_bps"] += bps
            if lot.get("override_of") is not None:
                o = ov(lot["override_of"])
                o["buy_bps"] += bps
                o["tickers"].add(sym)
                o["lots_open"] += 1
    if open_symbols_no_price:
        gaps.append("open lots with no price in positions.csv, left unmarked: " + ", ".join(sorted(open_symbols_no_price)))
    if qty_mismatch:
        gaps.append("fills and positions disagree on quantity (a transfer, a missing fill or a split Yahoo lacks): "
                    + ", ".join(sorted(qty_mismatch)))
    if opening_held:
        gaps.append(f"shares held since before the trade history ({history_starts}) are still open, cost unknown, "
                    "left unmarked: " + ", ".join(sorted(opening_held)))
    predates = None if not opening else (first_decision is None or history_starts <= first_decision)
    if predates is False:
        gaps.append(f"the trade history starts {history_starts}, after the first decision {first_decision}: "
                    "opening lots may have been bought under a decision, but their buy dates are unknown")
    if disagree:
        gaps.append(f"{len(disagree)} of {len(checked)} sell order(s) closed against recorded lots disagree with the "
                    "broker's realised P&L: see broker_check")
    untaxed = sum(1 for x in fills if x["f"].get("transfer_tax") is None)
    if untaxed:
        gaps.append(f"{untaxed} stock fill(s) have no transfer tax recorded (trades.csv predates the column; the next "
                    "sync fills it): taken as none, so taxed trades look cheaper than they were")
    if splits is None:
        gaps.append("split history not checked (--no-splits): a lot held across a split closes against the wrong quantity")

    asof_d = datetime.date.fromisoformat(asof)
    unmarked = []
    if marks_fn is None:
        gaps.append("followed sells and override sells not marked (offline, no prices)")
    else:
        px_cache = {}

        def later_px(sym, stored, day):
            yahoo = listing_yahoo(sym, stored)
            if yahoo not in px_cache:
                try:
                    px_cache[yahoo] = marks_fn(yahoo, history_starts or day.isoformat(), asof)
                except Exception:
                    px_cache[yahoo] = None
            prices = px_cache[yahoo]
            return yahoo, _close_on(prices, day), quote_currency(yahoo, prices)

        for x, dec, klass in sale_rows:
            sale_day = datetime.date.fromisoformat(x["day"])
            mark_day, open_mark = _mark_date(entries[dec], sale_day, asof_d)
            yahoo, raw, major = later_px(x["sym"], x.get("yahoo"), mark_day)
            if raw is None:
                unmarked.append(f"{x['sym']} {entries[dec]['id']}")
                continue
            # The close is already on today's split basis. Dividing by a later split would count it twice.
            if major is None:
                gap = f"{yahoo}: sale mark skipped; quote currency missing from price source"
                if gap not in gaps:
                    gaps.append(gap)
            later = _later_gbp(raw, yahoo, major, x["ccy"], x["fx"], sale_day, fx_fn)
            if later is None:
                unmarked.append(f"{x['sym']} {entries[dec]['id']}")
                continue
            later_gbp = later
            bps = x["q"] * (x["gbp"] - later_gbp) / _nav_on(nav, x["day"]) * 1e4
            if klass == "tagged":
                a = acc(dec, "decision")
                a["tickers"].add(x["sym"])
                a["sell_avoided_bps"] += bps
                a["sell_marks"] += 1
                a["last_sell"] = max(a["last_sell"] or x["day"], x["day"])
                if open_mark:
                    a["sell_open"] += 1
                else:
                    a["sell_resolved_bps"] += bps
            else:
                o = ov(dec)
                o["sell_bps"] += -bps
                o["tickers"].add(x["sym"])
                o["sell_marks"] += 1
                if open_mark:
                    o["sell_open"] += 1
    if unmarked:
        gaps.append("no later price for a followed or override sale, left unmarked: " + ", ".join(sorted(set(unmarked))))

    dec_rows, buckets = [], []
    for key, a in book.items():
        kind = meta[key]
        row = {"decision" if kind == "decision" else "bucket": entries[key]["id"] if kind == "decision" else key,
               "tickers": sorted(a["tickers"]),
               "realised_bps": round(a["realised_bps"], 1), "unrealised_bps": round(a["unrealised_bps"], 1),
               "total_bps": round(a["realised_bps"] + a["unrealised_bps"] + a["sell_avoided_bps"], 1),
               "lots_closed": a["lots_closed"], "lots_open": a["lots_open"],
               "first_buy": a["first_buy"], "last_sell": a["last_sell"]}
        if kind == "decision":
            row["sell_avoided_bps"] = round(a["sell_avoided_bps"], 1)
            row["sell_resolved_bps"] = round(a["sell_resolved_bps"], 1)
            row["sell_marks"] = a["sell_marks"]
            row["sell_open"] = a["sell_open"]
        (dec_rows if kind == "decision" else buckets).append(row)
    dec_rows.sort(key=lambda r: r["total_bps"], reverse=True)
    buckets.sort(key=lambda r: r["bucket"])
    closed = [r for r in dec_rows if r["lots_open"] == 0 and r.get("sell_open", 0) == 0]
    ov_rows = []
    for dec, o in overrides.items():
        credit = -o["buy_bps"] + o["sell_bps"]
        if o["sell_marks"] and (o["lots_closed"] or o["lots_open"]):
            side = "both"
        elif o["sell_marks"]:
            side = "sell"
        else:
            side = "buy"
        ov_rows.append({"decision": entries[dec]["id"], "side": side, "tickers": sorted(o["tickers"]),
                        "total_bps": round(o["buy_bps"] + o["sell_bps"], 1),
                        "buy_bps": round(o["buy_bps"], 1), "sell_bps": round(o["sell_bps"], 1),
                        "call_right": credit > 0, "call_credit_bps": round(credit, 1),
                        "lots_closed": o["lots_closed"], "lots_open": o["lots_open"],
                        "sell_marks": o["sell_marks"], "sell_open": o["sell_open"]})
    ov_rows.sort(key=lambda r: r["decision"])
    buy_ov = [r for r in ov_rows if r["side"] in ("buy", "both")]
    sell_ov = [r for r in ov_rows if r["side"] in ("sell", "both")]
    return {
        "asof": asof, "window_days": window_days,
        "decisions_with_fills": len(dec_rows),
        "summary": {"all": _stats([r["total_bps"] for r in dec_rows]),
                    "closed_only": _stats([r["realised_bps"] + r.get("sell_resolved_bps", 0) for r in closed]),
                    "realised_bps": round(sum(r["realised_bps"] for r in dec_rows), 1),
                    "unrealised_bps": round(sum(r["unrealised_bps"] for r in dec_rows), 1),
                    "sell_avoided_bps": round(sum(r.get("sell_avoided_bps", 0) for r in dec_rows), 1)},
        "decisions": dec_rows, "buckets": buckets,
        "overrides": {"summary": {"all": _stats([r["call_credit_bps"] for r in ov_rows]),
                                    "buys": {"n": len(buy_ov),
                                             "call_right": sum(1 for r in buy_ov if r["buy_bps"] < 0),
                                             "total_bps": round(sum(r["buy_bps"] for r in buy_ov), 1)},
                                    "sells": {"n": len(sell_ov),
                                              "call_right": sum(1 for r in sell_ov if r["sell_bps"] > 0),
                                              "total_bps": round(sum(r["sell_bps"] for r in sell_ov), 1)}},
                       "decisions": ov_rows},
        "pre_history": {"history_starts": history_starts, "first_decision": first_decision,
                        "symbols": len(opening), "sells": pre_sells,
                        "still_held": sorted(set(opening_held)), "predates_first_decision": predates},
        "splits": {"checked": splits is not None, "applied": sorted(splits_applied, key=lambda r: (r["date"], r["ticker"]))},
        "broker_check": {"realised_bps": round(sum(a["realised_bps"] for a in book.values()), 1),
                         "broker_realised_bps": round(broker_bps, 1),
                         "sell_orders_checked": len(checked), "agree": len(checked) - len(disagree) - len(average_cost),
                         "average_cost": average_cost, "disagree": disagree},
        "gaps": gaps,
        "read_me": [
            "bps are of NAV: realised on the NAV of the sell date, unrealised on the NAV of the as-of date, so a "
            "larger position moves a decision's figure more.",
            "A buy lot is credited to the decision that governed the BUY (fill_tags class 'tagged'). A followed "
            "sell is marked on its own decision: shares times (proceeds per share minus the later price) over NAV "
            "on the sale day. Positive means the sale avoided a fall. The later price is the close at Horizon-days "
            "from the entry, else Review-by, and never sooner than 30 days after the sale, once that date has "
            "passed; otherwise the latest close, an open mark. sell_avoided_bps is already inside total_bps, so "
            "hit rate and payoff still count the decision once. The close is read under the map, else the code "
            "stored on the fill. It is already on today's split basis. The sale-day exchange rate converts it. "
            "A series that quotes in another currency than the fill is converted from that currency at the sale day.",
            "Orders classed against sit in overrides, keyed by decision, and out of the decision hit rate. An "
            "overriding buy keeps its lot result (buy_bps). An overriding sell is the followed-sell mark with the "
            "sign reversed (sell_bps: positive means the price rose). The call was right when the override lost: "
            "call_credit_bps is minus the buy lots plus the reversed sell mark, and the table's hit rate and payoff "
            "are on that credit.",
            "WAIT-FOR triggers are checked when closes are read, so a buy after a fired trigger is tagged. The "
            "offline run skips that read and says so in gaps; the buy then stays against.",
            "Buys classed neutral, off_committee or before_first_decision sit in buckets and out of hit rate and payoff.",
            "FIFO per symbol in GBP per share, commission and transfer tax included, fills restated in today's shares "
            "across splits. The French, Italian and Spanish transaction taxes are worked out from the statute: the "
            "broker charges them apart from the trade, so broker_check leaves them out and cannot confirm them.",
            "broker_check.average_cost names sell orders the broker priced at the average cost of the shares held. "
            "The ledger still closes the oldest lots, which is the cost the open position carries when it can be "
            "checked. The broker's realised total converts that average-cost figure at the sell's exchange rate, so "
            "the two totals need not match on those orders.",
            "pre_history holds shares bought before the trade history starts, rebuilt as one opening lot per symbol "
            "at the front of FIFO and valued from the broker's realised P&L; when predates_first_decision is true "
            "none of it can belong to a decision, so it cannot add evidence to hit rate or payoff.",
            "Hit rate and payoff treat each decision as one observation. Few decisions means wide error: do not "
            "reweight a seat on fewer than 30 resolved calls.",
            "Nothing here is a recommendation to trade.",
        ],
    }


def fetch_closes_default(yahoo, start, end):
    """Split-adjusted daily closes, not dividend-adjusted, from `start` through `end` (ISO dates, both inclusive), in Yahoo's quote
    units. Read with Ticker.history(start, end), which common.py's shim serves for a start and an end.
    Raises when no close comes back."""
    import yfinance as yf
    end_excl = (datetime.date.fromisoformat(str(end)[:10]) + datetime.timedelta(days=1)).isoformat()

    def _download():
        df = yf.Ticker(yahoo).history(start=str(start)[:10], end=end_excl, auto_adjust=False, actions=True)
        if df is None or df.empty or "Close" not in getattr(df, "columns", []):
            raise ValueError(f"no prices for {yahoo}")
        df = _repair_quote_prices(df, yahoo)
        splits = split_events(df)
        s = df["Close"].dropna()
        if s.empty:
            raise ValueError(f"no prices for {yahoo}")
        idx = pd.to_datetime(s.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_localize(None)
        s = s.copy()
        s.index = idx.normalize()
        s.attrs["stock_splits"] = {d.strftime("%Y-%m-%d"): float(v) for d, v in splits.items()}
        return s
    return _cached("ledger_closes", f"{yahoo}|{start}|{end}|splits|quote-units", lambda: _retry(_download, no_retry=(ValueError,)))


def fetch_splits_default(yahoo, start):
    """[(ex-date ISO, ratio)] from Yahoo's split events since `start`; raises when Yahoo serves no split column."""
    import yfinance as yf
    from common import _cached, _retry

    def _download():
        df = yf.Ticker(yahoo).history(start=start, auto_adjust=False, actions=True)
        if df is None or df.empty or "Stock Splits" not in df.columns:
            raise ValueError(f"no split history for {yahoo}")
        sp = df["Stock Splits"]
        return [(d.strftime("%Y-%m-%d"), float(v)) for d, v in sp.items()
                if v and v > 0 and d.strftime("%Y-%m-%d") >= start]
    return _cached("ledger_splits", f"{yahoo}|{start}", lambda: _retry(_download, no_retry=(ValueError,)))


def read_splits(trades, fetch=fetch_splits_default):
    """({symbol: events}, [symbols not read]) for every stock symbol in trades.csv. A symbol listed on more than
    one venue is read from the first Yahoo code that answers: reading both would apply its splits twice.
    A symbol in common.IBKR_YAHOO is tried under that code first: trades.csv keeps the code a fill was given
    when it was stored, which misses a mapping added since."""
    stk = trades[trades["sec_type"] == "STK"] if len(trades) else trades
    start = str(trades["trade_time"].min())[:10] if len(trades) else None
    codes = {}
    for s, y in zip(stk["symbol"], stk["yahoo"]):
        for c in (IBKR_YAHOO.get(s), y if isinstance(y, str) and y else yahoo_symbol(s)):
            if c and c not in codes.setdefault(s, []):
                codes[s].append(c)
    out, missed = {}, []
    for sym in sorted(codes):
        for y in codes[sym]:
            try:
                out[sym] = fetch(y, start)
                break
            except Exception:
                continue
        else:
            missed.append(sym)
    return out, missed


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", required=True, help="folder holding trades.csv, nav.csv, positions.csv")
    ap.add_argument("--decisions", default=os.path.join(ROOT, "decisions"))
    ap.add_argument("--log", default=os.path.join(ROOT, "DECISION_LOG.md"))
    ap.add_argument("--window-days", type=int, default=30)
    ap.add_argument("--asof")
    ap.add_argument("--no-splits", action="store_true",
                    help="offline: skip Yahoo splits, sale marks and WAIT-FOR closes")
    ap.add_argument("--out-dir")
    a = ap.parse_args()
    trades = perf_store.read("trades", a.data_dir)
    nav = perf_store.read("nav", a.data_dir)
    asof = a.asof or str(nav.sort_values("date")["date"].iloc[-1])
    splits, missed = (None, []) if a.no_splits else read_splits(trades)
    closes_fn = marks_fn = None
    if not a.no_splits:
        def closes_fn(yahoo, start, _asof=asof):
            return fetch_closes_default(yahoo, _as_date(start).isoformat(), _asof)

        def marks_fn(yahoo, start, end, _asof=asof):
            return major_closes(yahoo, fetch_closes_default(yahoo, start, end or _asof))
    res = build(load_entries(a.log, a.decisions), trades, nav,
                perf_store.read("positions", a.data_dir), a.window_days, asof, splits,
                closes_fn=closes_fn, marks_fn=marks_fn)
    if missed:
        res["splits"]["not_read"] = missed
        res["gaps"].append("Yahoo gave no split history for: " + ", ".join(missed)
                           + " (taken as unsplit; a split there shows as a quantity disagreement)")
    if a.out_dir:
        os.makedirs(a.out_dir, exist_ok=True)
        path = os.path.join(a.out_dir, f"decision_ledger-{res['asof']}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(res, fh, indent=2)
        res["wrote"] = [path]
    jprint(res)


if __name__ == "__main__":
    main_guard(main)
