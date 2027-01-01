"""Offline test for tools/thesis_browser.py (static thesis browser build).

Run: python tests/test_thesis_browser.py
"""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import thesis_browser  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


THESIS = """# ABC — Investment Thesis

## Decision card
| Call | Horizon |
|---|---|
| **BUY** half size. **Conviction 6/10** | 12 months |

> **VERDICT: BUY half size.**

## CIO hard call
> **BUY half size. Conviction 6/10**

| Item | Value |
|---|---|
| Conviction | 6/10 |
| Horizon | 12 months |
| Entry | below 100 |
| Invalidation | close under 80 |
"""

VERDICT = {"schema": 1, "seat": "fundamental", "round": 1, "stance": "LONG", "conviction": 6,
           "currency": "USD", "fair_value": 120, "summary": "cheap", "overlay": None}

DEC = """### DEC-20260201-120000 — 2026-02-01 — ABC test entry (thesis)
- Ticker(s): ABC
- Ref-price: $95.00 USD
- Stance: BUY half size
- Review-by: 2026-08-01
- Outcome: open
- Link: theses/2026-02-01-ABC/THESIS.md
"""


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def main():
    tmp = tempfile.mkdtemp(prefix="tb_test_")
    try:
        theses = os.path.join(tmp, "theses")
        out = os.path.join(tmp, "out")
        for d in ("2026-01-01-ABC", "2026-02-01-ABC"):
            write(os.path.join(theses, d, "THESIS.md"), THESIS)
            write(os.path.join(theses, d, "prices.csv"), "SECRETPRICES,1\n")
            write(os.path.join(theses, d, "sources", "x.txt"), "SECRETSOURCE")
        write(os.path.join(theses, "2026-02-01-ABC", "reports", "fundamental.md"),
              "# Fundamental\n\nbody\n\n## VERDICT — fundamental\n\n```json\n" + json.dumps(VERDICT) + "\n```\n")
        write(os.path.join(tmp, "DECISION_LOG.md"), "# Decision Log\n")
        write(os.path.join(tmp, "decisions", "DEC-20260201-120000.md"), DEC)

        summary = thesis_browser.build(out_dir=out, theses_dir=theses, log_path=os.path.join(tmp, "DECISION_LOG.md"))
        check("summary counts runs", summary["runs"] == 2, str(summary))
        check("summary counts decs", summary["runs_with_dec"] == 1)
        check("no warnings", not summary["warnings"], str(summary["warnings"]))

        idx_path = os.path.join(out, "data", "index.js")
        text = open(idx_path, encoding="utf-8").read()
        prefix = "window.TB_INDEX = "
        check("index.js prefix", text.startswith(prefix))
        rows = json.loads(text[len(prefix):].strip().rstrip(";"))
        check("two rows", len(rows) == 2)
        check("newest first", rows[0]["folder"] == "2026-02-01-ABC")
        new, old = rows[0], rows[1]
        check("ticker/kind", new["ticker"] == "ABC" and new["kind"] == "single-equity")
        check("stance parsed", new["stance"] == "BUY", str(new["stance"]))
        check("DEC attached to right run", [d["id"] for d in new["decs"]] == ["DEC-20260201-120000"] and not old["decs"])
        check("ref price from DEC", new["ref_price"] == 95.0)
        check("seat fair value", new["fv_p50"] == 120 and new["n_seats"] == 1, str(new.get("fv_p50")))

        for r in rows:
            check("run js exists " + r["folder"], os.path.isfile(os.path.join(out, "data", "runs", r["data"])))
        run_js = open(os.path.join(out, "data", "runs", new["data"]), encoding="utf-8").read()
        check("run js wrapper", run_js.startswith('TB_RUN("2026-02-01-ABC", '))
        check("DEC text in run js", "ABC test entry" in run_js)
        check("report included", "reports/fundamental.md" in run_js)
        check("excluded content absent", "SECRETPRICES" not in run_js and "SECRETSOURCE" not in run_js)
        old_js = open(os.path.join(out, "data", "runs", old["data"]), encoding="utf-8").read()
        check("run without reports ok", "THESIS.md" in old_js and '"seats": []' in old_js.replace('"seats":[]', '"seats": []'))
        check("index.html copied", os.path.isfile(os.path.join(out, "index.html")))

        # missing decision log is tolerated; stale run files are cleaned
        write(os.path.join(out, "data", "runs", "stale.js"), "x")
        s2 = thesis_browser.build(out_dir=out, theses_dir=theses, log_path=os.path.join(tmp, "nope", "DECISION_LOG.md"))
        check("missing log tolerated", s2["runs"] == 2 and s2["warnings"])
        check("stale run js removed", not os.path.exists(os.path.join(out, "data", "runs", "stale.js")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if FAILURES:
        print("FAILED:", ", ".join(FAILURES))
        sys.exit(1)
    print("all ok")


if __name__ == "__main__":
    main()
