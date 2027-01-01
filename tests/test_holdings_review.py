"""Offline tests for tools/holdings_review.py (holdings register: live decision, kill rule, fair value, tail share).

Decisions are small DEC files in a temp dir (same field layout as decisions/DEC-*.md, invented tickers and
numbers), the book is a fixture dict, returns are synthetic; no network, no broker. Expected numbers are
hand-computed in the comments. Run: python tests/test_holdings_review.py
"""
import json
import os
import subprocess
import sys
import tempfile

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import cluster_stress as cs  # noqa: E402
import holdings_review as hr  # noqa: E402

FAILURES = []
ASOF = "2026-11-16"


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def near(a, b, tol=1e-6):
    return a is not None and abs(a - b) <= tol


def dec(n, date, ticker, stance="HOLD", outcome="open", review_by="2027-02-01", fv=None, kills=(),
        prose="<what would make this call wrong>", title="test call", hold_size=None, reunderwrite=None):
    """One decisions/DEC-<date>-<n>.md body in the real field layout."""
    did = f"DEC-{date.replace('-', '')}-{n:06d}"
    lines = [f"### {did} — {date} — {title} (thesis)",
             f"- Ticker(s): {ticker}", "- Ref-price: 100 USD", f"- Stance: {stance}",
             f"- Review-by: {review_by}", "- Horizon-days: 365", "- Benchmark: VWRP.L", "- P-thesis: 0.55"]
    if fv:
        lines.append(f"- Fair-value: {fv}")
    if hold_size is not None:
        lines.append(f"- Hold-size: {hold_size}% NAV")
    if reunderwrite:
        lines.append(f"- Re-underwrite: {reunderwrite}")
    lines += [f"- Kill: {k}" for k in kills]
    lines += ["- Run-mode: simulated", "- Decision:", "  - **Call:** test", "- Rationale:", "  - test",
              "- Context: test", f"- Kill / invalidation: {prose}", f"- Outcome: {outcome}",
              "- Link: theses/x/THESIS.md", ""]
    return did, "\n".join(lines)


def row(tk, w, price=100.0, ccy="USD", cluster="ai", ac="equity", yahoo=None):
    return {"ticker": tk, "yahoo": yahoo or tk, "currency": ccy, "qty": 7777.0, "price_local": price,
            "gbp": 98765.43, "weight": w, "cluster": cluster, "asset_class": ac}


def book(rows, cash=0.05):
    return {"as_of": ASOF, "nav": 543210.0, "rows": rows, "cash_pct": cash}


def run(rows, decs, cash=0.05, returns=None, **kw):
    """Write decs [(id, text)] to a temp dir, load them the way the CLI does, build."""
    with tempfile.TemporaryDirectory() as td:
        for did, text in decs:
            with open(os.path.join(td, did + ".md"), "w", encoding="utf-8") as f:
                f.write(text)
        gaps = []
        entries = hr.load_entries(td, None, gaps)
        return hr.build(book(rows, cash), entries, returns, gaps=gaps, **kw)


def one(out, tk):
    return next(h for h in out["holdings"] if h["ticker"] == tk)


FV_OK = "80 / 125 / 150 USD"
KILL = "AAA weekly-close < 70 USD"


# ---------------------------------------------------------------- 1. clean line
def test_clean_line():
    """price 100, p50 125 -> upside (125/100 - 1) x 100 = 25.0; 80 <= 100 <= 150 -> within."""
    d = dec(1, "2026-11-10", "AAA", fv=FV_OK, kills=[KILL], hold_size=20, reunderwrite="2027-02-01")
    h = one(run([row("AAA", 0.20)], [d]), "AAA")
    check("clean: no flags", h["flags"] == [], str(h["flags"]))
    check("clean: open / machine kill / ok review", h["decision"]["state"] == "open" and h["kill"] == "machine"
          and h["decision"]["review"] == "ok" and h["decision"]["id"] == d[0] and h["decision"]["age_days"] == 6)
    check("clean: upside 25.0 within band", near(h["fair_value"]["upside_to_p50_pct"], 25.0)
          and h["fair_value"]["price_vs_band"] == "within" and h["fair_value"]["from"] == d[0])
    check("clean: weight 20.0", near(h["weight_pct"], 20.0))
    lo = one(run([row("AAA", 0.2, price=70.0)], [d]), "AAA")["fair_value"]["price_vs_band"]
    hi = one(run([row("AAA", 0.2, price=160.0)], [d]), "AAA")["fair_value"]["price_vs_band"]
    check("band below_p25 / above_p75", lo == "below_p25" and hi == "above_p75", f"{lo} {hi}")


# ---------------------------------------------------------------- 2. orphans
def test_orphans():
    closed = dec(2, "2026-11-10", "CCC", stance="EXIT", outcome="closed-right", kills=["CCC close > 90 USD"],
                 fv=FV_OK)
    other = dec(3, "2026-11-10", "ZZZ", kills=["ZZZ close < 1 USD"])
    out = run([row("BBB", 0.1), row("CCC", 0.1)], [closed, other])
    b, c = one(out, "BBB"), one(out, "CCC")
    check("orphan: no entries", b["decision"]["state"] == "none" and {"ORPHAN", "NO-KILL", "NO-FV"} <= set(b["flags"])
          and b["kill"] == "none", str(b["flags"]))
    check("orphan: closed-only entry", c["decision"]["state"] == "closed" and c["decision"]["id"] == closed[0]
          and {"ORPHAN", "NO-KILL"} <= set(c["flags"]), str(c["flags"]))
    check("orphan: closed EXIT is not SELL-OPEN; its fair value still counts", "SELL-OPEN" not in c["flags"]
          and "NO-FV" not in c["flags"] and c["fair_value"]["from"] == closed[0])


# ---------------------------------------------------------------- 3. stale / due
def test_stale_and_due():
    """asof 2026-11-16: dated 2026-08-01 is 107 days old (> 90); review 2026-11-01 lapsed; 2026-11-20 is
    4 days out (due, <= 7); 2026-11-23 is exactly 7 days out (due); 2026-11-24 is 8 (ok)."""
    old = dec(1, "2026-08-01", "OLD", kills=["OLD close < 1 USD"])
    lap = dec(2, "2026-11-10", "LAP", review_by="2026-11-01", kills=["LAP close < 1 USD"])
    due = dec(3, "2026-11-10", "DUE", review_by="2026-11-20", kills=["DUE close < 1 USD"])
    d7 = dec(4, "2026-11-10", "DSE", review_by="2026-11-23", kills=["DSE close < 1 USD"])
    d8 = dec(5, "2026-11-10", "DEI", review_by="2026-11-24", kills=["DEI close < 1 USD"])
    out = run([row(t, 0.05) for t in ("OLD", "LAP", "DUE", "DSE", "DEI")], [old, lap, due, d7, d8])
    check("stale by age", "STALE" in one(out, "OLD")["flags"] and one(out, "OLD")["decision"]["age_days"] == 107)
    check("stale by lapsed review", "STALE" in one(out, "LAP")["flags"] and one(out, "LAP")["decision"]["review"] == "lapsed")
    check("due inside 7 days, not stale", one(out, "DUE")["decision"]["review"] == "due" and "STALE" not in one(out, "DUE")["flags"])
    check("due boundary 7 days / ok at 8", one(out, "DSE")["decision"]["review"] == "due"
          and one(out, "DEI")["decision"]["review"] == "ok")
    out2 = run([row("OLD", 0.05)], [old], stale_days=120)
    check("stale-days option", "STALE" not in one(out2, "OLD")["flags"])


# ---------------------------------------------------------------- 4. sub-min / unclassified / no-fv
def test_weight_cluster_fv_flags():
    d = [dec(1, "2026-11-10", t, kills=[f"{t} close < 1 USD"]) for t in ("SMALL", "EDGE", "UNC", "NOC", "GLD")]
    rows = [row("SMALL", 0.015), row("EDGE", 0.02), row("UNC", 0.1, cluster="unclassified"),
            row("NOC", 0.1, cluster=None), row("GLD", 0.1, ac="commodity_etc", cluster="gold")]
    out = run(rows, d)
    check("SUB-MIN below 2.0%, not at 2.0%", "SUB-MIN" in one(out, "SMALL")["flags"] and "SUB-MIN" not in one(out, "EDGE")["flags"])
    check("UNCLASSIFIED for 'unclassified' and missing", "UNCLASSIFIED" in one(out, "UNC")["flags"]
          and "UNCLASSIFIED" in one(out, "NOC")["flags"] and one(out, "NOC")["cluster"] == "unclassified")
    check("NO-FV only for equities", "NO-FV" in one(out, "SMALL")["flags"] and "NO-FV" not in one(out, "GLD")["flags"])
    check("non-equity without fv is unranked as non-equity",
          {"ticker": "GLD", "weight_pct": 10.0, "reason": "non-equity"} in out["unranked"])
    out2 = run([row("SMALL", 0.015)], d, min_weight_pct=1.0)
    check("min-weight option", "SUB-MIN" not in one(out2, "SMALL")["flags"])


# ---------------------------------------------------------------- 5. kill kinds
def test_kill_kinds():
    m = dec(1, "2026-11-10", "MAC", kills=["MAC close < 1 USD"], prose="also prose")
    p = dec(2, "2026-11-10", "PRO", prose="Wrong if the print misses and guidance is cut.")
    ph = dec(3, "2026-11-10", "PHD")                       # '<what would make this call wrong>'
    na = dec(4, "2026-11-10", "NAA", prose="n/a")
    out = run([row(t, 0.05) for t in ("MAC", "PRO", "PHD", "NAA")], [m, p, ph, na])
    check("kill machine beats prose", one(out, "MAC")["kill"] == "machine" and "NO-KILL" not in one(out, "MAC")["flags"])
    check("kill prose", one(out, "PRO")["kill"] == "prose" and "NO-KILL" not in one(out, "PRO")["flags"])
    check("placeholder text is none", one(out, "PHD")["kill"] == "none" and "NO-KILL" in one(out, "PHD")["flags"])
    check("n/a is none", one(out, "NAA")["kill"] == "none" and "NO-KILL" in one(out, "NAA")["flags"])


# ---------------------------------------------------------------- 6. sell-open
def test_sell_open():
    ex = dec(1, "2026-11-10", "EXI", stance="**EXIT** all in two legs", kills=["EXI close > 150 USD"])
    cl = dec(2, "2026-11-10", "CLO", stance="EXIT", outcome="closed-right", kills=["CLO close > 1 USD"])
    ok = dec(3, "2026-11-10", "OKK", kills=["OKK close < 1 USD"])
    out = run([row("EXI", 0.1), row("CLO", 0.1), row("OKK", 0.1)], [ex, cl, ok])
    check("SELL-OPEN on open EXIT", "SELL-OPEN" in one(out, "EXI")["flags"] and one(out, "EXI")["decision"]["stance"] == "EXIT")
    check("no SELL-OPEN on closed EXIT or HOLD", "SELL-OPEN" not in one(out, "CLO")["flags"] and "SELL-OPEN" not in one(out, "OKK")["flags"])
    rf = {r["ticker"]: r for r in out["review_first"]}
    check("SELL-OPEN in review_first with reason", rf.get("EXI", {}).get("reason") == "open sell call still held", str(rf))


def test_legacy_stance_words():
    """An open call written with one of the legacy log's coined stance words gets the flags of the token it stands
    for (source: the ask to read them here as the scorer does)."""
    trim = dec(1, "2026-11-10", "TRM", stance="TRIM-TO-CAP / DE-RISK — finish the second cut to the sector cap now")
    core = dec(2, "2026-11-10", "COR", stance="HOLD-CORE / HOLD-30-conditional / no adds. Not a short.")
    out = run([row("TRM", 0.1), row("COR", 0.1)], [trim, core])
    t, c = one(out, "TRM"), one(out, "COR")
    check("legacy TRIM-TO-CAP still held is SELL-OPEN", "SELL-OPEN" in t["flags"] and t["decision"]["stance"] == "TRIM",
          str(t["flags"]))
    check("legacy HOLD-CORE with no hurdle lines is NO-HURDLE", "NO-HURDLE" in c["flags"]
          and c["decision"]["default_action"] == "RE-UNDERWRITE", str(c["flags"]))


# ---------------------------------------------------------------- 7. matching
def test_matching():
    rr = dec(1, "2026-11-10", "RR.L", kills=["RR.L close < 1 GBp"])
    book_lvl = dec(2, "2026-11-12", "BOOK", stance="DE-RISK AAA, trim", kills=["AAA close < 1 USD"])
    mixed = dec(3, "2026-11-13", "BOOK (AAA, RR.L)", stance="TRIM AAA")
    out = run([row("RR.", 0.1, ccy="GBP", yahoo="RR.L"), row("AAA", 0.1)], [rr, book_lvl, mixed])
    r = one(out, "RR.")
    check("match through yahoo", r["decision"]["id"] == rr[0] and "ORPHAN" not in r["flags"], str(r["decision"]))
    a = one(out, "AAA")
    check("BOOK-level entries never match", a["decision"]["state"] == "none" and "ORPHAN" in a["flags"], str(a["decision"]))
    check("book-level SELL token does not trip SELL-OPEN", "SELL-OPEN" not in a["flags"] and "SELL-OPEN" not in r["flags"])
    # newest open wins; an older open and a newer closed entry do not
    o1 = dec(4, "2026-10-01", "NEW", kills=["NEW close < 1 USD"])
    o2 = dec(5, "2026-11-01", "NEW", stance="ADD", kills=["NEW close < 2 USD"])
    c3 = dec(6, "2026-11-12", "NEW", outcome="closed-wrong")
    g = one(run([row("NEW", 0.1)], [o1, o2, c3]), "NEW")["decision"]
    check("governing = newest OPEN entry", g["id"] == o2[0] and g["stance"] == "ADD", str(g))


# ---------------------------------------------------------------- 8. currency / pence
def test_currency_and_pence():
    mism = dec(1, "2026-11-10", "AAA", fv="80 / 125 / 150 EUR", kills=[KILL])
    out = run([row("AAA", 0.1)], [mism])
    h = one(out, "AAA")
    check("mismatch: no upside, status", h["fair_value"]["upside_to_p50_pct"] is None
          and h["fair_value"]["status"] == "currency_mismatch" and h["rank"] is None)
    check("mismatch: gap and unranked reason", any("AAA" in g and "EUR" in g for g in out["gaps"])
          and any(u["ticker"] == "AAA" and u["reason"] == "currency mismatch" for u in out["unranked"]), str(out["gaps"]))
    # LSE line: GBP row, price_local in POUNDS (13.00). 1100/1560/1800 pence = 11.00/15.60/18.00 pounds.
    # upside = 15.60 / 13.00 - 1 = 20.0%; band: 11 <= 13 <= 18 -> within.
    for ccy in ("GBp", "GBX", "GBP"):
        fv = f"1100 / 1560 / 1800 {ccy}" if ccy != "GBP" else "11 / 15.6 / 18 GBP"
        d = dec(2, "2026-11-10", "RR.L", fv=fv, kills=["RR.L close < 1 GBp"])
        f = one(run([row("RR.", 0.1, price=13.0, ccy="GBP", yahoo="RR.L")], [d]), "RR.")["fair_value"]
        check(f"LSE pounds row, fair value in {ccy}", near(f["upside_to_p50_pct"], 20.0) and f["price_vs_band"] == "within", str(f))
    d = dec(3, "2026-11-10", "RR.L", fv="11 / 15.6 / 18 USD", kills=["RR.L close < 1 GBp"])
    f = one(run([row("RR.", 0.1, price=13.0, ccy="GBP", yahoo="RR.L")], [d]), "RR.")["fair_value"]
    check("LSE GBP row with USD fair value is a mismatch", f["upside_to_p50_pct"] is None and f["status"] == "currency_mismatch")
    # USD-quoted line on the LSE (COFF.L style): row currency USD, price 60; fair value in USD x1; in pence -> mismatch
    d = dec(4, "2026-11-10", "COF.L", fv="50 / 72 / 90 USD", kills=["COF.L close < 1 USD"])
    f = one(run([row("COF", 0.1, price=60.0, ccy="USD", yahoo="COF.L", ac="commodity_etc")], [d]), "COF")["fair_value"]
    check("LSE USD row, fair value in USD", near(f["upside_to_p50_pct"], 20.0), str(f))
    d = dec(5, "2026-11-10", "COF.L", fv="50 / 72 / 90 GBp", kills=["COF.L close < 1 USD"])
    f = one(run([row("COF", 0.1, price=60.0, ccy="USD", yahoo="COF.L", ac="commodity_etc")], [d]), "COF")["fair_value"]
    check("LSE USD row, fair value in pence is a mismatch", f["upside_to_p50_pct"] is None)


# ---------------------------------------------------------------- 9. es_shares
def _returns():
    """20 days. wA=0.6, wB=0.3 (cash 0.1). Day 3: rA -0.05, rB -0.02 -> R = -0.030 - 0.006 = -0.036.
    Day 7: rA -0.03, rB -0.04 -> R = -0.018 - 0.012 = -0.030. Day 11: rA 0.01, rB -0.01 -> R = 0.003.
    Other days rA 0.01, rB 0 -> R = 0.006. alpha 0.1 -> k = 2 tail days: 3 and 7. ES = -0.033.
    mean rA|tail = -0.04 -> contribution 0.6 x -0.04 = -0.024 -> share 0.024/0.033 = 8/11 = 0.72727
    mean rB|tail = -0.03 -> contribution 0.3 x -0.03 = -0.009 -> share 0.009/0.033 = 3/11 = 0.27273."""
    idx = pd.bdate_range("2026-10-01", periods=20)
    a = [0.01] * 20
    b = [0.0] * 20
    a[3], b[3] = -0.05, -0.02
    a[7], b[7] = -0.03, -0.04
    b[11] = -0.01
    return pd.DataFrame({"A": a, "B": b}, index=idx)


def test_es_shares():
    df = _returns()
    w = {"A": 0.6, "B": 0.3}
    sh, win, _ = hr.es_shares(df, w, alpha=0.1)
    check("es shares by hand", near(sh["A"], 8 / 11) and near(sh["B"], 3 / 11), str(sh))
    check("es shares sum to 1", near(sh["A"] + sh["B"], 1.0))
    check("full history: no holding lacks days", win["short_history"] == [] and win["n_days"] == 20, str(win))
    # equality with cluster_stress on the same inputs, incl. a holding without history and a NaN day
    df2 = df.copy()
    df2.loc[df2.index[5], "B"] = float("nan")
    px2 = (1 + df2).cumprod()
    w3 = {"A": 0.5, "B": 0.3, "C": 0.1}
    sh3, _, _ = hr.es_shares(cs.own_returns(px2), w3, alpha=0.1)
    check("holding without history is None", sh3["C"] is None and near(sh3["A"] + sh3["B"], 1.0))
    for members in ({"A"}, {"B"}, {"A", "B"}, {"A", "B", "C"}):
        ref = cs.cluster_es_share(px2, w3, members, alpha=0.1)
        mine = round(100 * sum(sh3[t] for t in members if sh3[t] is not None), 2)
        check(f"matches cluster_es_share {sorted(members)}", abs(mine - ref["es_share_pct"]) <= 0.011,
              f"{mine} vs {ref['es_share_pct']}")
    pos = pd.DataFrame({"A": [0.01] * 20, "B": [0.02] * 20}, index=df.index)
    shp, _, gp = hr.es_shares(pos, w, alpha=0.1)
    check("non-negative book ES -> None + gap", shp["A"] is None and any("not negative" in g for g in gp), str(gp))
    # through build: es_share_pct 72.73 / 27.27, risk_ratio 0.72727/0.6 = 1.21 and 0.27273/0.3 = 0.91
    da = dec(1, "2026-11-10", "A", fv=FV_OK, kills=["A close < 1 USD"])
    db = dec(2, "2026-11-10", "B", fv=FV_OK, kills=["B close < 1 USD"])
    out = run([row("A", 0.6), row("B", 0.3)], [da, db], cash=0.1, returns=df, alpha=0.1)
    a, b = one(out, "A"), one(out, "B")
    check("build: es_share_pct", near(a["es_share_pct"], 72.73) and near(b["es_share_pct"], 27.27), f"{a['es_share_pct']} {b['es_share_pct']}")
    check("build: risk_ratio", near(a["risk_ratio"], 1.21) and near(b["risk_ratio"], 0.91), f"{a['risk_ratio']} {b['risk_ratio']}")
    out_nr = run([row("A", 0.6), row("B", 0.3), row("C", 0.05)], [da, db], returns=df, alpha=0.1)
    c = one(out_nr, "C")
    check("build: holding without history -> null + gap", c["es_share_pct"] is None and c["risk_ratio"] is None
          and any("no return history" in g and "C" in g for g in out_nr["gaps"]))


def test_es_shares_missing_returns():
    """Intent: the tail share uses real returns only and names the holdings that lack days, as
    cluster_stress.py does. B is listed on day 5, so the book's days are 5 to 19 (2026-10-08 to 2026-10-28,
    15 days) and the A loss on day 3 is not in the sample. alpha 0.1 -> k = 2 tail days: 7 (R = -0.030) and
    11 (R = 0.003), ES = -0.0135.
    mean rA|tail = -0.01  -> contribution 0.6 x -0.01  = -0.0060 -> share 4/9 = 0.44444
    mean rB|tail = -0.025 -> contribution 0.3 x -0.025 = -0.0075 -> share 5/9 = 0.55556
    Counting B's missing days as 0 puts day 3 in the tail instead of day 11 and gives B 0.2."""
    df = _returns()
    df.loc[df.index[:5], "B"] = float("nan")
    da = dec(1, "2026-11-10", "A", fv=FV_OK, kills=["A close < 1 USD"])
    db = dec(2, "2026-11-10", "B", fv=FV_OK, kills=["B close < 1 USD"])
    out = run([row("A", 0.6), row("B", 0.3)], [da, db], cash=0.1, returns=df, alpha=0.1)
    a, b = one(out, "A"), one(out, "B")
    check("late listing: shares from the common days", near(a["es_share_pct"], 44.44) and near(b["es_share_pct"], 55.56),
          f"{a['es_share_pct']} {b['es_share_pct']}")
    check("late listing: output names the days used and the holding that lacks days", out["tail_window"] == {
        "n_days": 15, "window_start": "2026-10-08", "window_end": "2026-10-28", "n_tail_days": 2,
        "short_history": [{"ticker": "B", "weight_pct_nav": 30.0, "days_covered": 15, "days_missing": 5,
                           "first_date": "2026-10-08", "last_date": "2026-10-28"}]}, str(out["tail_window"]))
    check("late listing: a gap names B and its days", any(g.startswith("B: 15 of 20 days covered") for g in out["gaps"]),
          str(out["gaps"]))
    # a column with no return at all is a holding without history, never a flat line with a 0% share
    df["C"] = float("nan")
    c = run([row("A", 0.6), row("B", 0.3), row("C", 0.05)], [da, db], returns=df, alpha=0.1)
    check("no return at all: no share, and a gap says so", one(c, "C")["es_share_pct"] is None
          and any("no return history for 1 holding(s): C" in g for g in c["gaps"]), str(c["gaps"]))
    # A stops the day before B starts: no day has both, so no line gets a share
    df.loc[df.index[5:], "A"] = float("nan")
    n = run([row("A", 0.6), row("B", 0.3)], [da, db], cash=0.1, returns=df, alpha=0.1)
    check("no common day: no shares, and the reason is not a missing history",
          one(n, "A")["es_share_pct"] is None and n["tail_window"]["n_days"] == 0
          and {u["reason"] for u in n["unranked"]} == {"no tail share (see gaps)"}, str(n["unranked"]))


# ---------------------------------------------------------------- 10. ranking
def test_ranking():
    """A: price 100, p50 125 -> +25.0; B: price 50, p50 60 -> +20.0. Without returns A (25) outranks B (20).
    With the 20-day fixture: A 25/1.21 = 20.66, B 20/0.91 = 21.98 -> B outranks A."""
    da = dec(1, "2026-11-10", "A", fv=FV_OK, kills=["A close < 1 USD"])
    db = dec(2, "2026-11-10", "B", fv="40 / 60 / 70 USD", kills=["B close < 1 USD"])
    rows = [row("A", 0.6, price=100.0), row("B", 0.3, price=50.0)]
    plain = run(rows, [da, db], cash=0.1)
    check("rank without returns", one(plain, "A")["rank"] == 1 and one(plain, "B")["rank"] == 2
          and near(one(plain, "A")["rank_metric"], 25.0))
    with_r = run(rows, [da, db], cash=0.1, returns=_returns(), alpha=0.1)
    check("rank with returns", one(with_r, "B")["rank"] == 1 and one(with_r, "A")["rank"] == 2
          and near(one(with_r, "A")["rank_metric"], 20.66) and near(one(with_r, "B")["rank_metric"], 21.98),
          f"{one(with_r, 'A')['rank_metric']} {one(with_r, 'B')['rank_metric']}")
    check("returns_supplied recorded", with_r["inputs"]["returns_supplied"] and not plain["inputs"]["returns_supplied"])
    # risk-ratio floor: a tiny risk ratio is floored at 0.25 (metric = upside / 0.25 = 4 x upside = 100)
    ret = pd.DataFrame({"A": [0.0] * 19 + [-0.0001], "B": [0.0] * 19 + [-0.1]}, index=pd.bdate_range("2026-10-01", periods=20))
    fl = run([row("A", 0.3, price=100.0), row("B", 0.3, price=50.0)], [da, db], returns=ret, alpha=0.05)
    rrA = one(fl, "A")["risk_ratio"]
    check("risk-ratio floor 0.25", rrA is not None and rrA < 0.25 and near(one(fl, "A")["rank_metric"], 100.0, 0.011),
          f"{rrA} {one(fl, 'A')['rank_metric']}")
    # stable tie-break: equal upside -> alphabetical
    t1 = dec(3, "2026-11-10", "ZZZ", fv=FV_OK, kills=["ZZZ close < 1 USD"])
    t2 = dec(4, "2026-11-10", "AAA", fv=FV_OK, kills=["AAA close < 1 USD"])
    tie = run([row("ZZZ", 0.1), row("AAA", 0.1)], [t1, t2])
    check("tie broken by ticker", one(tie, "AAA")["rank"] == 1 and one(tie, "ZZZ")["rank"] == 2)
    # bottom-quartile size: n=1 -> 1, n=4 -> 1, n=5 -> 2 (lowest upside first)
    o = None
    for n, want in ((1, 1), (4, 1), (5, 2)):
        ds_, rs = [], []
        for i in range(n):
            t = f"T{i}"
            # price 100, p50 = 110 + 10 i -> upside 10 + 10 i, so T0 is the lowest
            ds_.append(dec(10 + i, "2026-11-10", t, fv=f"90 / {110 + 10 * i} / 300 USD", kills=[f"{t} close < 1 USD"]))
            rs.append(row(t, 0.1))
        o = run(rs, ds_)
        got = [r["ticker"] for r in o["review_first"]]
        check(f"review_first size n={n}", len(got) == want and got == [f"T{i}" for i in range(want)], str(got))
    check("review_first reason (no returns)", o["review_first"][0]["reason"] == "lowest recorded upside to fair value")
    check("review_first reason (returns)", with_r["review_first"][0]["reason"] == "lowest recorded upside per unit of tail risk")
    check("review_first is empty when nothing ranks", run([row("X", 0.1)], [])["review_first"] == [])


# ---------------------------------------------------------------- 11. coverage / flag weights
def test_coverage():
    r1 = dec(1, "2026-11-10", "R1", fv=FV_OK, kills=["R1 close < 1 USD"])
    r2 = dec(2, "2026-11-10", "R2", prose="Wrong if the margin falls.")
    r3 = dec(3, "2026-11-10", "R3", outcome="closed-right", fv=FV_OK, kills=["R3 close < 1 USD"])
    rows = [row("R1", 0.30), row("R2", 0.20), row("R3", 0.10), row("R4", 0.05), row("R5", 0.01, cluster="unclassified")]
    out = run(rows, [r1, r2, r3], cash=0.34)
    s = out["summary"]
    check("n_holdings / cash", s["n_holdings"] == 5 and near(s["cash_pct"], 34.0))
    # open decision: R1 + R2 = 50; live kill rule (open): R1 + R2 = 50; machine Kill line on an open
    # decision: R1 only = 30 (R2 is prose, R3 is closed); fair value on record: R1 + R3 = 40
    check("coverage_pct_nav", s["coverage_pct_nav"] == {"open_decision": 50.0, "kill_rule": 50.0,
                                                        "kill_rule_machine": 30.0, "fair_value": 40.0},
          str(s["coverage_pct_nav"]))
    f = s["flags"]
    # ORPHAN R3+R4+R5 = 16; NO-KILL R3+R4+R5 = 16; NO-FV R2+R4+R5 = 26; SUB-MIN R5 = 1; UNCLASSIFIED R5 = 1
    check("flag totals", f["ORPHAN"] == {"n": 3, "weight_pct": 16.0} and f["NO-KILL"] == {"n": 3, "weight_pct": 16.0}
          and f["NO-FV"] == {"n": 3, "weight_pct": 26.0} and f["SUB-MIN"] == {"n": 1, "weight_pct": 1.0}
          and f["UNCLASSIFIED"] == {"n": 1, "weight_pct": 1.0} and f["STALE"]["n"] == 0 and f["SELL-OPEN"]["n"] == 0, str(f))
    check("sub_min block", s["sub_min"] == {"n": 1, "weight_pct": 1.0})
    check("every flag present in summary", set(f) == set(hr.FLAGS))
    check("holdings sorted by weight", [h["ticker"] for h in out["holdings"]] == ["R1", "R2", "R3", "R4", "R5"])
    check("n_ranked / n_unranked", s["n_ranked"] == 2 and s["n_unranked"] == 3, f"{s['n_ranked']} {s['n_unranked']}")
    # a percent-scaled file is detected
    pct = hr.build({"as_of": ASOF, "nav": 1.0, "cash_pct": 34.0,
                    "rows": [dict(r, weight=r["weight"] * 100) for r in rows]}, [])
    check("percent-scaled weights handled", near(pct["holdings"][0]["weight_pct"], 30.0) and near(pct["summary"]["cash_pct"], 34.0))


# ---------------------------------------------------------------- 12. privacy
def test_privacy():
    """No quantity (7777), price (123.45), GBP value (98765.43), NAV (543210) or fair-value level
    (91.1 / 151.1 / 201.1) from the fixture may appear in the output."""
    d = dec(1, "2026-11-10", "AAA", fv="91.1 / 151.1 / 201.1 USD", kills=[KILL])
    out = run([row("AAA", 0.2, price=123.45)], [d], returns=None)
    text = json.dumps(out)
    nums = []

    def walk(x):
        if isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, (int, float)) and not isinstance(x, bool):
            nums.append(float(x))
    walk(out)
    banned = {7777.0, 123.45, 98765.43, 543210.0, 91.1, 151.1, 201.1}
    check("privacy: no banned numeric leaf", not (banned & set(nums)), str(banned & set(nums)))
    check("privacy: no banned text", not any(s in text for s in ("7777", "123.45", "98765", "543210", "91.1", "151.1", "201.1")))
    # upside = (151.1 / 123.45 - 1) x 100 = 22.40
    check("privacy: upside present, levels absent", near(one(out, "AAA")["fair_value"]["upside_to_p50_pct"], 22.40, 0.011),
          str(one(out, "AAA")["fair_value"]))
    check("read_me says register not recommendation", out["read_me"] and "not a recommendation" in out["read_me"][0])


# ---------------------------------------------------------------- 12b. HOLD hurdle
def test_hold_hurdle():
    """Intent: a HOLD clears the bar of a new buy: it names the size it would buy today and a re-underwrite
    date; past that date it is STALE and defaults to TRIM. Book as of 2026-11-16."""
    ok = dec(10, "2026-11-10", "HOK", fv=FV_OK, kills=[KILL], hold_size=10, reunderwrite="2027-02-01")
    lapsed = dec(11, "2026-11-10", "LAP", fv=FV_OK, kills=[KILL], hold_size=10, reunderwrite="2026-11-15")
    bare = dec(12, "2026-11-10", "BAR", fv=FV_OK, kills=[KILL])
    big = dec(13, "2026-11-10", "BIG", fv=FV_OK, kills=[KILL], hold_size=6, reunderwrite="2027-02-01")
    zero = dec(14, "2026-11-10", "ZER", fv=FV_OK, kills=[KILL], hold_size=0, reunderwrite="2027-02-01")
    buy = dec(15, "2026-11-10", "BUY", stance="BUY", fv=FV_OK, kills=[KILL])
    out = run([row("HOK", 0.10), row("LAP", 0.10), row("BAR", 0.10), row("BIG", 0.10), row("ZER", 0.03),
               row("BUY", 0.10)], [ok, lapsed, bare, big, zero, buy])
    h = one(out, "HOK")
    check("hurdle: named size and future date -> no flag, no default", h["flags"] == []
          and h["decision"]["default_action"] is None and h["decision"]["hold_size_pct"] == 10.0
          and h["decision"]["re_underwrite"] == "2027-02-01", str(h["flags"]))
    h = one(out, "LAP")
    check("hurdle: past re-underwrite date -> STALE, default TRIM", "STALE" in h["flags"]
          and h["decision"]["default_action"] == "TRIM" and h["decision"]["review"] == "ok", str(h["flags"]))
    why = {r["ticker"]: r["reason"] for r in out["review_first"]}
    old = dec(16, "2026-06-01", "OLD", fv=FV_OK, kills=[KILL], hold_size=10, reunderwrite="2027-02-01", review_by="2027-02-01")
    why_old = {r["ticker"]: r["reason"] for r in run([row("OLD", 0.12)], [old])["review_first"]}
    check("hurdle: reason names the real cause", "re-underwrite date" in why["LAP"] and "above the 10% NAV" in why_old["OLD"]
          and "re-underwrite date" not in why_old["OLD"], f"{why} {why_old}")
    # Intent (captain's choice on the review): only a lapsed Re-underwrite forces TRIM; age or Review-by alone does not.
    aged = dec(17, "2026-06-01", "AGE", fv=FV_OK, kills=[KILL], hold_size=10, reunderwrite="2027-02-01")
    rlap = dec(18, "2026-11-10", "RLP", fv=FV_OK, kills=[KILL], hold_size=10, reunderwrite="2027-02-01", review_by="2026-11-01")
    o2 = run([row("AGE", 0.10), row("RLP", 0.10)], [aged, rlap])
    check("hurdle: aged or review-by-lapsed HOLD with a future stop is STALE but not defaulted to TRIM",
          all("STALE" in one(o2, t)["flags"] and one(o2, t)["decision"]["default_action"] is None for t in ("AGE", "RLP")),
          str([one(o2, t)["decision"] for t in ("AGE", "RLP")]))
    h = one(out, "BAR")
    check("hurdle: HOLD without the lines -> NO-HURDLE, default RE-UNDERWRITE", "NO-HURDLE" in h["flags"]
          and h["decision"]["default_action"] == "RE-UNDERWRITE", str(h["flags"]))
    h = one(out, "BIG")
    check("hurdle: held 10% vs would buy 6% -> OVER-SIZE, TRIM to 6", "OVER-SIZE" in h["flags"]
          and h["decision"]["default_action"] == "TRIM" and h["decision"]["trim_to_pct"] == 6.0, str(h["decision"]))
    h = one(out, "ZER")
    check("hurdle: would buy 0% NAV -> TRIM to 0", h["decision"]["default_action"] == "TRIM"
          and h["decision"]["trim_to_pct"] == 0.0, str(h["decision"]))
    h = one(out, "BUY")
    check("hurdle: a BUY is untouched", "NO-HURDLE" not in h["flags"] and h["decision"]["default_action"] is None)
    check("hurdle: review_first lists the TRIM defaults", {r["ticker"] for r in out["review_first"]} >= {"LAP", "BIG", "ZER"}
          and out["summary"]["flags"]["NO-HURDLE"]["n"] == 1 and out["summary"]["flags"]["OVER-SIZE"]["n"] == 2)


# ---------------------------------------------------------------- 13. CLI smoke
def test_cli():
    with tempfile.TemporaryDirectory() as td:
        ddir = os.path.join(td, "decisions")
        os.makedirs(ddir)
        did, text = dec(1, "2026-11-10", "AAA", fv=FV_OK, kills=[KILL])
        with open(os.path.join(ddir, did + ".md"), "w", encoding="utf-8") as f:
            f.write(text)
        bp = os.path.join(td, "portfolio_context.json")
        with open(bp, "w", encoding="utf-8") as f:
            json.dump(book([row("AAA", 0.2), row("BBB", 0.1)]), f)
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "holdings_review.py"), "--book", bp,
                            "--decisions", ddir, "--log", os.path.join(td, "none.md"), "--out-dir", os.path.join(td, "out")],
                           capture_output=True, text=True, env=env, encoding="utf-8")
        ok = r.returncode == 0
        out = None
        try:
            out = json.loads(r.stdout)
        except ValueError:
            ok = False
        check("cli: exit 0 and valid JSON", ok and out is not None, r.stderr[-120:])
        path = os.path.join(td, "out", f"holdings_review-{ASOF}.json")
        check("cli: writes the audit file", os.path.isfile(path))
        check("cli: content", bool(out) and out["asof"] == ASOF and out["summary"]["n_holdings"] == 2
              and any("ORPHAN" in h["flags"] for h in out["holdings"] if h["ticker"] == "BBB"))
        r2 = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "holdings_review.py")],
                            capture_output=True, text=True, env=env, encoding="utf-8")
        check("cli: no args -> usage, no traceback", r2.returncode != 0 and "Traceback" not in r2.stderr + r2.stdout)


if __name__ == "__main__":
    for fn in (test_clean_line, test_orphans, test_stale_and_due, test_weight_cluster_fv_flags, test_kill_kinds,
               test_sell_open, test_legacy_stance_words, test_matching, test_currency_and_pence, test_es_shares,
               test_es_shares_missing_returns, test_ranking,
               test_coverage, test_privacy, test_hold_hurdle, test_cli):
        fn()
    print(f"\n{len(FAILURES)} failure(s)" if FAILURES else "\nall ok")
    sys.exit(1 if FAILURES else 0)
