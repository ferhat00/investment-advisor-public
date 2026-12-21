"""Prior-context feed: what the committee already decided / ran on a ticker.

Usage: python tools/prior_context.py <TICKER> [<outdir>] [--asof YYYY-MM-DD] [--no-prices]
                                      [--max 10] [--dir decisions/] [--log DECISION_LOG.md]
                                      [--theses theses/]

Reads decisions/DEC-*.md + the frozen legacy DECISION_LOG.md and the theses/ run folders,
keeps what concerns TICKER (ENR == ENR.DE, 3750 == 3750.HK, BIDU == 9888.HK through
config/entities.json; never BOOK; see tools/entities.py) and emits
{decisions (newest first), runs, open_triggers, open_kills, chain, summary, entity, related, gaps}.
`related` lists OPEN decisions one hop out (same taxonomy cluster, or a peer in config/peers.json),
so a run on 0700.HK sees an open BABA call.
Neutral by design: it reports history, it does not recommend. Never raises on malformed
entries or fetch failures -- those become `gaps`. --no-prices does zero network.
"""
import argparse
import datetime
import json
import os
import re

from common import jprint, main_guard, yf_history
import decision_scoring as ds
import entities
from thesis_summary import first_sentence, parse_run_log, parse_thesis, run_key

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
_PAREN = re.compile(r"\([^)]*\)")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_FIELD_ANY = re.compile(r"^-\s+[A-Za-z][^:]{0,40}:")
_SUFFIX_SEG = re.compile(r"^(?:\d{4}|[A-Za-z]{2,})$")  # -HHMM, -FULL, -SCAN, -Grok ...


# --------------------------------------------------------------------------- names
def ticker_root(s):
    """'ENR.DE' -> 'ENR'; '3750HK' -> '3750'; '0700.HK' -> '700' (see entities.ticker_root)."""
    return entities.ticker_root(s)


def same_name(a, b):
    """True when two tickers denote the same issuer (entities.same_entity). BOOK never matches."""
    return entities.same_entity(a, b)


def _entry_tickers(line):
    toks = [t for t in re.split(r"[,;/\s]+", _PAREN.sub("", line or "")) if t]
    return toks


def _matched_token(entry, ticker):
    for t in _entry_tickers(entry.get("tickers")):
        if same_name(t, ticker):
            return t
    return None


def run_matches(folder, ticker):
    """True when a theses/<date>-<ID>[-suffix] folder is a run on `ticker`."""
    rid, _ = run_key(folder)
    parts = rid.split("-")
    while parts:
        if same_name("-".join(parts), ticker):
            return True
        if len(parts) > 1 and _SUFFIX_SEG.match(parts[-1]):
            parts.pop()
        else:
            return False
    return False


# --------------------------------------------------------------------------- loading
def _split_bodies(text):
    """{id: [body lines]} for each '### DEC-...' header (first occurrence wins per position)."""
    out, cur = [], None
    for ln in text.splitlines():
        m = ds._HEADER.match(ln)
        if m:
            cur = (m.group(1), [])
            out.append(cur)
        elif cur is not None:
            cur[1].append(ln)
    return out


def _link_text(lines):
    """Context + Rationale text of an entry (continuation lines included)."""
    keep, on = [], False
    for ln in lines:
        if _FIELD_ANY.match(ln):
            on = ln.startswith(("- Context:", "- Rationale:"))
        if on:
            keep.append(ln)
    return "\n".join(keep)


def _load_text(path, gaps):
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeError) as e:
        gaps.append(f"cannot read {os.path.basename(path)}: {e}")
        return []
    entries = []
    try:
        entries = ds._parse_lines(text.splitlines())
        bodies = _split_bodies(text)
        for e, (_, body) in zip(entries, bodies):
            e["_text"] = _link_text(body)
    except Exception as e:  # malformed file must not kill the feed
        gaps.append(f"cannot parse {os.path.basename(path)}: {type(e).__name__}: {e}")
    return entries


def load_entries(ddir, log, gaps):
    entries = []
    if ddir and os.path.isdir(ddir):
        for fn in sorted(os.listdir(ddir)):
            if fn.endswith(".md"):
                entries.extend(_load_text(os.path.join(ddir, fn), gaps))
    if log and os.path.isfile(log):
        entries.extend(_load_text(log, gaps))
    return entries


# --------------------------------------------------------------------------- shaping
def _is_open(e):
    tok = ((e.get("outcome_raw") or "").split() or [""])[0].rstrip(",;").lower()
    return tok == "open" and not ds.outcome_state(e.get("outcome_raw"))


def _raw_lines(items):
    return [d.get("raw") or d.get("text") or "" for d in items or []]


def shape(e, ticker, asof):
    v2 = e.get("v2") or {}
    ref, ccy = ds.parse_ref_price(e.get("ref_price_raw"))
    outcome_raw = e.get("outcome_raw")
    is_open = _is_open(e)
    rb = e.get("review_by")
    m = _DATE.search(rb or "")
    overdue = bool(is_open and m and m.group(0) < asof)
    return {
        "id": e["id"], "date": e["date"], "title": e.get("title"), "type": e.get("type"),
        "stance": ds.stance_token(e.get("stance_raw")), "stance_text": e.get("stance_raw"),
        "ref_price": ref, "ref_ccy": ccy, "review_by": rb, "overdue": overdue,
        "outcome": ((outcome_raw or "").split() or [None])[0],
        "outcome_state": ds.outcome_state(outcome_raw),
        "horizon_days": v2.get("horizon_days"),
        "triggers": _raw_lines(v2.get("triggers")), "kills": _raw_lines(v2.get("kills")),
        "run_mode": v2.get("run_mode"), "link": e.get("link_raw"),
        "move_since_pct": None,
        "_open": is_open, "_tok": _matched_token(e, ticker), "_text": e.get("_text", ""),
    }


def build_chain(sel):
    """sel: shaped decisions (any order) -> [{id, date, supersedes:[ids], basis}] oldest->newest."""
    ordered = sorted(sel, key=lambda d: (d["date"], d["id"]))
    ids = [d["id"] for d in ordered]
    sup = {i: {} for i in ids}
    for d in ordered:
        m = re.match(r"superseded:(" + ds.DEC_ID_RE + r")", (d.get("_outcome_raw") or "").strip())
        if m and m.group(1) in sup and m.group(1) != d["id"]:
            sup[m.group(1)].setdefault(d["id"], set()).add("outcome")  # new id supersedes d
    for pos, d in enumerate(ordered):
        earlier = set(ids[:pos]) - {d["id"]}
        for ref in re.findall(ds.DEC_ID_RE, d.get("_text") or ""):
            if ref in earlier:
                sup[d["id"]].setdefault(ref, set()).add("text")
    chain, seen = [], set()
    for d in ordered:
        if d["id"] in seen:
            continue
        seen.add(d["id"])
        s = sup.get(d["id"], {})
        chain.append({"id": d["id"], "date": d["date"], "supersedes": sorted(s),
                      "basis": sorted(set().union(*s.values())) if s else []})
    return chain


def summarise(ticker, decs, n_open_trig, n_runs, truncated):
    if not decs and not n_runs:
        return f"No prior decisions or runs on {ticker}."
    parts = []
    if decs:
        d = decs[0]
        call = " ".join(x for x in (d["stance"],) if x) or "n/a"
        if d["ref_price"] is not None:
            call += f" at {d['ref_price']:g}" + (f" {d['ref_ccy']}" if d["ref_ccy"] else "")
        status = d["outcome_state"] or d["outcome"] or "no outcome"
        if d["overdue"]:
            status += ", overdue"
        rb = f", review-by {d['review_by']}" if d["review_by"] else ""
        n = len(decs) + truncated
        parts.append(f"{n} prior decision{'s' if n != 1 else ''} "
                     f"(latest {d['id']} {call}, {status}{rb})")
    else:
        parts.append("No prior decisions")
    parts.append(f"{n_open_trig} open trigger{'s' if n_open_trig != 1 else ''}")
    parts.append(f"{n_runs} prior run{'s' if n_runs != 1 else ''}")
    return "; ".join(parts) + "."


# --------------------------------------------------------------------------- runs
def find_runs(theses_dir, ticker, asof, outdir=None):
    runs = []
    if not theses_dir or not os.path.isdir(theses_dir):
        return runs
    skip = os.path.abspath(outdir) if outdir else None
    for name in os.listdir(theses_dir):
        path = os.path.join(theses_dir, name)
        if not os.path.isdir(path) or (skip and os.path.abspath(path) == skip):
            continue
        rid, date = run_key(name)
        if not date or date > asof or not run_matches(name, ticker):
            continue
        has_thesis = os.path.isfile(os.path.join(path, "THESIS.md"))
        verdict = None
        try:
            th = parse_thesis(os.path.join(path, "THESIS.md")) if has_thesis else {}
            rl = parse_run_log(os.path.join(path, "run_log.md"))
            verdict = first_sentence(th.get("hard_call") or rl.get("hard_call"), limit=200)
        except Exception:
            verdict = None
        mode = "legacy"
        mp = os.path.join(path, "run_manifest.json")
        if os.path.isfile(mp):
            try:
                with open(mp, encoding="utf-8") as f:
                    mode = json.load(f).get("mode") or "legacy"
            except (OSError, ValueError, AttributeError):
                mode = "legacy"
        runs.append({"folder": name, "date": date, "has_thesis": has_thesis,
                     "verdict_line": verdict, "mode": mode})
    runs.sort(key=lambda r: (r["date"], r["folder"]), reverse=True)
    return runs


# --------------------------------------------------------------------------- prices
def add_prices(ticker, decs, asof, gaps):
    """Fill move_since_pct in place; one yf_history call. Failures -> per-entry gap strings."""
    cands = [d for d in decs if d["ref_price"]]
    if not cands:
        return
    sym = cands[0]["_tok"] or ticker  # the newest priced entry's own symbol (ENR -> ENR.DE)
    try:
        today = datetime.date.today()
        per = ds._period_for(datetime.date.fromisoformat(asof), today)
        hist = yf_history(sym, period=per)
        _, last = ds._close_on_or_before(hist, asof)
    except Exception as e:
        gaps.append(f"price fetch failed for {sym}: {type(e).__name__}: {e}")
        for d in cands:
            d["gap"] = "price fetch failed"
        return
    if last is None:
        gaps.append(f"no close on/before {asof} for {sym}")
        for d in cands:
            d["gap"] = "no price"
        return
    for d in cands:
        if not ds.ccy_matches(d["ref_ccy"], sym):
            d["gap"] = f"currency mismatch: ref {d['ref_ccy']} vs {sym} quote"
            gaps.append(f"{d['id']}: {d['gap']}")
            continue
        d["move_since_pct"] = round((last / d["ref_price"] - 1) * 100, 2)


# --------------------------------------------------------------------------- main API
MAX_LESSONS = 5
MAX_RELATED = 10


def _theme_key(tag):
    """Lesson theme tag -> taxonomy cluster key ('china-internet' -> 'china_internet')."""
    return re.sub(r"[\s\-]+", "_", str(tag or "").strip().lower())


def select_lessons(ddir, ticker, asof, max_n=MAX_LESSONS):
    """Lessons from decisions/LESSONS.md for the next run, ranked: same issuer (entities.same_entity),
    then same theme (the lesson's tag or tickers in one of the name's taxonomy clusters), then a
    related name (peer or cluster member), then the most recent others. Within a tier, promoted
    lessons first, then newest. Retired and merged lessons (decisions/LESSON_EVENTS.md) are skipped.
    Each row carries `lesson_id`, `state` and `match` (why it was picked)."""
    import lessons
    st = lessons.states(ddir)
    rows = [r for r in lessons.load(ddir) if r["date"] <= asof
            and st.get(r["lesson_id"], {}).get("state", "candidate") in ("candidate", "promoted")]
    themes = set(entities.themes(ticker))
    rel = entities.related(ticker)
    tiers = {"same-name": 0, "theme": 1, "related": 2, "recent": 3}
    picked = []
    for i, r in enumerate(rows):   # file order is oldest first
        toks = [t for t in re.split(r"[,;/\s]+", r["tickers"]) if t]
        if any(same_name(t, ticker) for t in toks):
            match = "same-name"
        elif _theme_key(r["theme"]) in themes or any(themes & set(entities.themes(t)) for t in toks):
            match = "theme"
        elif entities.related_match(toks, ticker, rel):
            match = "related"
        else:
            match = "recent"
        state = st.get(r["lesson_id"], {}).get("state", "candidate")
        picked.append((tiers[match], 0 if state == "promoted" else 1, -i, dict(r, state=state, match=match)))
    picked.sort(key=lambda x: x[:3])
    return [x[3] for x in picked[:max_n]]


def related_open(raw, ticker, asof, gaps, max_n=MAX_RELATED):
    """OPEN decisions on names one hop from `ticker` (same taxonomy cluster or a peer), newest
    first: {id, date, tickers, stance, review_by, why}. Same-issuer entries are not repeated here."""
    rel = entities.related(ticker)
    out = []
    if not rel:
        return out
    for e in raw:
        try:
            if e.get("date", "") > asof or not _is_open(e) or _matched_token(e, ticker):
                continue
            why = entities.related_match(_entry_tickers(e.get("tickers")), ticker, rel)
            if why:
                out.append({"id": e["id"], "date": e["date"], "tickers": e.get("tickers"),
                            "stance": ds.stance_token(e.get("stance_raw")), "review_by": e.get("review_by"),
                            "why": why})
        except Exception as ex:
            gaps.append(f"{e.get('id', '?')}: related check skipped ({type(ex).__name__}: {ex})")
    out.sort(key=lambda d: (d["date"], d["id"]), reverse=True)
    return out[:max_n]


def prior_context(ticker, outdir=None, asof=None, prices=True, max_n=10,
                  ddir=None, log=None, theses=None):
    asof = asof or datetime.date.today().isoformat()
    ddir = ddir if ddir is not None else os.path.join(ROOT, "decisions")
    log = log if log is not None else os.path.join(ROOT, "DECISION_LOG.md")
    theses = theses if theses is not None else os.path.join(ROOT, "theses")
    gaps = []
    raw = load_entries(ddir, log, gaps)
    sel = []
    for e in raw:
        try:
            if e.get("date", "") > asof or not _matched_token(e, ticker):
                continue
            d = shape(e, ticker, asof)
            d["_outcome_raw"] = e.get("outcome_raw")
            sel.append(d)
        except Exception as ex:
            gaps.append(f"{e.get('id', '?')}: malformed entry skipped ({type(ex).__name__}: {ex})")
    sel.sort(key=lambda d: (d["date"], d["id"]), reverse=True)
    chain = build_chain(sel)
    shown, truncated = sel[:max_n], max(0, len(sel) - max_n)
    if prices:
        add_prices(ticker, shown, asof, gaps)
    else:
        for d in shown:
            if d["ref_price"]:
                d["gap"] = "prices disabled (--no-prices)"
    open_trig = [{"id": d["id"], "line": ln} for d in sel if d["_open"] for ln in d["triggers"]]
    open_kill = [{"id": d["id"], "line": ln} for d in sel if d["_open"] for ln in d["kills"]]
    runs = find_runs(theses, ticker, asof, outdir)
    related = related_open(raw, ticker, asof, gaps)
    for d in sel:
        for k in ("_open", "_tok", "_text", "_outcome_raw"):
            d.pop(k, None)
    return {"ticker": ticker, "asof": asof, "decisions": shown, "truncated": truncated,
            "runs": runs, "open_triggers": open_trig, "open_kills": open_kill, "chain": chain,
            "summary": summarise(ticker, shown, len(open_trig), len(runs), truncated),
            "lessons": select_lessons(ddir, ticker, asof),
            "entity": entities.describe(ticker), "related": related,
            "gaps": gaps}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ticker")
    ap.add_argument("outdir", nargs="?", default=None)
    ap.add_argument("--asof", default=None, help="YYYY-MM-DD (default today)")
    ap.add_argument("--no-prices", action="store_true", help="skip the price fetch (zero network)")
    ap.add_argument("--max", type=int, default=10, help="max decisions listed (default 10)")
    ap.add_argument("--dir", default=None, help="decisions directory (default repo decisions/)")
    ap.add_argument("--log", default=None, help="legacy DECISION_LOG.md path")
    ap.add_argument("--theses", default=None, help="theses directory (default repo theses/)")
    a = ap.parse_args()
    out = prior_context(a.ticker, a.outdir, a.asof, not a.no_prices, a.max, a.dir, a.log, a.theses)
    if a.outdir:
        os.makedirs(a.outdir, exist_ok=True)
        with open(os.path.join(a.outdir, "prior_context.json"), "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2, default=str)
            f.write("\n")
    jprint(out)


if __name__ == "__main__":
    main_guard(main)
