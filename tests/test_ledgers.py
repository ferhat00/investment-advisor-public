"""Offline tests for the measurement ledgers: seat_value, adherence, noise_audit.

Synthetic fixtures in a temp dir, no network, no real theses/ or trade data.
Run: python tests/test_ledgers.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

import pandas as pd

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
TOOLS = os.path.join(ROOT, "tools")
sys.path.insert(0, TOOLS)

import adherence as ad  # noqa: E402

# The call-value fixtures price VWRP.L as the benchmark, whatever the policy benchmark is.
ad.PRIMARY = "VWRP.L"
import noise_audit as na  # noqa: E402
import seat_value as sv  # noqa: E402

FAILURES = []
DASH = "—"


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def close(a, b, tol=1e-6):
    return a is not None and abs(a - b) < tol


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


# ---------------------------------------------------------------- seat_value
def report(theses, run, seat, stance, conv, fv=None, shape="text"):
    p = os.path.join(theses, run, "reports", f"{seat}.md")
    if shape == "json":
        obj = {"schema": 2, "seat": seat, "round": 1, "stance": stance, "conviction": conv,
               "summary": "x", "fair_value": fv}
        write(p, f"prose\n\n## VERDICT {DASH} {seat}\n\n```json\n{json.dumps(obj)}\n```\n")
    else:
        fvl = f"Target / fair value: ${fv}\n" if fv else "Target / fair value: n/a\n"
        write(p, f"prose\n\n## VERDICT {DASH} {seat}\nStance: {stance}\nConviction: {conv}\n{fvl}")


def dec(did, date, token, run):
    return (f"### {did} {DASH} {date} {DASH} Test (thesis)\n- Ticker(s): AAA\n- Stance: {token} at 1, 0% NAV\n"
            f"- Review-by: 2026-12-01\n- Outcome: open\n- Link: theses/{run}/THESIS.md\n\n")


def test_seat_value():
    tmp = tempfile.mkdtemp()
    try:
        th = os.path.join(tmp, "theses")
        # run 1: JSON (fundamental) + text shapes. 4 long, forensic-bear lone bearish. Final BUY (long).
        r1 = "2026-01-01-AAA"
        report(th, r1, "fundamental", "LONG", 6, 100, "json")
        report(th, r1, "quality", "LONG", 6, 100.5)
        report(th, r1, "tail-risk", "LONG", 6, 150)
        report(th, r1, "value", "LONG", 6)
        report(th, r1, "forensic-bear", "AVOID", 8)
        report(th, r1, "redteam-bear", "AVOID", 9)        # round 2: skipped
        report(th, r1, "cro", "NEUTRAL", 5)               # overlay: presence only
        # run 2: all bearish except value (legacy token HOLD -> NEUTRAL). Final EXIT (bearish).
        r2 = "2026-01-02-BBB"
        for s in ("fundamental", "quality", "tail-risk", "forensic-bear"):
            report(th, r2, s, "AVOID", 7)
        report(th, r2, "value", "HOLD", 5)
        # run 3: value NO_EDGE (written 'NO EDGE'); long majority; final via THESIS.md hard call EXIT.
        r3 = "2026-01-03-CCC"
        for s in ("fundamental", "quality", "tail-risk"):
            report(th, r3, s, "LONG", 6)
        report(th, r3, "forensic-bear", "AVOID", 7)
        report(th, r3, "value", "NO EDGE", 0)
        write(os.path.join(th, r3, "THESIS.md"), "## 3. CIO hard call\nThe call is **EXIT** today.\n")
        # run 4: unparseable folder -> skipped, not a crash
        write(os.path.join(th, "2026-01-04-DDD", "reports", "fundamental.md"), "no verdict here at all\n")
        log = os.path.join(tmp, "DECISION_LOG.md")
        write(log, "# log\n\n" + dec("DEC-001", "2026-01-01", "BUY", r1) + dec("DEC-002", "2026-01-02", "EXIT", r2))
        res = sv.build(th, os.path.join(tmp, "decisions"), log, "2026-11-13")
        s = res["seats"]
        check("sv: final sources", res["final_decision_source"] == {"decision_entry": 2, "thesis_md": 1, "none": 0},
              str(res["final_decision_source"]))
        check("sv: unparseable folder skipped", [x["run"] for x in res["skipped"]] == ["2026-01-04-DDD"],
              str(res["skipped"]))
        fb = s["forensic-bear"]
        check("sv: forensic runs/dissent",
              fb["runs"] == 3 and fb["dissents"] == 2 and close(fb["dissent_rate"], 2 / 3, 1e-3),
              str((fb["runs"], fb["dissents"], fb["dissent_rate"])))
        check("sv: forensic lone dissent runs", fb["lone_dissent_runs"] == ["2026-01-01-AAA", "2026-01-03-CCC"],
              str(fb["lone_dissent_runs"]))
        check("sv: changed-the-call proxy", close(fb["dissent_and_final_went_seat_way"], 0.5),
              str(fb["dissent_and_final_went_seat_way"]))
        check("sv: forensic agree rate", close(fb["agree_rate"], 2 / 3, 1e-3), str(fb["agree_rate"]))
        v = s["value"]
        check("sv: value NO_EDGE rate", close(v["no_edge_rate"], 1 / 3, 1e-3), str(v["no_edge_rate"]))
        check("sv: value dissent excludes NO_EDGE", v["dissents"] == 1 and close(v["dissent_rate"], 0.5),
              str((v["dissents"], v["dissent_rate"])))
        check("sv: value agree rate", close(v["agree_rate"], 0.5), str(v["agree_rate"]))
        check("sv: value dissent final not seat way", close(v["dissent_and_final_went_seat_way"], 0.0), "")
        check("sv: value mean conviction ignores NO_EDGE", close(v["mean_conviction"], 5.5), str(v["mean_conviction"]))
        check("sv: fundamental never dissents", s["fundamental"]["dissents"] == 0 and s["fundamental"]["small_n"], "")
        check("sv: fv duplicates (json+text shapes)",
              close(s["fundamental"]["fv_duplicate_rate"], 1.0) and close(s["quality"]["fv_duplicate_rate"], 1.0)
              and close(s["tail-risk"]["fv_duplicate_rate"], 0.0),
              str((s["fundamental"]["fv_duplicate_rate"], s["tail-risk"]["fv_duplicate_rate"])))
        check("sv: overlay presence only", s["cro"]["runs"] == 1 and "dissent_rate" not in s["cro"], "")
        check("sv: round-2 skipped", "redteam-bear" not in s, "")
        check("sv: first/last",
              s["fundamental"]["first_run"] == "2026-01-01" and s["fundamental"]["last_run"] == "2026-01-03", "")
        check("sv: groups", res["groups"]["lean_core"]["runs"] == 12 and res["groups"]["lenses"]["runs"] == 3
              and res["groups"]["overlays"]["runs"] == 1, str({k: g["runs"] for k, g in res["groups"].items()}))
        check("sv: read_me present", len(res["read_me"]) >= 3, "")
        # parser shapes
        p = sv.parse_report("## VERDICT\nStance: LONG-LEAN (starter)\nConviction: 7/10\n"
                            "Target / fair value: $1,115–$1,490 (x)\n")
        check("sv: text shape range midpoint",
              p["stance"] == "LONG" and close(p["fv"], 1302.5) and p["conviction"] == 7.0, str(p))
        check("sv: unknown stance recorded", sv.parse_report("## VERDICT\nStance: ZORP\n")["reason"] is not None, "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ adherence
def trade(tid, sym, side, day, sec="STK"):
    return {"trade_id": tid, "symbol": sym, "sec_type": sec, "side": side, "size": 7777,
            "price": 1234.56, "net_amount": 9999.99, "trade_time": f"{day}T10:00:00Z"}


def test_adherence():
    tmp = tempfile.mkdtemp()
    try:
        trades = [trade("1", "ZZZ", "BUY", "2026-03-01"), trade("2", "AAA", "BUY", "2026-03-15"),
                  trade("3", "BBB", "BUY", "2026-03-20"), trade("4", "RR", "BUY", "2026-03-13"),
                  trade("5", "DDD", "SELL", "2026-03-12"), trade("6", "ZZZ", "BUY", "2026-04-30"),
                  trade("6", "ZZZ", "BUY", "2026-04-30")]          # duplicate id is merged
        tf = os.path.join(tmp, "trades.json")
        write(tf, json.dumps({"trades": trades}))

        def e(i, date, token, tk):
            return (f"### DEC-{i:03d} {DASH} {date} {DASH} T (thesis)\n- Ticker(s): {tk}\n- Stance: {token} at 1\n"
                    f"- Outcome: open\n- Link: theses/x/\n\n")
        log = os.path.join(tmp, "DECISION_LOG.md")
        write(log, "# log\n\n" + e(1, "2026-03-10", "BUY", "AAA") + e(2, "2026-03-10", "EXIT", "BBB")
              + e(3, "2026-03-10", "BUY", "CCC") + e(4, "2026-03-10", "PASS", "EEE")
              + e(5, "2026-01-01", "BUY", "FFF") + e(6, "2026-03-12", "ADD", "RR.L")
              + e(7, "2026-03-10", "HOLD", "DDD") + e(8, "2026-03-10", "BUY", "AAA, BBB")
              + e(9, "2026-03-10", "POLICY", "AAA"))
        fills = ad.load_fills([tf])
        res = ad.build(ad.load_entries(log, os.path.join(tmp, "decisions")), fills, 30, n_files=1)
        cls = {r["id"]: r["class"] for c in ad.CLASSES for r in res["entries"][c]}
        check("ad: followed", cls.get("DEC-001") == "followed", str(cls))
        check("ad: contradicted (bought an EXIT name)", cls.get("DEC-002") == "contradicted", "")
        check("ad: not_executed", cls.get("DEC-003") == "not_executed", "")
        check("ad: consistent_inaction", cls.get("DEC-004") == "consistent_inaction", "")
        check("ad: unknown outside coverage", cls.get("DEC-005") == "unknown", "")
        check("ad: broker symbol mapped (RR -> RR.L)", cls.get("DEC-006") == "followed", "")
        check("ad: sold a HOLD name is contradicted", cls.get("DEC-007") == "contradicted", "")
        check("ad: multi-ticker and POLICY excluded",
              "DEC-008" not in cls and "DEC-009" not in cls
              and res["excluded"] == {"no_single_ticker": 1, "non_directional_token": 1}, str(res["excluded"]))
        check("ad: counts", res["counts"] == {"followed": 2, "contradicted": 2, "not_executed": 1,
                                              "consistent_inaction": 1, "unknown": 1, "partial": 0}, str(res["counts"]))
        check("ad: days_to_first_fill",
              next(r for r in res["entries"]["followed"] if r["id"] == "DEC-001")["days_to_first_fill"] == 5, "")
        check("ad: coverage", res["coverage"] == {"first_fill_date": "2026-03-01", "last_fill_date": "2026-04-30",
                                                  "files": 1}, str(res["coverage"]))
        check("ad: unmapped lists ZZZ", "ZZZ" in res["unmapped"], str(res["unmapped"]))
        check("ad: by_stance", res["by_stance"]["BUY"]["counts"]["followed"] == 1, "")
        check("ad: pure classify rules", ad.classify("WAIT-FOR", [], False) == "consistent_inaction"
              and ad.classify("WAIT-FOR", [("d", "BUY")], True) == "followed"
              and ad.classify("WAIT-FOR", [], True) == "not_executed", "")
        out = os.path.join(tmp, "out")
        r = subprocess.run([sys.executable, "adherence.py", "--trades", tf, "--decisions", os.path.join(tmp, "nodec"),
                            "--log", log, "--out-dir", out, "--asof", "2026-11-13"], cwd=TOOLS,
                           capture_output=True, text=True)
        path = os.path.join(out, "adherence-2026-11-13.json")
        check("ad: CLI writes file", r.returncode == 0 and os.path.isfile(path), r.stderr[:80])
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                raw = fh.read()
            leaked = [t for t in ("7777", "1234.56", "9999.99", "net_amount") if t in raw]
            check("ad: JSON has no quantities/prices/amounts", not leaked, str(leaked))
            check("ad: stdout has none either", "7777" not in r.stdout and "1234.56" not in r.stdout, "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ adherence: call value and book-level entries
BDAYS = pd.bdate_range("2026-02-02", "2026-12-31")


def anchors(points):
    """Close series from {date: close} anchors, forward-filled (so a date between anchors keeps the last one)."""
    s = pd.Series({pd.Timestamp(k): float(v) for k, v in points.items()}).reindex(BDAYS).ffill()
    return s


def px_fn(table):
    def fn(tk):
        s = table.get(tk)
        return {"local": s, "gbp": s} if s is not None else None
    return fn


def ent(i, date, tk, stance, extra=""):
    return (f"### DEC-{i:03d} {DASH} {date} {DASH} T (thesis)\n- Ticker(s): {tk}\n- Stance: {stance}\n{extra}"
            f"- Outcome: open\n- Link: theses/x/\n\n")


def run_ad(tmp, entries_text, trades, **kw):
    log = os.path.join(tmp, "L.md")
    write(log, "# log\n\n" + entries_text)
    tf = os.path.join(tmp, "t.json")
    write(tf, json.dumps({"trades": trades}))
    fills = ad.load_fills([tf])
    return ad.build(ad.load_entries(log, os.path.join(tmp, "nodir")), fills, 30, n_files=1, **kw)


def row_of(res, dec):
    return next(r for c in ad.CLASSES for r in res["entries"][c] if r["id"] == dec)


def test_legacy_stance_words():
    """The legacy log's coined stance words, on invented Stance lines, count as the token they stand for in both
    ledgers (source: the ask to read them here as the scorer does)."""
    trim = f"TRIM-TO-CAP / DE-RISK {DASH} finish the second cut to the sector cap now"
    tmp = tempfile.mkdtemp()
    try:
        lines = {   # id: (ticker, Stance line, class); AAA, BBB and CCC are bought inside the window, DDD and EEE not
            1: ("AAA", trim, "contradicted"),
            2: ("BBB", "NEITHER / PASS on the pair · watch only", "contradicted"),
            3: ("CCC", "**STAGED BUY** (nothing sent)", "followed"),
            4: ("DDD", f"**STAGGER** {DASH} in three parts, conviction **5/10**", "not_executed"),
            5: ("EEE", "WAIT (nothing at this price; not a short)", "consistent_inaction"),
        }
        trades = [trade("z1", "ZZZ", "BUY", "2026-03-01"), trade("z2", "ZZZ", "BUY", "2026-04-30")] + [
            trade(tk, tk, "BUY", "2026-03-15") for tk in ("AAA", "BBB", "CCC")]
        res = run_ad(tmp, "".join(ent(i, "2026-03-10", tk, st) for i, (tk, st, _) in lines.items()), trades)
        got = {r["id"]: c for c in ad.CLASSES for r in res["entries"][c]}
        check("ad: legacy stance words classified", got == {f"DEC-{i:03d}": v[2] for i, v in lines.items()}, str(got))
        check("ad: legacy stance words grouped under the token they stand for",
              {k: sum(v["counts"].values()) for k, v in res["by_stance"].items()}
              == {"TRIM": 1, "PASS": 1, "BUY": 2, "WAIT-FOR": 1}, str(sorted(res["by_stance"])))

        # A TRIM is a bearish final call, so a seat that said AVOID agrees with it.
        th, folder = os.path.join(tmp, "theses"), "2026-07-20-AAA"
        for s in ("fundamental", "quality", "tail-risk"):
            report(th, folder, s, "AVOID", 7)
        log = os.path.join(tmp, "DECISION_LOG.md")
        write(log, "# log\n\n" + dec("DEC-936", "2026-07-20", trim, folder))
        res = sv.build(th, os.path.join(tmp, "decisions"), log, "2026-11-13")
        check("sv: TRIM-TO-CAP is the run's final call, bearish", res["final_decision_source"]["decision_entry"] == 1
              and res["seats"]["quality"]["agree_rate"] == 1.0, str(res["final_decision_source"]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_call_value():
    tmp = tempfile.mkdtemp()
    try:
        base = [trade("z1", "ZZZ", "BUY", "2026-03-01"), trade("z2", "ZZZ", "BUY", "2026-04-30")]
        asof = "2026-12-31"
        # 1. followed BUY: T1 100 -> 110 on 04-09 (+10%), VWRP 100 -> 102 (+2%): +8.00; 91d: 130 vs 105 -> +25.00
        t1 = base + [trade("a", "T1", "BUY", "2026-03-15")]
        px = {"T1": anchors({"2026-03-10": 100, "2026-04-09": 110, "2026-06-09": 130}),
              "VWRP.L": anchors({"2026-03-10": 100, "2026-04-09": 102, "2026-06-09": 105})}
        r1 = run_ad(tmp, ent(1, "2026-03-10", "T1", "BUY at 1"), t1, prices=px_fn(px), asof=asof)
        row = row_of(r1, "DEC-001")
        check("cv: followed BUY +8.00 at 30d", row["class"] == "followed" and row["call_value_pct"]["30"] == 8.0
              and row["call_value_pct"]["91"] == 25.0 and row["basis"] == "ticker_vs_VWRP.L", str(row))
        # 2. contradicted HOLD (sold in the window): T2 -20%, VWRP flat -> sign +1 -> -20.00
        t2 = base + [trade("b", "T2", "SELL", "2026-03-20")]
        px = {"T2": anchors({"2026-03-10": 100, "2026-04-09": 80}), "VWRP.L": anchors({"2026-02-02": 100})}
        r2 = run_ad(tmp, ent(2, "2026-03-10", "T2", "HOLD at 1"), t2, prices=px_fn(px), asof=asof)
        row = row_of(r2, "DEC-002")
        check("cv: contradicted HOLD -20.00", row["class"] == "contradicted" and row["call_value_pct"]["30"] == -20.0,
              str(row))
        # 3. not_executed EXIT: T3 -15%, VWRP -5% -> sign -1 x (-15 - -5) = +10.00 (not selling cost 10)
        px = {"T3": anchors({"2026-03-10": 100, "2026-04-09": 85}),
              "VWRP.L": anchors({"2026-03-10": 100, "2026-04-09": 95})}
        r3 = run_ad(tmp, ent(3, "2026-03-10", "T3", "EXIT at 1"), base, prices=px_fn(px), asof=asof)
        row = row_of(r3, "DEC-003")
        check("cv: not_executed EXIT +10.00", row["class"] == "not_executed" and row["call_value_pct"]["30"] == 10.0,
              str(row))
        # 4. PASS with no fills: T4 +6%, VWRP +1% -> sign -1 x 5 = -5.00
        px = {"T4": anchors({"2026-03-10": 100, "2026-04-09": 106}),
              "VWRP.L": anchors({"2026-03-10": 100, "2026-04-09": 101})}
        r4 = run_ad(tmp, ent(4, "2026-03-10", "T4", "PASS at 1"), base, prices=px_fn(px), asof=asof)
        row = row_of(r4, "DEC-004")
        check("cv: PASS consistent_inaction -5.00", row["class"] == "consistent_inaction"
              and row["call_value_pct"]["30"] == -5.0, str(row))
        # 5. WAIT-FOR whose trigger fired on 03-20, bought 03-25: sign +1, window starts 03-20.
        #    T5 100 on 03-20 -> 110 on 04-17 (+10%), VWRP 100 -> 101 (+1%): +9.00 (entry-date start would give ~-ve)
        t5 = base + [trade("c", "T5", "BUY", "2026-03-25")]
        closes = pd.Series([95.0, 95.0, 88.0], index=pd.to_datetime(["2026-03-10", "2026-03-19", "2026-03-20"]))
        px = {"T5": anchors({"2026-03-10": 50, "2026-03-20": 100, "2026-04-17": 110}),
              "VWRP.L": anchors({"2026-03-10": 100, "2026-03-20": 100, "2026-04-17": 101})}
        text = ent(5, "2026-03-10", "T5", "WAIT-FOR <=90 at 1", "- Review-by: 2026-12-01\n"
                   "- Trigger: T5 close <= 90 USD -> BUY\n")
        r5 = run_ad(tmp, text, t5, prices=px_fn(px), asof=asof, closes_fn=lambda tk, st: closes)
        row = row_of(r5, "DEC-005")
        check("cv: fired WAIT-FOR signs +1 from the trigger date", row["class"] == "followed"
              and row["call_value_pct"]["30"] == 9.0, str(row))
        # 6. horizon not elapsed: asof 2026-05-01 -> 30d present, 91d null and excluded from stats
        px = {"T1": anchors({"2026-03-10": 100, "2026-04-09": 110, "2026-06-09": 130}),
              "VWRP.L": anchors({"2026-03-10": 100, "2026-04-09": 102, "2026-06-09": 105})}
        r6 = run_ad(tmp, ent(1, "2026-03-10", "T1", "BUY at 1"), t1, prices=px_fn(px), asof="2026-05-01")
        row = row_of(r6, "DEC-001")
        st = r6["call_value"]["by_class"]["followed"]
        check("cv: unelapsed horizon is null, other horizon kept", row["call_value_pct"] == {"30": 8.0, "91": None},
              str(row["call_value_pct"]))
        check("cv: null excluded from the stats", st["30"]["n"] == 1 and st["91"]["n"] == 0 and st["91"]["mean"] is None
              and r6["call_value"]["unpriced"] == 0, str(st))
        r6b = run_ad(tmp, ent(1, "2026-03-10", "T1", "BUY at 1"), t1, prices=px_fn({"VWRP.L": px["VWRP.L"]}),
                     asof=asof)
        check("cv: missing price window counted, no raise", r6b["call_value"]["unpriced"] == 2
              and row_of(r6b, "DEC-001")["call_value_pct"] == {"30": None, "91": None},
              str(r6b["call_value"]["unpriced"]))
        # A long-yen WAIT-FOR on JPY=X (USD/JPY), as the log writes one. The closes are the ones the shared fetch
        # serves, each dated on the session it ends (read 2026-12-31): JPY=X 163.611 -> 158.904 is yen +2.962%,
        # VWRP.L 140.12 -> 142.36 is +1.599% (07-24 to 08-21; 30d ends 08-23). No trigger fired, so sign -1:
        # -(2.962 - 1.599) = -1.36. The pair as quoted would give +4.48.
        px = {"JPY=X": pd.Series([163.611, 158.904], index=pd.to_datetime(["2026-07-24", "2026-08-21"])),
              "VWRP.L": pd.Series([140.12, 142.36], index=pd.to_datetime(["2026-07-24", "2026-08-21"]))}
        text = (f"### DEC-904 {DASH} 2026-07-24 {DASH} USD/JPY: buy yen on a lower close (thesis)\n"
                "- Ticker(s): JPY=X\n- Stance: WAIT-FOR (<155.5 daily close, then long-yen in two parts)\n"
                "- Review-by: 2026-08-28\n- Outcome: open\n- Link: theses/x/\n\n")
        row = row_of(run_ad(tmp, text, base, prices=px_fn(px), asof=asof), "DEC-904")
        check("cv: a long-yen call on JPY=X is valued long yen", row["call_value_pct"]["30"] == -1.36, str(row))
        # 7. override pool. VWRP flat. T1 BUY followed (+10 @30d, +20 @91d); T2 HOLD sold (-20, -30) contradicted;
        #    T3 EXIT not executed (T3 -15, -20 -> sign -1 -> +15, +20).
        #    override mean = (-20 + 15)/2 = -2.5 (30d), (-30 + 20)/2 = -5 (91d); followed - override = 12.5, 25
        t7 = base + [trade("a", "T1", "BUY", "2026-03-15"), trade("b", "T2", "SELL", "2026-03-20")]
        px = {"T1": anchors({"2026-03-10": 100, "2026-04-09": 110, "2026-06-09": 120}),
              "T2": anchors({"2026-03-10": 100, "2026-04-09": 80, "2026-06-09": 70}),
              "T3": anchors({"2026-03-10": 100, "2026-04-09": 85, "2026-06-09": 80}),
              "VWRP.L": anchors({"2026-02-02": 100})}
        text = ent(1, "2026-03-10", "T1", "BUY at 1") + ent(2, "2026-03-10", "T2", "HOLD at 1") \
            + ent(3, "2026-03-10", "T3", "EXIT at 1")
        r7 = run_ad(tmp, text, t7, prices=px_fn(px), asof=asof)
        cv = r7["call_value"]
        check("cv: override pooled mean by hand", close(cv["override"]["30"]["mean"], -2.5)
              and close(cv["override"]["91"]["mean"], -5.0) and cv["override"]["30"]["n"] == 2
              and "meaning" in cv["override"], str(cv["override"]["30"]))
        check("cv: followed_minus_override by hand", cv["followed_minus_override"] == {"30": 12.5, "91": 25.0},
              str(cv["followed_minus_override"]))
        # median of (-20, 15) = -2.5; the per-month split must account for every pooled call
        bm = cv["override"]["by_entry_month"]["30"]
        check("cv: override median and by_entry_month", close(cv["override"]["30"]["median"], -2.5)
              and sum(v["n"] for v in bm.values()) == 2
              and "contradicted_by_entry_month" in cv["override"], str(bm))
        check("cv: by_class carries the small-n note", cv["by_class"]["followed"]["30"].get("note", "").startswith("n<"))
        check("cv: meaning states equal-weighting", any("NOT weighted by position size" in m for m in cv["meaning"]))
        # 10. privacy
        raw = json.dumps(r7)
        leaked = [t for t in ("7777", "1234.56", "9999.99") if t in raw]
        check("cv: no sizes/prices/amounts in the output", not leaked, str(leaked))
        check("cv: read_me states the mode run", any("Call value is computed" in m for m in r7["read_me"])
              and any("trigger-aware" in m or "from fills alone" in m for m in r7["read_me"]))
        no_px = run_ad(tmp, text, t7)
        check("cv: no prices -> no call_value block and no per-row value",
              "call_value" not in no_px and "call_value_pct" not in row_of(no_px, "DEC-001")
              and any("No prices supplied" in m for m in no_px["read_me"]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_book_level():
    tmp = tempfile.mkdtemp()
    try:
        base = [trade("z1", "ZZZ", "BUY", "2026-03-01"), trade("z2", "ZZZ", "BUY", "2026-04-30")]
        fl = base + [trade("l1", "L1", "SELL", "2026-03-12"),
                     trade("m1", "M1", "SELL", "2026-03-12"), trade("m2", "M2", "SELL", "2026-03-13"),
                     trade("m3", "M3", "SELL", "2026-03-14")]
        text = (ent(201, "2026-03-10", "BOOK", "DE-RISK light: SELL L1 30, L2 35, L3 15 (limits 12%)")
                + ent(202, "2026-03-10", "BOOK", "TRIM M1/M2, exit M3; AI cluster 31.2%->~24-26%; no adds")
                + ent(203, "2026-03-10", "BOOK", "DE-RISK: SELL N1 10, N2 5")
                + ent(204, "2026-03-10", "BOOK", "DE-RISK cluster to 40%; no adds")
                + ent(205, "2026-03-10", "BOOK", "HOLD the book")
                + ent(206, "2026-03-10", "BOOK", "POLICY cap"))
        res = run_ad(tmp, text, fl, known_symbols={"L2", "L3", "N1", "N2"})
        a, b, c, d = (row_of(res, f"DEC-{i}") for i in (201, 202, 203, 204))
        check("book: partial with legs_named 3 / legs_filled 1", a["class"] == "partial" and a["legs_named"] == 3
              and a["legs_filled"] == 1 and a["scope"] == "book", str(a))
        check("book: all legs sold -> followed", b["class"] == "followed" and b["legs_named"] == 3
              and b["legs_filled"] == 3, str(b))
        check("book: no leg sold -> not_executed", c["class"] == "not_executed" and c["legs_named"] == 2
              and c["legs_filled"] == 0, str(c))
        check("book: no parseable legs -> unknown with a reason", d["class"] == "unknown" and d["legs_named"] == 0
              and d["reason"] == "book-level entry with no parseable legs", str(d))
        check("book: other tokens stay excluded", res["excluded"]["non_directional_token"] == 2, str(res["excluded"]))
        check("book: BOOK never in unmapped", "BOOK" not in res["unmapped"], str(res["unmapped"]))
        check("book: book_level counts and CLASSES include partial",
              "partial" in ad.CLASSES and res["book_level"]["counts"] == {
                  "followed": 1, "partial": 1, "contradicted": 0, "not_executed": 1, "consistent_inaction": 0,
                  "unknown": 1}, str(res["book_level"]))
        check("book: partial counted in rates and by_stance", res["counts"]["partial"] == 1
              and res["by_stance"]["DE-RISK"]["counts"]["partial"] == 1, str(res["counts"]))
        check("book: legs parse ignores stance words and numbers",
              ad.parse_legs("DE-RISK AI 31.2% SELL L1 30 and NAV", {"L1"}) == ["L1"])
        # 9. book value from an injected daily series: -4% on 03-12 -> +4.00 vs cash; VWRP -1% -> +3.00 vs benchmark
        ser = pd.Series(0.0, index=pd.bdate_range("2026-03-11", "2026-06-30"))
        ser.loc["2026-03-12"] = -0.04
        px = {"VWRP.L": anchors({"2026-03-10": 100, "2026-04-09": 99})}
        r = run_ad(tmp, ent(207, "2026-03-10", "BOOK", "DE-RISK: SELL L1 30"), fl, prices=px_fn(px),
                   asof="2026-12-31", book_series=ser)
        row = row_of(r, "DEC-207")
        check("book: value vs cash +4.00, vs benchmark +3.00", row["basis"] == "book_vs_cash"
              and row["call_value_pct"]["30"] == 4.0 and row["call_value_vs_benchmark_pct"]["30"] == 3.0
              and row["call_value_pct"]["91"] == 4.0, str(row))
        bc = r["call_value"]["book_calls"]["pooled"]["30"]
        check("book: book_calls pooled stat", close(bc["vs_cash"]["mean"], 4.0) and close(bc["vs_benchmark"]["mean"], 3.0),
              str(bc))
        r_ns = run_ad(tmp, ent(207, "2026-03-10", "BOOK", "DE-RISK: SELL L1 30"), fl, prices=px_fn(px),
                      asof="2026-12-31")
        check("book: no series -> null values", row_of(r_ns, "DEC-207")["call_value_pct"] == {"30": None, "91": None})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- noise_audit
def mkrun(root, name, seats, size=None):
    rows = [{"seat": s, "round": 1, "stance": st, "conviction": cv, "p_thesis": p, "fair_value": fv}
            for s, st, cv, p, fv in seats]
    write(os.path.join(root, name, "verdicts.json"), json.dumps({"status": "ok", "rows": rows}))
    if size is not None:
        write(os.path.join(root, name, "size_book.json"), json.dumps({"size_pct_nav": size}))
    return os.path.join(root, name)


def test_noise():
    tmp = tempfile.mkdtemp()
    try:
        a = mkrun(tmp, "a", [("s1", "LONG", 6, 0.60, 100), ("s2", "AVOID", 7, 0.70, 50),
                             ("s3", "NEUTRAL", 5, None, None)], 2.0)
        b = mkrun(tmp, "b", [("s1", "LONG", 8, 0.65, 102), ("s2", "LONG", 7, 0.55, 54),
                             ("s3", "NEUTRAL", 5, None, None)], 2.5)
        r = na.audit([a, b], "t")
        s = r["seats"]
        check("na: flip detected", s["s2"]["stance_flip"] and not s["s1"]["stance_flip"], "")
        check("na: share flipped", close(r["committee"]["share_flipped"], 0.333, 1e-3),
              str(r["committee"]["share_flipped"]))
        check("na: p_thesis range", close(s["s1"]["p_thesis_range"], 0.05) and close(s["s2"]["p_thesis_range"], 0.15), "")
        check("na: fv rel range", close(s["s1"]["fair_value_rel_range_pct"], 1.98, 1e-2),
              str(s["s1"]["fair_value_rel_range_pct"]))
        check("na: conviction range", close(s["s1"]["conviction_range"], 2.0), "")
        # committee medians: a -> p [0.6, 0.7] = 0.65 ; b -> [0.65, 0.55] = 0.60
        check("na: committee median p_thesis", close(r["committee"]["median_p_thesis"]["a"], 0.65)
              and close(r["committee"]["median_p_thesis"]["b"], 0.60)
              and close(r["committee"]["median_p_thesis_range"], 0.05), str(r["committee"]["median_p_thesis"]))
        check("na: median fair value", close(r["committee"]["median_fair_value"]["a"], 75.0)
              and close(r["committee"]["median_fair_value"]["b"], 78.0), str(r["committee"]["median_fair_value"]))
        check("na: size range pp", close(r["committee"]["size_range_pp"], 0.5), str(r["committee"]["size_range_pp"]))
        check("na: noisy on flips", r["verdict"] == "noisy", r["verdict"])
        calm = [("s1", "LONG", 6, 0.6, 100), ("s2", "AVOID", 7, 0.7, 50)]
        c1, c2, c3 = (mkrun(tmp, "c1", calm, 2.0), mkrun(tmp, "c2", calm, 2.4), mkrun(tmp, "c3", calm, 3.5))
        check("na: within_band", na.audit([c1, c2])["verdict"] == "within_band", "")
        three = na.audit([c1, c2, c3])
        check("na: sizing breach is noisy", three["verdict"] == "noisy"
              and close(three["committee"]["size_range_pp"], 1.5), str(three["verdict"]))
        check("na: thresholds named", na.SIZE_BAND_PP == 1.0 and na.FLIP_BAND == 0.20, "")
        nosize = na.audit([mkrun(tmp, "n1", calm), mkrun(tmp, "n2", calm)])
        check("na: no size_book falls back to flips", nosize["verdict"] == "within_band" and "verdict_note" in nosize, "")
        sk = na.audit([c1, c2, os.path.join(tmp, "missing")])
        check("na: missing folder skipped", len(sk["skipped"]) == 1 and sk["verdict"] == "within_band",
              str(sk["skipped"]))
        out = os.path.join(tmp, "o", "noise.json")
        p = subprocess.run([sys.executable, "noise_audit.py", c1, c2, "--out", out, "--label", "x"], cwd=TOOLS,
                           capture_output=True, text=True)
        check("na: CLI writes --out", p.returncode == 0 and os.path.isfile(out), p.stderr[:80])
        # overlay seat: stance is always NEUTRAL, so the call is the adjustment and the seat's own sizing;
        # a shared size_book.json input has zero range by construction and must not decide the verdict
        def ovrun(name, adj, sz):
            d = mkrun(tmp, name, [], 1.5)
            write(os.path.join(d, "verdicts.json"), json.dumps({"status": "ok", "rows": [
                {"seat": "cro", "round": 1, "stance": "NEUTRAL", "conviction": 7, "overlay": adj,
                 "sizing_pct_nav": sz}]}))
            return d
        o1, o2, o3 = ovrun("o1", "CONSTRAIN", 1.5), ovrun("o2", "HALT-ADDS", 0), ovrun("o3", "CONSTRAIN", 1.2)
        ov = na.audit([o1, o2])
        cro = ov["seats"]["cro"]
        check("na: overlay flip counted", cro["overlay_flip"] and cro["flipped"] and not cro["stance_flip"]
              and ov["committee"]["seats_flipped"] == 1, str(cro))
        check("na: seat sizing range", close(cro["sizing_range_pp"], 1.5)
              and close(ov["committee"]["seat_sizing_max_range_pp"], 1.5)
              and ov["committee"]["seat_sizing_widest"] == "cro", str(ov["committee"]))
        check("na: shared size_book range is zero", close(ov["committee"]["size_range_pp"], 0.0), "")
        check("na: overlay audit noisy", ov["verdict"] == "noisy", ov["verdict"])
        same = na.audit([o1, o3])
        check("na: overlay within band", same["verdict"] == "within_band"
              and not same["seats"]["cro"]["flipped"] and close(same["seats"]["cro"]["sizing_range_pp"], 0.3),
              str(same["seats"]["cro"]))
        wide = na.audit([ovrun("w1", "CONSTRAIN", 0), ovrun("w2", "CONSTRAIN", 1.91)])
        check("na: seat sizing alone makes it noisy", wide["verdict"] == "noisy"
              and wide["committee"]["seats_flipped"] == 0, wide["verdict"])
        check("na: voting seats carry no overlay", r["seats"]["s1"]["overlay"] is None
              and not r["seats"]["s1"]["overlay_flip"], "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_seat_value()
    test_adherence()
    test_legacy_stance_words()
    test_call_value()
    test_book_level()
    test_noise()
    print(f"\n{len(FAILURES)} failure(s)" if FAILURES else "\nall ledger tests passed")
    sys.exit(1 if FAILURES else 0)
