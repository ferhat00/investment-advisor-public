"""Escalation: book-level sell calls that are reissued run after run and never executed (ticket G-06).

Reads one or more trade_history.json exports (read-only; fill_tags.load_trades, merged by trade_id) and the
decision log. For every still-open book-level call (a decision whose Ticker(s) starts with BOOK, e.g. a
DE-RISK naming lines to trim) it reads the lines the call says to SELL and checks the broker orders for a
matching SELL inside the call's window. No network. Quantities, prices, amounts and P&L are never written
to the output: only tickers, dates, DEC ids, stance tokens, counts and plain sentences.

CLI:
  python tools/escalation.py --trades <trade_history.json> [--trades ...] [--decisions decisions]
         [--log DECISION_LOG.md] [--window-days 30] [--min-repeats 3]
  -> JSON on stdout. The same block appears in the daily digest (decision_review.py digest --trades ...).

Definitions (window = the call date to call date + window-days):
  executed     a SELL order on the leg inside the window
  pending      not executed, and the window ends after the last fill in the data (it is not over yet)
  unexecuted   not executed, and the window is closed
  call status  executed (every sell leg executed) | partial | pending | not_executed
  leg streak   the most recent consecutive calls (pending ones left out) that named the leg as a sell and
               left it unexecuted; the leg is listed at min-repeats or more
  call streak  the most recent consecutive calls (pending ones left out) with status not_executed; the
               calls are listed at min-repeats or more
Close a call you chose not to follow with `decision_review.py close <DEC-ID> --outcome "declined - <reason>"`;
it then drops out of this check. Legs are read from the decision's sentences, so check each row against
the decision text. Nothing here is a recommendation to trade.
"""
import argparse
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import IBKR_YAHOO, jprint, main_guard  # noqa: E402
import decision_scoring as ds  # noqa: E402
import fill_tags  # noqa: E402
from adherence import is_book_entry, load_entries  # noqa: E402

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

READ_ME = [
    "A leg streak is the number of most recent book-level calls in a row that told you to sell the line and "
    "were not followed by a sell of it inside the window.",
    "A call streak is the number of most recent book-level calls in a row where none of the sell lines was sold.",
    "A call whose window is still open (the fills do not yet cover it) is left out, so it neither extends nor "
    "breaks a streak.",
    "Legs are read from the decision's sentences, so each row should be checked against the decision text.",
    "A call closed as declined (or superseded, or any other closed outcome) drops out of this check.",
    "Nothing here is a recommendation to trade.",
]


def _date(s):
    try:
        return datetime.date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def _is_open(e):
    oc = (e.get("outcome_raw") or "").strip().lstrip("*_` ").lower()
    return oc == "" or oc.startswith("open")


def _empty(window_days, min_repeats, gaps, cov=None):
    return {"window_days": window_days, "min_repeats": min_repeats, "legs": [], "calls": [], "call_streak": 0,
            "coverage": cov or {"first_fill_date": None, "last_fill_date": None, "book_calls_considered": 0,
                                "calls_pending": 0, "calls_without_sell_legs": 0},
            "gaps": gaps, "read_me": list(READ_ME)}


def _trailing(items, pred):
    """Trailing run of items satisfying pred (items in date order)."""
    run = []
    for it in reversed(items):
        if not pred(it):
            break
        run.append(it)
    return run[::-1]


def repeated_unexecuted(entries, trades, window_days=30, min_repeats=3):
    """Book-level sell calls reissued and still unexecuted. Pure: entries and trades are passed in."""
    orders = fill_tags._orders(trades or [])
    if not orders:
        return _empty(window_days, min_repeats, ["no stock orders in the fills supplied; nothing to check"])
    dates = [_date(o["date"]) for o in orders]
    first_fill, last_fill = min(dates), max(dates)
    known = {o["symbol"] for o in orders} | set(IBKR_YAHOO)
    sells = [(o, _date(o["date"])) for o in orders if o["side"] == "SELL"]

    def names(o):
        return {o["symbol"], o["symbol"].rstrip("."), o["yahoo"]}

    def sells_in(leg, lo, hi):
        keys = {leg, leg.rstrip(".")}
        return [d for o, d in sells if keys & names(o) and (lo is None or d >= lo) and (hi is None or d <= hi)]

    calls, no_sell, gaps = [], 0, []
    for e in entries:
        if not (is_book_entry(e.get("tickers")) and _is_open(e)):
            continue
        d = _date(e.get("date"))
        if d is None or not first_fill <= d <= last_fill:
            continue
        dirn = fill_tags.direction(e.get("stance_raw"))
        default = dirn if dirn in ("buy", "sell", "hold") else None
        legs = fill_tags.book_leg_dirs(e.get("tickers"), e.get("stance_raw"), known, default)
        sell_legs = [lg for lg, v in legs.items() if v == "sell"]
        if not sell_legs:
            no_sell += 1
            continue
        end = d + datetime.timedelta(days=window_days)
        status = {}
        for lg in sell_legs:
            if sells_in(lg, d, end):
                status[lg] = "executed"
            elif end > last_fill:
                status[lg] = "pending"
            else:
                status[lg] = "unexecuted"
        vals = list(status.values())
        n_ex = vals.count("executed")
        if n_ex == len(vals):
            cs = "executed"
        elif n_ex:
            cs = "partial"
        elif "pending" in vals:
            cs = "pending"
        else:
            cs = "not_executed"
        calls.append({"id": e["id"], "date": d, "stance": ds.graded_stance(e.get("stance_raw")),
                      "legs": status, "status": cs})
    calls.sort(key=lambda c: (c["date"], c["id"]))

    by_leg = {}
    for c in calls:
        for lg, st in c["legs"].items():
            if st != "pending":
                by_leg.setdefault(lg, []).append((c, st))
    legs_out = []
    for lg, rows in by_leg.items():
        run = _trailing(rows, lambda r: r[1] == "unexecuted")
        if len(run) < min_repeats:
            continue
        last_sell = sells_in(lg, None, None)
        legs_out.append({"ticker": lg, "calls": len(rows), "executed": sum(1 for _, s in rows if s == "executed"),
                         "unexecuted_streak": len(run), "decisions": [c["id"] for c, _ in run],
                         "first_date": run[0][0]["date"].isoformat(), "last_date": run[-1][0]["date"].isoformat(),
                         "last_sell_date": max(last_sell).isoformat() if last_sell else None})
    legs_out.sort(key=lambda g: (-g["unexecuted_streak"], g["ticker"]))

    live = [c for c in calls if c["status"] != "pending"]
    run = _trailing(live, lambda c: c["status"] == "not_executed")
    call_rows = [{"id": c["id"], "date": c["date"].isoformat(), "stance": c["stance"],
                  "legs_named": len(c["legs"]), "legs_executed": list(c["legs"].values()).count("executed"),
                  "status": c["status"]} for c in run] if len(run) >= min_repeats else []
    return {"window_days": window_days, "min_repeats": min_repeats, "legs": legs_out, "calls": call_rows,
            "call_streak": len(run),
            "coverage": {"first_fill_date": first_fill.isoformat(), "last_fill_date": last_fill.isoformat(),
                         "book_calls_considered": len(calls),
                         "calls_pending": sum(1 for c in calls if c["status"] == "pending"),
                         "calls_without_sell_legs": no_sell},
            "gaps": gaps, "read_me": list(READ_ME)}


def main():
    ap = argparse.ArgumentParser(description="Book-level sell calls reissued and still unexecuted (read-only)")
    ap.add_argument("--trades", action="append", required=True, help="trade_history.json (repeatable)")
    ap.add_argument("--decisions", default=os.path.join(ROOT, "decisions"))
    ap.add_argument("--log", default=os.path.join(ROOT, "DECISION_LOG.md"))
    ap.add_argument("--window-days", type=int, default=30)
    ap.add_argument("--min-repeats", type=int, default=3)
    a = ap.parse_args()
    jprint(repeated_unexecuted(load_entries(a.log, a.decisions), fill_tags.load_trades(a.trades),
                               a.window_days, a.min_repeats))


if __name__ == "__main__":
    main_guard(main)
