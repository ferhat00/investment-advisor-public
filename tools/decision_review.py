"""Review sweep + close for the one-file-per-entry decision log (decisions/DEC-*.md).

  python decision_review.py sweep [--asof YYYY-MM-DD] [--dir decisions] [--all]
  python decision_review.py digest [--asof YYYY-MM-DD] [--out watch_digest.json] [--md watch_digest.md]
                                   [--events] [--near-pct 3] [--no-legacy] [--since YYYY-MM-DD]
                                   [--fail-on-unchecked] [--trades trade_history.json ...] [--min-repeats 3]
  python decision_review.py resolve <DEC-YYYYMMDD-HHMMSS> F1 yes|no [--date YYYY-MM-DD] [--note "..."] [--dir decisions]
  python decision_review.py close <DEC-YYYYMMDD-HHMMSS> --outcome "<token> ..." [--dir decisions]
                                  [--lesson "..." --theme T --failure-mode F]

`sweep` is read-only. For every entry whose Outcome is still 'open' (and, unless --all, that is
past its Review-by or carries price Trigger/Kill lines) it evaluates each machine-readable price
line against daily closes from the entry date to asof (weekly-close = last close of each ISO
week), and PROPOSES an outcome: killed > triggered > expired > review > open. Nothing is ever
written by sweep; `event:` lines are only listed for manual review. A currency mismatch between a
line and the ticker's quote currency (GBp/GBX vs GBP included) is reported as a gap and never
auto-converted; a failed price fetch degrades to a gap string on that entry.

`digest` is the watcher: the same read-only evaluation, laid out as the list a person acts on --
FIRED (a Trigger closed through its level; hits on a level read from prose are listed apart as
"possible fills"), STOP-HIT (a Kill fired), NEAR (within 3% of a level),
LAPSED (open past Review-by), DUE (Review-by within 7 days), REPEATED-UNEXECUTED (book-level sell
calls reissued without a matching fill; only with --trades, see tools/escalation.py), GATE CHECKS (dated `event:` lines
whose date has passed) and, with --events, earnings inside 7 days. Entries with no Trigger line
get a best-effort level read from the Stance line ("WAIT-FOR <=EUR122"), flagged
`parsed_from_prose`. It covers decisions/ and the frozen legacy log, writes
watch_digest.json/.md when asked, and never calls a broker: it notifies, the user acts.
A price line may carry `| after: YYYY-MM-DD` (evaluated from that date) and `| requires: tok, tok`
(echoed as "confirm before acting", never evaluated). A Kill that fires on a WAIT-FOR / WATCH entry
is listed as PLAN-CANCEL (no position held). A line that cannot be evaluated is listed as UNCHECKED
(treat as unmonitored; --fail-on-unchecked exits 2 after writing the outputs when the cause is a
fetch / no-data failure). --since marks items `new` (fired/stop: first hit on/after the date; gate:
date after it; near: not already near at that date) so a daily run notifies only what changed.

`resolve <DEC-ID> <F-id> yes|no [--date] [--note]` records the result of an EVENT `- Forecast:` line (G-10) as a
'- Forecast-result:' line after the Outcome line (or replaces that id's line); `excess` forecasts are resolved
from prices by tools/scorecard.py and refused here. The digest lists event forecasts whose `by` date has passed
with no result (`forecasts_due`) and those falling due within 7 days (`forecasts_upcoming`), for ALL entries
(open or closed: calibration evidence outlives the call).

`close` rewrites ONLY the '- Outcome:' line of decisions/<ID>.md, byte-for-byte elsewhere
(line endings preserved). The text must start with an allowed outcome token
(open | triggered | killed | expired | closed-right | closed-wrong | declined | superseded:<DEC id>).
`declined` closes a call the owner chose not to execute and must carry a reason
(`declined - owner keeps the line`); it is no longer open and is not graded as right or wrong.
With --lesson it also appends one line to decisions/LESSONS.md (append-only), which
tools/prior_context.py feeds back into the next run on the same name.
Legacy DEC-NNN entries live in the frozen DECISION_LOG.md and are edited there by hand.
"""
import argparse
import datetime
import os
import re
import sys

import pandas as pd

from common import jprint, main_guard, quote_currency, safe, yf_history
from decision_scoring import (OUTCOME_TOKENS, _OPS, _parse_lines, _period_for, ccy_matches,
                              outcome_valid, parse_ref_price, stance_token)
from vocab import is_plausible_ticker

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
_NEW_ID = re.compile(r"^DEC-\d{8}-\d{6}$")
_LEGACY_ID = re.compile(r"^DEC-\d{3,}$")


def weekly_closes(closes, asof=None):
    """Last close of each ISO week -> Series indexed by that last trading date.

    The final week is dropped while it is still in progress (its last bar is before Friday and
    `asof` has not passed that week's Sunday) so a mid-week print is never a 'weekly close'."""
    s = closes.dropna()
    if s.empty:
        return s
    iso = s.index.isocalendar()
    key = pd.Series((iso["year"].astype(int) * 100 + iso["week"].astype(int)).values, index=s.index)
    out = s[(key != key.shift(-1)).values]  # last bar of each ISO week
    if asof is not None and len(out):
        last = out.index[-1]
        sunday = last + pd.Timedelta(days=6 - last.weekday())
        if last.weekday() < 4 and pd.Timestamp(asof) <= sunday:
            out = out.iloc[:-1]
    return out


def eval_price_line(line, closes, start, asof):
    """Evaluate one parsed price Trigger/Kill against a daily close Series.

    -> {fired: True|False|None, first_date, close, gap}. `start`/`asof` are datetime.date; the
    window is [max(start, line['after']), asof]. A line whose `after` date is still in the future is
    not yet active (fired False, no gap). Pure (no network): the Series is injected."""
    res = {"line": line["raw"], "fired": None, "first_date": None, "close": None, "gap": None}
    after = line.get("after")
    if after:
        after_d = datetime.date.fromisoformat(after)
        start = max(start, after_d)
    if not ccy_matches(line["ccy"], line["ticker"]):
        res["gap"] = (f"currency mismatch: line says {line['ccy']}, {line['ticker']} quotes in "
                      f"{_quote_label(line['ticker'])}; not evaluated (no auto-conversion)")
        return res
    if after and start > asof:
        res.update(fired=False, inactive_until=start.isoformat())
        return res
    s = closes.dropna() if closes is not None else None
    if s is None or s.empty:
        res["gap"] = f"no price data for {line['ticker']}"
        return res
    s = s[(s.index >= pd.Timestamp(start)) & (s.index <= pd.Timestamp(asof))]
    if s.empty:
        # A window opened in the last few days simply has no bar yet (entry logged today, weekend,
        # holiday): that is "nothing to evaluate yet", not missing data. An older empty window is.
        if (asof - start).days > PENDING_DAYS:
            res["gap"] = f"no {line['series']} observations between {start} and {asof}"
        else:
            res.update(fired=False, pending=f"no {line['series']} bar yet since {start}")
        return res
    if line["series"] == "weekly-close":
        s = weekly_closes(s, asof)
        if s.empty:   # daily bars exist but no week has completed inside the window
            res.update(fired=False, pending=f"no completed week yet since {start}")
            return res
    hit = s[_OPS[line["op"]](s, line["level"])]
    res["fired"] = bool(len(hit))
    if len(hit):
        res["first_date"] = hit.index[0].strftime("%Y-%m-%d")
        res["close"] = round(float(hit.iloc[0]), 4)
    return res


def _quote_label(ticker):
    q = quote_currency(ticker)
    return "GBp (pence)" if q == "GBP" else q


def propose_outcome(kills, triggers, overdue, horizon_elapsed):
    if any(k.get("fired") for k in kills):
        return "killed"
    fired = [t for t in triggers if t.get("fired")]
    if fired:   # a PROPOSED token only (never a valid closing Outcome): price hit but conditions unconfirmed
        return "price-hit-unconfirmed" if all(t.get("requires") for t in fired) else "triggered"
    if overdue and horizon_elapsed:
        return "expired"
    return "review" if overdue else "open"


def _fetch_closes(ticker, start):
    """Daily closes from `start` to now via common.yf_history (cached, retried)."""
    return yf_history(ticker, _period_for(start))["Close"]


def evaluate_entry(e, asof, closes_fn=_fetch_closes):
    """Sweep row for one parsed entry. `closes_fn(ticker, start_date) -> Series` is injectable."""
    asof_d = datetime.date.fromisoformat(asof)
    entry_d = datetime.date.fromisoformat(e["date"])
    rb = e.get("review_by")
    try:
        rb_d = datetime.date.fromisoformat(rb) if rb else None
    except ValueError:
        rb_d = None
    overdue = bool(rb_d and rb_d <= asof_d)
    v2 = e.get("v2") or {}
    hz = v2.get("horizon_days")
    elapsed = bool(hz and entry_d + datetime.timedelta(days=hz) <= asof_d)
    cache, errs = {}, []

    def closes(tk):
        if tk not in cache:
            cache[tk] = safe(lambda: closes_fn(tk, entry_d), f"{tk} price fetch", errs)
        return cache[tk]

    def run(lines):
        out = []
        for ln in lines:
            if ln["kind"] != "price":
                continue
            r = eval_price_line(ln, closes(ln["ticker"]), entry_d, asof_d)
            if r["fired"] is None and r["gap"] is None:
                r["gap"] = "evaluation unavailable"
            if ln.get("token"):
                r["token"] = ln["token"]
            if ln.get("requires"):
                r["requires"] = ln["requires"]
            out.append(r)
        return out

    trig, kill = run(v2.get("triggers", [])), run(v2.get("kills", []))
    row = {"id": e["id"], "tickers": e.get("tickers"), "stance": stance_token(e.get("stance_raw")),
           "review_by": rb, "overdue_days": (asof_d - rb_d).days if overdue else 0,
           "triggers": trig, "kills": kill,
           "events": [x["text"] for x in v2.get("triggers", []) + v2.get("kills", []) if x["kind"] == "event"],
           "proposed_outcome": propose_outcome(kill, trig, overdue, elapsed)}
    if hz:
        row["horizon_days"] = hz
        row["horizon_elapsed"] = elapsed
    if not v2.get("triggers") and not v2.get("kills") and overdue:
        row["note"] = "no v2 Trigger/Kill lines; overdue -> manual review"
    gaps = [x["gap"] for x in trig + kill if x.get("gap")] + errs
    if gaps:
        row["gap"] = "; ".join(sorted(set(gaps)))
    if v2.get("errors"):
        row["v2_errors"] = v2["errors"]
    return row


def load_entries(ddir):
    rows = []
    if os.path.isdir(ddir):
        for fn in sorted(os.listdir(ddir)):
            if fn.endswith(".md"):
                with open(os.path.join(ddir, fn), encoding="utf-8") as f:
                    rows.extend(_parse_lines(f.read().splitlines()))
    rows.sort(key=lambda e: e["id"], reverse=True)
    return rows


def _has_price_lines(e):
    v2 = e.get("v2") or {}
    return any(x["kind"] == "price" for x in v2.get("triggers", []) + v2.get("kills", []))


def sweep(ddir, asof, include_all=False, closes_fn=_fetch_closes):
    asof_d = datetime.date.fromisoformat(asof)
    rows = []
    for e in load_entries(ddir):
        if not (e.get("outcome_raw") or "").strip().lower().startswith("open"):
            continue
        rb = e.get("review_by") or ""
        try:
            past = datetime.date.fromisoformat(rb) <= asof_d
        except ValueError:
            past = False
        if include_all or past or _has_price_lines(e):
            rows.append(evaluate_entry(e, asof, closes_fn))
    summary = {}
    for r in rows:
        summary[r["proposed_outcome"]] = summary.get(r["proposed_outcome"], 0) + 1
    return {"asof": asof, "dir": ddir, "entries": rows, "n": len(rows), "summary": summary,
            "with_gaps": sum(1 for r in rows if r.get("gap")),
            "note": "read-only; proposed_outcome is a prompt for review, apply with: decision_review.py close <ID> --outcome ..."}


# ----------------------------------------------------------------------------- digest
NEAR_PCT = 3.0
PENDING_DAYS = 5   # an evaluation window this young may legitimately hold no bar yet
DUE_DAYS = 7
_PROSE_LEVEL = re.compile(r"(≤|<=|<)\s*(HK\$|A\$|[$€£])?\s*([0-9][\d,]*(?:\.\d+)?)"
                          r"(?![\d.,]*\s*(?:%|bn\b|m\b|k\b|x\b|/sh|GW|MW))\s*(p\b)?")
_SYM_CCY = {"$": "USD", "€": "EUR", "£": "GBP", "HK$": "HKD", "A$": "AUD"}


def prose_triggers(e):
    """Best-effort price levels read from the Stance line of a single-ticker WAIT-FOR entry that
    has no machine Trigger line: 'WAIT-FOR <=EUR122' / 'WAIT-FOR ... ≤$90'. Returns parsed
    price-line dicts (same shape as a Trigger) flagged parsed_from_prose. A level is kept only
    when it is a BUY-side level ('<=' / '<'; a '>=' in a WAIT-FOR line is a condition on something
    else), is not introduced by the word 'stop', matches how the ticker is quoted, and lies within
    0.3x-3x the Ref-price -- so '≤2% NAV', '>=$15/sh net cash' or 'stop <$76' is never read as an
    entry level. This is a prompt for a human look, not a machine trigger: dated or conditional
    gates in the same sentence ('after the 6 Nov close') are invisible to it."""
    tickers = [t for t in re.split(r"[,;\s]+", (e.get("tickers") or "").strip()) if t]
    if len(tickers) != 1 or stance_token(e.get("stance_raw")) != "WAIT-FOR":
        return []
    tk = tickers[0]
    ref, _ = parse_ref_price(e.get("ref_price_raw"))
    q = quote_currency(tk)
    out = []
    for m in _PROSE_LEVEL.finditer(e.get("stance_raw") or ""):
        if re.search(r"stop[\w\- ]{0,20}$", (e.get("stance_raw") or "")[:m.start()], re.I):
            continue
        op = {"≤": "<="}.get(m.group(1), m.group(1))
        level = float(m.group(3).replace(",", ""))
        if m.group(4):
            ccy = "GBp"
        elif m.group(2):
            ccy = _SYM_CCY[m.group(2)]
        else:
            ccy = "GBp" if q == "GBP" else q
        if not ccy_matches(ccy, tk) or (ref and not 0.3 * ref <= level <= 3.0 * ref):
            continue
        raw = f"{tk} close {op} {level:g} {ccy}"
        if raw not in {x["raw"] for x in out}:
            out.append({"kind": "price", "raw": raw, "ticker": tk, "series": "close", "op": op,
                        "level": level, "ccy": ccy, "token": None, "parsed_from_prose": True})
    return out


def _is_open(e):
    """Open unless the Outcome says otherwise; legacy entries bold the token ('**open')."""
    return (e.get("outcome_raw") or "open").strip().lstrip("*_` ").lower().startswith("open")


_ISO_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


def review_date(e):
    """First valid ISO date in the Review-by value, or None. Legacy entries annotate it
    ('2026-10-28 (Q3 print)', 'first empty orders pull, or 2026-09-10, whichever is sooner')."""
    for m in _ISO_DATE.finditer(e.get("review_by") or ""):
        try:
            return datetime.date.fromisoformat(m.group(1))
        except ValueError:
            continue
    return None


def _distance_pct(line, closes, asof_d):
    """Signed % the last close sits from the level, or None."""
    if closes is None:
        return None, None
    s = closes.dropna()
    s = s[s.index <= pd.Timestamp(asof_d)]
    if s.empty or not line["level"]:
        return None, None
    last = float(s.iloc[-1])
    return last, (last / line["level"] - 1.0) * 100.0


def _price_lines(e):
    """(kind, line) pairs for an entry's price Trigger/Kill lines; prose-read levels when it has no Trigger."""
    v2 = e.get("v2") or {}
    trig = [t for t in v2.get("triggers", []) if t["kind"] == "price"] or prose_triggers(e)
    kill = [k for k in v2.get("kills", []) if k["kind"] == "price"]
    return [("trigger", ln) for ln in trig] + [("kill", ln) for ln in kill]


def digest(ddir, asof, log=None, closes_fn=_fetch_closes, events_fn=None, near_pct=NEAR_PCT, since=None,
           trades=None, min_repeats=3):
    """Watcher digest over open entries. Pure apart from the injected closes_fn / events_fn.

    Each ticker is fetched ONCE, from the earliest entry date of any open entry that watches it, so an
    older entry is never evaluated against a window that starts at a newer entry's date. `since`
    (YYYY-MM-DD) marks each item `new` (see the rules in the module docstring); without it all are new.
    Price lines that could not be evaluated are listed in `unchecked`, never silently dropped.
    `trades` (broker fills, optional) switches on `repeated_unexecuted` (tools/escalation.py); None -> None."""
    asof_d = datetime.date.fromisoformat(asof)
    since_d = datetime.date.fromisoformat(str(since)) if since else None
    entries = load_entries(ddir)
    if log and os.path.isfile(log):
        with open(log, encoding="utf-8") as fh:
            entries += _parse_lines(fh.read().splitlines())
    out = {k: [] for k in ("fired", "fired_prose", "stop_hit", "plan_cancel", "near", "unchecked", "lapsed", "due_soon",
                           "gate_checks_due", "gate_checks_upcoming", "forecasts_due", "forecasts_upcoming",
                           "earnings_7d", "gaps")}
    live = [e for e in entries if _is_open(e) and e.get("date")]
    earliest = {}   # pre-pass: earliest entry date per ticker referenced by a price line
    for e in live:
        d0 = datetime.date.fromisoformat(e["date"])
        for _, ln in _price_lines(e):
            earliest[ln["ticker"]] = min(d0, earliest.get(ln["ticker"], d0))
    cache, fetch_err, tickers_open = {}, {}, set()

    def closes(tk):
        if tk not in cache:
            errs = []
            cache[tk] = safe(lambda: closes_fn(tk, earliest[tk]), f"{tk} price fetch", errs)
            if errs:
                fetch_err[tk] = errs[0]
                out["gaps"].append(errs[0])
        return cache[tk]

    for e in live:
        entry_d = datetime.date.fromisoformat(e["date"])
        base = {"id": e["id"], "tickers": e.get("tickers"), "stance": stance_token(e.get("stance_raw")),
                "review_by": e.get("review_by")}
        v2 = e.get("v2") or {}
        rb = review_date(e)
        lapsed_row, fired_kills, fired_trigs = None, [], []
        if rb and rb <= asof_d:
            lapsed_row = dict(base, overdue_days=(asof_d - rb).days, title=e.get("title"))
            out["lapsed"].append(lapsed_row)
        elif rb and (rb - asof_d).days <= DUE_DAYS:
            out["due_soon"].append(dict(base, days_left=(rb - asof_d).days))
        for kind, ln in _price_lines(e):
            s = closes(ln["ticker"])
            r = eval_price_line(ln, s, entry_d, asof_d)
            item = dict(base, line=ln["raw"], kind=kind, new=True)
            if ln.get("parsed_from_prose"):
                item["parsed_from_prose"] = True
            if ln.get("token"):
                item["action"] = ln["token"]
            if ln.get("requires"):
                item["requires"], item["unconfirmed"] = ln["requires"], True
            if r.get("gap"):
                out["gaps"].append(f"{e['id']}: {r['gap']}")
                fetch = not r["gap"].startswith("currency mismatch")
                out["unchecked"].append(dict(base, line=ln["raw"], kind=kind, new=True, fetch_failure=fetch,
                                             reason=r["gap"] if not fetch else fetch_err.get(ln["ticker"], r["gap"])))
                continue
            last, dist = _distance_pct(ln, s, asof_d)
            item["last_close"], item["distance_pct"] = rnd4(last), rnd4(dist)
            if r["fired"]:
                (fired_kills if kind == "kill" else fired_trigs).append({"fired": True, "requires": ln.get("requires")})
                item.update(first_date=r["first_date"], close=r["close"])
                item["new"] = since_d is None or r["first_date"] >= since_d.isoformat()
                if kind == "kill":   # no position is held under a WAIT-FOR / WATCH entry: a plan-cancel level
                    key = "plan_cancel" if base["stance"] in ("WAIT-FOR", "WATCH") else "stop_hit"
                else:
                    key = "fired_prose" if ln.get("parsed_from_prose") else "fired"
                out[key].append(item)
            elif r.get("inactive_until"):
                continue   # `after:` date not reached: nothing to report yet
            elif dist is not None and abs(dist) <= near_pct:
                if since_d is not None:
                    _, d0 = _distance_pct(ln, s, since_d)
                    item["new"] = d0 is None or abs(d0) > near_pct
                out["near"].append(item)
        if lapsed_row is not None:   # a mechanical proposal for the weekly roll-up; nothing is closed here
            hz = v2.get("horizon_days")
            elapsed = bool(hz and entry_d + datetime.timedelta(days=hz) <= asof_d)
            lapsed_row["proposed_outcome"] = propose_outcome(fired_kills, fired_trigs, True, elapsed)
        for x in v2.get("triggers", []) + v2.get("kills", []):
            if x["kind"] == "event" and x.get("date"):
                d = datetime.date.fromisoformat(x["date"])
                if d <= asof_d:
                    out["gate_checks_due"].append(dict(base, event=x["text"], date=x["date"],
                                                       days_since=(asof_d - d).days,
                                                       new=since_d is None or d > since_d))
                elif (d - asof_d).days <= DUE_DAYS:
                    out["gate_checks_upcoming"].append(dict(base, event=x["text"], date=x["date"],
                                                            days_left=(d - asof_d).days))
        for tk in re.split(r"[,;\s]+", (e.get("tickers") or "").strip()):
            if tk and tk != "BOOK" and is_plausible_ticker(tk):   # prose tokens would each cost a failed lookup
                tickers_open.add(tk)
    for e in entries:   # G-10: event forecasts awaiting a hand-written result (all entries, open or closed)
        v2 = e.get("v2") or {}
        for f in v2.get("forecasts", []):
            if f["kind"] != "event" or f["id"] in v2.get("forecast_results", {}):
                continue
            d = datetime.date.fromisoformat(f["by"])
            item = {"id": e["id"], "forecast": f["id"], "tickers": e.get("tickers"), "by": f["by"],
                    "p": f["p"], "observable": f["observable"]}
            if d <= asof_d:
                out["forecasts_due"].append(dict(item, days_since=(asof_d - d).days,
                                                 new=since_d is None or d > since_d))
            elif (d - asof_d).days <= DUE_DAYS:
                out["forecasts_upcoming"].append(dict(item, days_left=(d - asof_d).days))
    if events_fn is not None:
        for tk in sorted(tickers_open):
            errs = []
            ev = safe(lambda: events_fn(tk, asof_d), f"{tk} event calendar", errs)
            if ev and ev.get("days_to_earnings") is not None and 0 <= ev["days_to_earnings"] <= DUE_DAYS:
                out["earnings_7d"].append({"ticker": tk, "next_earnings": ev.get("next_earnings"),
                                           "days": ev["days_to_earnings"]})
    out["lapsed"].sort(key=lambda r: -r["overdue_days"])
    out["gaps"] = sorted(set(out["gaps"]))
    repeated = None
    if trades is not None:
        try:
            import escalation
            repeated = escalation.repeated_unexecuted(entries, trades, min_repeats=min_repeats)
        except Exception as ex:   # never let the escalation check break the digest
            repeated = None
            out["gaps"] = sorted(set(out["gaps"] + [f"repeated-unexecuted check failed: {type(ex).__name__}: {ex}"]))
    lesson_gc = None
    try:   # lesson merge / retire proposals (tools/lessons.py gc); never let it break the digest
        import lessons
        lesson_gc = lessons.gc(ddir, os.path.join(os.path.dirname(os.path.abspath(ddir)), "theses"), asof)
    except Exception as ex:
        out["gaps"] = sorted(set(out["gaps"] + [f"lesson gc skipped: {type(ex).__name__}: {ex}"]))
    counts = {k: len(v) for k, v in out.items()}
    act = ("fired", "stop_hit", "plan_cancel", "near", "gate_checks_due", "forecasts_due", "unchecked")
    actionable = sum(counts[k] for k in act)
    actionable_new = sum(1 for k in act for x in out[k] if x.get("new", True))
    return {"asof": asof, "since": since_d.isoformat() if since_d else None, "open_entries": len(live),
            "counts": counts, "actionable": actionable, "actionable_new": actionable_new, **out,
            "repeated_unexecuted": repeated, "lesson_gc": lesson_gc,
            "note": "read-only watcher: it notifies, the user acts. Close entries with decision_review.py close."}


def rnd4(x):
    return None if x is None else round(float(x), 4)


def render_digest_md(d, max_lapsed=200):
    c = d["counts"]
    new_n = d.get("actionable_new", d["actionable"])
    L = [f"# Watch digest, {d['asof']}", "",
         f"{d['open_entries']} open entries. Fired {c['fired']}, possible fills read from prose {c['fired_prose']}, "
         f"stop-hit {c['stop_hit']}, plan-cancel {c.get('plan_cancel', 0)}, near {c['near']}, "
         f"unchecked {c.get('unchecked', 0)}, "
         f"lapsed {c['lapsed']}, due within {DUE_DAYS}d {c['due_soon']}, gate checks due {c['gate_checks_due']}, "
         f"forecasts due {c.get('forecasts_due', 0)}."]
    if d.get("since"):
        L.append(f"New since {d['since']}: {new_n} of {d['actionable']} actionable items (marked NEW, listed first).")
    L += ["", "Read-only: nothing here places or changes an order.", ""]

    def table(title, rows, cols):
        if not rows:
            return
        flagged = d.get("since") and any("new" in r for r in rows)
        rows = sorted(rows, key=lambda r: not r.get("new", True))   # new items first (stable)
        cols = [("", lambda r: "NEW" if r.get("new") else "")] + cols if flagged else cols
        L.extend([f"## {title} ({len(rows)})", "", "| " + " | ".join(h for h, _ in cols) + " |",
                  "|" + "---|" * len(cols)])
        for r in rows:
            L.append("| " + " | ".join(str(f(r) if callable(f) else r.get(f, "")).replace("|", "/") for _, f in cols) + " |")
        L.append("")

    prose = lambda r: "prose" if r.get("parsed_from_prose") else "line"
    confirm = lambda r: ("price hit - confirm before acting: " + ", ".join(r["requires"])) if r.get("unconfirmed") else ""
    lvl = [("Entry", "id"), ("Ticker", "tickers"), ("Level", "line"), ("Last close", "last_close"),
           ("Distance %", lambda r: f"{r['distance_pct']:+.1f}" if r.get("distance_pct") is not None else ""),
           ("Source", prose)]
    hit = lvl + [("First hit", "first_date"), ("Note", confirm)]
    table("Fired triggers", d["fired"], hit)
    table("Stops hit", d["stop_hit"], hit)
    table("PLAN-CANCEL LEVEL HIT (no position under this entry)", d.get("plan_cancel", []), hit)
    table("UNCHECKED (could not evaluate - treat as unmonitored)", d.get("unchecked", []),
          [("Entry", "id"), ("Ticker", "tickers"), ("Kind", "kind"), ("Line", "line"), ("Reason", "reason")])
    if d["fired_prose"]:
        L.extend(["Levels below were read from the Stance sentence, not from a `Trigger:` line. Dated or conditional",
                  "gates in the same sentence are not checked, so treat each as a prompt to look, not as a fill.", ""])
    table("Possible fills (level read from prose)", d["fired_prose"], hit)
    table(f"Near a level (within {NEAR_PCT:g}%)", d["near"], lvl)
    table("Gate checks due", d["gate_checks_due"], [("Entry", "id"), ("Ticker", "tickers"), ("Event", "event"),
                                                    ("Date", "date"), ("Days since", "days_since")])
    table("Gate checks coming up", d["gate_checks_upcoming"], [("Entry", "id"), ("Ticker", "tickers"),
                                                               ("Event", "event"), ("Date", "date")])
    fc_cols = [("Entry", "id"), ("Forecast", "forecast"), ("Ticker", "tickers"), ("By", "by"), ("P", "p"),
               ("Observable", "observable")]
    table("Forecasts due (record with: decision_review.py resolve <id> <F> yes|no)", d.get("forecasts_due", []),
          fc_cols + [("Days since", "days_since")])
    table("Forecasts coming up", d.get("forecasts_upcoming", []), fc_cols)
    table("Earnings within 7 days", d["earnings_7d"], [("Ticker", "ticker"), ("Date", "next_earnings"), ("Days", "days")])
    table(f"Review-by within {DUE_DAYS} days", d["due_soon"], [("Entry", "id"), ("Ticker", "tickers"),
                                                              ("Stance", "stance"), ("Review-by", "review_by")])
    table("Lapsed (open past Review-by)", d["lapsed"][:max_lapsed],
          [("Entry", "id"), ("Ticker", "tickers"), ("Stance", "stance"), ("Review-by", "review_by"),
           ("Days overdue", "overdue_days"), ("Proposed", "proposed_outcome")])
    if d["lapsed"]:
        L += ["Proposed outcomes are mechanical (a fired kill -> killed; a fired trigger -> triggered, or "
              "price-hit-unconfirmed when it has unconfirmed conditions; horizon elapsed -> expired; else "
              "review). Nothing is closed: accept one with `python tools/decision_review.py close <ID> "
              "--outcome <token> ...`.", ""]
    if "repeated_unexecuted" in d:
        L.extend(_repeated_md(d["repeated_unexecuted"]))
    g = d.get("lesson_gc") or {}
    if g.get("merge") or g.get("retire") or g.get("unknown_failure_modes"):
        L.extend([f"## Lesson proposals ({len(g.get('merge', [])) + len(g.get('retire', []))})", "",
                  "From `tools/lessons.py gc`; nothing is applied. Accept one by running its command.", ""])
        L += [f"- merge {m['merge']} into {m['into']} (similarity {m['similarity']}): `{m['command']}`"
              for m in g.get("merge", [])]
        L += [f"- retire {r['retire']} ({r['age_days']} days, never retrieved): `{r['command']}`"
              for r in g.get("retire", [])]
        if g.get("unknown_failure_modes"):
            L.append("- failure modes not in config/failure_modes.json: " + ", ".join(g["unknown_failure_modes"]))
        L.append("")
    if d["gaps"]:
        L.extend([f"## Data gaps ({len(d['gaps'])})", ""] + [f"- {g}" for g in d["gaps"][:40]] + [""])
    return "\n".join(L)


def _repeated_md(r):
    """REPEATED-UNEXECUTED section: book-level sell calls reissued with no matching fill. No amounts."""
    L = ["## REPEATED-UNEXECUTED", ""]
    if r is None:
        return L + ["Not checked (no fills supplied).", ""]
    if not r.get("legs") and not r.get("calls"):
        L.append(f"None: no sell leg has gone unexecuted across {r.get('min_repeats')} or more consecutive book calls.")
    for g in r.get("legs", []):
        L.append(f"- Leg {g['ticker']}: unexecuted in {g['unexecuted_streak']} consecutive calls "
                 f"({', '.join(g['decisions'])}); last sold {g.get('last_sell_date') or 'never in the fills'}.")
    for c in r.get("calls", []):
        L.append(f"- Call {c['id']} ({c['date']}, {c.get('stance') or 'n/a'}): "
                 f"{c['legs_executed']} of {c['legs_named']} sell legs executed, {c['status']}.")
    if r.get("call_streak", 0) >= r.get("min_repeats", 3):
        L.append(f"- {r['call_streak']} consecutive book calls with no sell leg executed.")
    for g in r.get("gaps", []):
        L.append(f"- Gap: {g}")
    return L + [""]


def render_lapsed_md(d, scorecard=None):
    """The lapsed-entry sweep as a worksheet: one row per open entry past its Review-by, with what
    the scorecard says happened since, and a PROPOSED next step. Nothing is closed by this."""
    key = lambda r: (r["id"], str(r["tickers"]) if r.get("tickers") else None)   # legacy ids repeat across tickers
    rows = {key(r): r for r in (scorecard or {}).get("entries", [])}   # (id, None) = id-only fallback
    prose = {}
    for r in d.get("fired_prose", []):
        prose.setdefault(key(r), []).append(f"{r['line']} (first {r['first_date']})")
    L = [f"# Lapsed-entry sweep, {d['asof']}", "",
         f"{len(d['lapsed'])} open entries are past their Review-by date ({d['open_entries']} open in total). "
         "This is a worksheet, not a set of changes: no decision record has been edited.", "",
         "Proposed step, by rule:", "",
         "- **check fill**: a buy level read from the Stance sentence has traded. Confirm against your fills, "
         "then close as `triggered` or `expired`.",
         "- **close-right / close-wrong**: a directional call whose horizon has passed; the scorecard graded it "
         "on GBP return against VWRP.L.",
         "- **expire or extend**: a WAIT-FOR / WATCH entry with no level reached and nothing to grade.",
         "- **review**: no usable price data, a book-level entry, or a multi-leg call; needs a human read.", "",
         "Close with `python3 tools/decision_review.py close <DEC-ID> --outcome \"<token> ...\" --lesson \"...\"` "
         "(new ids) or by editing the Outcome line in `DECISION_LOG.md` (legacy ids).", "",
         "| Entry | Ticker(s) | Stance | Review-by | Days over | GBP return % | vs VWRP.L % | Proposed |",
         "|---|---|---|---|---|---|---|---|"]
    counts = {}
    for r in d["lapsed"]:
        sc = rows.get(key(r)) or rows.get((r["id"], None)) or {}
        ret, ex, right = sc.get("return_gbp_pct"), sc.get("excess_pct"), sc.get("right")
        if key(r) in prose:
            step = "check fill: " + "; ".join(prose[key(r)])
        elif right is True:
            step = "close-right"
        elif right is False:
            step = "close-wrong"
        elif r.get("stance") in ("WAIT-FOR", "WATCH") and sc.get("status") == "scored":
            step = "expire or extend"
        else:
            step = "review" + (f" ({sc['gap']})" if sc.get("gap") else "")
        sk = step.split(":")[0].split(" (")[0]
        counts[sk] = counts.get(sk, 0) + 1
        fmt = lambda x: "" if x is None else f"{x:+.1f}"
        L.append(f"| {r['id']} | {str(r.get('tickers') or '').replace('|', '/')[:40]} | {r.get('stance') or ''} | "
                 f"{str(r.get('review_by') or '')[:10]} | {r['overdue_days']} | {fmt(ret)} | {fmt(ex)} | {step.replace('|', '/')} |")
    L += ["", "Proposed steps: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])) + ".", ""]
    return "\n".join(L)


# ----------------------------------------------------------------------------- lessons
LESSONS_FILE = "LESSONS.md"
_LESSONS_HEAD = """# Lessons register (append-only)

One line per closed decision: what the outcome taught. Written by
`python3 tools/decision_review.py close <DEC-ID> --outcome "..." --lesson "..." [--theme T] [--failure-mode F]`.
`tools/prior_context.py` feeds the lessons on the same name (then the most recent others) into the
next run's `HOUSE_VIEW.md`. Never edit or delete a line; add a new one if a lesson is revised.

Format: `- <DEC id> | <closed date> | <tickers> | <theme> | <failure mode> | <lesson>`

"""


def append_lesson(ddir, dec_id, tickers, lesson, theme=None, failure_mode=None, date=None):
    clean = lambda x: " ".join(str(x or "-").replace("|", "/").split()) or "-"
    text = clean(lesson)
    if text == "-":
        raise ValueError("--lesson is empty")
    path = os.path.join(ddir, LESSONS_FILE)
    line = (f"- {dec_id} | {date or datetime.date.today().isoformat()} | {clean(tickers)} | {clean(theme)} | "
            f"{clean(failure_mode)} | {text}")
    new = not os.path.isfile(path)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        if new:
            fh.write(_LESSONS_HEAD)
        fh.write(line + "\n")
    return line


def load_lessons(ddir):
    """-> [{id, date, tickers, theme, failure_mode, lesson}] in file order (oldest first)."""
    path = os.path.join(ddir, LESSONS_FILE)
    rows = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                parts = [x.strip() for x in ln.rstrip("\n").split("|")]
                if ln.startswith("- DEC-") and len(parts) >= 6:
                    rows.append({"id": parts[0][2:].strip(), "date": parts[1], "tickers": parts[2],
                                 "theme": parts[3], "failure_mode": parts[4], "lesson": " | ".join(parts[5:])})
    return rows


_OUTCOME_LINE = re.compile(r"(?m)^(- Outcome:)[^\r\n]*")


def close_entry(ddir, dec_id, outcome, lesson=None, theme=None, failure_mode=None):
    """Rewrite ONLY the '- Outcome:' line. Returns {id, path, old, new}. Raises ValueError.
    With `lesson`, also appends one line to decisions/LESSONS.md; the lesson needs a failure mode
    from config/failure_modes.json, checked before anything is written, and the result carries its
    `route` (the kind of fix it calls for: tool fix, lesson, persona edit, policy rule, record only)."""
    dec_id = dec_id.strip()
    route = None
    if lesson:
        import lessons
        if not str(lesson).strip():
            raise ValueError("--lesson is empty")
        if not failure_mode:
            raise ValueError("--lesson needs --failure-mode (see config/failure_modes.json or `tools/lessons.py route`)")
        route = lessons.route(failure_mode)
    if _LEGACY_ID.match(dec_id):
        raise ValueError(f"{dec_id} is a legacy entry in the frozen DECISION_LOG.md; edit its Outcome line there by hand")
    if not _NEW_ID.match(dec_id):
        raise ValueError(f"{dec_id!r} is not a DEC-YYYYMMDD-HHMMSS id")
    text = (outcome or "").strip()
    if "\n" in text or "\r" in text:
        raise ValueError("--outcome must be a single line")
    if not outcome_valid(text):
        raise ValueError(f"outcome must start with one of {' | '.join(OUTCOME_TOKENS)} | superseded:<DEC id>; got {text[:40]!r}")
    if text.lower().startswith("declined"):
        reason = text[len("declined"):].lstrip(" \t-\u2014\u2013:")
        if len(reason.replace(" ", "")) < 3:
            raise ValueError("declined needs a reason: --outcome \"declined - <why the call was not executed>\"")
    path = os.path.join(ddir, dec_id + ".md")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"no such entry: {path}")
    with open(path, encoding="utf-8", newline="") as f:  # newline="" keeps CRLF/LF byte-for-byte
        raw = f.read()
    m = _OUTCOME_LINE.search(raw)
    if not m:
        raise ValueError(f"{dec_id}: no '- Outcome:' line to rewrite")
    old = m.group(0)
    new = f"- Outcome: {text}"
    raw = raw[:m.start()] + new + raw[m.end():]
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(raw)
    res = {"id": dec_id, "path": path, "old": old, "new": new}
    if lesson:
        tm = re.search(r"(?m)^- Ticker\(s\):\s*(.*)$", raw)
        res["lesson"] = append_lesson(ddir, dec_id, tm.group(1).strip() if tm else "-", lesson, theme, failure_mode)
        res["route"] = route
    return res


_FORECAST_RESULT_LINE = re.compile(r"(?m)^- Forecast-result:[ \t]*(F\d+)[ \t]*\|[^\r\n]*")


def resolve_forecast(ddir, dec_id, forecast_id, answer, date=None, note=None):
    """Write the '- Forecast-result: F1 | yes | YYYY-MM-DD | <note>' line of an EVENT forecast (G-10): inserted
    after the Outcome line (and any earlier result lines), or replacing this id's existing line. The rest of the
    file is untouched byte-for-byte (line endings preserved). Refuses legacy ids, unknown forecast ids, 'excess'
    forecasts (prices resolve those) and a date before the entry date. Returns {id, path, forecast, old, new}."""
    dec_id, forecast_id = dec_id.strip(), forecast_id.strip()
    if _LEGACY_ID.match(dec_id):
        raise ValueError(f"{dec_id} is a legacy entry in the frozen DECISION_LOG.md; it carries no Forecast lines")
    if not _NEW_ID.match(dec_id):
        raise ValueError(f"{dec_id!r} is not a DEC-YYYYMMDD-HHMMSS id")
    ans = (answer or "").strip().lower()
    if ans not in ("yes", "no"):
        raise ValueError(f"result must be yes or no; got {answer!r}")
    day = datetime.date.fromisoformat(date).isoformat() if date else datetime.date.today().isoformat()
    text = " ".join(str(note or "").replace("|", "/").split())
    path = os.path.join(ddir, dec_id + ".md")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"no such entry: {path}")
    with open(path, encoding="utf-8", newline="") as f:  # newline="" keeps CRLF/LF byte-for-byte
        raw = f.read()
    ents = _parse_lines(raw.splitlines())
    v2 = (ents[0].get("v2") or {}) if ents else {}
    fc = next((x for x in v2.get("forecasts", []) if x["id"] == forecast_id), None)
    if fc is None:
        raise ValueError(f"{dec_id} has no Forecast {forecast_id}")
    if fc["kind"] == "excess":
        raise ValueError(f"{forecast_id} is an 'excess' forecast: the scorecard resolves it from prices, not by hand")
    if day < ents[0]["date"]:
        raise ValueError(f"--date {day} is before the entry date {ents[0]['date']}")
    eol = "\r\n" if "\r\n" in raw else "\n"
    new = f"- Forecast-result: {forecast_id} | {ans} | {day}" + (f" | {text}" if text else "")
    old, last = None, None
    for m in _FORECAST_RESULT_LINE.finditer(raw):
        last = m
        if m.group(1) == forecast_id:
            old = m
            break
    if old is not None:
        raw = raw[:old.start()] + new + raw[old.end():]
        res_old = old.group(0)
    else:
        if last is None:
            last = _OUTCOME_LINE.search(raw)
            if not last:
                raise ValueError(f"{dec_id}: no '- Outcome:' line to put the result after")
        raw = raw[:last.end()] + eol + new + raw[last.end():]
        res_old = None
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(raw)
    return {"id": dec_id, "path": path, "forecast": forecast_id, "old": res_old, "new": new}


def main():
    ap = argparse.ArgumentParser(description="Decision review: sweep open entries, close one by hand")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("sweep", help="read-only: evaluate triggers/kills, propose outcomes")
    p.add_argument("--asof", default=None, help="YYYY-MM-DD; default today")
    p.add_argument("--dir", default=os.path.join(ROOT, "decisions"))
    p.add_argument("--all", action="store_true", help="include open entries that are neither overdue nor have price lines")
    p = sub.add_parser("close", help="rewrite only the Outcome line of decisions/<ID>.md")
    p.add_argument("dec_id")
    p.add_argument("--outcome", required=True)
    p.add_argument("--dir", default=os.path.join(ROOT, "decisions"))
    p.add_argument("--lesson", help="one line: what this outcome taught (appended to decisions/LESSONS.md)")
    p.add_argument("--theme", help="theme tag for the lesson, e.g. ai-power, gold, uk-banks")
    p.add_argument("--failure-mode", help="required with --lesson; a mode from config/failure_modes.json, e.g. "
                                          "trigger-never-filled, data-error, thesis-wrong (`tools/lessons.py route <mode>`)")
    p = sub.add_parser("resolve", help="record the result of an event Forecast (a Forecast-result line)")
    p.add_argument("dec_id")
    p.add_argument("forecast_id", help="e.g. F1")
    p.add_argument("result", choices=("yes", "no"))
    p.add_argument("--date", help="YYYY-MM-DD the forecast was resolved; default today")
    p.add_argument("--note", help="one line: what was observed")
    p.add_argument("--dir", default=os.path.join(ROOT, "decisions"))
    p = sub.add_parser("digest", help="read-only watcher: fired / near / stop-hit / lapsed / due")
    p.add_argument("--asof", default=None)
    p.add_argument("--dir", default=os.path.join(ROOT, "decisions"))
    p.add_argument("--log", default=os.path.join(ROOT, "DECISION_LOG.md"), help="legacy log (also swept)")
    p.add_argument("--no-legacy", action="store_true")
    p.add_argument("--events", action="store_true", help="also list earnings within 7 days (one calendar call per ticker)")
    p.add_argument("--near-pct", type=float, default=NEAR_PCT)
    p.add_argument("--since", help="YYYY-MM-DD: mark each fired/stop/gate/near item `new` (first seen after this date)")
    p.add_argument("--fail-on-unchecked", action="store_true",
                   help="exit 2 (after writing the outputs) when a price line could not be evaluated for lack of data")
    p.add_argument("--trades", action="append", default=[],
                   help="trade_history.json (repeatable): adds the REPEATED-UNEXECUTED check (local fills; omit in CI)")
    p.add_argument("--min-repeats", type=int, default=3, help="consecutive unexecuted calls before a leg is listed")
    p.add_argument("--out", help="write the JSON digest here")
    p.add_argument("--md", help="write the markdown digest here")
    p.add_argument("--max-lapsed", type=int, default=200, help="rows of the lapsed table in the markdown")
    p.add_argument("--lapsed-md", help="write the lapsed-entry worksheet here")
    p.add_argument("--scorecard", help="scorecard-<date>.json: adds returns and a proposed step to --lapsed-md")
    a = ap.parse_args()
    if a.cmd == "digest":
        asof = datetime.date.fromisoformat(a.asof).isoformat() if a.asof else datetime.date.today().isoformat()
        events_fn = None
        if a.events:
            import event_calendar

            def events_fn(tk, today):
                return event_calendar.ticker_events(tk, today, [], light=True)
        since = datetime.date.fromisoformat(a.since).isoformat() if a.since else None
        trades = None
        if a.trades:
            import fill_tags
            trades = fill_tags.load_trades(a.trades)
        d = digest(a.dir, asof, None if a.no_legacy else a.log, events_fn=events_fn, near_pct=a.near_pct, since=since,
                   trades=trades, min_repeats=a.min_repeats)
        if a.out:
            import json
            with open(a.out, "w", encoding="utf-8") as fh:
                json.dump(d, fh, indent=1, default=str)
                fh.write("\n")
        if a.md:
            with open(a.md, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(render_digest_md(d, a.max_lapsed))
        if a.lapsed_md:
            import json
            sc = json.load(open(a.scorecard, encoding="utf-8")) if a.scorecard else None
            with open(a.lapsed_md, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(render_lapsed_md(d, sc))
        jprint(d)
        if a.fail_on_unchecked and any(x["fetch_failure"] for x in d["unchecked"]):
            sys.exit(2)
        return
    if a.cmd == "sweep":
        asof = a.asof or datetime.date.today().isoformat()
        try:
            asof = datetime.date.fromisoformat(asof).isoformat()
        except ValueError:
            raise ValueError(f"--asof must be a valid YYYY-MM-DD date, got {asof!r}")
        jprint(sweep(a.dir, asof, a.all))
    elif a.cmd == "resolve":
        jprint(resolve_forecast(a.dir, a.dec_id, a.forecast_id, a.result, a.date, a.note))
    else:
        jprint(close_entry(a.dir, a.dec_id, a.outcome, a.lesson, a.theme, a.failure_mode))


if __name__ == "__main__":
    main_guard(main)
