"""Working orders: what is resting at the broker, and which held lines contradict their latest decision.

Pure and offline. It only READS the saved result of the allowed read-only `get_account_orders` call
(<run>/ibkr_orders.json); it never calls the broker and never creates, changes or cancels an order.

CLI (read-only): python tools/working_orders.py <run>/ibkr_orders.json -> tickers, sides, types, status.

Two functions:
  parse_orders(raw)  the saved orders read -> {read, orders, working, unparsed, gaps}. `raw` None means the
                     orders were NOT read (state unknown); an empty list means the broker said nothing rests.
  reconcile(rows, entries, working, asof, window_days)
                     held lines whose latest open decision says sell or avoid, and unheld lines whose latest
                     open decision says hold, each with whether a working order in that direction exists.

The reconcile output carries tickers, decision ids, dates, stance tokens, statuses and booleans only: no
quantities or prices. Nothing here is a recommendation to trade.
"""
import datetime
import re

WORKING_STATUSES = frozenset({"NEW", "SUBMITTED", "PRESUBMITTED", "PENDINGSUBMIT", "PENDING_SUBMIT",
                              "PARTIALLY_FILLED", "PARTIALLYFILLED", "PREPARED"})
NOT_WORKING_STATUSES = frozenset({"FILLED", "CANCELLED", "CANCELED", "INACTIVE", "EXPIRED", "REJECTED"})
TIFS = ("DAY", "GTC", "IOC", "OPG", "GTD", "DTC", "FOK")
_DESC = re.compile(r"^\s*(buy|sell)\s+([\d,.]+)\s+(\S+)", re.I)


def _num(v):
    """Float from a number or a string with thousands commas; None when absent or unparseable."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return None


def _tif(secondary):
    if not isinstance(secondary, str):
        return None
    last = secondary.split(",")[-1].strip()
    for t in TIFS:
        if last.upper() == t:
            return "Day" if t == "DAY" else t
    return None


def _clean_ticker(tok):
    tok = (tok or "").split("@", 1)[0].strip()
    return tok or None


def parse_orders(raw):
    """Parse the saved `get_account_orders` result (dict with an `orders` list, a bare list, or None)."""
    if raw is None:
        return {"read": False, "orders": [], "working": [], "unparsed": 0,
                "gaps": ["orders not read: the state of resting orders is unknown"]}
    if isinstance(raw, dict):
        if not isinstance(raw.get("orders"), list):
            raise ValueError("orders result is a dict without an `orders` list")
        items = raw["orders"]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError(f"orders result must be a list or a dict with `orders`, got {type(raw).__name__}")
    orders, gaps, unparsed = [], [], 0
    for i, o in enumerate(items):
        oid = o.get("order_id") if isinstance(o, dict) else None
        label = f"order {oid}" if oid is not None else f"order #{i}"
        if not isinstance(o, dict):
            unparsed += 1
            gaps.append(f"{label}: not parsed")
            continue
        desc = o.get("primary_description")
        m = _DESC.match(desc) if isinstance(desc, str) else None
        ticker = _clean_ticker(str(o.get("ticker") or o.get("symbol") or "")) or (
            _clean_ticker(m.group(3)) if m else None)
        side = str(o.get("side") or "").strip().upper() or (m.group(1).upper() if m else "")
        if ticker is None or side not in ("BUY", "SELL"):
            unparsed += 1
            gaps.append(f"{label}: ticker or side not determined")
            continue
        status = str(o.get("order_status") or o.get("status") or "").strip().upper()
        remaining = _num(o.get("remaining_shares_qty"))
        if status in WORKING_STATUSES:
            working = remaining != 0
        elif status in NOT_WORKING_STATUSES:
            working = False
        else:
            working = True
            gaps.append(f"{label}: unknown status {status or '(none)'!r}, treated as working")
        orders.append({
            "order_id": oid, "ticker": ticker, "side": side, "order_type": o.get("order_type"),
            "tif": _tif(o.get("secondary_description")), "status": status or None, "working": working,
            "total_qty": _num(o.get("total_shares_qty")), "remaining_qty": remaining,
            "limit_price": _num(o.get("limit_price")), "order_time": o.get("order_time")})
    return {"read": True, "orders": orders, "working": [x for x in orders if x["working"]],
            "unparsed": unparsed, "gaps": gaps}


def row_keys(ticker, yahoo=None):
    """Symbol forms a line can be matched by (upper-cased): itself, without a trailing dot, its Yahoo symbol."""
    ks = {ticker, ticker.rstrip(".")}
    if yahoo:
        ks.add(yahoo)
    return {k.upper() for k in ks if k}


def resting(working, ticker, side, yahoo=None):
    """True/False: a working order on this ticker in this side ('BUY'/'SELL') exists; None when the orders
    were not read (`working` is None)."""
    if working is None:
        return None
    ks = {k.rstrip(".") for k in row_keys(ticker, yahoo)}
    return any(o["side"] == side and (o["ticker"] or "").upper().rstrip(".") in ks for o in working)


def _is_open(outcome_raw):
    t = (outcome_raw or "").lstrip("*_` \t").lower()
    return t == "" or t.startswith("open")


def _date(s):
    return datetime.date.fromisoformat(str(s)[:10])


STALE_DAYS = 30


def reconcile(rows, entries, working, asof=None, window_days=None, stale_days=STALE_DAYS):
    """Held lines that contradict their latest open decision (see module docstring). An item whose
    decision is more than `stale_days` old is kept but marked `stale`, and counted apart."""
    import decision_scoring as ds
    import fill_tags as ft
    from adherence import is_book_entry
    from common import IBKR_YAHOO, yahoo_symbol

    rows = list(rows or [])
    known = {r["ticker"] for r in rows if r.get("ticker")} | set(IBKR_YAHOO)
    asof_d = _date(asof) if asof else None
    descs = []
    for e in entries or []:
        if not e.get("date") or not _is_open(e.get("outcome_raw")):
            continue
        try:
            d = _date(e["date"])
        except ValueError:
            continue
        if asof_d is not None and (d > asof_d or (window_days is not None
                                                  and (asof_d - d).days > window_days)):
            continue
        stance = e.get("stance_raw")
        dirn = ft.direction(stance)
        desc = {"id": e["id"], "date": e["date"], "d": d, "stance": ds.graded_stance(stance or ""),
                "dir": dirn, "legs": None, "keys": None, "names": [], "scope": "book"}
        if is_book_entry(e.get("tickers")):
            desc["legs"] = ft.book_leg_dirs(e.get("tickers"), stance, known,
                                            dirn if dirn in ("buy", "sell", "hold") else None)
        else:
            stances = ds.entry_leg_stances(e)
            tks = list(stances) if stances else ft.entry_tickers(e.get("tickers"))
            if not tks:
                continue
            desc["stances"] = stances
            desc["keys"] = set().union(*(ft._keys(t) for t in tks))
            desc["names"] = tks
            desc["scope"] = "ticker" if len(tks) == 1 else "multi"
        descs.append(desc)

    def latest(ticker, yahoo, keys):
        best = None
        for desc in descs:
            stance = desc["stance"]
            if desc["legs"] is not None:
                leg = next((k for k in keys if k in desc["legs"]), None)
                if leg is None:
                    continue
                dirn = desc["legs"][leg]
            elif desc["stances"]:
                leg = ft.matching_entry_ticker(desc["stances"], ticker, yahoo)
                if leg is None:
                    continue
                stance = desc["stances"][leg]
                dirn = ft.direction(stance)
            elif desc["keys"] & keys:
                dirn = desc["dir"]
            else:
                continue
            if best is None or (desc["date"], desc["id"]) > (best[0]["date"], best[0]["id"]):
                best = (desc, dirn, stance)
        return best

    held, held_keys, universe = [], set(), {}
    for r in rows:
        tk = r.get("ticker")
        if not tk:
            continue
        keys = {tk, tk.rstrip(".")} | ({r["yahoo"]} if r.get("yahoo") else set())
        if (r.get("qty") or 0) > 0:
            held.append((tk, r.get("yahoo"), keys))
            held_keys |= {k.upper().rstrip(".") for k in keys}
        else:
            universe.setdefault(yahoo_symbol(tk.rstrip(".")), (tk, r.get("yahoo"), keys))
    for desc in descs:
        for t in (desc["legs"] if desc["legs"] is not None else desc["names"]):
            universe.setdefault(yahoo_symbol(t.rstrip(".")),
                                (t, None, {t, t.rstrip("."), yahoo_symbol(t.rstrip("."))}))

    items = []

    def add(tk, yahoo, keys, status, hit):
        desc, _, stance = hit
        age = (asof_d - desc["d"]).days if asof_d is not None else None
        items.append({
            "ticker": tk, "status": status, "decision": desc["id"], "decision_date": desc["date"],
            "stance": stance, "scope": desc["scope"],
            "days_since_decision": age,
            "stale": (age > stale_days) if age is not None and stale_days is not None else None,
            "resting_sell": resting(working, tk, "SELL", yahoo),
            "resting_buy": resting(working, tk, "BUY", yahoo)})

    for tk, yahoo, keys in held:
        hit = latest(tk, yahoo, keys)
        if hit is None:
            continue
        if hit[1] == "sell":
            add(tk, yahoo, keys, "held_with_open_sell_call", hit)
        elif hit[1] == "avoid":
            add(tk, yahoo, keys, "held_against_avoid", hit)
    seen = set()
    for _, (tk, yahoo, keys) in sorted(universe.items()):
        if {k.upper().rstrip(".") for k in keys} & held_keys:
            continue
        hit = latest(tk, yahoo, keys)
        if hit is not None and hit[1] == "hold" and tk not in seen:
            seen.add(tk)
            add(tk, yahoo, keys, "not_held_against_hold", hit)
    items.sort(key=lambda x: (x["status"], x["ticker"]))
    counts, counts_recent = {}, {}
    for x in items:
        counts[x["status"]] = counts.get(x["status"], 0) + 1
        if not x["stale"]:
            counts_recent[x["status"]] = counts_recent.get(x["status"], 0) + 1
    return {"items": items, "counts": counts, "counts_recent": counts_recent, "stale_days": stale_days,
            "read_me": _read_me(window_days, stale_days)}


def _read_me(window_days, stale_days=STALE_DAYS):
    return [
        (f"stale: the decision is more than {stale_days} days old. Many open entries are never closed, so a "
         "stale item is usually a call overtaken by later trading and belongs in the lapsed-entry sweep; "
         "counts_recent leaves stale items out." if stale_days is not None else
         "No staleness marker is applied."),
        "held_with_open_sell_call: the line is still held and its latest open decision says sell "
        "(EXIT, SELL, TRIM, DE-RISK, REDUCE). held_against_avoid: held, and its latest open decision is "
        "PASS or AVOID. not_held_against_hold: not held, and its latest open decision says keep it (HOLD).",
        "An open sell call with a resting sell order is waiting on the broker, not ignored. resting_sell / "
        "resting_buy are True or False when the orders were read and None when they were not: None is "
        "unknown, not 'no order'.",
        "TRIM is reported like a sell because the target quantity is in the decision's prose, not in a "
        "field; a trim may already be partly done.",
        "Legs of a book-level call are read from its sentences (the last action word before the name), so "
        "each book-scope row should be checked against the decision text.",
        ("No age limit is applied: an old open call still counts until it is closed."
         if window_days is None else f"Only decisions dated within {window_days} days before the as-of date count."),
        "Nothing here is a recommendation to trade.",
    ]


def main():
    """Read-only: summarise a saved get_account_orders result (tickers, sides, types, status only)."""
    import argparse
    import json
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from common import jprint
    ap = argparse.ArgumentParser(description="Summarise a saved, read-only orders pull (ibkr_orders.json)")
    ap.add_argument("orders_file", help="<run>/ibkr_orders.json: the saved get_account_orders result")
    a = ap.parse_args()
    with open(a.orders_file, encoding="utf-8") as fh:
        res = parse_orders(json.load(fh))
    keep = ("ticker", "side", "order_type", "tif", "status", "working", "order_time")
    jprint({"read": res["read"], "working_count": len(res["working"]),
            "orders": [{k: o.get(k) for k in keep} for o in res["orders"]],
            "unparsed": res["unparsed"], "gaps": res["gaps"]})


if __name__ == "__main__":
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from common import main_guard
    main_guard(main)
