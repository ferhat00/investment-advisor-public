"""Holdings register: does every line in the book have a live decision, and how do the lines compare?

Looks at the book from the HOLDINGS side (decision_review.py sweeps decisions, not holdings). For each
line in a portfolio_context.json it finds the governing committee decision (the newest OPEN entry on the
name; a holding matches on its `ticker` OR its `yahoo` symbol, book-level entries never match), whether
that decision carries a kill rule, whether its Review-by has lapsed, the committee's own recorded
fair value (newest entry on the name that has a Fair-value line) and, with --prices, the line's share of
the book's tail loss. It reports and ranks review candidates; it never recommends a trade.

CLI:
  python tools/holdings_review.py --book theses/<run>/portfolio_context.json
         [--decisions decisions] [--log DECISION_LOG.md] [--asof YYYY-MM-DD]
         [--min-weight-pct N] [--stale-days 90] [--due-days 7]
         [--prices [--alpha 0.05]] [--out-dir audits]
  -> JSON on stdout; with --out-dir also writes <out-dir>/holdings_review-<asof>.json
  --min-weight-pct defaults to min_position_pct_nav in config/policy.json (else 2.0); the output's
  inputs.min_weight_pct_from says flag, policy or default.

Flags: ORPHAN (no OPEN decision on the name), STALE (governing decision older than --stale-days or its
Review-by lapsed), SUB-MIN (weight below --min-weight-pct), UNCLASSIFIED (cluster), NO-KILL (governing
decision has no Kill line / Kill / invalidation field; always set with ORPHAN), NO-FV (equity with no
recorded fair value), SELL-OPEN (an OPEN EXIT/SELL/TRIM/DE-RISK/REDUCE is still held),
NO-HURDLE (governing OPEN HOLD lacks Hold-size or Re-underwrite), OVER-SIZE (held above the Hold-size the
HOLD says it would buy today).
HOLD hurdle: an OPEN HOLD must say the size it would buy today (Hold-size) and a Re-underwrite date. Past
that date the line is STALE and `decision.default_action` is TRIM (a HOLD stale only by age or Review-by is
flagged for review but keeps its future Re-underwrite stop and is not defaulted to TRIM); a line held above
its Hold-size also defaults to TRIM, to `trim_to_pct`. A HOLD with no hurdle lines gets default_action
RE-UNDERWRITE until it has them. Nothing here trades: the committee decides.
A SELL-OPEN line also carries `resting_sell` (True/False) when the book has a `working_orders` block that
was read, else None; summary.sell_open_resting counts those with a resting sell.

Units: portfolio_context `weight` and `cash_pct` are fractions of NAV (0.067 = 6.7%); a percent-scaled
file is detected and handled. `price_local` of a GBP row on an LSE line is in POUNDS (not pence), so a
fair value written in GBp/GBX is divided by 100 and one written in GBP is used as is.

Privacy: the output holds percentages, counts, dates, tickers, cluster names, DEC ids and stance tokens
only. No quantities, prices, fair-value levels, NAV or money amounts. No network unless --prices.
"""
import argparse
import datetime
import json
import math
import os
import re
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard, rnd  # noqa: E402
import cluster_stress as cs  # noqa: E402
import decision_scoring as ds  # noqa: E402
import prior_context as pc  # noqa: E402
import working_orders as wo_mod  # noqa: E402

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
SELL_TOKENS = frozenset({"EXIT", "SELL", "TRIM", "DE-RISK", "REDUCE"})
FLAGS = ("ORPHAN", "STALE", "SUB-MIN", "UNCLASSIFIED", "NO-KILL", "NO-FV", "SELL-OPEN", "NO-HURDLE", "OVER-SIZE")
RISK_RATIO_FLOOR = 0.25
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_KILL_FIELD = re.compile(r"^-\s+Kill / invalidation:\s*(.*)$")
_PLACEHOLDERS = {"", "n/a", "na", "none", "nil", "tbd", "tba", "-", "--", "—", "–"}


# --------------------------------------------------------------------------- loading
def _is_placeholder(text):
    t = (text or "").strip().strip("*_` ").lower()
    return t in _PLACEHOLDERS or bool(re.fullmatch(r"<[^>]*>", t))


def _kill_prose_map(ddir, log, gaps):
    """{decision id: 'Kill / invalidation' text} for entries whose field is non-placeholder."""
    paths = []
    if ddir and os.path.isdir(ddir):
        paths += [os.path.join(ddir, fn) for fn in sorted(os.listdir(ddir)) if fn.endswith(".md")]
    if log and os.path.isfile(log):
        paths.append(log)
    out = {}
    for p in paths:
        try:
            with open(p, encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeError) as e:
            gaps.append(f"cannot read {os.path.basename(p)} for kill text: {e}")
            continue
        for dec_id, body in pc._split_bodies(text):
            parts, on = [], False
            for ln in body:
                m = _KILL_FIELD.match(ln)
                if m:
                    on, parts = True, [m.group(1)]
                elif pc._FIELD_ANY.match(ln):
                    on = False
                elif on and ln.strip():
                    parts.append(ln.strip())
            txt = " ".join(parts).strip()
            if txt and not _is_placeholder(txt):
                out.setdefault(dec_id, txt)
    return out


def load_entries(ddir, log, gaps):
    """prior_context.load_entries plus the prose kill text of each entry (`_kill_prose`)."""
    entries = pc.load_entries(ddir, log, gaps)
    kmap = _kill_prose_map(ddir, log, gaps)
    for e in entries:
        e["_kill_prose"] = kmap.get(e.get("id"))
    return entries


# --------------------------------------------------------------------------- tail-risk share
def es_shares(returns, weights, alpha=0.05):
    """Euler expected-shortfall share per holding. Pure. Same days (cluster_stress.common_days) and
    tail-day rule (k = max(ceil(alpha * n), 1) worst book days) as cluster_stress.cluster_es_share.

    returns: DataFrame[date x holding] of daily GBP simple returns, NaN where a holding has none.
    weights: {holding: fraction of NAV} for ALL holdings (cash earns 0). Returns ({holding: share or
    None}, window, gaps); shares of the priced holdings sum to 1. window: the days the shares rest on
    and `short_history`, the holdings that lack days."""
    df, short_history, gaps = cs.common_days(returns, weights)
    shares = {t: None for t in weights}
    n = len(df)
    window = {"n_days": n, "window_start": cs._day(df.index[0]) if n else None,
              "window_end": cs._day(df.index[-1]) if n else None, "n_tail_days": 0,
              "short_history": short_history}
    if n < 2:
        gaps.append("no usable return history: tail shares not computed")
        return shares, window, gaps
    w = pd.Series({c: weights[c] for c in df.columns}, dtype=float)
    rp = df.mul(w, axis=1).sum(axis=1)
    k = window["n_tail_days"] = max(int(math.ceil(alpha * n)), 1)
    if k < cs.MIN_TAIL_DAYS:
        gaps.append(f"only {k} tail day(s) at alpha={alpha:g} (< {cs.MIN_TAIL_DAYS}): read the tail shares as "
                    f"indicative")
    tail = rp.nsmallest(k).index
    es_p = float(rp.loc[tail].mean())
    if not es_p < 0:
        gaps.append("book expected shortfall is not negative on the worst days: no tail shares")
        return shares, window, gaps
    contrib = w * df.loc[tail].mean()
    for c in df.columns:
        shares[c] = float(contrib[c]) / es_p
    return shares, window, gaps


# --------------------------------------------------------------------------- fair value
def _fv_scale(yahoo, row_ccy, fv_ccy):
    """Multiplier turning a fair-value figure into the unit of the row's `price_local`, or None.

    price_local is in the row's own currency; on a GBP row (including LSE lines, which yfinance quotes
    in pence) it is in pounds, so GBp/GBX -> x0.01 and GBP -> x1. A bare yahoo symbol can still be a
    LSE line (HLN, CSH2), so the row currency is the primary key; ccy_matches is the fallback when the
    row carries no currency."""
    c = (fv_ccy or "").strip()
    if not c:
        return None
    rc = (row_ccy or "").strip().upper()
    if rc:
        if rc == "GBP":
            return 0.01 if c in ("GBp", "GBX") else 1.0 if c.upper() == "GBP" else None
        return 1.0 if c.upper() == rc and c not in ("GBp", "GBX") else None
    return 1.0 if ds.ccy_matches(c, yahoo) and c not in ("GBp", "GBX") else None


def _fair_value_block(entry, row, gaps):
    v2 = entry.get("v2") or {}
    fv = v2.get("fair_value")
    out = {"from": entry["id"], "date": entry["date"], "upside_to_p50_pct": None,
           "price_vs_band": None, "status": "ok"}
    price = row.get("price_local")
    try:
        price = float(price)
    except (TypeError, ValueError):
        price = None
    if not price or price <= 0:
        out["status"] = "no_price"
        gaps.append(f"{row['ticker']}: no usable price in the book row; fair value from {entry['id']} not compared")
        return out
    s = _fv_scale(row.get("yahoo"), row.get("currency"), fv["ccy"])
    if s is None:
        out["status"] = "currency_mismatch"
        gaps.append(f"{row['ticker']}: fair value in {fv['ccy']} from {entry['id']} cannot be reconciled with "
                    f"the row's {row.get('currency') or 'unknown'} price; no upside computed")
        return out
    p25, p50, p75 = (fv[k] * s for k in ("p25", "p50", "p75"))
    out["upside_to_p50_pct"] = rnd((p50 / price - 1.0) * 100.0, 2)
    out["price_vs_band"] = "below_p25" if price < p25 else "above_p75" if price > p75 else "within"
    return out


# --------------------------------------------------------------------------- build
def _d(s):
    return datetime.date.fromisoformat(s)


def _scale_fraction(book):
    """Weights and cash_pct are fractions of NAV; if the file carries percents (total > 5) divide by 100."""
    rows = book.get("rows") or []
    nav = book.get("nav")
    ws = []
    for r in rows:
        w = r.get("weight")
        if w is None and nav and r.get("gbp") is not None:
            w = float(r["gbp"]) / float(nav)
        ws.append(float(w or 0.0))
    cash = float(book.get("cash_pct") or 0.0)
    k = 100.0 if (sum(ws) + cash) > 5.0 else 1.0
    return [w / k for w in ws], cash / k


def _entries_for(entries, row, asof):
    out = []
    for e in entries:
        try:
            if (e.get("date") or "") > asof or (e.get("tickers") or "").upper().strip().startswith("BOOK"):
                continue
            if pc._matched_token(e, row["ticker"]) or (
                    row.get("yahoo") and pc._matched_token(e, row["yahoo"])):
                out.append(e)
        except Exception:
            continue
    out.sort(key=lambda e: (e["date"], e["id"]), reverse=True)
    return out


def _kill_kind(e):
    if ((e.get("v2") or {}).get("kills") or []):
        return "machine"
    return "prose" if e.get("_kill_prose") and not _is_placeholder(e["_kill_prose"]) else "none"


def _review(e, is_open, asof, due_days):
    rb = e.get("review_by")
    m = _DATE.search(rb or "")
    if not is_open or not m:
        return (m.group(0) if m else None), "none"
    d = m.group(0)
    if d < asof:
        return d, "lapsed"
    due = (_d(asof) + datetime.timedelta(days=due_days)).isoformat()
    return d, "due" if d <= due else "ok"


def _wsum(hs, pred):
    return rnd(sum(h["weight_pct"] for h in hs if pred(h)), 2)


def build(book, entries, returns=None, asof=None, min_weight_pct=2.0, stale_days=90, due_days=7,
          alpha=0.05, gaps=None):
    """Pure core. book: portfolio_context dict; entries: loaded decision entries; returns: optional
    DataFrame[date x ticker] of daily GBP returns (None = no tail-risk shares)."""
    gaps = [] if gaps is None else gaps
    asof = asof or book.get("as_of") or datetime.date.today().isoformat()
    asof = str(asof)[:10]
    weights_frac, cash_frac = _scale_fraction(book)
    merged, order = {}, []
    for r, w in zip(book.get("rows") or [], weights_frac):
        tk = r.get("ticker")
        if not tk:
            continue
        if tk in merged:
            merged[tk]["_w"] += w
            gaps.append(f"{tk}: more than one row in the book; weights summed")
            continue
        merged[tk] = dict(r, _w=w)
        order.append(tk)
    weights = {t: merged[t]["_w"] for t in order}

    shares, tail_window, miss = {}, None, []
    if returns is not None:
        shares, tail_window, g = es_shares(returns, weights, alpha)
        gaps.extend(g)
        miss = [t for t in order if weights[t] > 0 and not (t in returns.columns and returns[t].notna().any())]
        if miss:
            gaps.append(f"no return history for {len(miss)} holding(s): {', '.join(miss)}; no tail share")

    holdings = []
    for tk in order:
        row = merged[tk]
        w = row["_w"]
        ents = _entries_for(entries, row, asof)
        gov = next((e for e in ents if pc._is_open(e)), ents[0] if ents else None)
        is_open = bool(gov and pc._is_open(gov))
        flags = []
        if gov is None or not is_open:
            flags.append("ORPHAN")
        if gov is None:
            dec = {"id": None, "date": None, "stance": None, "state": "none", "age_days": None,
                   "review_by": None, "review": "none"}
            kill = "none"
        else:
            rb, rev = _review(gov, is_open, asof, due_days)
            dec = {"id": gov["id"], "date": gov["date"], "stance": pc.stance_for(gov, row.get("yahoo"), tk),
                   "state": "open" if is_open else "closed",
                   "age_days": (_d(asof) - _d(gov["date"])).days, "review_by": rb, "review": rev}
            kill = _kill_kind(gov)
        if gov is not None and (dec["age_days"] > stale_days or dec["review"] == "lapsed"):
            flags.append("STALE")
        default_action, trim_to = None, None
        if is_open and dec["stance"] == "HOLD":
            v2 = gov.get("v2") or {}
            hs, ru = v2.get("hold_size_pct"), v2.get("re_underwrite")
            dec["hold_size_pct"], dec["re_underwrite"] = hs, ru
            if ru is not None and ru < asof and "STALE" not in flags:
                flags.append("STALE")
            if hs is None or ru is None:
                flags.append("NO-HURDLE")
                default_action = "RE-UNDERWRITE"
            if hs is not None and w * 100.0 > hs + 1e-9:
                flags.append("OVER-SIZE")
                trim_to = hs
            if (ru is not None and ru < asof) or trim_to is not None:
                default_action = "TRIM"
        dec["default_action"], dec["trim_to_pct"] = default_action, trim_to
        if w * 100.0 < min_weight_pct:
            flags.append("SUB-MIN")
        if (row.get("cluster") or "unclassified") == "unclassified":
            flags.append("UNCLASSIFIED")
        if gov is None or not is_open or kill == "none":
            flags.append("NO-KILL")
        fv_entry = next((e for e in ents if (e.get("v2") or {}).get("fair_value")), None)
        fv = _fair_value_block(fv_entry, row, gaps) if fv_entry else None
        # A description-style ticker ("XMPL GILT 1.25% 2030 ...") is a bond line even when the snapshot
        # labels it equity: a fair-value band does not apply to it.
        if fv is None and row.get("asset_class") == "equity" and " " not in tk:
            flags.append("NO-FV")
        if is_open and dec["stance"] in SELL_TOKENS:
            flags.append("SELL-OPEN")
        sh = shares.get(tk)
        es_pct = rnd(sh * 100.0, 2) if sh is not None else None
        rr = rnd(sh / w, 2) if sh is not None and w > 0 else None
        up = fv["upside_to_p50_pct"] if fv else None
        metric = None
        if up is not None:
            if returns is None:
                metric = up
            elif rr is not None:
                metric = up / max(rr, RISK_RATIO_FLOOR)
        holdings.append({
            "ticker": tk, "cluster": row.get("cluster") or "unclassified", "asset_class": row.get("asset_class"),
            "weight_pct": rnd(w * 100.0, 2), "decision": dec, "kill": kill, "fair_value": fv,
            "es_share_pct": es_pct, "risk_ratio": rr,
            "rank_metric": rnd(metric, 2) if metric is not None else None, "rank": None, "flags": flags})
    holdings.sort(key=lambda h: (-h["weight_pct"], h["ticker"]))

    # Resting sell orders (portfolio_context `working_orders`, read-only broker pull): only SELL-OPEN
    # lines carry a True/False; None when the orders were not read or the line is not SELL-OPEN.
    wo = book.get("working_orders")
    wo_read = isinstance(wo, dict) and wo.get("read") is True
    working = (wo.get("orders") or []) if wo_read else None
    for h in holdings:
        h["resting_sell"] = (wo_mod.resting(working, h["ticker"], "SELL", merged[h["ticker"]].get("yahoo"))
                             if wo_read and "SELL-OPEN" in h["flags"] else None)

    ranked = sorted((h for h in holdings if h["rank_metric"] is not None),
                    key=lambda h: (-h["rank_metric"], h["ticker"]))
    for i, h in enumerate(ranked, 1):
        h["rank"] = i
    unranked = []
    for h in holdings:
        if h["rank"] is not None:
            continue
        fv = h["fair_value"]
        if fv is None:
            why = "no fair value on record" if "NO-FV" in h["flags"] else "non-equity"
        elif fv["upside_to_p50_pct"] is None:
            why = "currency mismatch" if fv["status"] == "currency_mismatch" else "no usable price"
        else:
            why = "no return history" if h["ticker"] in miss else "no tail share (see gaps)"
        unranked.append({"ticker": h["ticker"], "weight_pct": h["weight_pct"], "reason": why})

    n_bottom = max(int(math.ceil(len(ranked) / 4.0)), 1) if ranked else 0
    rf = {}
    for h in reversed(ranked[len(ranked) - n_bottom:]):
        rf[h["ticker"]] = ["lowest recorded upside per unit of tail risk" if returns is not None
                           else "lowest recorded upside to fair value"]
    for h in holdings:
        if "SELL-OPEN" in h["flags"]:
            rf.setdefault(h["ticker"], []).append("open sell call still held")
    for h in holdings:
        if h["decision"].get("default_action") == "TRIM":
            d = h["decision"]
            causes = []
            if d.get("re_underwrite") and d["re_underwrite"] < asof:
                causes.append("HOLD past its re-underwrite date")
            if d.get("trim_to_pct") is not None:
                causes.append(f"held above the {d['trim_to_pct']:g}% NAV it would buy today")
            rf.setdefault(h["ticker"], []).append("; ".join(causes) + ": defaults to TRIM")
    by_t = {h["ticker"]: h for h in holdings}
    review_first = [{"ticker": t, "rank": by_t[t]["rank"], "weight_pct": by_t[t]["weight_pct"],
                     "reason": "; ".join(rs)} for t, rs in rf.items()]

    inv = sum(h["weight_pct"] for h in holdings)

    def cov(pred):
        return rnd(sum(h["weight_pct"] for h in holdings if pred(h)), 2) if holdings else 0.0

    summary = {
        "n_holdings": len(holdings), "cash_pct": rnd(cash_frac * 100.0, 2),
        "coverage_pct_nav": {"open_decision": cov(lambda h: h["decision"]["state"] == "open"),
                             "kill_rule": cov(lambda h: h["decision"]["state"] == "open" and h["kill"] != "none"),
                             "kill_rule_machine": cov(lambda h: h["decision"]["state"] == "open"
                                                      and h["kill"] == "machine"),
                             "fair_value": cov(lambda h: h["fair_value"] is not None)},
        "flags": {f: {"n": sum(1 for h in holdings if f in h["flags"]),
                      "weight_pct": _wsum(holdings, lambda h, f=f: f in h["flags"])} for f in FLAGS},
        "sub_min": {"n": sum(1 for h in holdings if "SUB-MIN" in h["flags"]),
                    "weight_pct": _wsum(holdings, lambda h: "SUB-MIN" in h["flags"])},
        "sell_open_resting": (sum(1 for h in holdings if h["resting_sell"]) if wo_read else None),
        "n_ranked": len(ranked), "n_unranked": len(unranked), "invested_pct_nav": rnd(inv, 2)}
    return {
        "asof": asof, "book_as_of": book.get("as_of"),
        "inputs": {"min_weight_pct": min_weight_pct, "stale_days": stale_days, "due_days": due_days,
                   "alpha": alpha, "returns_supplied": returns is not None},
        "summary": summary, "tail_window": tail_window, "holdings": holdings, "review_first": review_first,
        "unranked": unranked,
        "gaps": gaps, "read_me": _read_me(returns is not None)}


def _read_me(with_returns):
    r = ["This is a register, not a recommendation: it reports and ranks review candidates and never says to "
         "trade.",
         "Fair values are the committee's own recorded numbers and may be old: see the `date` of the entry each "
         "comes from.",
         "Rank compares only the lines that have a usable fair value; unranked lines are listed with the reason.",
         "ORPHAN means no OPEN decision on the name; the name may have closed ones (state 'closed').",
         "STALE is a governing decision older than the stale limit, a lapsed Review-by or, for a HOLD, a lapsed Re-underwrite date; SELL-OPEN is an open "
         "sell-type call on a line that is still held. resting_sell says whether a working SELL order for that "
         "line is at the broker (True/False), or None when the orders were not read; an open sell call with a "
         "resting sell is waiting on the broker.",
         "A HOLD must clear the bar of a new buy: Hold-size is the size it would buy today and Re-underwrite is "
         "its time stop. A lapsed Re-underwrite date, or a weight above Hold-size, sets decision.default_action to TRIM "
         "(trim_to_pct for the size case): the default stands unless a new decision re-underwrites the line.",
         "Only a machine Kill line is watched by the daily digest; kill 'prose' is an exit rule written in a "
         "sentence, whose price and macro levels only the review sweep checks (coverage: kill_rule_machine "
         "versus kill_rule)."]
    if with_returns:
        r.append("Tail-risk share is each line's share of the book's expected shortfall on its worst days, a "
                 "historical sample of at most 2 years (about 25 tail days at alpha 5%): read it as indicative. "
                 "It uses only the days every priced line has a return, so one recent listing shortens the "
                 "sample for the whole book: tail_window gives the days used and, in short_history, the lines "
                 "that lack days. Same-day returns understate lines that close before a US sell-off registers "
                 "(Asian listings). Rank metric "
                 "= upside to the recorded p50 divided by max(risk ratio, 0.25).")
    else:
        r.append("No returns were supplied (no --prices), so the rank metric is upside to the recorded p50 alone "
                 "and there are no tail-risk shares.")
    return r


# --------------------------------------------------------------------------- CLI
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--book", required=True, help="<run>/portfolio_context.json")
    ap.add_argument("--decisions", default=os.path.join(ROOT, "decisions"))
    ap.add_argument("--log", default=os.path.join(ROOT, "DECISION_LOG.md"))
    ap.add_argument("--asof", default=None, help="YYYY-MM-DD (default: the book's as_of)")
    ap.add_argument("--min-weight-pct", type=float, default=None,
                    help="default: min_position_pct_nav in config/policy.json, else 2.0")
    ap.add_argument("--stale-days", type=int, default=90)
    ap.add_argument("--due-days", type=int, default=7)
    ap.add_argument("--prices", action="store_true", help="fetch 2y GBP daily returns (network) for tail shares")
    ap.add_argument("--alpha", type=float, default=0.05)
    ap.add_argument("--out-dir", default=None)
    a = ap.parse_args()
    with open(a.book, encoding="utf-8") as fh:
        book = json.load(fh)
    gaps = []
    entries = load_entries(a.decisions, a.log, gaps)
    returns = None
    if a.prices:
        try:
            returns, _, errs = cs.book_returns(book)
            gaps.extend(f"price fetch: {e}" for e in errs)
            if returns is None or returns.empty:
                gaps.append("no return history fetched; tail shares not computed")
                returns = None
        except Exception as e:
            gaps.append(f"price fetch failed: {type(e).__name__}: {e}")
            returns = None
    min_w, min_from = a.min_weight_pct, "flag"
    if min_w is None:
        pv = None
        try:
            import policy as policy_mod
            pv = policy_mod.rule(policy_mod.load_policy(), "min_position_pct_nav").get("value")
        except Exception as e:
            gaps.append(f"config/policy.json not read ({type(e).__name__}): default minimum weight used")
        min_w, min_from = (float(pv), "policy") if pv is not None else (2.0, "default")
    out = build(book, entries, returns, asof=a.asof, min_weight_pct=min_w,
                stale_days=a.stale_days, due_days=a.due_days, alpha=a.alpha, gaps=gaps)
    out["inputs"]["returns_supplied"] = returns is not None
    out["inputs"]["min_weight_pct_from"] = min_from
    if a.out_dir:
        os.makedirs(a.out_dir, exist_ok=True)
        with open(os.path.join(a.out_dir, f"holdings_review-{out['asof']}.json"), "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2, default=str)
            f.write("\n")
    jprint(out)


if __name__ == "__main__":
    main_guard(main)
