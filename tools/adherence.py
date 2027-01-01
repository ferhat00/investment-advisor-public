"""Decision versus fill: separates committee skill from the behaviour gap.

Joins logged decisions (decisions/*.md + the frozen DECISION_LOG.md) to broker fills from one or
more trade_history.json exports (read-only; loaded with trade_stats.load, merged by trade_id) and
classifies what happened in the window after a directional entry. No network unless --prices. Fill
quantities, prices and amounts never appear in the output.

CLI:
  python tools/adherence.py --trades theses/<run>/trade_history.json [--trades other.json ...]
         [--decisions decisions] [--log DECISION_LOG.md] [--window-days 30]
         [--out-dir audits] [--asof YYYY-MM-DD] [--prices [--book portfolio_context.json]]
  -> JSON on stdout; with --out-dir also writes <out-dir>/adherence-<asof>.json

Classes (window = [entry date, entry date + window-days]; fills are stock (STK) fills mapped to the
Yahoo ticker with common.yahoo_symbol):
  followed            fill in the called direction (BUY/ADD -> buy; TRIM/EXIT/SELL/DE-RISK/REDUCE -> sell)
  partial             book-level (Ticker(s): BOOK) DE-RISK/TRIM/EXIT entries: some but not all legs named in the
                      stance text sold in the window (all = followed, none = not_executed, no legs = unknown)
  contradicted        opposite fills only (sold a BUY/ADD/HOLD name; bought a TRIM/EXIT/SELL name;
                      bought a PASS/AVOID name). WATCH/WAIT-FOR with any fill and no trigger fired.
  not_executed        BUY/ADD/TRIM/EXIT/SELL with no fill in the window
  consistent_inaction HOLD/PASS/AVOID/WATCH/WAIT-FOR with no fill (also HOLD with buys only, PASS/AVOID
                      with sells only: neither contradicts the call)
  unknown             the entry date is outside [first fill date, last fill date] of the supplied files
Waiting entries use price Trigger lines or, if none exist, levels in the Stance when a `closes_fn(ticker, start)`
is injected into `build()` (the CLI supplies one with --prices). A multi-ticker wait then contributes one row
per ticker with a readable level. A window starts at its ticker's first qualifying price hit, if any; a buy
in that window counts as followed, and no fill is not_executed. Non-price conditions are not evaluated.
With --prices each entry also gets call_value_pct (30d / 91d, ticker GBP excess return over VWRP.L signed by
the call; book-level entries: minus the book's return, from --book via book_attribution) and the output a
call_value block (per-call, equal-weighted: not a NAV effect).
"""
import argparse
import datetime
import json
import os
import re
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard, yahoo_symbol, IBKR_YAHOO, rnd  # noqa: E402
from decision_scoring import split_tickers  # noqa: E402
import decision_review as dr  # noqa: E402
from vocab import WATCH_STANCES  # noqa: E402
import trade_stats  # noqa: E402
from scorecard import PRIMARY  # noqa: E402

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

BUY_TOKENS = frozenset({"BUY", "ADD"})
SELL_TOKENS = frozenset({"TRIM", "EXIT", "SELL", "DE-RISK", "REDUCE"})
HOLD_TOKENS = frozenset({"HOLD"})
AVOID_TOKENS = frozenset({"PASS", "AVOID"})
WAIT_TOKENS = WATCH_STANCES
CLASSES = ("followed", "partial", "contradicted", "not_executed", "consistent_inaction", "unknown")


def load_entries(log, ddir):
    """Read both sources without collapsing legacy blocks that share an id."""
    import decision_scoring as ds
    return ds.load_entries(log, ddir)


def single_ticker(raw):
    """The one symbol a Ticker(s) field names (split_tickers), else None."""
    tks = split_tickers(raw)[0]
    return tks[0] if len(tks) == 1 else None


def load_fills(paths):
    """Merged, deduped STK fills as [(date, side, yahoo_symbol, ibkr_symbol)] plus coverage."""
    seen, fills = set(), []
    for p in paths:
        for t in trade_stats.load(p):
            tid = t.get("trade_id")
            if tid in seen:
                continue
            seen.add(tid)
            if t.get("sec_type") != "STK" or t.get("side") not in ("BUY", "SELL") or not t.get("trade_time"):
                continue
            fills.append((t["trade_time"][:10], t["side"], yahoo_symbol(t["symbol"]), t["symbol"]))
    fills.sort()
    return fills


def _d(s):
    return datetime.date.fromisoformat(s)


def classify(token, fills_in_window, trigger_fired):
    """Pure class rule. fills_in_window: list of (date, side). -> class name."""
    buys = [f for f in fills_in_window if f[1] == "BUY"]
    sells = [f for f in fills_in_window if f[1] == "SELL"]
    if token in BUY_TOKENS:
        return "followed" if buys else "contradicted" if sells else "not_executed"
    if token in SELL_TOKENS:
        return "followed" if sells else "contradicted" if buys else "not_executed"
    if token in HOLD_TOKENS:
        return "contradicted" if sells else "consistent_inaction"
    if token in AVOID_TOKENS:
        return "contradicted" if buys else "consistent_inaction"
    if token in WAIT_TOKENS:
        if trigger_fired:
            return "followed" if buys else "not_executed"
        return "contradicted" if fills_in_window else "consistent_inaction"
    return None


SIGN_PLUS = frozenset({"BUY", "ADD", "HOLD"})
HORIZONS = (30, 91)
OVERRIDE_MEANING = ("mean value of the calls that were not followed; above zero means not following them cost "
                    "return per call, below zero means the overrides were right")


def is_book_entry(raw):
    return (raw or "").upper().strip().startswith("BOOK")


def parse_legs(stance_raw, known):
    """Distinct known symbols named in a book-level stance (order of first mention). Only tokens written
    in upper case in the text count, so prose words that happen to be symbols ("be", "su", "mu") are not
    legs; numbers under four digits (share counts) are dropped; a trailing '.' is tried stripped."""
    legs = []
    for tok in re.split(r"[^A-Za-z0-9.]+", stance_raw or ""):
        if tok != tok.upper():
            continue
        for t in dict.fromkeys((tok, tok.rstrip("."))):
            if not t or (t.isdigit() and len(t) < 4) or t not in known:
                continue
            if t not in legs:
                legs.append(t)
            break
    return legs


def _leg_fills(leg, fills_by_leg, start, end, side):
    keys = {leg, yahoo_symbol(leg)}
    out = []
    for k in keys:
        out += [f for f in fills_by_leg.get(k, []) if f[1] == side and start <= _d(f[0]) <= end]
    return sorted(set(out))


def _ret(prices, tk, start, h, asof):
    """GBP total return of `tk` over [start, start + h days] or None (not elapsed / unavailable)."""
    import scorecard as sc
    end = start + datetime.timedelta(days=h)
    if end > asof:
        return None, False
    px = prices(tk)
    w = sc._window(px["gbp"], start, end) if px else None
    return (w[0] if w else None), w is None


def _book_ret(series, start, h, asof):
    end = start + datetime.timedelta(days=h)
    if series is None or len(series) == 0 or end > asof:
        return None
    ix = pd.DatetimeIndex(series.index)
    if ix.max() < pd.Timestamp(end) - pd.Timedelta(days=4) or ix.min() > pd.Timestamp(start) + pd.Timedelta(days=4):
        return None
    sel = series[(ix > pd.Timestamp(start)) & (ix <= pd.Timestamp(end))].astype(float)
    return float(np.prod(1.0 + sel.to_numpy()) - 1.0) if len(sel) else None


def _ticker_row(e, tk, token, fills, first, last, window_days, lines, closes_fn):
    date = e.get("date")
    row = {"id": e["id"], "date": date, "ticker": tk, "stance": token, "scope": "ticker", "class": "unknown",
           "days_to_first_fill": None, "window_truncated": None, "_start": date, "_sign": 1 if token in SIGN_PLUS else -1,
           "_entry": e}
    if not date or not first or not (first <= date <= last):
        return row
    start = _d(date)
    fired = None
    if lines:
        try:
            fired = dr.first_price_hit(lines, lambda listing: closes_fn(listing, start), start, _d(last))
        except Exception:
            fired = None
    if fired:
        start = _d(fired)
        row["_sign"] = 1
    end = start + datetime.timedelta(days=window_days)
    win = [f for f in fills if start <= _d(f[0]) <= end]
    cls = classify(token, win, bool(fired))
    called_side = "BUY" if token in BUY_TOKENS or fired else "SELL" if token in SELL_TOKENS else None
    pick = [f for f in win if f[1] == called_side] if cls == "followed" and called_side else win
    row.update({"class": cls, "days_to_first_fill": (_d(pick[0][0]) - start).days
                if pick and cls in ("followed", "contradicted") else None,
                "window_truncated": _d(last) < end, "_start": start.isoformat()})
    return row


def build(entries, fills, window_days=30, closes_fn=None, n_files=0, prices=None, asof=None,
          book_series=None, known_symbols=None, horizons=HORIZONS):
    first = fills[0][0] if fills else None
    last = fills[-1][0] if fills else None
    import decision_scoring as ds
    from fill_tags import entry_tickers, matching_entry_ticker

    by_sym, fills_by_leg = {}, {}
    for f in fills:
        by_sym.setdefault(f[2], []).append((f[0], f[1]))
        for k in {f[2], f[3]}:
            fills_by_leg.setdefault(k, []).append((f[0], f[1]))
    known = {f[3] for f in fills} | set(IBKR_YAHOO) | {str(s).upper() for s in (known_symbols or [])}
    rows, excluded = [], {"no_single_ticker": 0, "non_directional_token": 0}
    wanted = set()
    tokens = BUY_TOKENS | SELL_TOKENS | HOLD_TOKENS | AVOID_TOKENS | WAIT_TOKENS
    for e in sorted(entries, key=lambda x: (x.get("date") or "", x["id"])):
        token = ds.graded_stance(e.get("stance_raw"))
        stances = ds.entry_leg_stances(e)
        if not stances and token not in tokens:
            excluded["non_directional_token"] += 1
            continue
        date = e.get("date")
        if is_book_entry(e.get("tickers")):
            if token not in SELL_TOKENS:
                excluded["non_directional_token"] += 1
                continue
            legs = parse_legs(e.get("stance_raw"), known)
            wanted.update(legs)
            row = {"id": e["id"], "date": date, "ticker": "BOOK", "stance": token, "scope": "book",
                   "days_to_first_fill": None, "window_truncated": None, "legs_named": len(legs),
                   "legs_filled": 0, "_start": date, "_sign": -1}
            if not date or not first or not (first <= date <= last):
                row["class"] = "unknown"
            elif not legs:
                row["class"] = "unknown"
                row["reason"] = "book-level entry with no parseable legs"
            else:
                start = _d(date)
                end = start + datetime.timedelta(days=window_days)
                hit = {lg: _leg_fills(lg, fills_by_leg, start, end, "SELL") for lg in legs}
                n_hit = sum(1 for v in hit.values() if v)
                row["legs_filled"] = n_hit
                row["class"] = "followed" if n_hit == len(legs) else "partial" if n_hit else "not_executed"
                firsts = [_d(v[0][0]) for v in hit.values() if v]
                row["days_to_first_fill"] = (min(firsts) - start).days if firsts else None
                row["window_truncated"] = _d(last) < end
            rows.append(row)
            continue
        if stances:
            lines = dr.price_triggers_by_ticker(e, stances) if closes_fn is not None else {}
            leg_fills = {}
            for day, side, yahoo, symbol in fills:
                if leg := matching_entry_ticker(stances, symbol, yahoo):
                    leg_fills.setdefault(leg, []).append((day, side))
                    wanted.add(symbol)
            for leg, stance in stances.items():
                if stance not in tokens:
                    excluded["non_directional_token"] += 1
                    continue
                triggers = lines.get(leg) if stance in WAIT_TOKENS else None
                rows.append(_ticker_row(e, leg, stance, leg_fills.get(leg, []), first, last,
                                        window_days, triggers, closes_fn))
            continue
        tk = single_ticker(e.get("tickers"))
        tickers, lines, ticker_fills = [tk] if tk else [], {}, by_sym
        if token in WAIT_TOKENS and closes_fn is not None:
            tickers = tickers or entry_tickers(e.get("tickers"))
            lines = dr.price_triggers_by_ticker(e, tickers)
            if not tk:
                ticker_fills = {}
                if lines:
                    for day, side, yahoo, symbol in fills:
                        match = matching_entry_ticker(tickers, symbol, yahoo)
                        if match in lines:
                            ticker_fills.setdefault(match, []).append((day, side))
                            wanted.add(yahoo)
                tickers = [t for t in tickers if t in lines]
        if not tickers:
            excluded["no_single_ticker"] += 1
        for t in tickers:
            wanted.add(t)
            rows.append(_ticker_row(e, t, token, ticker_fills.get(t, []), first, last, window_days, lines.get(t), closes_fn))

    unpriced = 0
    if prices is not None:
        import scorecard as sc
        asof_d = _d(asof) if asof else datetime.date.today()
        for r in rows:
            if not r["_start"]:
                continue
            start = _d(r["_start"])
            # an FX pair runs the way the call holds it (a long-yen call on JPY=X gains when USD/JPY falls)
            px_r = sc.entry_prices(r["_entry"], [r["ticker"]], prices)[0] if r["scope"] == "ticker" else prices
            vals, vsb = {}, {}
            for h in horizons:
                rb, miss_b = _ret(prices, PRIMARY, start, h, asof_d)
                if r["scope"] == "book":
                    br = _book_ret(book_series, start, h, asof_d)
                    vals[str(h)] = rnd(-br * 100, 2) if br is not None else None
                    vsb[str(h)] = rnd(-(br - rb) * 100, 2) if br is not None and rb is not None else None
                else:
                    rt, miss_t = _ret(px_r, r["ticker"], start, h, asof_d)
                    if rt is None or rb is None:
                        vals[str(h)] = None
                        unpriced += 1 if (miss_t or miss_b) else 0
                    else:
                        vals[str(h)] = rnd(r["_sign"] * (rt - rb) * 100, 2)
            r["call_value_pct"] = vals
            r["basis"] = "book_vs_cash" if r["scope"] == "book" else f"ticker_vs_{PRIMARY}"
            if r["scope"] == "book":
                r["call_value_vs_benchmark_pct"] = vsb

    counts = {c: sum(1 for r in rows if r["class"] == c) for c in CLASSES}
    known_n = len(rows) - counts["unknown"]
    rates = {c: round(counts[c] / known_n, 3) if known_n else None for c in CLASSES if c != "unknown"}
    by_stance = {}
    for r in rows:
        by_stance.setdefault(r["stance"], {c: 0 for c in CLASSES})[r["class"]] += 1
    stance_out = {}
    for tok, cn in sorted(by_stance.items()):
        kn = sum(v for c, v in cn.items() if c != "unknown")
        stance_out[tok] = {"counts": cn, "rates": {c: round(cn[c] / kn, 3) if kn else None
                                                    for c in CLASSES if c != "unknown"}}
    unmapped = sorted(s for s in {f[3] for f in fills}
                      if s not in IBKR_YAHOO and s not in wanted and yahoo_symbol(s) == s)
    out = {
        "window_days": window_days, "entries_classified": len(rows), "excluded": excluded,
        "counts": counts, "rates_excl_unknown": rates, "by_stance": stance_out,
        "book_level": {"counts": {c: sum(1 for r in rows if r["class"] == c and r["scope"] == "book")
                                  for c in CLASSES}},
        "entries": {c: [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows if r["class"] == c]
                    for c in CLASSES},
        "coverage": {"first_fill_date": first, "last_fill_date": last, "files": n_files},
        "unmapped": unmapped,
    }
    if prices is not None:
        out["call_value"] = _call_value(rows, horizons, unpriced)
    out["read_me"] = _read_me(prices is not None, closes_fn is not None)
    return out


def _call_value(rows, horizons, unpriced):
    import scorecard as sc
    tick = [r for r in rows if r["scope"] == "ticker" and r["class"] != "unknown"]
    book = [r for r in rows if r["scope"] == "book" and r["class"] != "unknown"]

    def stat(rs, h, key="call_value_pct", cluster="ticker"):
        pairs = [(r[key].get(str(h)), r[cluster] if cluster != "id" else r["id"]) for r in rs]
        pairs = [p for p in pairs if p[0] is not None]
        out = sc._stat([p[0] for p in pairs], clusters=[p[1] for p in pairs])
        out["median"] = rnd(float(np.median([p[0] for p in pairs])), 2) if pairs else None
        return out

    def by_month(rs, h):
        """n and mean per entry month: several calls in one sell-off are one episode, not several."""
        groups = {}
        for r in rs:
            v = r["call_value_pct"].get(str(h))
            if v is not None:
                groups.setdefault((r.get("date") or "")[:7], []).append(v)
        return {m: {"n": len(v), "mean": rnd(float(np.mean(v)), 2)} for m, v in sorted(groups.items())}

    by_class = {c: {str(h): stat([r for r in tick if r["class"] == c], h) for h in horizons}
                for c in CLASSES if c != "unknown"}
    ov_rows = [r for r in tick if r["class"] in ("contradicted", "not_executed", "partial")]
    override = {str(h): stat(ov_rows, h) for h in horizons}
    override["by_entry_month"] = {str(h): by_month(ov_rows, h) for h in horizons}
    override["contradicted_by_entry_month"] = {
        str(h): by_month([r for r in ov_rows if r["class"] == "contradicted"], h) for h in horizons}
    override["meaning"] = OVERRIDE_MEANING
    fmo = {}
    for h in horizons:
        a, b = by_class["followed"][str(h)]["mean"], override[str(h)]["mean"]
        fmo[str(h)] = rnd(a - b, 2) if a is not None and b is not None else None
    book_calls = {}
    groups = {c: [r for r in book if r["class"] == c] for c in ("followed", "partial", "not_executed")}
    groups["pooled"] = book
    for g, rs in groups.items():
        book_calls[g] = {str(h): {"vs_cash": stat(rs, h, cluster="id"),
                                  "vs_benchmark": stat(rs, h, "call_value_vs_benchmark_pct", "id")}
                         for h in horizons}
    return {
        "horizons_days": list(horizons), "by_class": by_class, "override": override,
        "followed_minus_override": fmo, "book_calls": book_calls, "unpriced": unpriced,
        "meaning": [
            "Values are per call (per priced ticker on a multi-ticker wait), equal-weighted: NOT weighted by "
            "position size, so they are not a NAV effect.",
            "Intervals cluster by ticker only. Calls logged in the same weeks on related names are one "
            "episode, so read by_entry_month before the interval: a mean carried by one month is one event.",
            f"Ticker entries: sign x (ticker GBP return - {PRIMARY} GBP return) x 100 over the horizon after "
            "the entry date (after the trigger date for a fired WAIT-FOR). Sign +1 for BUY/ADD/HOLD and a fired "
            "WAIT-FOR; -1 for TRIM/EXIT/SELL/DE-RISK/REDUCE/PASS/AVOID/WATCH/WAIT-FOR. Positive = the call "
            "added return versus the benchmark.",
            f"Horizons are calendar days ({', '.join(str(h) for h in horizons)}); a horizon not elapsed at asof "
            "is null and excluded.",
            "Book-level entries: basis book_vs_cash is minus the book's compounded return over the horizon "
            "(de-risking means raising cash); vs_benchmark is minus (book return - benchmark return). Null "
            "without the book series.",
        ]}


def _read_me(with_prices, with_closes):
    return [
        "Behaviour gap, not committee skill: a not_executed call may be a deliberate choice, a missed "
        "trigger or a trade made in another account; the export covers the ISA fills supplied only.",
        "Windows that run past the last fill date are flagged window_truncated on the entry and bias "
        "toward not_executed; entries before the first fill or after the last are 'unknown'.",
        "Rates exclude 'unknown'. HOLD with buys only and PASS/AVOID with sells only are not "
        "contradictions. WAIT-FOR/WATCH/WATCH-FOR with any fill and no fired trigger counts as contradicted.",
        "Legacy Stance lines that name a call per ticker count once per written leg, not once per decision id.",
        "Book-level entries (Ticker(s): BOOK) with a sell-type stance are scored on the legs named in the "
        "stance text: followed = every leg sold in the window, partial = some, not_executed = none, unknown = "
        "no parseable legs.",
        ("Waiting entries are classified trigger-aware: price Trigger lines first, otherwise Stance levels. "
         "Multiple tickers can contribute one row each if they have a readable level. A price hit does not "
         "confirm non-price conditions."
         if with_closes else
         "No prices were supplied for trigger evaluation, so WAIT-FOR is classified from fills alone."),
        ("Call value is computed from supplied prices; see call_value.meaning."
         if with_prices else "No prices supplied: no call value was computed."),
        "Output carries no quantities, prices or amounts by design.",
    ]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--trades", action="append", required=True)
    ap.add_argument("--decisions", default=os.path.join(ROOT, "decisions"))
    ap.add_argument("--log", default=os.path.join(ROOT, "DECISION_LOG.md"))
    ap.add_argument("--window-days", type=int, default=30)
    ap.add_argument("--out-dir")
    ap.add_argument("--asof", default=datetime.date.today().isoformat())
    ap.add_argument("--prices", action="store_true", help="fetch prices: call value + trigger-aware WAIT-FOR")
    ap.add_argument("--book", help="portfolio_context.json (with --prices): book-level call value")
    a = ap.parse_args()
    fills = load_fills(a.trades)
    entries = load_entries(a.log, a.decisions)
    kw, gaps = {}, []
    if a.prices:
        import scorecard as sc
        errs = []
        dates = [e["date"] for e in entries if e.get("date")]
        earliest = _d(min(dates)) if dates else datetime.date.fromisoformat(a.asof)
        kw.update(prices=sc.make_prices(earliest, errs), asof=a.asof, closes_fn=dr._fetch_closes)
        if a.book:
            try:
                import book_attribution as ba
                with open(a.book, encoding="utf-8") as fh:
                    book = json.load(fh)
                bf = ba.load_fills(a.trades)
                bdates = [t["trade_time"][:10] for t in bf if t.get("trade_time")]
                cands = [earliest] + ([_d(min(bdates))] if bdates else [])
                cands.append(datetime.date(_d(book["as_of"]).year, 1, 1))
                res_b = ba.build(book, bf, ba.default_price_fn(min(cands) - datetime.timedelta(days=10)),
                                 n_files=len(a.trades), with_series=True)
                ser = res_b.get("series")
                if ser:
                    kw["book_series"] = pd.Series(ser["actual_daily_ret"], index=pd.to_datetime(ser["dates"]))
                else:
                    gaps.append("book series unavailable: book-level call values are null")
                kw["known_symbols"] = [r.get("ticker") for r in (book.get("rows") or []) if r.get("ticker")]
            except Exception as ex:
                gaps.append(f"book attribution failed ({type(ex).__name__}): book-level call values are null")
        res = {"asof": a.asof, **build(entries, fills, a.window_days, n_files=len(a.trades), **kw)}
        res["gaps"] = gaps + list(dict.fromkeys(errs))
    else:
        res = {"asof": a.asof, **build(entries, fills, a.window_days, n_files=len(a.trades))}
    if a.out_dir:
        os.makedirs(a.out_dir, exist_ok=True)
        path = os.path.join(a.out_dir, f"adherence-{a.asof}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(res, fh, indent=2)
        res["wrote"] = [path]
    jprint(res)


if __name__ == "__main__":
    main_guard(main)
