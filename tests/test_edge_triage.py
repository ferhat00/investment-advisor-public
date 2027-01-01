#!/usr/bin/env python3
"""Edge triage (tools/edge_triage.py): the one-line triage, Edge: none routing, and the base rate
reaching round-1 seat prompts without the variant perception. Offline; temp folders only.
Intent: the captain's ask for an edge triage before full runs and base-rate-anchored seats."""
import json
import os
import sys
import shutil

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
import edge_triage  # noqa: E402
import spawn  # noqa: E402
import roster  # noqa: E402
import test_roster as tr  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + name + ("" if ok else f"  -- {detail}"))
    if not ok:
        FAILURES.append(name)


def refused(**kw):
    try:
        edge_triage.validate(**kw)
    except ValueError as e:
        return str(e)
    return ""


GOOD = dict(variant="Street prices the margin recovery as a one-off; capex data says it repeats",
            base_rate=0.46, base_rate_source="UK mid-cap single names vs VWRP.L, 12 months", edge="analytical",
            route=None)


def test_validate():
    rec = edge_triage.validate(**GOOD)
    check("an edge routes to the full run", rec["route"] == "full" and rec["edge"] == "analytical")
    check("the line carries edge, variant, base rate and route",
          edge_triage.render_line(rec) == "Edge: analytical | Variant: Street prices the margin recovery as a one-off; "
          "capex data says it repeats | Base rate: 0.46 (UK mid-cap single names vs VWRP.L, 12 months) | Route: full")
    none = dict(GOOD, edge="none")
    check("Edge: none without a route is refused", "--route" in refused(**none))
    check("Edge: none with a full route is refused", "--route" in refused(**dict(none, route="full")))
    check("Edge: none to a quick run", edge_triage.validate(**dict(none, route="quick"))["route"] == "quick")
    check("Edge: none to a PASS", edge_triage.validate(**dict(none, route="pass"))["route"] == "pass")
    check("an edge cannot be routed to a PASS", "only for Edge: none" in refused(**dict(GOOD, route="pass")))
    check("behavioral is stored as behavioural", edge_triage.validate(**dict(GOOD, edge="behavioral"))["edge"] == "behavioural")
    check("an unknown edge is refused", "--edge" in refused(**dict(GOOD, edge="vibes")))
    for bad in (0, 1, 1.2, -0.1, True, "0.5"):
        check(f"base rate {bad!r} is refused", "probability" in refused(**dict(GOOD, base_rate=bad)))
    check("a missing reference class is refused", "reference class" in refused(**dict(GOOD, base_rate_source=" ")))
    check("an empty variant is refused", "--variant" in refused(**dict(GOOD, variant="")))
    check("a long variant is refused", "one short line" in refused(**dict(GOOD, variant="x" * 241)))
    check("newlines in the variant collapse to one line",
          "\n" not in edge_triage.validate(**dict(GOOD, variant="a\nb"))["variant"])


def test_files_and_seats():
    tmp, rd = tr.run(files={"credit.json": {"net_debt_ebitda": 3.4, "interest_coverage_ebit": 20, "altman_z": 4}})
    try:
        roster.write(rd, roster.plan(rd, tr.DECIDED))
        before = spawn.render(rd, 1, write=False)
        check("no triage, no base-rate sentence in a seat prompt", "Base rate for this question" not in before["texts"]["fundamental"])
        edge_triage.write(rd, **GOOD)
        md = open(os.path.join(rd, "EDGE_TRIAGE.md")).read()
        check("EDGE_TRIAGE.md is one line", md.count("\n") == 1 and md.startswith("Edge: analytical"))
        check("read returns the stored record", edge_triage.read(rd)["base_rate"] == 0.46)
        res = spawn.render(rd, 1, write=False)
        man = json.load(open(os.path.join(rd, "run_manifest.json")))
        for seat in man["roster"]["voting"]:
            t = res["texts"][seat]
            check(f"{seat}: prompt starts from the base rate",
                  "Base rate for this question: 0.46 (UK mid-cap single names vs VWRP.L, 12 months)" in t)
            check(f"{seat}: prompt does not leak the variant perception or the triage files",
                  "Street prices" not in t and "edge_triage" not in t and "EDGE_TRIAGE" not in t)
        check("overlays and baseline do not get the base rate",
              all("Base rate for this question" not in res["texts"][s] for s in ("cro", "baseline")))
        open(os.path.join(rd, "edge_triage.json"), "w").write("{not json")
        check("a corrupt triage file reads as none, never an error", edge_triage.read(rd) is None)
    finally:
        shutil.rmtree(tmp)


def test_guard_lists():
    check("spawn lists edge_triage.json as a round-1 exclusion", "edge_triage.json" in spawn.NEVER_ROUND1)


if __name__ == "__main__":
    test_validate()
    test_files_and_seats()
    test_guard_lists()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
