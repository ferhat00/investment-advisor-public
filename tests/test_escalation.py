"""Offline tests for tools/escalation.py (book-level sell calls reissued and never executed) and the
`declined` outcome word. Fixtures are built in code with invented tickers, DEC ids and small numbers; no
network, no broker. Expected values are hand-computed in the comments. Run: python tests/test_escalation.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import decision_log as dl  # noqa: E402
import decision_review as dr  # noqa: E402
import decision_scoring as ds  # noqa: E402
import escalation as esc  # noqa: E402

FAILURES = []
DASH = "—"


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def E(i, date, stance="DE-RISK: trim AAA and BBB", outcome="open", tickers="BOOK"):
    return {"id": i, "date": date, "tickers": tickers, "stance_raw": stance, "review_by": None,
            "outcome_raw": outcome, "v2": {}}


def T(tid, sym, side, day, sec="STK"):
    return {"trade_id": tid, "symbol": sym, "company_name": "x", "sec_type": sec, "currency": "USD", "side": side,
            "size": 37.0, "price": 913.13, "net_amount": 7331.77, "realized_pnl": 55.55, "commission": 1.0,
            "order_id": f"o{tid}", "trade_time": f"{day}T10:00:00Z", "exchange": "X"}


# AAA and BBB are bought on 03-01 so both are known symbols; fills run to END.
def base_trades(end="2026-06-01", extra=()):
    return [T("b1", "AAA", "BUY", "2026-03-01"), T("b2", "BBB", "BUY", "2026-03-01"),
            T("z", "ZZZ", "BUY", end), *extra]


CALLS3 = [E("DEC-20260401-100000", "2026-04-01"), E("DEC-20260410-100000", "2026-04-10"),
          E("DEC-20260420-100000", "2026-04-20")]


def entry_file(dec_id, date, stance, outcome="open", ticker="BOOK", eol="\n"):
    lines = [f"### {dec_id} {DASH} {date} {DASH} Test entry (trade)",
             f"- Ticker(s): {ticker}", "- Ref-price: n/a", f"- Stance: {stance}", "- Review-by: 2027-02-12",
             "- Decision:", "  - **Call:** x", "- Rationale:", "  - y", "- Context: z",
             "- Agents/Tools: n/a", "- Kill / invalidation: free text",
             f"- Outcome: {outcome}", "- Link: theses/x/THESIS.md", ""]
    return eol.join(lines)


def main():
    # 1. acceptance fixture: calls 04-01, 04-10, 04-20 each name AAA and BBB (sells); fills to 06-01, last
    # window ends 05-20 < 06-01 so nothing is pending. Both legs streak 3, call streak 3.
    r = esc.repeated_unexecuted(CALLS3, base_trades())
    ids = [e["id"] for e in CALLS3]
    check("1 both legs listed, streak 3, ids oldest first",
          [(g["ticker"], g["unexecuted_streak"], g["decisions"]) for g in r["legs"]]
          == [("AAA", 3, ids), ("BBB", 3, ids)], str(r["legs"]))
    check("1 call streak 3, calls not_executed",
          r["call_streak"] == 3 and [c["status"] for c in r["calls"]] == ["not_executed"] * 3
          and [c["id"] for c in r["calls"]] == ids and r["calls"][0]["legs_named"] == 2
          and r["calls"][0]["stance"] == "DE-RISK", str(r["calls"]))
    check("1 leg row dates", r["legs"][0]["first_date"] == "2026-04-01" and r["legs"][0]["last_date"] == "2026-04-20"
          and r["legs"][0]["last_sell_date"] is None and r["legs"][0]["calls"] == 3 and r["legs"][0]["executed"] == 0)
    check("1 coverage", r["coverage"] == {"first_fill_date": "2026-03-01", "last_fill_date": "2026-06-01",
                                          "book_calls_considered": 3, "calls_pending": 0,
                                          "calls_without_sell_legs": 0}, str(r["coverage"]))

    # 1b. the legacy log's TRIM-TO-CAP is listed as the TRIM it stands for (source: the ask to read its coined words
    # here as the scorer does)
    r = esc.repeated_unexecuted([dict(e, stance_raw="TRIM-TO-CAP / DE-RISK: AAA and BBB") for e in CALLS3], base_trades())
    check("1b legacy TRIM-TO-CAP calls listed as TRIM", [c["stance"] for c in r["calls"]] == ["TRIM"] * 3, str(r["calls"]))

    # 2. AAA sold 05-05: inside the windows of calls 2 (to 05-10) and 3 (to 05-20), not call 1 (to 05-01).
    # AAA non-pending: [unex, ex, ex] -> trailing unexecuted run 0. BBB still 3. Latest call partial.
    r = esc.repeated_unexecuted(CALLS3, base_trades(extra=[T("s1", "AAA", "SELL", "2026-05-05")]))
    check("2 leg A not listed, leg B listed", [g["ticker"] for g in r["legs"]] == ["BBB"]
          and r["legs"][0]["unexecuted_streak"] == 3, str(r["legs"]))
    check("2 partial latest call -> call streak 0, no calls", r["call_streak"] == 0 and r["calls"] == [])

    # 3. window 30: call 04-01 ends 05-01. Sell 05-02 (31 days) is late; sell 05-01 (30 days) counts.
    one = [E("DEC-20260401-100000", "2026-04-01")]
    r = esc.repeated_unexecuted(one, base_trades(extra=[T("s", "AAA", "SELL", "2026-05-02")]), min_repeats=1)
    a = [g for g in r["legs"] if g["ticker"] == "AAA"]
    check("3 sell at 31 days does not count; last_sell_date reports it",
          len(a) == 1 and a[0]["last_sell_date"] == "2026-05-02", str(r["legs"]))
    r = esc.repeated_unexecuted(one, base_trades(extra=[T("s", "AAA", "SELL", "2026-05-01")]), min_repeats=1)
    check("3 sell at exactly 30 days counts", [g["ticker"] for g in r["legs"]] == ["BBB"], str(r["legs"]))

    # 4. last call 06-01, fills end 06-06: its window runs to 07-01 > 06-06, so it is pending and left out.
    early = [E("DEC-20260310-100000", "2026-03-10"), E("DEC-20260320-100000", "2026-03-20"),
             E("DEC-20260330-100000", "2026-03-30")]
    late = E("DEC-20260601-100000", "2026-06-01")
    r = esc.repeated_unexecuted(early + [late], base_trades(end="2026-06-06"))
    check("4 pending call left out, streak still 3",
          [g["unexecuted_streak"] for g in r["legs"]] == [3, 3] and r["call_streak"] == 3
          and r["coverage"]["calls_pending"] == 1 and "DEC-20260601-100000" not in r["legs"][0]["decisions"],
          str(r))
    r = esc.repeated_unexecuted(early[1:] + [late], base_trades(end="2026-06-06"))
    check("4 two earlier calls + pending -> nothing listed", r["legs"] == [] and r["calls"] == []
          and r["call_streak"] == 2, str(r))

    # 5. min_repeats
    two = CALLS3[:2]
    check("5 min_repeats=2 lists a streak of 2",
          len(esc.repeated_unexecuted(two, base_trades(), min_repeats=2)["legs"]) == 2)
    check("5 default 3 does not", esc.repeated_unexecuted(two, base_trades())["legs"] == [])

    # 6. closed outcomes drop out (they do not break the run, they are simply not considered)
    for oc in (f"declined {DASH} not doing this", "superseded:DEC-20260501-100000 redo"):
        mid = E("DEC-20260410-100000", "2026-04-10", outcome=oc)
        r = esc.repeated_unexecuted([CALLS3[0], mid, CALLS3[2]], base_trades())
        check(f"6 {oc.split()[0]} call not considered: 2 left, nothing listed",
              r["legs"] == [] and r["coverage"]["book_calls_considered"] == 2, str(r["coverage"]))
        four = [CALLS3[0], mid, CALLS3[2], E("DEC-20260425-100000", "2026-04-25")]
        r = esc.repeated_unexecuted(four, base_trades())
        check(f"6 {oc.split()[0]} with a fourth call: streak 3 without it",
              r["legs"][0]["unexecuted_streak"] == 3 and "DEC-20260410-100000" not in r["legs"][0]["decisions"])

    # 7. a leg after HOLD is not a sell leg; a non-sell stance with no action words is skipped and counted
    hold = [E(f"DEC-2026040{i}-100000", f"2026-04-0{i}", stance="DE-RISK: trim AAA; HOLD BBB") for i in (1, 2, 3)]
    r = esc.repeated_unexecuted(hold, base_trades())
    check("7 BBB after HOLD is not a leg", [g["ticker"] for g in r["legs"]] == ["AAA"], str(r["legs"]))
    wait = [E("DEC-20260405-100000", "2026-04-05", stance="WATCH the book: AAA BBB")]
    r = esc.repeated_unexecuted(wait, base_trades())
    check("7 no sell legs: skipped and counted", r["coverage"]["calls_without_sell_legs"] == 1
          and r["coverage"]["book_calls_considered"] == 0 and r["legs"] == [])

    # 8. no orders
    r = esc.repeated_unexecuted(CALLS3, [])
    check("8 no trades -> empty structure with a gap", r["legs"] == [] and r["calls"] == [] and r["call_streak"] == 0
          and r["gaps"] and r["coverage"]["first_fill_date"] is None and r["read_me"])
    r = esc.repeated_unexecuted(CALLS3, [T("c", "AAA", "BUY", "2026-03-01", sec="CASH")])
    check("8 non-stock fills only -> gap", bool(r["gaps"]) and r["legs"] == [])

    # 9. close_entry with declined
    tmp = tempfile.mkdtemp()
    try:
        d = os.path.join(tmp, "decisions")
        os.makedirs(d)
        did = "DEC-20261111-100000"
        p = os.path.join(d, did + ".md")
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(entry_file(did, "2026-11-11", "DE-RISK: trim AAA", eol="\r\n"))
        old = open(p, "rb").read()
        res = dr.close_entry(d, did, f"declined {DASH} owner chose to keep the line")
        new = open(p, "rb").read()
        exp = old.replace(b"- Outcome: open", f"- Outcome: declined {DASH} owner chose to keep the line".encode())
        check("9 declined rewrites only the Outcome line", new == exp and res["old"] == "- Outcome: open")
        n, errs = dl.check_dir(d, None)
        check("9 check_dir accepts it", errs == [] and n == 1, str(errs))
        before = open(p, "rb").read()
        for bad in ("declined", f"declined {DASH} ", "declined - ", "declined: x", f"declined {DASH} ok"[:12]):
            try:
                dr.close_entry(d, did, bad)
                ok = False
            except ValueError as ex:
                ok = "reason" in str(ex)
            check(f"9 {bad!r} refused with a reason message", ok)
        check("9 refusals leave the file untouched", open(p, "rb").read() == before)
        dr.close_entry(d, did, "declined - abc")
        check("9 three characters of reason accepted", b"- Outcome: declined - abc" in open(p, "rb").read())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 10. token validation and state
    check("10 declined valid", ds.outcome_valid("declined - x") and ds.outcome_valid(f"declined {DASH} x"))
    check("10 declinedX invalid", not ds.outcome_valid("declinedX"))
    check("10 declined is a closed state, not open", ds.outcome_state("declined - x") == "declined"
          and not dr._is_open({"outcome_raw": "declined - x"}))

    # 11. digest block
    tmp = tempfile.mkdtemp()
    try:
        d = os.path.join(tmp, "decisions")
        os.makedirs(d)
        for e in CALLS3:
            with open(os.path.join(d, e["id"] + ".md"), "w", encoding="utf-8", newline="") as f:
                f.write(entry_file(e["id"], e["date"], e["stance_raw"]))
        empty = lambda tk, start: pd.Series(dtype=float)  # noqa: E731
        out = dr.digest(d, "2026-06-10", closes_fn=empty, trades=base_trades())
        blk = out["repeated_unexecuted"]
        check("11 digest block present", blk is not None and [g["ticker"] for g in blk["legs"]] == ["AAA", "BBB"]
              and blk["call_streak"] == 3, str(blk and blk["legs"]))
        md = dr.render_digest_md(out)
        check("11 markdown has the section", "REPEATED-UNEXECUTED" in md and "Leg AAA" in md and "Call DEC-20260420-100000" in md)
        out = dr.digest(d, "2026-06-10", closes_fn=empty)
        md = dr.render_digest_md(out)
        check("11 no trades -> None and 'not checked'", out["repeated_unexecuted"] is None
              and "REPEATED-UNEXECUTED" in md and "Not checked (no fills supplied)" in md)
        out = dr.digest(d, "2026-06-10", closes_fn=empty, trades=[])
        md = dr.render_digest_md(out)
        check("11 empty fills -> gap lines, no crash", out["repeated_unexecuted"]["gaps"] and "Gap:" in md)
        out = dr.digest(d, "2026-06-10", closes_fn=empty, trades=base_trades(), min_repeats=4)
        md = dr.render_digest_md(out)
        check("11 empty block says none", out["repeated_unexecuted"]["legs"] == [] and "None:" in md)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 12. privacy
    r = esc.repeated_unexecuted(CALLS3, base_trades(extra=[T("s1", "AAA", "SELL", "2026-05-05")]))
    blob = json.dumps(r)
    check("12 no amounts in the output", not any(x in blob for x in ("7331.77", "913.13", "55.55", "37.0")))

    def keys(o):
        if isinstance(o, dict):
            for k, v in o.items():
                yield k
                yield from keys(v)
        elif isinstance(o, list):
            for v in o:
                yield from keys(v)
    check("12 no forbidden keys", not ({"size", "price", "net_amount", "realized_pnl"} & set(keys(r))))

    # 13. CLI: no args -> usage, non-zero, no traceback
    p = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "escalation.py")], capture_output=True,
                       text=True, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    txt = p.stdout + p.stderr
    check("13 CLI no args", p.returncode != 0 and "usage" in txt.lower() and "Traceback" not in txt, txt[:120])

    print(f"\n{len(FAILURES)} failure(s)" if FAILURES else "\nall checks passed")
    sys.exit(1 if FAILURES else 0)


if __name__ == "__main__":
    main()
