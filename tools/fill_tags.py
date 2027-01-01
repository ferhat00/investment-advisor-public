"""Fill tags: maps every broker stock ORDER to the committee decision that governed it, or marks it off-committee.

Reads one or more trade_history.json exports (read-only; trade_stats.load, merged by trade_id) and the
decision log. Reports the class of each order, orders per week, and re-buys soon after a loss-making exit.
No network unless --prices. Quantities, prices, amounts and P&L are never written to the output: only
classes, dates, tickers, DEC ids, stance tokens, counts and percentages.

CLI:
  python tools/fill_tags.py --trades <trade_history.json> [--trades ...] [--decisions decisions]
         [--log DECISION_LOG.md] [--window-days 30] [--rebuy-days N] [--buys-per-week-limit N]
         [--asof YYYY-MM-DD] [--prices] [--out-dir audits]
  -> JSON on stdout; with --out-dir also writes <out-dir>/fill_tags-<asof>.json
  --rebuy-days and --buys-per-week-limit default to the policy in config/policy.json (rebuy_cooling_off_days,
  new_buy_tickets_per_week.max); without that file the defaults are 30 days and no limit. The output's
  `policy` block says whether each came from the flag, the policy or the default.
  --asof defaults to the last fill date. Without --prices the run is fully offline (no turnover share, WAIT-FOR
  triggers not evaluated).

An order is every fill with the same order_id (stock fills only, BUY/SELL). It is matched by DATE to the latest
decision naming that ticker (alone or in a list; or a book-level entry naming it) logged in
[order date - window-days, order date], or in the window after a waiting level is reached with --prices:
  tagged                the order is in the direction the governing decision called (BUY/ADD/fired WAIT-FOR -> buy;
                        TRIM/EXIT/SELL/DE-RISK/REDUCE -> sell)
  against               the order is opposite (sell on BUY, buy on EXIT/PASS/AVOID, sell on HOLD, buy on an
                        untriggered WAIT-FOR/WATCH)
  neutral               the decision does not speak to the order (buy on HOLD, sell on PASS/AVOID/WAIT-FOR,
                        or a non-directional stance)
  off_committee         no decision on that ticker inside the window
  before_first_decision the order predates the first logged decision (excluded from every rate and share)
Re-buy after a loss: a BUY on a name sold at a realised loss (earlier order, same symbol) within --rebuy-days.
"""
import argparse
import datetime
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard, yahoo_symbol, listing_yahoo, IBKR_YAHOO  # noqa: E402
import trade_stats  # noqa: E402
import decision_review as dr  # noqa: E402
import decision_scoring as ds  # noqa: E402
from adherence import (load_entries, is_book_entry, _d,  # noqa: E402
                       BUY_TOKENS, SELL_TOKENS, HOLD_TOKENS, AVOID_TOKENS, WAIT_TOKENS)

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

CLASSES = ("tagged", "against", "neutral", "off_committee", "before_first_decision")
IN_SCOPE = ("tagged", "against", "neutral", "off_committee")
# A Ticker(s) field is read up to the first qualifier: what follows names peers or a screen, not the call.
_DASH = re.compile(r"\u2014|\s-\s")
_CUT = re.compile(r"[;(]|\b(?:peers?|screen|basket|context|broader|reference|universe|scan)\b", re.I)


def _is_label(tok):
    """A word that is a label, not a symbol: over five letters with no suffix or digit ('CLUSTER'), or a
    hyphenated word whose tail is over three characters ('AI-INFRA'; 'BRK-B', 'NOVO-B.CO' and 'BTC-USD' stay)."""
    if "-" in tok:
        return len(tok.split(".", 1)[0].rsplit("-", 1)[-1]) > 3
    return tok.isalpha() and len(tok) > 5


def entry_tickers(raw):
    """Symbols a decision's Ticker(s) field names as its call, in order, split by decision_scoring.split_tickers.
    Only the part up to the first qualifier (peers, screen, a bracket, ';') is split: the scorer also grades a
    screened basket, but an order in a name that was only screened does not follow the decision. When the field
    is written 'LABEL - tickers' the label names nothing, so the first dash-separated part that names a ticker
    is used."""
    for seg in _DASH.split(raw or ""):
        head = _CUT.split(seg, maxsplit=1)[0]
        out = [t for t in ds.split_tickers(head)[0] if not _is_label(t)]
        if out:
            return out
    return []


def _keys(tk):
    """Forms an order can match a decision ticker by: itself, its mapped Yahoo symbol, and the part before
    an exchange suffix ('TURU.L' -> 'TURU', '0883.HK' -> '883'), which is how the broker names the line."""
    ks = {tk, yahoo_symbol(tk)}
    if "." in tk.rstrip("."):
        base = tk.split(".", 1)[0]
        ks.add(base)
        if base.isdigit():
            ks.add(base.lstrip("0") or "0")
    return ks


_VERBS = {**{v: "sell" for v in ("EXIT", "TRIM", "SELL", "CUT", "REDUCE", "ROTATE")},
          **{v: "hold" for v in ("HOLD", "KEEP")}, **{v: "buy" for v in ("BUY", "ADD")}}
_NEGATE = frozenset({"NO", "ZERO", "HALT", "BLOCK", "NOT", "STOP", "WITHOUT"})


def book_leg_dirs(tickers_raw, stance_raw, known, default):
    """{leg: 'buy' | 'sell' | 'hold'} for a book-level entry, read from its Ticker(s) field and then its
    stance text (the first mention of a line wins). A leg is a known symbol written in upper case (a
    trailing '.' or an exchange suffix is tried stripped; numbers under four digits are share counts).
    Each leg takes the last action word written before it in the same text, in any case and singular or
    plural: sell (EXIT, TRIM, SELL, CUT, REDUCE, ROTATE), hold (HOLD, KEEP) or buy (BUY, ADD). An action
    word right after NO, ZERO, HALT, BLOCK, NOT, STOP or WITHOUT ('zero adds', 'HALT-ADDS') is skipped.
    With no action word before it a leg takes `default` (the entry's own direction); a leg with no
    direction at all is dropped."""
    out = {}
    for text in (tickers_raw, stance_raw):
        state, prev, prev2 = default, "", ""
        for tok in re.split(r"[^A-Za-z0-9.]+", text or ""):
            if not tok:
                continue
            up = tok.upper()
            verb = _VERBS.get(up) or (_VERBS.get(up[:-1]) if up.endswith("S") else None)
            negated = prev in _NEGATE or prev2 in _NEGATE
            prev, prev2 = up, prev
            if verb:
                if not negated:
                    state = verb
                continue
            if tok != up or state is None:
                continue
            for t in dict.fromkeys((tok, tok.rstrip("."), tok.split(".", 1)[0])):
                if t and not (t.isdigit() and len(t) < 4) and t in known:
                    out.setdefault(t, state)
                    break
    return out


def load_trades(paths):
    """Merged trade records from several exports, de-duplicated by trade_id."""
    seen, out = set(), []
    for p in paths:
        for t in trade_stats.load(p):
            tid = t.get("trade_id")
            if tid in seen:
                continue
            seen.add(tid)
            out.append(t)
    return out


def direction(stance_raw):
    """buy / sell / hold / avoid / wait / other, from the stance token."""
    tok = ds.graded_stance(stance_raw or "")
    if tok in BUY_TOKENS:
        return "buy"
    if tok in SELL_TOKENS:
        return "sell"
    if tok in HOLD_TOKENS:
        return "hold"
    if tok in AVOID_TOKENS:
        return "avoid"
    if tok in WAIT_TOKENS:
        return "wait"
    return "other"


def _orders(trades):
    """Stock fills grouped into orders (internal _value / _realized are never emitted)."""
    groups = {}
    for i, t in enumerate(trades):
        if t.get("sec_type") != "STK" or t.get("side") not in ("BUY", "SELL") or not t.get("trade_time"):
            continue
        groups.setdefault(t.get("order_id") if t.get("order_id") is not None else f"_fill{i}", []).append(t)
    orders = []
    for fills in groups.values():
        first = min(fills, key=lambda f: f["trade_time"])
        sym = first["symbol"]
        orders.append({
            "date": first["trade_time"][:10], "time": first["trade_time"], "symbol": sym,
            "yahoo": yahoo_symbol(sym), "price_yahoo": listing_yahoo(sym, first.get("yahoo")),
            "side": first["side"], "n_fills": len(fills),
            "currency": first.get("currency"), "key": str(first.get("order_id")) if first.get("order_id") is not None else None,
            "_value": (sum(abs(f["net_amount"]) for f in fills)
                       if all(f.get("net_amount") is not None for f in fills) else None),
            "_realized": sum(f.get("realized_pnl") or 0 for f in fills),
        })
    orders.sort(key=lambda o: (o["time"], o["symbol"]))
    return orders


def _verdict(dirn, side):
    if dirn == "buy":
        return "tagged" if side == "BUY" else "against"
    if dirn == "sell":
        return "tagged" if side == "SELL" else "against"
    if dirn == "hold":
        return "against" if side == "SELL" else "neutral"
    if dirn in ("avoid", "wait"):
        return "against" if side == "BUY" else "neutral"
    return "neutral"


def _counts(rows):
    return {c: sum(1 for r in rows if r["class"] == c) for c in IN_SCOPE}


def matching_entry_ticker(tickers, symbol, yahoo, listing=None):
    """A known listing disambiguates broker codes shared by more than one venue."""
    listing = listing or yahoo
    if listing in tickers:
        return listing
    keys = {yahoo, symbol, symbol.rstrip(".")}
    matches = [tk for tk in tickers if _keys(tk) & keys]
    return matches[0] if len(matches) == 1 else None


def build(entries, trades, window_days=30, rebuy_days=30, buys_per_week_limit=None,
          fx_fn=None, closes_fn=None, asof=None, n_files=0, with_keys=False):
    """with_keys adds two join keys to each row for tools/decision_ledger.py, both left out of the audit
    output: `order_key`, the broker order_id, and `entry_index`, the governing decision's position in
    `entries` (legacy blocks can share an id and a date)."""
    orders = _orders(trades)
    gaps = []
    known = {o["symbol"] for o in orders} | set(IBKR_YAHOO)
    dated = [(i, e) for i, e in enumerate(entries) if e.get("date")]
    first_dec = min((e["date"] for _, e in dated), default=None)
    if not dated:
        gaps.append("no decision entries supplied: every order is before_first_decision")

    decs, matchable = [], {"ticker": 0, "multi": 0, "book": 0, "none": 0}
    for i, e in dated:
        book = is_book_entry(e.get("tickers"))
        dirn = direction(e.get("stance_raw"))
        d = {"id": e["id"], "date": e["date"], "dir": dirn,
             "tok": ds.graded_stance(e.get("stance_raw") or ""), "keys": None, "legs": None, "scope": "book",
             "entry_index": i}
        if book:
            d["legs"] = book_leg_dirs(e.get("tickers"), e.get("stance_raw"), known,
                                      dirn if dirn in ("buy", "sell", "hold") else None)
            if not d["legs"]:
                matchable["none"] += 1
                continue
        else:
            stances = ds.entry_leg_stances(e)
            tks = list(stances) if stances else entry_tickers(e.get("tickers"))
            if not tks:
                matchable["none"] += 1
                continue
            d["stances"] = stances
            d["keys"] = set().union(*(_keys(t) for t in tks))
            d["scope"] = "ticker" if len(tks) == 1 else "multi"
            if closes_fn is not None and (dirn == "wait" or WAIT_TOKENS.intersection(stances.values())):
                d["tickers"] = tks
                d["triggers"] = dr.price_triggers_by_ticker(e, tks)
        matchable[d["scope"]] += 1
        decs.append(d)

    closes_cache, trig_cache, trig_errs = {}, {}, []

    def trigger_fire(d, order, leg):
        tk = leg or matching_entry_ticker(d["tickers"], order["symbol"], order["yahoo"], order["price_yahoo"])
        lines = d["triggers"].get(tk)
        if not lines:
            return None
        start, day = _d(d["date"]), order["date"]
        # Distinct legacy blocks can share a printed id and ticker but set different triggers.
        key = (d["entry_index"], tk, order["price_yahoo"], day)
        if key not in trig_cache:
            def closes(listing):
                # An explicit Trigger can use an unmapped broker code. Do not re-route a known listing or Stance level.
                if listing == order["symbol"] == order["yahoo"] and not lines[0].get("parsed_from_prose"):
                    listing = order["price_yahoo"]
                ck = (listing, start)
                if ck not in closes_cache:
                    closes_cache[ck] = closes_fn(listing, start)
                return closes_cache[ck]

            fire = None
            try:
                fire = dr.first_price_hit(lines, closes, start, _d(day))
            except Exception as ex:
                trig_errs.append(type(ex).__name__)
            trig_cache[key] = fire
        return trig_cache[key]

    def governing(o):
        day = _d(o["date"])
        keys = {o["yahoo"], o["symbol"], o["symbol"].rstrip(".")}
        cands = []
        for d in decs:
            tok, dirn, leg = d["tok"], d["dir"], None
            if d["legs"] is not None:
                book_leg = next((k for k in (o["symbol"], o["yahoo"], o["symbol"].rstrip(".")) if k in d["legs"]), None)
                if book_leg is None:
                    continue
                dirn = d["legs"][book_leg]
            elif d["stances"]:
                leg = matching_entry_ticker(d["stances"], o["symbol"], o["yahoo"], o["price_yahoo"])
                if leg is None:
                    continue
                tok = d["stances"][leg]
                dirn = direction(tok)
            elif not keys & d["keys"]:
                continue
            ed = _d(d["date"])
            if dirn == "wait" and closes_fn is not None and ed <= day:
                f = trigger_fire(d, o, leg)
                if f and _d(f) <= day <= _d(f) + datetime.timedelta(days=window_days):
                    cands.append((d["date"], d["id"], d, "buy", True, tok))
                    continue
            if ed <= day <= ed + datetime.timedelta(days=window_days):
                cands.append((d["date"], d["id"], d, dirn, False, tok))
        return max(cands, key=lambda c: (c[0], c[1])) if cands else None

    rows = []
    for o in orders:
        row = {"date": o["date"], "ticker": o["symbol"], "yahoo": o["yahoo"], "side": o["side"],
               "n_fills": o["n_fills"], "decision": None, "stance": None, "scope": None,
               "days_since_decision": None}
        if first_dec is None or o["date"] < first_dec:
            row["class"] = "before_first_decision"
        else:
            g = governing(o)
            if g is None:
                row["class"] = "off_committee"
            else:
                _, _, d, dirn, fired, tok = g
                row["class"] = _verdict(dirn, o["side"])
                row.update(decision=d["id"], stance=tok, scope=d["scope"],
                           days_since_decision=(_d(o["date"]) - _d(d["date"])).days)
                if with_keys:
                    row["entry_index"] = d["entry_index"]
                if fired:
                    row["trigger_fired"] = True
        row["_o"] = o
        rows.append(row)

    # re-buy after a loss (lookback uses every STK order, including pre-first-decision sells)
    loss_sells = [o for o in orders if o["side"] == "SELL" and o["_realized"] < 0]
    for r in rows:
        if r["side"] != "BUY":
            continue
        r["rebuy_after_loss"] = False
        r["days_since_loss_exit"] = None
        if r["class"] == "before_first_decision":
            continue
        o = r["_o"]
        ds_ = [(_d(o["date"]) - _d(s["date"])).days for s in loss_sells
               if s["symbol"] == o["symbol"] and s["time"] < o["time"]
               and 0 <= (_d(o["date"]) - _d(s["date"])).days <= rebuy_days]
        if ds_:
            r["rebuy_after_loss"] = True
            r["days_since_loss_exit"] = min(ds_)

    scope_rows = [r for r in rows if r["class"] != "before_first_decision"]
    counts = {c: sum(1 for r in rows if r["class"] == c) for c in CLASSES}
    n_scope = len(scope_rows)
    rates = {c: (round(counts[c] / n_scope, 3) if n_scope else None) for c in IN_SCOPE}

    # turnover share (GBP at current rates; the values themselves are never emitted)
    share = None
    if n_scope:
        if fx_fn is None:
            gaps.append("turnover share not computed: no FX rates supplied (run with --prices)")
        else:
            bad_ccy, no_val, total, by_c = set(), False, 0.0, {c: 0.0 for c in IN_SCOPE}
            rate_cache = {}
            for r in scope_rows:
                o = r["_o"]
                if o["_value"] is None:
                    no_val = True
                    continue
                ccy = o["currency"] or "GBP"
                if ccy not in rate_cache:
                    try:
                        rate_cache[ccy] = fx_fn(ccy)
                    except Exception:
                        rate_cache[ccy] = None
                if not rate_cache[ccy]:
                    bad_ccy.add(ccy)
                    continue
                v = o["_value"] * rate_cache[ccy]
                total += v
                by_c[r["class"]] += v
            if no_val or bad_ccy:
                why = []
                if no_val:
                    why.append("some orders have no net amount")
                if bad_ccy:
                    why.append("no FX rate for " + ", ".join(sorted(bad_ccy)))
                gaps.append("turnover share not computed: " + "; ".join(why))
            elif total <= 0:
                gaps.append("turnover share not computed: zero turnover in scope")
            else:
                share = {c: round(100.0 * by_c[c] / total, 1) for c in IN_SCOPE}

    by_side = {s: _counts([r for r in scope_rows if r["side"] == s]) for s in ("BUY", "SELL")}
    months = sorted({r["date"][:7] for r in scope_rows})
    by_month = {m: _counts([r for r in scope_rows if r["date"][:7] == m]) for m in months}

    offs = {}
    for r in scope_rows:
        if r["class"] == "off_committee":
            offs[r["ticker"]] = offs.get(r["ticker"], 0) + 1
    off_list = [{"ticker": t, "orders": n} for t, n in sorted(offs.items(), key=lambda kv: (-kv[1], kv[0]))][:15]
    against_by = {}
    for r in scope_rows:
        if r["class"] == "against":
            against_by[r["stance"]] = against_by.get(r["stance"], 0) + 1

    buys = [r for r in scope_rows if r["side"] == "BUY"]
    rb = [r for r in buys if r["rebuy_after_loss"]]
    by_cls = {}
    for r in rb:
        by_cls[r["class"]] = by_cls.get(r["class"], 0) + 1
    rebuy = {"buy_orders": len(buys), "count": len(rb),
             "pct_of_buy_orders": round(100.0 * len(rb) / len(buys), 1) if buys else None, "by_class": by_cls}

    weeks_out = _weeks(scope_rows)
    nb = [w["buy_orders"] for w in weeks_out]
    summ = {"weeks": len(weeks_out),
            "buy_orders_mean": round(sum(nb) / len(nb), 2) if nb else None,
            "buy_orders_median": _median(nb), "buy_orders_max": max(nb) if nb else None,
            "limit": buys_per_week_limit}
    if buys_per_week_limit is not None:
        over = sum(1 for n in nb if n > buys_per_week_limit)
        summ["weeks_over_limit"] = over
        summ["weeks_over_limit_pct"] = round(100.0 * over / len(nb), 1) if nb else None

    out_orders = []
    for r in rows:
        x = {k: v for k, v in r.items() if k != "_o"}
        if with_keys:
            x["order_key"] = r["_o"]["key"]
        if r["side"] != "BUY":
            x.pop("rebuy_after_loss", None)
            x.pop("days_since_loss_exit", None)
        out_orders.append(x)
    if trig_errs:
        gaps.append(f"WAIT-FOR trigger prices unavailable for some entries ({sorted(set(trig_errs))[0]}): "
                    "those were classified without prices")
    all_dates = [o["date"] for o in orders]
    return {
        "window_days": window_days, "rebuy_days": rebuy_days,
        "asof": asof or (max(all_dates) if all_dates else None),
        "orders_total": len(orders), "orders_in_scope": n_scope,
        "counts": counts, "rates_in_scope": rates, "share_of_turnover_pct": share,
        "by_side": by_side, "by_month": by_month, "off_committee_by_ticker": off_list,
        "against_by_stance": against_by, "rebuy_after_loss": rebuy,
        "orders_per_week": {"summary": summ, "weeks": weeks_out},
        "orders": out_orders,
        "coverage": {"first_fill_date": min(all_dates) if all_dates else None,
                     "last_fill_date": max(all_dates) if all_dates else None,
                     "first_decision_date": first_dec, "files": n_files,
                     "decisions_by_match": matchable},
        "gaps": gaps,
        "read_me": _read_me(buys_per_week_limit),
    }


def _median(v):
    if not v:
        return None
    s = sorted(v)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _weeks(rows):
    if not rows:
        return []
    ds_ = [_d(r["date"]) for r in rows]
    mon = min(ds_) - datetime.timedelta(days=min(ds_).weekday())
    end = max(ds_)
    out, cur = [], mon
    while cur <= end:
        y, w, _ = cur.isocalendar()
        label = f"{y}-W{w:02d}"
        wk = [r for r in rows if (_d(r["date"]) - mon).days // 7 == (cur - mon).days // 7]
        out.append({"week": label,
                    "buy_orders": sum(1 for r in wk if r["side"] == "BUY"),
                    "sell_orders": sum(1 for r in wk if r["side"] == "SELL"),
                    "names_bought": len({r["ticker"] for r in wk if r["side"] == "BUY"}),
                    "off_committee_orders": sum(1 for r in wk if r["class"] == "off_committee")})
        cur += datetime.timedelta(days=7)
    return out


def _read_me(limit):
    msgs = [
        "tagged: the order went the way the governing decision called. against: it went the opposite way "
        "(sold a BUY name, bought a name called EXIT/PASS/AVOID, sold a HOLD, or bought a WAIT-FOR name before "
        "its trigger). neutral: the decision did not speak to the order (a buy on HOLD, a sell on PASS, or a "
        "non-directional stance). off_committee: no decision on that ticker inside the window. "
        "before_first_decision: older than the first logged decision, left out of every rate and share.",
        "Matching is by date only, so a decision logged later the same day as an order counts as before it.",
        "scope says how the decision was matched: ticker (the decision names one ticker), multi (it names "
        "several and the call is applied to each, which is looser), book (a book-level call naming the "
        "line). decisions_by_match counts decisions of each kind; 'none' cannot govern any order.",
        "In a book-level call each named line takes the last action word written before it (exit, trim, "
        "sell, cut, reduce, rotate; hold, keep; buy, add); with none, it takes the call's own direction. "
        "This reads the sentence, not a field, so check a book-scope row against the decision text before "
        "relying on it.",
        "With prices, a waiting decision uses price Trigger lines or, if none exist, levels in the Stance. "
        "Only the matched ticker's levels count. A price hit does not confirm non-price conditions.",
        "One order can be several fills; the fills of one order are counted once.",
        "The window starts on the decision date, or on the first qualifying price hit for a fired wait. "
        "A slow execution outside the window can show as off_committee.",
        "Turnover share uses current FX rates and the cash amounts of the orders, so it is approximate. "
        "Amounts are used only to form percentages and are never written out.",
        ("No weekly buy limit was supplied, so no week is judged over a limit."
         if limit is None else f"Weeks over the limit count weeks with more than {limit} buy orders."),
        "A re-buy after a loss is a buy on a name sold at a realised loss in an earlier order within the "
        "re-buy window; the loss-making sell may predate the first decision.",
        "Nothing here is a recommendation to trade.",
    ]
    return msgs


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--trades", action="append", required=True)
    ap.add_argument("--decisions", default=os.path.join(ROOT, "decisions"))
    ap.add_argument("--log", default=os.path.join(ROOT, "DECISION_LOG.md"))
    ap.add_argument("--window-days", type=int, default=30)
    ap.add_argument("--rebuy-days", type=int, default=None,
                    help="default: rebuy_cooling_off_days in config/policy.json, else 30")
    ap.add_argument("--buys-per-week-limit", type=int, default=None,
                    help="default: new_buy_tickets_per_week.max in config/policy.json, else none")
    ap.add_argument("--asof")
    ap.add_argument("--prices", action="store_true", help="fetch FX (turnover share) and closes (WAIT-FOR triggers)")
    ap.add_argument("--out-dir")
    a = ap.parse_args()
    trades = load_trades(a.trades)
    entries = load_entries(a.log, a.decisions)
    kw, pre_gaps = {}, []
    pol, pol_sha = None, None
    try:
        import policy as policy_mod
        pol = policy_mod.load_policy()
        pol_sha = pol.get("sha")
    except Exception as ex:
        pre_gaps.append(f"config/policy.json not read ({type(ex).__name__}): default re-buy days and "
                        "weekly buy limit used")
    rebuy_days, rebuy_from = a.rebuy_days, "flag"
    if rebuy_days is None:
        pv = policy_mod.rule(pol, "rebuy_cooling_off_days").get("value") if pol else None
        rebuy_days, rebuy_from = (int(pv), "policy") if pv is not None else (30, "default")
    weekly_limit, limit_from = a.buys_per_week_limit, "flag"
    if weekly_limit is None:
        pm = policy_mod.rule(pol, "new_buy_tickets_per_week").get("max") if pol else None
        weekly_limit, limit_from = (int(pm), "policy") if pm is not None else (None, "none")
    if a.prices:
        kw["closes_fn"] = dr._fetch_closes

        def fx_fn(ccy):
            try:
                return trade_stats.to_gbp(1.0, ccy)
            except Exception:
                return None
        kw["fx_fn"] = fx_fn
    res = build(entries, trades, a.window_days, rebuy_days, weekly_limit,
                asof=a.asof, n_files=len(a.trades), **kw)
    res["gaps"] = pre_gaps + res["gaps"]
    res["policy"] = {"file": "config/policy.json", "sha": pol_sha, "rebuy_days_from": rebuy_from,
                     "buys_per_week_limit_from": limit_from}
    if a.out_dir:
        os.makedirs(a.out_dir, exist_ok=True)
        path = os.path.join(a.out_dir, f"fill_tags-{res['asof']}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(res, fh, indent=2)
        res["wrote"] = [path]
    jprint(res)


if __name__ == "__main__":
    main_guard(main)
